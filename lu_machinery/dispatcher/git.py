"""Worktree creation and observational Git delivery reporting."""

import contextvars
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import datetime
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlencode

# A checkout that tracks DESCRIPTOR is enrolled in the installed agent deployment; STATE is its ownership manifest.
from lu_machinery.agent_deploy.plan import DESCRIPTOR as AGENT_DEPLOY_DESCRIPTOR
from lu_machinery.agent_deploy.plan import STATE as AGENT_DEPLOY_STATE
from lu_machinery.common import git_credentials, json_depth, profile
from lu_machinery.common.commit_id import COMMIT_ID, is_commit_id
from lu_machinery.common.git_context import origin_tracking_refspec, sanitized_git_env
from lu_machinery.common.git_credentials import canonical_origins as canonical_origins
from lu_machinery.common.git_credentials import verification_credentials
from lu_machinery.common.repo_root import (
    configured_github_slug,
    machinery_path,
    main_checkout_root,
    product_root,
    project_interpreter,
    repos_root,
    state_root,
)
from lu_machinery.common.task_scratch import TaskScratchError, allocate, ensure_scratch_root
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher import scope, shared_checkout, site_deps
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.git_durability import apply_git_durability_env, preserve_git_durability_env
from lu_machinery.orchestration.execution_safe_git import GIT as EXECUTION_SAFE_GIT
from lu_machinery.orchestration.execution_safe_git import run_git as execution_safe_git
from lu_machinery.orchestration.execution_safe_git import safe_git_env
from lu_machinery.orchestration.fleet_repos import ascii_repo_slug, parse_ascii_positive_int, same_repository
from lu_machinery.storage.topology import STORE_FILES

# Default trees excluded from dispatch worktrees.
SPARSE_EXCLUDE_DEFAULT = frozenset({
    "curriculum", "wiki", "data/projects", "data/lexicon", "data/datasets", "data/processed",
    "registry/projects", "registry/lexicon/source-inventory",
    "registry/lexicon/source-inventory-review-decisions", "site/src/content", "site/src/data",
})
# Excluded trees a tool reads from the worktree when an owned path is this prefix
# or under it. Curriculum was measured by running the validator and the fresh-build
# engine: both open registry/lexicon/source-inventory, and the engine opens
# site/src/content for built lesson pages. data/lexicon stays excluded; the evidence
# reader uses the primary checkout when the worktree has no copy.
OWNED_PATH_INPUTS = {
    "curriculum": frozenset({"registry/lexicon/source-inventory", "site/src/content"}),
    "tests/projects/open_model_data": frozenset({"data/projects"}),
    "scripts/projects/open_model_data": frozenset({"data/projects"}),
}
GIT_BINARY = shutil.which("git", path=os.defpath)
# Bound for each explicit fetch of the ownership walk. On the 8 GB public repository
# the bounded fetch measured about one second and the blob-less full-history fallback
# about three; 60 seconds leaves headroom for a slow link without hanging a settling task.
VERIFICATION_FETCH_TIMEOUT = 60
# Committer-clock slack below the task start date. Speed depends on this value;
# correctness does not, because _complete_since_task_base checks the fetched graph.
HISTORY_SLACK_SECONDS = 86400
# One apply measured 2.2 s on learn-ukrainian (947 outputs). It runs under the worktree lock, so the bound
# also caps how long a hung deployer delays other creations and attachments.
AGENT_DEPLOY_TIMEOUT = 120


class VerificationFetchError(subprocess.CalledProcessError):
    """A transport refusal with only allow-listed, non-sensitive diagnostics."""

    def __init__(self, code: int, stderr: str):
        reasons = (
            ("couldn't find remote ref", "remote ref missing"),
            ("not our ref", "remote object missing"),
            ("Authentication failed", "authentication failed"),
            ("could not read Username", "authentication unavailable"),
            ("Could not resolve host", "host resolution failed"),
            ("Failed to connect", "connection failed"),
            ("no commits selected for shallow requests", "shallow request selected no commits"),
        )
        http = re.search(r"The requested URL returned error: ([45][0-9]{2})\b", stderr)
        self.reason = (f"HTTP {http[1]}" if http else
                       next((reason for marker, reason in reasons if marker in stderr), "unclassified transport error"))
        super().__init__(code, ["git", "fetch"], output="", stderr=self.reason)
        # BaseException retains the original constructor arguments for repr and pickling.
        self.args = (code, self.reason)

    def __str__(self) -> str:
        return f"git fetch failed (exit {self.returncode}; {self.reason})"


def _ownership_fetch(run, record: dict, *args: str, phase: str) -> None:
    """Retain classified failures and give recoverable transport errors one retry."""
    for attempt in (1, 2):
        try:
            run("fetch", "--no-tags", "--no-write-fetch-head", "--filter=blob:none", *args,
                timeout=VERIFICATION_FETCH_TIMEOUT)
            return
        except (VerificationFetchError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            record.setdefault("owned_paths_fetch_failures", []).append({
                "phase": phase, "attempt": attempt,
                "reason": (exc.reason if isinstance(exc, VerificationFetchError) else
                           "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "unclassified transport error"),
                "returncode": getattr(exc, "returncode", None)})
            if attempt == 2 or (isinstance(exc, VerificationFetchError) and
                                exc.reason in {"remote ref missing", "remote object missing"}):
                raise


def _verification_git(path: Path, *args: str, strip: bool = True, git_dir: Path | None = None,
                      timeout: float = 30, credential_remote: str | None = None) -> str:
    """Use the system Git with no inherited Git configuration or process redirects."""
    if not GIT_BINARY:
        raise ValueError("system Git unavailable")
    env = {key: os.environ[key] for key in ("HOME", "SSH_AUTH_SOCK", "GH_CONFIG_DIR", "XDG_CONFIG_HOME")
           if key in os.environ}
    env.update(PATH=os.defpath, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    apply_git_durability_env(env)
    credentials = verification_credentials(credential_remote) if credential_remote else []
    try:
        output = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [GIT_BINARY, "--no-replace-objects", "-c", "core.alternateRefsCommand=",
             "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never",
             "-c", "maintenance.auto=false", "-c", "gc.auto=0",
             *(arg for setting in credentials for arg in ("-c", setting)),
             *([f"--git-dir={git_dir}"] if git_dir else []), "-C", str(path), *args],
            capture_output=True, text=True, check=True, timeout=timeout, env=env,
        ).stdout
    except subprocess.CalledProcessError as exc:
        # Neither transport/helper output nor a credential-bearing URL may
        # become a delivery error, traceback, or durable task record.
        if args[0] == "fetch":
            raise VerificationFetchError(exc.returncode, exc.stderr or "") from None
        raise subprocess.CalledProcessError(exc.returncode, [GIT_BINARY, args[0]],
                                            output="", stderr="isolated Git command failed") from None
    except subprocess.TimeoutExpired as exc:
        raise subprocess.TimeoutExpired([GIT_BINARY, args[0]], exc.timeout) from None
    return output.strip() if strip else output


def verification_origin(path: Path) -> str:
    entries = [entry.partition("\n") for entry in
               _verification_git(path, "config", "--null", "--includes", "--list", strip=False).split("\0") if entry]
    if any(key.startswith("alias.") or (key.startswith("url.") and
           key.endswith((".insteadof", ".pushinsteadof"))) for key, _, _ in entries):
        raise ValueError("worker Git aliases or URL rewrites cannot be verified")
    urls = [value for key, _, value in entries if key == "remote.origin.url"]
    if len(urls) != 1 or not urls[0] or urls[0].startswith("-"):
        raise ValueError("ownership verification requires one origin URL")
    return urls[0]


def _complete_since_task_base(run, shallow: Path, task_base: str) -> bool:
    """Whether the fetched graph is enough to walk the delivery above the task start.

    Callers walk from the delivery tip, excluding the task start and the upstream
    tip. Single-parent commits are diffed against their parent and
    merges are re-run, which recomputes the merge bases of their parents.

    Every commit the walk inspects needs its real parents. A bounded fetch records
    each shallow boundary commit without parents, so no boundary may lie on a
    tip's path above the task start. A boundary parent is itself present with its
    tree, so a single-parent diff against it is exact.

    A merge in the inspected range needs the complete ancestry of its parents to
    be recomputed. A graph with shallow boundaries does not provide it, so a
    delivery with any merge above the task start requires non-shallow history.
    """
    tips = ("refs/heads/delivery", "refs/heads/upstream")
    return (task_base in run("rev-list", *tips).split()
            and set(shallow.read_text().split()).isdisjoint(run("rev-list", *tips, "--not", task_base).split())
            and not run("rev-list", "--min-parents=2", "refs/heads/delivery", "--not", task_base))


@contextmanager
def _private_remote_git(task_id: str, remote: str, tip: str | None = None):
    """Use one recorded URL in the ownership verifier's private Git namespace."""
    scratch = allocate(task_id + "-ownership")
    try:
        run = partial(_verification_git, scratch.payload_dir, git_dir=scratch.payload_dir, credential_remote=remote)
        # Only ls-remote works independently of the object format. Fetch must parse the pinned refspecs.
        object_format = "sha256" if tip is not None and len(tip) == 64 else "sha1"
        run("init", "--bare", "--template=", f"--object-format={object_format}")
        for key, value in (("maintenance.auto", "false"),
                           ("remote.origin.url", remote), ("remote.origin.promisor", "true"),
                           ("remote.origin.partialCloneFilter", "blob:none"),
                           ("extensions.partialClone", "origin")):
            run("config", key, value)
        yield run, scratch.payload_dir
    finally:
        try:
            scratch.remove()
        finally:
            scratch.preserve()


class OriginBaseRequired(ValueError):
    """``ref`` is not the ``origin/<branch>`` form ownership verification accepts."""


def verifiable_origin_base(ref: str) -> str:
    """The base ownership verification accepts: ``refs/remotes/`` stripped, then ``origin/<branch>``.

    A commit SHA, a local branch name, and any other ref raise ``OriginBaseRequired``.
    Dispatch refuses a workspace-write ``--base`` with this check instead of copying it.
    """
    base = ref.removeprefix("refs/remotes/")
    if not base.startswith("origin/"):
        raise OriginBaseRequired("ownership verification requires an origin base")
    return base


@contextmanager
def ownership_git(record: dict, head: str | None = None):
    """Walk trusted remote objects in a private config/ref namespace.

    Fetch the exact exit snapshot, or the attributed merged pull request's final
    ``head``, by commit ID. The caller establishes publication independently.
    Pin the recorded base and start and the remote default HEAD for a branch walk.
    A merged pull request instead uses its verified pre-merge parent so its own
    commits cannot disappear from the walk when they reach the default branch.

    A command-line include.path override is not a local-config sandbox. A fresh
    bare Git directory excludes both worker config and config.worktree,
    their includes, grafts and replacement refs. Objects and refs come only from
    the remote URL recorded before provider execution. No local objects are reused.

    The transfer is blob-less and starts at the task start date, so it stays small
    on a multi-gigabyte repository. Blobs are fetched lazily from the same URL only
    when a merge must be re-run. If a remote tip is dated before the cutoff (clock
    skew), that bounded history does not reach the task start on every path, or the
    delivery contains a merge, the full blob-less history is fetched instead and
    must leave the repository unshallow.

    The explicit fetches get VERIFICATION_FETCH_TIMEOUT. Lazy blob transfers run
    inside the caller's commands and share those commands' 30-second timeout.
    """
    from lu_machinery.dispatcher import ownership

    remote = record["worktree_remote_url"]
    if verification_origin(Path(record["worktree_path"])) != remote:
        raise ValueError("origin URL changed since dispatch")
    base = verifiable_origin_base(record["worktree_base_ref"])
    base_sha, start_sha = ownership.task_base_and_start(record)
    delivery_ref = f"refs/heads/{record['worktree_branch']}"
    allowed_refs = set(_delivery_refs(record))
    # Ignore unrecorded branch names so an observed ref cannot widen delivery trust.
    if record.get("remote_ref") in allowed_refs:
        delivery_ref = record["remote_ref"]
    base_ref = f"refs/heads/{base.removeprefix('origin/')}"
    delivery_sha = record["head_sha"] if head is None else head
    if not is_commit_id(delivery_sha):
        raise ValueError("delivery head must be a full object name")
    if head is None and record.get("remote_ref") and record.get("remote_head_sha") != delivery_sha:
        raise ValueError("remote delivery tip does not match snapshot")
    pinned_objects: tuple[str, ...] = (f"+{delivery_sha}:refs/heads/delivery", f"+{start_sha}:refs/ownership/start")
    if base_sha != start_sha:
        pinned_objects += (f"+{base_sha}:refs/ownership/base",)
    with _private_remote_git(record["task_id"], remote, delivery_sha) as (run, git_dir):
        run("check-ref-format", base_ref)
        upstream_sha = start_sha
        if head is None:
            default_branch, upstream_sha = _advertised_default(run)
            if delivery_ref in {base_ref, f"refs/heads/{default_branch}"}:
                raise ValueError("delivery ref must differ from base ref")
        refspecs = (f"+{upstream_sha}:refs/heads/upstream", *pinned_objects)
        try:
            _ownership_fetch(run, record, "--depth=1", "--", "origin", *refspecs, phase="initial")
        except VerificationFetchError as exc:
            if exc.reason in {"remote ref missing", "remote object missing"}:
                # A bundled fetch cannot identify which requested object was absent.
                try:
                    _ownership_fetch(run, record, "--depth=1", "--", "origin",
                                     base_sha, phase="recorded-base")
                except VerificationFetchError as base_exc:
                    if base_exc.reason in {"remote ref missing", "remote object missing"}:
                        raise ownership.TaskBaseError("WORKTREE_BASE_SHA_NOT_COMMIT") from None
                    raise
            raise
        ownership.verify_task_commits(run, base_sha, start_sha)
        since = int(run("show", "-s", "--format=%ct", start_sha)) - HISTORY_SLACK_SECONDS
        # Git selects no history below a tip dated before the cutoff and aborts the
        # bounded fetch; its message does not reach HTTPS clients, so decide by date.
        bounded = min(map(int, run("show", "-s", "--format=%ct", "refs/heads/upstream",
                                   "refs/heads/delivery").split())) >= since
        if bounded:
            _ownership_fetch(run, record, f"--shallow-since=@{since}", "--", "origin", *refspecs,
                             phase="bounded-history")
        if run("rev-parse", "--is-shallow-repository") == "true" and (
            not bounded or base_sha != start_sha or not _complete_since_task_base(run, git_dir / "shallow", start_sha)
        ):
            # A takeover can rewrite the original tip. Fetch its history explicitly so
            # excluding the recorded start still excludes its inherited ancestors.
            _ownership_fetch(run, record, "--unshallow", "--", "origin", *refspecs, phase="full-history")
            if run("rev-parse", "--is-shallow-repository") != "false":
                raise ValueError("full history could not be fetched")
        ownership.verify_base_ancestry(run, base_sha, start_sha)
        if run("rev-parse", "--verify", "refs/heads/upstream^{commit}") != upstream_sha:
            raise ValueError("remote upstream tip does not match fetched commit")
        if run("rev-parse", "--verify", "refs/heads/delivery^{commit}") != delivery_sha:
            raise ValueError("remote delivery tip does not match snapshot")
        yield run


# Only the lesson repository has these inputs. Even without sibling courses, a life plus
# the shared tools exceeds 350 MB with the docs, test fixtures and Atlas data present.
_COURSES = {"bio": "bio/entries", "hist": "history/lessons", "a1": "a1/lessons"}
_DATA = "site/src/data"
_VERSIONS = "site/page-versions"
_BLOBS = f"{_VERSIONS}/blobs"
_COURSE_DIRS = {f"{_DATA}/{path.split('/')[0]}" for path in _COURSES.values()}
_READER_TREES = {"docs", "plans", "tests", "registry/atlas", "scripts/projects", "site/public/audio"}
_PAGE_TREES = {"docs", "tests/fixtures", "registry/atlas", f"{_DATA}/etymology-manifest.json"}
LESSON_TREES = _COURSE_DIRS | {_BLOBS} | _READER_TREES | _PAGE_TREES


def lesson_pages(paths, label: str | None) -> set[str]:
    """The version directory says hist, but the source directory says history."""
    pages = {label} if label else set()
    for path in paths:
        root = scope._literal_root(path) or ""
        for kind, source in _COURSES.items():
            for prefix in (f"{_DATA}/{source}/", f"{_VERSIONS}/{kind}/"):
                if root.startswith(prefix):
                    pages.add(f"{kind}/{root.removeprefix(prefix).split('/')[0]}")
    return {p for p in pages if re.fullmatch(r"(?:bio|hist|a1)/[a-z0-9-]+", p)}


def sparse_excludes(includes=(), owned_paths=(), *, lesson=False, reader=False, pages=()) -> list[str]:
    includes = {name.strip().strip("/") for name in includes}
    allowed = SPARSE_EXCLUDE_DEFAULT | LESSON_TREES if lesson else SPARSE_EXCLUDE_DEFAULT
    if includes - allowed:
        raise ValueError("--sparse-include must name a default-excluded tree: " + ", ".join(sorted(allowed)))
    roots = {root for path in owned_paths if (root := scope._literal_root(path))}
    defaults = set(SPARSE_EXCLUDE_DEFAULT)
    if lesson:
        defaults.update(_COURSE_DIRS, {_BLOBS})
        if reader:
            defaults.update(_READER_TREES)
        elif pages or any(root == d or root.startswith(d + "/") for root in roots for d in _COURSE_DIRS):
            defaults.update(_PAGE_TREES)
            roots.update(f"{_DATA}/{_COURSES[p.split('/')[0]]}" for p in pages)
        # A page may own the blob directory for new editions. Keep its old blobs by digest below.
        roots = {r for r in roots if not r.startswith(_BLOBS + "/") and not (pages and r == _BLOBS)}
        roots.update(includes & (LESSON_TREES | {_DATA}))
    for root in roots:
        includes.update(tree for tree in defaults
                        if root == tree or root.startswith(tree + "/") or tree.startswith(root + "/"))
        for prefix, trees in OWNED_PATH_INPUTS.items():
            if root == prefix or root.startswith(prefix + "/"):
                includes.update(trees)
    return sorted(defaults - includes)


def _page_blobs(run_git, path: Path, sha: str, pages, owned_paths) -> set[str]:
    """Read the pinned tree, never the primary checkout. Later receipts can have their own named manifests."""
    keep = {root for raw in owned_paths if (root := scope._literal_root(raw)) and root.startswith(_BLOBS + "/")}
    for page in sorted(pages):
        directory = f"{_VERSIONS}/{page}/"
        names = run_git(path, "ls-tree", "-rz", "--name-only", sha, "--", directory, raw=True)
        for name in names.split("\0"):
            if not re.fullmatch(r"[a-f0-9]{64}/(?:manifest|[a-f0-9]{64})\.json", name.removeprefix(directory)):
                continue
            try:
                manifest = json_depth.loads(run_git(path, "cat-file", "blob", f"{sha}:{name}"), max_depth=json_depth.MAX_DEPTH_CEILING)
                for digest in manifest["files"].values():
                    if re.fullmatch("[a-f0-9]{64}", digest):
                        keep.add(f"{_BLOBS}/{digest}")
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                raise ValueError("Unreadable page version manifest. Use --full-checkout to repair it.") from None
    return keep


def _lesson_patterns(run_git, path: Path, sha: str, excluded: list[str], pages, reader: bool, owned_paths) -> list[str]:
    """Exclude existing files only in the new writer cuts. Git refuses ordinary add under a negative directory."""
    extra = set(excluded) & (LESSON_TREES | {_DATA})
    patterns = [f"!/{name}/" for name in excluded if name not in extra]
    if _DATA in extra:
        extra -= _COURSE_DIRS
    if reader:
        patterns.extend(f"!/{name}/" for name in sorted(extra))
        for page in sorted(pages):
            kind, slug = page.split("/")
            plans = {"bio": "bio-drafts", "hist": "history-drafts", "a1": "a1-course/lessons"}[kind]
            patterns.extend((f"/{_DATA}/{_COURSES[kind]}/{slug}/", f"/plans/{plans}/{slug}/",
                             f"/plans/{plans}/{slug}-sources/", f"/plans/teacher-reads/{page}.json",
                             f"/{_DATA}/language-checks/{page}.json", f"/{_DATA}/source-checks/{page}.json"))
            if kind == "a1":
                patterns.append(f"/site/public/audio/{page}/")
    keep = _page_blobs(run_git, path, sha, pages, owned_paths) if _BLOBS in extra else set()
    if reader:
        patterns.extend(f"/{name}" for name in sorted(keep) if re.fullmatch(_BLOBS + r"/[a-f0-9]{64}", name))
    elif extra:
        names = run_git(path, "ls-tree", "-rz", "--name-only", sha, "--", *sorted(extra), raw=True)
        for name in names.split("\0"):
            # Leave wildcards, controls and undecodable Git bytes (surrogate escapes) out of the text rules.
            if name and name not in keep and name.isprintable() and not any(c in name for c in "*?[\\") and not name.endswith(" "):
                patterns.append(f"!/{name}")
    if "docs" in extra:
        patterns.extend(("/docs/workflow/**", "/docs/runbooks/**"))
    if _DATA not in excluded:
        # Astro imports both redirect lists even for a single A1 unit test.
        patterns.extend(("/site/src/data/bio/retired.mjs", "/site/src/data/history/retired.mjs"))
    return patterns


def _git(path: Path, *args: str, isolate: bool = False, strip: bool = True, env: dict | None = None,
         raw: bool = False, stdin: str | None = None) -> str:
    """Git's output as text. ``raw`` keeps every byte of file names: text mode folds CR and CRLF into LF."""
    run_env = {**(sanitized_git_env(strip_config_injection=True) if isolate else os.environ), "GIT_TERMINAL_PROMPT": "0",
               **(env or {})}
    if isolate:
        preserve_git_durability_env(run_env)
    output: str | bytes = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=not raw, input=stdin,
        check=True,
        timeout=30,
        env=run_env,
    ).stdout
    if isinstance(output, bytes):
        return os.fsdecode(output)
    return output.strip() if strip else output


def _fleet_repos_path() -> Path:
    return profile.config_path("fleet_repos", default=machinery_path("config/fleet_repos.yaml"))


def pin_settlement_registry() -> None:
    """Load the registry for Git, guarded worktree removal, and closeout before provider execution."""
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    git_credentials.repository_registry(git_credentials.default_config_path())
    git_credentials.repository_registry(_fleet_repos_path())
    load_fleet_repos()


def repository_key(name: str | None) -> str | None:
    """The fleet key of a registered GitHub ``owner/name``; any other name, a key included, comes back unchanged."""
    if name is None or "/" not in name or not name.isascii():
        return name
    for key, item in git_credentials.repository_registry(_fleet_repos_path()).items():
        slugs = (item.get("github"), item.get("alternate_github"), configured_github_slug() if item.get("default") else None)
        if name.casefold() in {slug.casefold() for slug in slugs if slug}:
            return key
    return name


def listed_keys(repos: Mapping[str, dict]) -> str:
    """Public diagnostics must not enumerate private targets."""
    return ", ".join(sorted(key for key, row in repos.items()
                            if row.get("visibility") != "private" and not str(row.get("role")).startswith("private-")))


def resolve_repo(key: str | None = None) -> tuple[Path, dict]:
    repos = git_credentials.repository_registry(_fleet_repos_path())
    key = key or next((name for name, item in repos.items() if item.get("default")), None)
    if key not in repos:
        raise ValueError(f"unknown repository key: use {listed_keys(repos)} or a registered GitHub owner/name")
    item = {**repos[key], "key": key}
    slug = configured_github_slug() if item.get("default") else None
    if slug is not None:
        # A configured slug names the default repository (#12681); unset, the catalog's value stands.
        item["github"] = slug
    if item.get("default"):
        return main_checkout_root(product_root()).resolve(), item
    if not item.get("local_name", "").strip():
        raise ValueError("repository registry entry requires a local name")
    sibling = repos_root() / item["local_name"]
    if item.get("external"):
        if sibling.is_symlink() or (sibling / ".git").is_symlink() or not (sibling / ".git").is_dir():
            raise ValueError("external repository requires a primary sibling checkout")
        if verification_origin(sibling) not in canonical_origins(item):
            raise ValueError("external checkout origin does not match the registered repository")
    return sibling.resolve(), item


def publish_start(repo: Path, repository: dict, branch: str, task_id: str, *, label: str = "publish branch") -> tuple[str, str]:
    """Start published fix rounds at origin's tip without moving the local PR branch."""
    remote = verification_origin(repo)
    if remote not in canonical_origins(repository):
        raise ValueError(f"{label} origin must match the registered canonical repository URL")
    source = f"refs/heads/{branch}"
    with _private_remote_git(task_id, remote) as (run, _):
        try:
            advertised = run("ls-remote", "--exit-code", "--heads", "--", "origin", source)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 2:
                raise
            raise ValueError(f"branch_absent_on_remote: {label} is absent from the canonical remote: {branch}") from None
        fields = advertised.split()
        if len(fields) != 2 or fields[1] != source or not is_commit_id(fields[0]):
            raise ValueError(f"{label} must advertise one full object name")
        sha = fields[0]
    # Materialize the immutable advertised object, never a worker-writable ref.
    # Shared URL rewrites can make this transfer fail, but cannot change its SHA.
    _verification_git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--", remote,
                      sha, timeout=VERIFICATION_FETCH_TIMEOUT, credential_remote=remote)
    return sha, remote


def review_branch_start(repo: Path, repository: dict, branch: str, task_id: str, *, base: str | None = None) -> str:
    """The remote head a read-only ``--branch`` dispatch checks out (#12441).

    The local ``refs/heads/<branch>`` is never consulted or moved: the advertised
    remote object is fetched by SHA, exactly as a published write start. A
    commit-SHA ``--base`` naming a different commit is refused typed instead of
    being silently ignored; a ref ``--base`` (the ``origin/main`` default) stays
    the review's base ref and does not name the checkout commit.
    """
    sha, _remote = publish_start(repo, repository, branch, task_id, label="review branch")
    # A hex base is a pin. Never let rev-parse expand a prefix into the advertised SHA.
    if base and re.fullmatch(r"[0-9a-fA-F]+", base) and (not is_commit_id(base) or base != sha):
        raise ValueError(
            f"read_only_branch_base_mismatch: --base {base} is not the full remote head of {branch} ({sha}); "
            "drop --base or pass the remote head"
        )
    return sha


def worktree_plan(repo: Path, agent: str, task_id: str, base: str, cwd=None, worktree=None, *, exact=False):
    branch = f"{agent}/{task_id}"
    parent = repo / ".worktrees" / "dispatch" / agent
    path = Path(cwd or worktree or parent / task_id).absolute()
    resolved = path.resolve()
    if not resolved.is_relative_to(parent.resolve()) or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("worktree must be inside the agent's dispatch directory without symlinks")
    if cwd:
        if Path(_git(path, "rev-parse", "--show-toplevel")).resolve() != path.resolve():
            raise ValueError("cwd must name an existing dispatch worktree root")
        if Path(_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != repo / ".git":
            raise ValueError("cwd belongs to a different repository")
        branch = _git(path, "symbolic-ref", "--short", "HEAD")
    if exact:
        # A published start is used verbatim; shared replace refs must not re-resolve it.
        if not is_commit_id(base):
            raise ValueError("exact start must be a full object name")
        _verification_git(repo, "cat-file", "-e", f"{base}^{{commit}}")
        return path, branch, base
    if not cwd and base in {"origin/main", "refs/remotes/origin/main"}:
        # Fetch the explicit ref even in a clone with a narrow fetch mapping.
        with fetch_lock(repo):
            try:
                remote = verification_origin(repo)
                _verification_git(repo, "fetch", "--no-tags", "--no-prune", "--no-prune-tags", "--refmap=",
                                  "--no-recurse-submodules", "--no-write-fetch-head", "--", "origin",
                                  origin_tracking_refspec("main"), timeout=VERIFICATION_FETCH_TIMEOUT,
                                  credential_remote=remote)
            except (ValueError, VerificationFetchError) as exc:
                raise ValueError(f"worktree_base_fetch_failed: origin/main: {exc}") from None
            except subprocess.TimeoutExpired:
                raise ValueError("worktree_base_fetch_failed: origin/main: git fetch timed out") from None
            sha = _verification_git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        return path, branch, sha
    sha = _git(path if cwd else repo, "rev-parse", "--verify", f"{('HEAD' if cwd else base)}^{{commit}}")
    return path, branch, sha


_HELD_WORKTREE_LOCKS: contextvars.ContextVar[frozenset[tuple[int, str]]] = contextvars.ContextVar(
    "held_dispatch_worktree_locks", default=frozenset()
)


@contextmanager
def _file_lock(
    lock_file: Path,
    *,
    busy_message: str,
    timeout: float | None = None,
    create_parent: bool = False,
) -> Iterator[None]:
    """Acquire an exclusive flock on ``lock_file`` with same-context reentrancy."""
    if create_parent:
        lock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved = str(lock_file.parent.resolve() / lock_file.name)
    key = (os.getpid(), resolved)
    if key in _HELD_WORKTREE_LOCKS.get():
        yield
        return
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "rb") as lock:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if deadline is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(busy_message) from None
                time.sleep(0.05)
        token = _HELD_WORKTREE_LOCKS.set(_HELD_WORKTREE_LOCKS.get() | {key})
        try:
            yield
        finally:
            _HELD_WORKTREE_LOCKS.reset(token)


# Bounds creation's wait on the short shared .git metadata lock, matching worktree_claims.DEFAULT_LOCK_TIMEOUT_S.
WORKTREE_LOCK_TIMEOUT = 30.0


@contextmanager
def worktree_lock(repo: Path, *, timeout: float | None = None) -> Iterator[None]:
    """Short repository metadata lock for shared ``.git`` config and worktree registration."""
    with _file_lock(
        repo / ".git" / "dispatch-worktree.lock",
        busy_message="dispatcher worktree attachment lock busy",
        timeout=timeout,
    ):
        yield


@contextmanager
def fetch_lock(repo: Path, *, timeout: float | None = None) -> Iterator[None]:
    """Serialize origin/main fetches without blocking worktree creation, attachment, or removal."""
    with _file_lock(
        repo / ".git" / "dispatch-fetch.lock",
        busy_message="dispatcher fetch lock busy",
        timeout=timeout,
    ):
        yield


@contextmanager
def review_budget_lock(
    repo_slug: str,
    *,
    tasks_root: Path | None = None,
    timeout: float | None = None,
) -> Iterator[None]:
    """Serialize review-budget check through task-record publication per repository."""
    root = tasks_dir() if tasks_root is None else tasks_root
    key = hashlib.sha256(repo_slug.encode("utf-8")).hexdigest()[:32]
    lock_file = root.parent / "locks" / "review-budget" / f"{key}.lock"
    with _file_lock(
        lock_file,
        busy_message="dispatcher review budget lock busy",
        timeout=timeout,
        create_parent=True,
    ):
        yield


def worktree_path_lock(repo: Path, path: Path, *, timeout: float | None = None):
    """Hold the canonical per-worktree lock shared with ``worktree_claims`` removers."""
    from lu_machinery.orchestration import worktree_claims

    return worktree_claims.worktree_lock(
        path,
        lock_dir=worktree_claims.repository_lock_dir(worktree_claims.control_plane_root(repo)),
        timeout_s=timeout,
    )


def _worktree_config_enabled(repo: Path) -> bool:
    """True when ``repo/.git/config`` already sets ``extensions.worktreeConfig = true``."""
    try:
        text = (repo / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    in_extensions = False
    value: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            in_extensions = line.lower() == "[extensions]"
            continue
        if in_extensions and "=" in line:
            key, _, val = line.partition("=")
            if key.strip().lower() == "worktreeconfig":
                value = val.split("#", 1)[0].split(";", 1)[0].strip().lower()
    return value == "true"


def create_worktree(repo: Path, path: Path, branch: str, sha: str, *, full_checkout=False, sparse_include=(),
                    owned_paths=(), lesson=False, reader=False, pages=(),
                    exact=False, registration: dict | None = None, creator_actor: str | None = None,
                    on_reserved=None, deploy_agents: bool = False, preview: bool = False,
                    branch_goes: bool = False, withheld_paths=()) -> None:
    """Create a task worktree; ``registration`` (see register_worktree) also keeps its registry entry true.

    ``deploy_agents`` (write tasks) applies the checkout's agent deployment (``deploy_agent_extensions``) under
    the per-worktree lock, so an attachment waits for it without blocking other worktrees. A deployment that
    refuses raises, so the task never launches; the tree it leaves stays attributed like any other failed
    creation's. ``preview`` (a dry run) only refuses a taken path or branch, and creates nothing;
    ``branch_goes`` says the start first removes that branch with an earlier run's tree.

    The entry is written before the tree exists and confirmed after, all under the per-worktree lock that
    settlement removes (and archives) under, so a later dispatch to the same path cannot interleave.
    Only shared ``.git`` metadata mutation (``config`` + ``worktree add --no-checkout``) holds the short
    repository lock. With ``on_reserved``, an absent path is attributed under the same per-worktree lock
    before the exclusive ``mkdir`` reserves it. Thus even a death immediately after ``mkdir`` leaves
    attribution. A failure removes the reservation only while it is still empty; attribution must survive
    until the tree is verifiably gone.
    """
    if preview:
        if os.path.lexists(path):
            raise ValueError(f"worktree path already exists: {path}")
        with suppress(subprocess.SubprocessError):  # a repository that cannot be listed fails on its own in the start
            if f"worktree {path}" in _git(repo, "worktree", "list", "--porcelain", isolate=True).splitlines():
                raise ValueError(f"worktree path is missing but still registered in Git: {path}")
            if not branch_goes and f"refs/heads/{branch}" in _git(
                    repo, "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}", isolate=True).splitlines():
                raise ValueError(f"branch already exists: {branch}")
        return
    excluded = sparse_excludes(sparse_include, owned_paths, lesson=lesson, reader=reader, pages=pages)
    # A published start is checked out as that exact object, not a shared replacement.
    no_replace = ("--no-replace-objects",) if exact else ()

    def run_git(where, *args, **kwargs):
        return _git(where, *no_replace, *args, isolate=True, **kwargs)

    path.parent.mkdir(parents=True, exist_ok=True)
    # Hold the per-worktree lock across creation; take the short repository lock only for shared .git metadata.
    with worktree_path_lock(repo, path):
        if registration:
            register_worktree(path=path, branch=branch, sha=sha, **registration)
        reserved = False
        def ensure_config() -> None:
            if not _worktree_config_enabled(repo):
                run_git(repo, "config", "--local", "extensions.worktreeConfig", "true")

        def apply_sparse() -> None:
            if full_checkout and not withheld_paths:
                run_git(path, "sparse-checkout", "disable")
            elif lesson and not full_checkout:
                patterns = ["/*", *_lesson_patterns(run_git, path, sha, excluded, pages, reader, owned_paths)]
                patterns.extend(f"!/{name}" for name in withheld_paths)
                run_git(path, "sparse-checkout", "set", "--no-cone", "--stdin", stdin="\n".join(patterns) + "\n")
            else:
                # Mandatory exclusions also cover files/symlinks at a withheld directory's name.
                optional = [] if full_checkout else excluded
                run_git(path, "sparse-checkout", "set", "--no-cone", "--", "/*",
                        *(f"!/{name}/" for name in optional), *(f"!/{name}" for name in withheld_paths))

        try:
            seed_root = repo / ".git" / "dispatch-checkout-seed"
            if on_reserved is not None:
                with worktree_lock(repo, timeout=WORKTREE_LOCK_TIMEOUT):
                    if os.path.lexists(path):
                        raise FileExistsError(f"worktree path already exists: {path}")
                    on_reserved()
                    path.mkdir()
                    reserved = True
            if withheld_paths or not shared_checkout.try_shared_worktree(
                repo, path, branch, sha, seed_root=seed_root, timeout=WORKTREE_LOCK_TIMEOUT,
                run_git=run_git, repo_lock=lambda: worktree_lock(repo, timeout=WORKTREE_LOCK_TIMEOUT),
                ensure_config=ensure_config, apply_sparse=apply_sparse,
            ):
                with worktree_lock(repo, timeout=WORKTREE_LOCK_TIMEOUT):
                    ensure_config()
                    run_git(repo, "worktree", "add", "--no-checkout", "--no-track", "-b", branch, str(path), sha)
                apply_sparse()
                run_git(path, "reset", "--hard", sha)
            if deploy_agents:
                deploy_agent_extensions(path, sha)
            from lu_machinery.orchestration.worktree_claims import new_helper_creator, publish_helper_creator

            receipt_path, receipt = new_helper_creator(
                path.resolve(), repo_root=repo,
                actor=creator_actor or os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID") or f"uid:{os.getuid()}",
                source="dispatcher_helper", reason=f"dispatcher helper created {branch}",
            )
            publish_helper_creator(receipt_path, receipt)
            if registration:
                confirm_worktree(registration["registry"], path)
                _install_refresh_hooks(path, registration["registry"])
        except BaseException as exc:
            if reserved:
                with suppress(OSError):
                    path.rmdir()  # only an empty reservation: git's partial output, if any, stays for inspection
            if registration:
                # Reconciling the registry is cleanup. Its own error must not replace the creation error.
                try:
                    _reconcile_failed_creation(repo, registration["registry"], path, f"{type(exc).__name__}")
                except BaseException as cleanup_exc:
                    text = f"{type(cleanup_exc).__name__}: {cleanup_exc}"[:300]
                    logging.getLogger(__name__).warning("worktree registry reconcile failed: %s", text)
                    try:
                        exc.add_note(f"worktree registry reconcile failed: {text}")
                    except BaseException as again:
                        logging.getLogger(__name__).warning(
                            "worktree registry reconcile failed: %s", f"{type(again).__name__}: {again}"[:300]
                        )
            raise
    # Outside the lock: a store miss runs one npm install, and other creations must not wait for it.
    site_deps.provision(repo, path)


def _git_failure(step: str, exc: BaseException) -> ValueError:
    """``agent_deploy_failed`` for a Git step of the deployment that could not run or failed."""
    detail = (f"exit {exc.returncode}" if isinstance(exc, subprocess.CalledProcessError)
              else "timed out" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__)
    return ValueError(f"agent_deploy_failed: git {step} failed ({detail})")


def _agent_deploy(root: Path, *args: str) -> str:
    """Run the deployer on the checkout at ``root`` and return its stdout; any failure is ``agent_deploy_failed``."""
    try:
        interpreter = project_interpreter(env=os.environ)
        # The interpreter is the configured project interpreter every worker hook runs (child_env), not task input.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [str(interpreter), "-I", "-m", "lu_machinery.agent_deploy", "--project-root", str(root), *args],  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            timeout=AGENT_DEPLOY_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"agent_deploy_failed: no result within {AGENT_DEPLOY_TIMEOUT} s") from None
    except (OSError, ValueError) as exc:
        raise ValueError(f"agent_deploy_failed: project interpreter unavailable ({type(exc).__name__})") from None
    if result.returncode:
        reason = (result.stderr.strip().splitlines() or ["no diagnostic"])[-1][:300]
        raise ValueError(f"agent_deploy_failed: exit {result.returncode}: {reason}")
    return result.stdout


def _agent_deploy_enrolled_with_head(root: Path, commit: str) -> tuple[bool, str]:
    head = _checkout_head(root)
    try:
        enrolled = any(_git(root, "--no-replace-objects", "ls-tree", "--full-tree", "--name-only", tip, "--",
                            AGENT_DEPLOY_DESCRIPTOR, isolate=True) for tip in dict.fromkeys((commit, head)))
    except (OSError, subprocess.SubprocessError) as exc:
        raise _git_failure("enrollment read", exc) from None
    return enrolled, head


def agent_deploy_enrolled(path: Path, commit: str) -> bool:
    """Whether the checkout at ``path`` is enrolled in the installed agent deployment.

    It is when ``commit`` (the task's admitted start) or the checkout's HEAD tracks the descriptor, whatever
    the working tree holds; read from the objects (``--no-replace-objects``) with root-relative paths
    (``--full-tree``), so no replace ref or worktree prefix the checkout's own configuration sets can hide it.
    A Git step that fails is ``agent_deploy_failed``.
    """
    return _agent_deploy_enrolled_with_head(path.resolve(), commit)[0]


def _checkout_head(root: Path) -> str:
    try:
        return _git(root, "--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}", isolate=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _git_failure("enrollment read", exc) from None


def deploy_agent_extensions(path: Path, commit: str) -> bool:
    """Give a write worktree of an enrolled checkout its product's agent extensions (hooks, settings, rules).

    Provider CLIs load project settings from the worktree they run in, never from the primary checkout, and an
    enrolled checkout (``agent_deploy_enrolled``) tracks none of its generated outputs: without this a headless
    worker runs without the product's guards. Only a tree its creation just checked out gets it; a write task
    never borrows (``--cwd``) an enrolled tree. Everything is bound to ``commit``, the task's admitted start: an
    enrolled checkout whose HEAD is no longer that commit refuses. The checkout's own apply contract
    (``agent_deploy --project-root``, as ``npm run agents:deploy`` or ``agents_extensions/deploy.sh`` run it)
    runs under the project interpreter the worker's hooks use, composed from the commit's objects
    (``--inputs-commit``), never from the checkout, so no working-tree edit or file the sparse checkout hides
    changes the plan. The deployer's own check then verifies the outputs against that plan and prints its
    manifest, which names the outputs checked here. A checkout that is not enrolled is left as it is (False).
    Each refusal is a ``ValueError`` whose first word is its typed reason: ``agent_deploy_failed`` when the
    deployment cannot be applied or verified, ``agent_deploy_outputs_not_ignored`` when one of its outputs is
    tracked or not ignored by the repository's own rules (its ignore files and ``info/exclude``; no user-level
    excludes file, which the worker may not share), so the worker could commit it.
    """
    root = path.resolve()  # the deployer takes only the canonical checkout root
    enrolled, head = _agent_deploy_enrolled_with_head(root, commit)
    if not enrolled:
        return False
    if head != commit:
        raise ValueError(f"agent_deploy_failed: the checkout's HEAD {head[:12]} is not the task's start {commit[:12]}")
    _agent_deploy(root, "--inputs-commit", commit)
    verified = _agent_deploy(root, "--check", "--print-manifest", "--inputs-commit", commit)
    try:
        outputs = [AGENT_DEPLOY_STATE, *(str(name) for name in json_depth.loads(verified, max_depth=16)["files"])]
    except (ValueError, RecursionError, KeyError, TypeError):
        raise ValueError("agent_deploy_failed: the verified manifest cannot be read") from None
    # Only the deployment's own outputs are listed.
    try:
        listed = _git(root, "-c", "core.excludesFile=/dev/null", "ls-files", "-z", "--cached", "--others",
                      "--exclude-standard", "--", *outputs, isolate=True, strip=False,
                      env={"GIT_LITERAL_PATHSPECS": "1"}).split("\0")
    except (OSError, subprocess.SubprocessError) as exc:
        raise _git_failure("output listing", exc) from None
    if names := [name for name in listed if name]:
        raise ValueError(f"agent_deploy_outputs_not_ignored: the checkout does not ignore {', '.join(names[:3])}")
    return True


def registry_path(repo: Path, repository: dict) -> Path | None:
    """The worktree registry the target repository declares (``worktree_registry`` in fleet_repos.yaml).

    The value is relative to that repository's primary checkout; a repository without it has no registry.
    """
    declared = repository.get("worktree_registry")
    if not declared:
        return None
    relative = PurePosixPath(str(declared))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("worktree_registry must be a path inside the repository")
    return repo / relative


def lock_until(lock, deadline: float) -> bool:
    """Take the exclusive lock on an open file; ``False`` when ``deadline`` (monotonic) passes first."""
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            # nosemgrep: python.lang.best-practice.arbitrary-sleep
            time.sleep(0.05)  # not-a-parameter: flock has no timeout of its own, so this is its poll step


def read_registry(registry: Path) -> dict:
    """The registry's content; an absent one reads as empty, and a damaged one raises ``OSError`` or ``ValueError``."""
    if not os.path.lexists(registry):
        return {"worktrees": {}, "artifacts": {}}
    data = json_depth.loads(registry.read_text(encoding="utf-8"), max_depth=512)
    if not isinstance(data, dict) or not isinstance(data.get("worktrees"), dict):
        raise ValueError(f"worktree registry has an invalid shape: {registry}")
    return data


def registry_update(registry: Path, key: str, change, *, timeout: float | None = None) -> dict | None:
    """Read-modify-write one ``worktrees`` entry in the target repository's own registry format.

    Serialized by an exclusive lock beside the registry and published by atomic replace, so a concurrent
    dispatch or hand edit through the same lock never loses an update. ``change`` receives the current
    entry (or None) and returns the new one, or None to leave the registry untouched; entries are never
    removed. A registry that does not exist yet starts empty: it is ignored runtime state, so a new clone has
    none (#3193). An unreadable or malformed
    registry is refused, never recreated: the audit treats it as an unknown to resolve. ``timeout`` bounds the
    wait for the lock (TimeoutError); without it the wait is unbounded, as registration's always was.
    """
    registry.parent.mkdir(parents=True, exist_ok=True)
    with open(registry.with_name(registry.name + ".lock"), "ab") as lock:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if deadline is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"worktree registry lock is held: {registry}") from None
                time.sleep(0.05)
        data = read_registry(registry)
        entry = change(data["worktrees"].get(key))
        if entry is None:
            return None
        data["worktrees"][key] = entry
        # A new registry is private, like the task records it names. ``mkstemp`` never creates it wider than 0600, and
        # the explicit mode restores what the umask took from the owner. An existing registry keeps its mode.
        descriptor, staged = tempfile.mkstemp(dir=registry.parent, prefix=f".{registry.name}.", suffix=".tmp")
        temporary = Path(staged)
        try:
            with open(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), stat.S_IMODE(registry.stat().st_mode) if registry.exists() else 0o600)
                handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, registry)
        finally:
            temporary.unlink(missing_ok=True)
        return entry


def _key(path: Path) -> str:
    """The absolute, normalized spelling Git reports for the worktree, which is what the audit matches."""
    return str(Path(path).resolve())


def register_worktree(registry: Path, path: Path, *, agent: str, task_id: str, initiator: str | None,
                      purpose: str, branch: str, sha: str) -> None:
    """Record a worktree the dispatcher is about to create: active, no PR yet, starting head.

    A path that already holds a live worktree is refused: its record belongs to that tree's owner.
    """
    if (Path(path) / ".git").exists():
        raise ValueError(f"worktree registry: {path} already holds a worktree; its record is not replaced")
    summary = " ".join(purpose.split())[:200] or f"dispatch task {task_id}"
    owner = f"{agent} dispatch task {task_id}; initiator {initiator or 'none'}"
    registry_update(registry, _key(path), lambda _old: dict(
        owner=owner, purpose=summary, branch=branch, head=sha, state="active",
        next_action="the dispatcher archives this record when settlement removes the worktree", pr=None))


def confirm_worktree(registry: Path, path: Path) -> None:
    """Replace the intended branch and head by what Git reports for the created worktree."""
    branch, head = _git(path, "symbolic-ref", "--short", "HEAD"), _git(path, "rev-parse", "HEAD")
    registry_update(registry, _key(path), lambda old: {**(old or {}), "branch": branch, "head": head})


def archive_worktree(registry: Path, path: Path, reason: str, head: str | None = None) -> bool:
    """Mark a registered worktree archived with the reason; False when it has no entry (none is invented)."""
    entry = registry_update(registry, _key(path), lambda old: None if old is None else {
        **old, "state": "archived", "next_action": reason, **({"head": head} if head else {})})
    return entry is not None


def _reconcile_failed_creation(repo: Path, registry: Path, path: Path, error: str) -> None:
    """After a failed creation, archive the entry only when Git shows no worktree there; a surviving one stays active."""
    try:
        listing = _git(repo, "worktree", "list", "--porcelain", isolate=True)
        live = any(line == f"worktree {_key(path)}" for line in listing.splitlines())
        if live:
            confirm_worktree(registry, path)
        else:
            archive_worktree(registry, path, f"worktree was not created ({error})")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # the original error is the one raised; the audit reports whatever the registry still holds


def refresh_worktree(registry: Path, path: Path, pr: int | None = None) -> bool:
    """Bring an active entry's branch and head (and ``pr`` once known) to what Git reports for the live tree.

    Same lock, fsync and replace as registration. A missing, archived or foreign entry is left as it is, and a
    detached HEAD keeps the recorded branch. False when nothing was written.
    """
    head = _git(path, "rev-parse", "HEAD", isolate=True)
    try:
        branch = _git(path, "symbolic-ref", "--short", "HEAD", isolate=True)
    except subprocess.CalledProcessError:
        branch = None

    def change(old):
        if not isinstance(old, dict) or old.get("state") != "active":
            return None
        return {**old, "head": head, **({"branch": branch} if branch else {}), **({"pr": pr} if pr else {})}
    return registry_update(registry, _key(path), change, timeout=REFRESH_LOCK_WAIT) is not None


REFRESH_LOCK_WAIT = 10.0  # seconds; a refresh never stalls a commit or settlement behind a held registry lock


def push_gate_refusal(checkout: Path, gate: Mapping[str, str], commit: str | None = None,
                      branch: str | None = None) -> str | None:
    """Why a push from ``checkout`` would not run the hooks its repository requires, or ``None`` (#2883).

    ``gate`` maps each required hook to the SHA-256 of its file; an empty one requires none. ``commit`` and ``branch``
    are the start of a worktree that does not exist yet. Its configuration can depend on its branch and its place, and
    Git can convert a tracked hook on checkout. So Git answers from a private directory made like that worktree's own.
    That chooses a server. The run checks its real checkout again before its provider starts.
    """
    if not gate:
        return None
    if commit is None:
        return _hooks_refusal(checkout, gate)
    try:
        def where(*args: str) -> Path:
            return Path(_git(checkout, "rev-parse", "--path-format=absolute", *args, isolate=True))

        common, own_config = where("--git-common-dir"), where("--git-path", "config.worktree")
        (common / "worktrees").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=common / "worktrees", prefix="push-gate-") as temp:
            private, top = Path(temp), Path(temp, "checkout")
            (private / "locked").write_text("push gate check")  # against a concurrent ``git worktree prune``
            # Without a ``gitdir`` file this is no registered worktree: Git lists none and holds no branch for it.
            (private / "commondir").write_text(f"{common}\n")
            (private / "HEAD").write_text(f"ref: refs/heads/{branch}\n" if branch else f"{commit}\n")
            if own_config.is_file():  # ``git worktree add`` copies it too
                shutil.copyfile(own_config, private / "config.worktree")
            top.mkdir()
            return _hooks_refusal(top, gate, commit, {"GIT_DIR": temp, "GIT_WORK_TREE": str(top)})
    except (OSError, ValueError, subprocess.SubprocessError):
        return "push_gate_unreadable: hooks path"


def _hooks_refusal(checkout: Path, gate: Mapping[str, str], commit: str | None = None,
                   env: dict[str, str] | None = None) -> str | None:
    """Compare the hook files Git would run in ``checkout`` with ``gate``; with ``commit``, write its hooks first."""
    try:
        top = Path(_git(checkout, "rev-parse", "--show-toplevel", isolate=True, env=env))
        try:
            configured = _git(top, "config", "--type=path", "--get", "core.hooksPath", isolate=True, env=env)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:  # 1: the key is not set, so all worktrees share the repository's own directory
                raise
            hooks = Path(_git(top, "rev-parse", "--git-common-dir", isolate=True, env=env), "hooks")
        else:
            if not configured:
                return "push_gate_missing: hooks path"  # an empty value turns every hook off
            hooks = Path(configured)
            if commit is not None and not hooks.is_absolute():
                _git(top, "-c", "core.hooksPath=/dev/null", "read-tree", commit, isolate=True, env=env)
                for hook in gate:
                    name = os.path.normpath(hooks / hook)
                    with suppress(subprocess.CalledProcessError):  # not in the commit: the file is missing below
                        # An unreviewed commit must not choose a program that runs here.
                        if not _git(top, "check-attr", "--cached", "filter", "--", name, isolate=True, env=env).endswith(
                                (": unspecified", ": unset")):
                            return f"push_gate_unreadable: {hook}"
                        _git(top, "checkout-index", "--", name, isolate=True, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "push_gate_unreadable: hooks path"
    for hook, expected in sorted(gate.items()):
        path = top / hooks / hook
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                return f"push_gate_unreadable: {hook}"
            if not os.access(path, os.X_OK):
                return f"push_gate_not_executable: {hook}"
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                return f"push_gate_differs: {hook}"
        except (FileNotFoundError, NotADirectoryError):
            return f"push_gate_missing: {hook}"
        except OSError:
            return f"push_gate_unreadable: {hook}"
    return None


REFRESH_HOOKS = ("post-commit", "post-rewrite", "post-merge", "post-checkout")


def _install_refresh_hooks(path: Path, registry: Path) -> None:
    """Make every commit, amend, rebase or merge in the worktree refresh its registry entry.

    The hooks live in the worktree's own Git directory behind a worktree-scoped ``core.hooksPath``; the
    repository's other hooks stay in force by symlink, and its own hook of the same name runs first. A
    failure leaves the tree without the live refresh (settlement still records the final head) and never
    blocks creation.
    """
    try:
        def where(*args):
            return Path(_git(path, "rev-parse", "--path-format=absolute", *args, isolate=True))
        try:
            # Git expands a leading ~ and resolves a relative core.hooksPath against the worktree top level.
            chain = Path(path) / _git(path, "config", "--path", "--get", "core.hooksPath", isolate=True)
        except subprocess.CalledProcessError:
            chain = where("--git-path", "hooks")
        hooks = where("--git-path", "dispatch-hooks")
        hooks.mkdir(exist_ok=True)
        if chain.is_dir():
            for entry in sorted(chain.iterdir()):
                if entry.name not in REFRESH_HOOKS and entry.is_file() and os.access(entry, os.X_OK) \
                        and not entry.name.endswith(".sample"):
                    (hooks / entry.name).symlink_to(entry)
        root = state_root()
        refresh = " ".join(shlex.quote(word) for word in (sys.executable, "-I", "-m", "lu_machinery.dispatcher.git", "refresh",
                                                          _key(path), str(registry)))
        for name in REFRESH_HOOKS:
            script = hooks / name
            script.write_text(
                f"#!/bin/sh\nchain={shlex.quote(str(chain / name))}\n"
                f'if [ -x "$chain" ]; then "$chain" "$@"; fi\n'
                f"cd {shlex.quote(str(root))} && timeout 20 {refresh} || echo 'dispatcher: registry refresh failed' >&2\n"
                "exit 0\n")
            script.chmod(0o755)
        _git(path, "config", "--worktree", "core.hooksPath", str(hooks), isolate=True)
    except (OSError, subprocess.SubprocessError):
        pass


def _refresh_at_settlement(record: dict, tree: Path, head: str) -> str | None:
    """Record a retained tree's final head (and its one open pull request) in the repository's registry.

    Only for a tree the dispatcher created; a failure never blocks settlement and is reported as the note.
    """
    try:
        repo, info = resolve_repo(record.get("repo"))
        registry = registry_path(repo, info)
        if registry is None:
            return None
        pr = None
        with suppress(GitHubRefused, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
            slug, _ = _repo_and_base(record)
            branch = record["worktree_branch"]
            if slug:
                matching = [
                    item["number"] for item in _branch_pulls(slug, branch)
                    if item.get("state") == "open"
                    and isinstance(item.get("head"), dict)
                    and item["head"].get("ref") == branch
                    and item["head"].get("sha") == head
                    and _same_repo_pr(item, slug)
                    and type(item.get("number")) is int and item["number"] > 0
                ]
                pr = matching[0] if len(matching) == 1 else None
        return "refreshed" if refresh_worktree(registry, tree, pr) else "no_entry"
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return f"failed: {type(exc).__name__}: {exc}"


# Fixed conventional slots for sandbox refusal and legacy cleanup, never provisioning.
DATABASE_LINKS = tuple(f"data/{STORE_FILES[store][0]}" for store in ("sources", "vesum"))
# Legacy dependency links earlier dispatches provisioned; never provisioned again.
NODE_LINKS = ("node_modules", "site/node_modules")
# Work this branch contains on the canonical remote is published, even after its own branch was deleted.
MAIN_REF = "refs/heads/main"
# A squash merge leaves the task's own commit out of main; its pull-request head ref still proves the push.
PULL_HEADS = "refs/pull/*/head"
PULL_HEAD = re.compile(r"refs/pull/[0-9]+/head")




def _autocrlf_binary(data: bytes) -> bool:
    """Whether Git's autocrlf heuristic refuses to convert ``data``.

    Same counts as Git's ``gather_stats`` / ``convert_is_binary``: a lone CR, a NUL, or more
    non-printable bytes than one per 128 printable bytes. CR before LF is a line ending, not a
    lone CR. DEL and the other controls except BS, HT, ESC and FF are non-printable. A trailing
    byte 0x1a is not counted.
    """
    printable = nonprintable = lonecr = nul = 0
    index = 0
    size = len(data)
    while index < size:
        byte = data[index]
        if byte == 13:
            if index + 1 < size and data[index + 1] == 10:
                index += 2
                continue
            lonecr += 1
            index += 1
            continue
        if byte == 10:
            index += 1
            continue
        if byte == 127 or (byte < 32 and byte not in (8, 9, 12, 27)):
            nonprintable += 1
            if byte == 0:
                nul += 1
        else:
            printable += 1
        index += 1
    if size >= 1 and data[-1] == 0x1A:
        nonprintable -= 1
    return bool(lonecr or nul or (printable >> 7) < nonprintable)


def _hidden_tracked_changes(tree: Path) -> bool:
    return next(_hidden_paths(tree), None) is not None


def _hidden_paths(tree: Path) -> Iterator[str]:
    """Identify where the tree holds uncommitted tracked work that ``git status --porcelain`` cannot see.

    Status trusts the assume-unchanged and skip-worktree index flags, so every flagged entry is compared here:
    a missing file is a deletion, except a skip-worktree entry the sparse-checkout rules exclude; a present one
    must keep the entry's type and executable bit, and its bytes must equal the entry's checkout form
    (cat-file --filters; a symlink's target text raw). With ``core.autocrlf`` true, a file Git will
    convert matches only when dropping a CR before LF yields the stored blob. Git converts when the
    autocrlf heuristic says text, ``text`` and ``crlf`` are not unset, and ``working-tree-encoding`` is
    unset. A flagged submodule
    entry or a path under a symlinked
    directory counts as changed. Each initialized submodule is checked the same way, with its own status run
    with --ignore-submodules=none, since its index flags and its own submodules' ignore settings hide work
    from the superproject; a submodule path under a symlink, or a non-empty submodule directory without its
    Git metadata, counts as changed. Filter drivers stay disabled (execution_safe_git), so a driver-filtered or
    re-encoded file can read changed, never clean.
    """
    local = partial(execution_safe_git, cwd=tree, capture_output=True, check=True, timeout=30)

    def enabled(key: str) -> bool:
        value: bytes = local(["config", "--type=bool", key], check=False).stdout
        return value.strip() != b"false"

    def under_symlink(parts: tuple[str, ...]) -> bool:
        return any(os.path.islink(tree.joinpath(*parts[:depth])) for depth in range(1, len(parts)))

    flagged: list[tuple[bool, str, str, str]] = []
    submodules: dict[str, None] = {}
    for entry in local(["ls-files", "--stage", "-v", "-z"]).stdout.split(b"\0"):
        if not entry:
            continue
        meta, raw_name = entry[2:].split(b"\t", 1)
        mode, oid, _stage = meta.decode("ascii").split(" ")
        name = os.fsdecode(raw_name)
        if entry[:1].islower() or entry[:1] == b"S":
            flagged.append((entry[:1] in (b"S", b"s"), mode, oid, name))
        elif mode == "160000":
            submodules[name] = None
    executable = symlinks = True
    if flagged:
        executable, symlinks = enabled("core.fileMode"), enabled("core.symlinks")
    absent, converted, raw = [], [], []
    for skip, mode, oid, name in flagged:
        path = tree / name
        if mode == "160000" or under_symlink(PurePosixPath(name).parts):
            yield name
            continue
        if not os.path.lexists(path):
            if not skip:
                yield name
                continue
            absent.append(name)
            continue
        info = os.lstat(path)
        if mode == "120000":
            if not (stat.S_ISLNK(info.st_mode) or (not symlinks and stat.S_ISREG(info.st_mode))):
                yield name
                continue
            raw.append((oid, path))
        elif not stat.S_ISREG(info.st_mode) or (executable and bool(info.st_mode & 0o100) != (mode == "100755")):
            yield name
        else:
            converted.append((oid, name))
    if absent:
        if local(["config", "--type=bool", "core.sparseCheckout"], check=False).stdout.strip() != b"true":
            yield from absent
        else:
            # check-rules reads only configuration and the rules file, never the index, so no fsmonitor or hook runs.
            # The fixed Git executable and literal argv run in the sanitized Git environment; no shell runs.
            included = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                [EXECUTION_SAFE_GIT, "--no-pager", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
                 "-C", str(tree), "sparse-checkout", "check-rules", "-z"],
                input=b"".join(os.fsencode(name) + b"\0" for name in absent), env=safe_git_env(),
                capture_output=True, check=True, timeout=30,
            ).stdout
            yield from (os.fsdecode(entry) for entry in included.split(b"\0") if entry)
    for (_oid, path), blob in zip(raw, _batch_blobs(local, [oid for oid, _ in raw]), strict=True):
        if (os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()) != blob:
            yield str(path.relative_to(tree))
    # One request per entry: a batch request strips a path's leading blanks, and with --filters its header
    # gives the stored size, not the converted one.
    autocrlf = None

    def converts(name: str, work_bytes: bytes, filtered: bytes) -> bool:
        nonlocal autocrlf
        if _autocrlf_binary(work_bytes) or _autocrlf_binary(filtered):
            return False
        if autocrlf is None:
            # Missing or non-bool (for example "input") is not true: only an explicit true converts.
            autocrlf = local(["config", "--type=bool", "core.autocrlf"], check=False).stdout.strip() == b"true"
        if not autocrlf:
            return False
        # -z triples are path, attribute, value. A short or failed read does not convert.
        parts = local(
            ["check-attr", "-z", "text", "crlf", "working-tree-encoding", "--", name], check=False
        ).stdout.split(b"\0")
        values: dict[bytes, bytes] = {}
        for offset in range(0, len(parts) - 2, 3):
            values[parts[offset + 1]] = parts[offset + 2]
        if values.get(b"text") in (None, b"unset") or values.get(b"crlf") in (None, b"unset"):
            return False
        return values.get(b"working-tree-encoding") in (None, b"unspecified")

    for oid, name in converted:
        work_bytes = (tree / name).read_bytes()
        filtered = local(["cat-file", "--filters", f"--path={name}", oid]).stdout
        if converts(name, work_bytes, filtered):
            # The clean form is the stored blob. Matching the checkout form is not enough: a blob that
            # already contains CR stays different after autocrlf is turned on.
            if work_bytes.replace(b"\r\n", b"\n") == local(["cat-file", "blob", oid]).stdout:
                continue
            yield name
            continue
        if work_bytes != filtered:
            yield name
    for name in submodules:
        path = tree / name
        if under_symlink((*PurePosixPath(name).parts, ".git")):
            yield name
            continue
        if not os.path.lexists(path / ".git"):
            # An uninitialized submodule is an empty directory or none; files left without their Git metadata are
            # invisible to the superproject's status and may be tracked work.
            if os.path.isdir(path) and os.listdir(path):
                yield name
            continue
        nested = partial(execution_safe_git, cwd=path, stat_integrity=True, capture_output=True, check=True, timeout=30)
        if nested(["status", "--porcelain", "--ignore-submodules=none"]).stdout or _hidden_tracked_changes(path):
            yield name


def _batch_blobs(local, oids: list[str]) -> list[bytes]:
    """Stored contents of the named blobs, in order, from one NUL-separated ``cat-file --batch`` request."""
    if not oids:
        return []
    out = local(["cat-file", "--batch", "-Z"], input=b"".join(oid.encode() + b"\0" for oid in oids)).stdout
    blobs, position = [], 0
    for _ in oids:
        end = out.index(b"\0", position)
        header = out[position:end].split(b" ")
        if len(header) != 3 or header[1] != b"blob":
            raise ValueError("flagged index entry has no readable blob")
        position = end + 1 + int(header[2])
        blobs.append(out[end + 1:position])
        position += 1
    return blobs


def task_start_remote_refs(task_id: str, remote: str) -> list[str]:
    """The distinct commits every branch of the recorded remote pointed at before the writer starts, sorted (#1615).

    The read runs in the ownership verifier's private Git namespace, never in the writer's worktree. Only the tip
    commits are kept: settlement needs what was reachable, not the branch names. Any failure raises: the caller
    then stores no start refs, and settlement credits the task with nothing.
    """
    with _private_remote_git(task_id + "-start-refs", remote) as (run, _):
        listing = run("ls-remote", "--heads", "--", "origin")
    refs: dict[str, str] = {}
    for line in listing.splitlines():
        sha, _, ref = line.partition("\t")
        if not is_commit_id(sha) or not ref.startswith("refs/heads/") or ref in refs:
            raise ValueError("remote branch advertisement is malformed")
        refs[ref] = sha
    if not refs:
        raise ValueError("remote advertises no branch")
    return sorted(set(refs.values()))


def credited_commits(record: dict, head: str) -> tuple[list[str] | None, str]:
    """The commits this run wrote, as ``(sorted SHAs, "computed")``, else ``(None, reason)`` (#1615).

    Credited commits are ``worktree_start_sha..head`` minus every commit reachable from the remote base branch at
    settlement or from any branch tip commit the remote advertised at task start (``task_start_remote_refs``): a merge or
    fast-forward from main, another unmerged branch and a takeover predecessor's commits all stay with whoever
    wrote them. The walk uses only objects fetched from the recorded remote URL into the verifier's private
    namespace (commits only, ``--filter=tree:0``); no worktree object, configuration, hook or commit trailer is
    read. Absent start refs or any failed fetch or walk credit nothing.
    """
    tips = record.get("task_start_remote_refs")
    if not isinstance(tips, list) or not tips or not all(is_commit_id(sha) for sha in tips):
        return None, "task_start_remote_refs_absent"
    remote = record.get("worktree_remote_url")
    start = record.get("worktree_start_sha") or record.get("worktree_base_sha")
    if not isinstance(remote, str) or not remote:
        return None, "remote_unrecorded"
    if not is_commit_id(start) or not is_commit_id(head):
        return None, "start_or_head_unrecorded"
    try:
        base = verifiable_origin_base(str(record.get("worktree_base_ref") or "")).removeprefix("origin/")
    except OriginBaseRequired:
        return None, "base_unverifiable"
    tips = sorted(set(tips))
    refspecs = [f"+{head}:refs/credit/head", f"+{start}:refs/credit/start", f"+refs/heads/{base}:refs/credit/base",
                *(f"+{sha}:refs/credit/tip/{index}" for index, sha in enumerate(tips))]
    try:
        with _private_remote_git(record["task_id"] + "-credit", remote, head) as (run, _):
            run("check-ref-format", f"refs/heads/{base}")
            run("fetch", "--no-tags", "--no-write-fetch-head", "--filter=tree:0", "--", "origin", *refspecs,
                timeout=VERIFICATION_FETCH_TIMEOUT)
            if run("rev-parse", "--verify", "refs/credit/head^{commit}") != head:
                return None, "remote_head_mismatch"
            listing = run("rev-list", "refs/credit/head", "^refs/credit/start", "^refs/credit/base",
                          *(f"^refs/credit/tip/{index}" for index in range(len(tips))))
    except VerificationFetchError as exc:
        return None, f"fetch_failed:{exc.reason}"
    except (OSError, ValueError, subprocess.SubprocessError, TaskScratchError):
        return None, "walk_failed"
    commits = listing.split()
    if not all(is_commit_id(sha) for sha in commits):
        return None, "walk_failed"
    return sorted(commits), "computed"


def _delivery_refs(record: dict) -> list[str]:
    """The remote branches this run may deliver on: the recorded ones, then those of the pull requests main gave it."""
    from lu_machinery.dispatcher import ownership

    names = [record["worktree_branch"], record.get("publish_branch"),
             *(given["branch"] for given in ownership.given_prs(record))]
    return list(dict.fromkeys(f"refs/heads/{name}" for name in names if name is not None))


def snapshot_delivery(spec: TaskSpec, record: dict) -> dict:
    from lu_machinery.dispatcher import ownership

    delivery = dict(
        head_sha=None, remote_head_sha=None, remote_ref=None, publish_branch=record.get("publish_branch"),
        push_state="unknown", push_state_reason="observation_failed", commits_ahead=None,
        worktree_dirty_on_exit=None, worktree_untracked_only_on_exit=None,
    )
    try:
        scoped = spec.mode == "workspace-write" and bool(record.get("owned_paths"))
        if scoped:
            base_sha, start_sha = ownership.task_base_and_start(record)
        else:
            start_sha = record.get("worktree_start_sha", record["worktree_base_sha"])
        local = partial(execution_safe_git, cwd=spec.worktree, capture_output=True, text=True, check=True, timeout=30)
        head = local(["rev-parse", "HEAD"]).stdout.strip()
        try:
            ahead = int(local(["rev-list", "--count", f"{start_sha}..HEAD"]).stdout)
        except subprocess.CalledProcessError:
            if scoped:
                ownership.verify_task_commits(partial(_verification_git, spec.worktree), base_sha, start_sha)
            raise
        # What an earlier holder committed is no delivery of this run.
        taken, mine = ownership.taken_over(lambda *args: local([*args]).stdout, record, "HEAD", start_sha)
        if taken:
            ahead = len(mine) + int(local(["rev-list", "--count", "HEAD", "--not", start_sha, *taken]).stdout)
        delivery.update(head_sha=head, commits_ahead=ahead)
        # --ignore-submodules=none overrides submodule.<name>.ignore and diff.ignoreSubmodules, so a submodule
        # edit or new submodule commit is reported whatever the tree configures. stat_integrity forces
        # core.trustctime and core.checkStat to their defaults, so a worker's stat settings cannot hide an edit,
        # and --untracked-files=all overrides status.showUntrackedFiles. The listed names are read as bytes
        # (_porcelain), so no file name can fail a decode or split one entry in two.
        changed, untracked = _porcelain(local(
            ["status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none"],
            stat_integrity=True, text=False).stdout)
        hidden = list(_hidden_paths(spec.worktree))
        if hidden:
            delivery["audit_hidden"] = hidden
        # Untracked files alone, which settlement's removal preserves, leave the merge rescue open
        # (worker._enforce_delivery); it reads this status, taken with head_sha, never the tree again.
        delivery.update(worktree_dirty_on_exit=bool(changed or untracked) or bool(hidden),
                        worktree_untracked_only_on_exit=bool(untracked) and not changed and not hidden)
        if spec.mode == "read-only":
            delivery["push_state"] = "not_applicable"
            delivery["push_state_reason"] = "read_only"
        else:
            remote_url = record["worktree_remote_url"]
            if verification_origin(spec.worktree) != remote_url:
                raise ValueError("origin URL changed since dispatch")
            if "placement_open_stack" in record:
                # The landing receipt pins the pair to look up. It grants no additional delivery ref.
                repo, _ = _repo_and_base(record)
                if not repo or head != record.get("placement_landed_commit") or not scoped:
                    raise ValueError("unverified placed stack")
                parent, = _branch_pulls(repo, record["worktree_branch"])
                stack = _open_stack(record, parent, head, remote_default(record)[0])
                if stack != record["placement_open_stack"]:
                    raise ValueError("placed stack changed")
                refs = [stack["ref"]]
                heads = {stack["ref"]: head}
            else:
                refs = _delivery_refs(record)
                with _private_remote_git(record["task_id"], remote_url) as (run, _):
                    remote = run("ls-remote", "--heads", "origin", *refs)
                heads = {ref: sha for sha, ref in (line.split() for line in remote.splitlines()) if ref in refs}
            matched = next((ref for ref in refs if heads.get(ref) == delivery["head_sha"]), None)
            delivery["remote_ref"] = matched
            delivery["remote_head_sha"] = heads[matched] if matched else next(iter(heads.values()), None)
            delivery["push_state"] = "pushed" if delivery["remote_head_sha"] == delivery["head_sha"] else "unpushed"
            delivery["push_state_reason"] = (
                "remote_head_matches" if matched else "remote_head_differs" if heads else "remote_branch_missing"
            )
    except ownership.TaskBaseError as exc:
        delivery["push_state_reason"] = str(exc)
    # RecursionError: submodules nested past the interpreter's limit leave the tree unknown, never clean.
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, TaskScratchError) as exc:
        # A later status or remote lookup failure cannot invalidate a completed comparison.
        if spec.mode == "workspace-write" and delivery["commits_ahead"] is None:
            delivery["commit_count_reason"] = "git_timeout" if isinstance(exc, subprocess.TimeoutExpired) else "git_failed"
    if spec.mode != "read-only" and delivery["worktree_dirty_on_exit"]:
        delivery["push_state"] = "unpushed"
        delivery["push_state_reason"] = "dirty_worktree"
    if spec.mode == "workspace-write" and "task_start_remote_refs" in record:
        # Statistics attribution only (#1615): it never changes the delivery or push state above.
        delivery["credited_commits"], delivery["credited_commits_reason"] = (
            credited_commits(record, delivery["head_sha"]) if delivery["head_sha"]
            else (None, "head_unobserved"))
    return delivery


_REMOTE_SLUG = re.compile(r"(?:https://[^/]+/|git@[^:]+:|ssh://[^/]+/)([\w.-]+/[\w.-]+?)(?:\.git)?/?", re.ASCII)


class GitHubRefused(ValueError):
    """The shared GitHub client's reserve or hold admission refused a read; nothing was sent."""


# A run with one GitHub degraded mode (the hourly hygiene run) sets this around settlement: once it
# reports the run degraded, no further GitHub read is sent (github_degraded_when).
_KEPT_BRANCHES: contextvars.ContextVar = contextvars.ContextVar("kept_branches", default=None)
_GITHUB_DEGRADED: contextvars.ContextVar = contextvars.ContextVar("dispatcher_github_degraded", default=None)


@contextmanager
def github_degraded_when(degraded, *, kept_branches=None):
    """Refuse every GitHub read of this context, before it is sent, while ``degraded()`` is true."""
    kept_token = _KEPT_BRANCHES.set(kept_branches)
    token = _GITHUB_DEGRADED.set(degraded)
    try:
        yield
    finally:
        _GITHUB_DEGRADED.reset(token)
        _KEPT_BRANCHES.reset(kept_token)


def _gh(*args: str, missing_commit: bool = False) -> str:
    from lu_machinery.common import github_client

    degraded = _GITHUB_DEGRADED.get()
    if degraded is not None and degraded():
        raise GitHubRefused("the run's GitHub reads are degraded")
    proc = github_client.run(["gh", *args], capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0:
        if github_client.refusal_of(proc) is not None:
            raise GitHubRefused("GitHub admission refused the read")
        failure = getattr(proc, "github_result", None)
        if missing_commit and isinstance(failure, github_client.Result) and failure.status in {404, 422}:
            return ""  # this association lookup cannot find the commit; it is not a transport failure
        raise ValueError("GitHub read failed")
    return proc.stdout


def _repo_and_base(record: dict) -> tuple[str | None, str]:
    """The recorded GitHub repository and the base branch name for PR attribution."""
    match = _REMOTE_SLUG.fullmatch(record["worktree_remote_url"])
    return (match.group(1) if match else None,
            verifiable_origin_base(record["worktree_base_ref"]).removeprefix("origin/"))


def _accepted_prs(task_id: str, repo: str) -> list[int]:
    """Numbers of ``repo`` pull requests this task accepted through ``pr_ownership``, current or since cleared."""
    target = ascii_repo_slug(repo, strip=False)
    if target is None:
        return []
    from lu_machinery.orchestration import pr_ownership

    data = pr_ownership.load(pr_ownership.state_path())
    # Decision custody stores its decision owner in ``successor``. That is not a task acceptance.
    keys = [
        key for key, handoff in data["handoffs"].items()
        if handoff.get("successor") == task_id and not pr_ownership.decision_custody(handoff)
    ]
    keys += [
        entry["pr"] for entry in data["history"]
        if entry.get("event") == "accepted" and entry.get("successor") == task_id
        and not pr_ownership.decision_custody(entry)
    ]
    accepted: set[int] = set()
    for key in keys:
        if not isinstance(key, str) or not key.isascii():
            continue
        key_repo, _, key_num = key.rpartition("#")
        number = parse_ascii_positive_int(key_num)
        if number is not None and same_repository(ascii_repo_slug(key_repo, strip=False), target):
            accepted.add(number)
    return sorted(accepted)


def _same_repo_pr(pr: dict, repo: str) -> bool:
    """Whether a REST pull-request object has both head and base strictly in ``repo``."""
    target = ascii_repo_slug(repo, strip=False)
    if target is None:
        return False
    head = pr.get("head")
    base = pr.get("base")
    head_repo = head.get("repo") if isinstance(head, dict) else None
    base_repo = base.get("repo") if isinstance(base, dict) else None
    head_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    base_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    head_slug = ascii_repo_slug(head_name, strip=False)
    base_slug = ascii_repo_slug(base_name, strip=False)
    # Both names describe live repositories in one response. The old name could now belong to a fork.
    return base_slug is not None and head_slug == base_slug and same_repository(base_slug, target)


def _branch_pulls(repo: str, branch: str) -> list[dict]:
    """Pull requests for ``repo``'s exact ``branch`` via one conditional REST query."""
    if not isinstance(repo, str) or not repo.isascii():
        raise ValueError("branch pull-request lookup requires owner/repo and branch")
    owner, sep, name = repo.partition("/")
    if not sep or not owner or not name or "/" in name or not isinstance(branch, str) or not branch:
        raise ValueError("branch pull-request lookup requires owner/repo and branch")
    query = urlencode({"head": f"{owner}:{branch}", "state": "all", "per_page": 100})
    raw = json_depth.loads(_gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls?{query}"), max_depth=512)
    if not isinstance(raw, list) or any(not isinstance(page, list) for page in raw):
        raise ValueError("branch pull-request listing has unexpected shape")
    rows = [pr for page in raw for pr in page]
    if any(not isinstance(pr, dict) for pr in rows):
        raise ValueError("branch pull-request row has unexpected shape")
    return rows


def _commit_messages(repo: str, number: int) -> list[str]:
    """Commit messages on ``repo`` pull request ``number`` via conditional REST pagination."""
    raw = json_depth.loads(
        _gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/commits?per_page=100"),
        max_depth=512,
    )
    if not isinstance(raw, list) or any(not isinstance(page, list) for page in raw):
        raise ValueError("pull-request commit listing has unexpected shape")
    messages: list[str] = []
    for page in raw:
        for entry in page:
            commit = entry.get("commit") if isinstance(entry, dict) else None
            message = commit.get("message") if isinstance(commit, dict) else None
            if not isinstance(message, str):
                raise ValueError("pull-request commit entry has unexpected shape")
            messages.append(message)
    return messages


def _delivery_prs(record: dict, repo: str) -> list[int]:
    """Candidate PRs from ``pr_ownership`` acceptance and exact recorded-branch REST lookups.

    Each recorded branch is queried via ``GET repos/{repo}/pulls?head=<owner>:<branch>&state=all``
    through ``github_client`` conditional reads (free 304 when unchanged). Branch names discover
    candidates, never attribution; unrecorded split branches require ``pr_ownership accept``.
    """
    numbers = set(_accepted_prs(record["task_id"], repo))
    branches = sorted({record["worktree_branch"], record.get("publish_branch")} - {None})
    for branch in branches:
        for pr in _branch_pulls(repo, branch):
            number = pr.get("number")
            if type(number) is not int or number <= 0:
                raise ValueError("branch pull-request row has invalid number")
            head = pr.get("head")
            ref = head.get("ref") if isinstance(head, dict) else None
            if ref == branch and _same_repo_pr(pr, repo) and isinstance(pr.get("merged_at"), str) and pr["merged_at"]:
                numbers.add(number)
    return sorted(numbers)


def _commit_pulls(repo: str, commit_sha: str) -> Iterator[dict]:
    # --slurp keeps every page on the client's conditional path: without it a page that is not
    # a list is re-sent as a native gh read, which is never conditional.
    listed = _gh("api", "--paginate", "--slurp", f"repos/{repo}/commits/{commit_sha}/pulls", missing_commit=True)
    pages = json_depth.loads(listed or "[]", max_depth=512)
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise ValueError("commit pull-request listing has unexpected shape")
    for pr in (pr for page in pages for pr in page):
        if not isinstance(pr, dict):
            raise ValueError("commit pull-request row has unexpected shape")
        candidate = pr.get("number")
        if type(candidate) is not int or candidate <= 0:
            raise ValueError("commit pull-request row has invalid number")
        yield pr


def _commit_pull_candidates(repo: str, commit_sha: str, seen: set[int]) -> Iterator[int]:
    for pr in _commit_pulls(repo, commit_sha):
        candidate = pr["number"]
        if candidate not in seen and _same_repo_pr(pr, repo):
            seen.add(candidate)
            yield candidate


def _merged_delivery_candidates(record: dict, repo: str) -> Iterator[int]:
    """Try recorded-branch candidates before exact-head association; neither is attribution by itself."""
    seen: set[int] = set()
    for number in _delivery_prs(record, repo):
        seen.add(number)
        yield number
    head = record.get("head_sha")
    # A zero-commit snapshot cannot attribute a PR by head association alone: another task's
    # merged PR can share that starting head. A branch candidate still needs a task trailer,
    # acceptance, or an unchanged exit head on the recorded publish branch.
    commits = record.get("commits_ahead")
    queried_head: str | None = None
    if head and type(commits) is int and commits > 0 and is_commit_id(head):
        queried_head = head
        yield from _commit_pull_candidates(repo, head, seen)
    merged_tip = record.get("placement_merged_tip")
    start = record.get("worktree_start_sha", record.get("worktree_base_sha"))
    if (
        isinstance(merged_tip, str)
        and merged_tip != start
        and merged_tip != queried_head
        and is_commit_id(merged_tip)
    ):
        yield from _commit_pull_candidates(repo, merged_tip, seen)


_DEFAULT_BRANCH = re.compile(r"ref: refs/heads/([^\r\n\t ]+)\tHEAD")


def _advertised_default(run: Callable[..., str]) -> tuple[str, str]:
    """Read origin's default branch and its tip in one ref advertisement."""
    lines = run("ls-remote", "--symref", "--", "origin", "HEAD").split("\n")
    names = [match[1] for line in lines if (match := _DEFAULT_BRANCH.fullmatch(line))]
    tips = [match[1] for line in lines if (match := re.fullmatch(rf"({COMMIT_ID.pattern})\tHEAD", line))]
    if len(names) != 1 or len(tips) != 1:
        raise ValueError("remote default branch is not advertised")
    return names[0], tips[0]


def remote_default(record: dict) -> tuple[str, str]:
    """The recorded remote's default branch and tip, fetched together from its advertisement."""
    remote = record["worktree_remote_url"]
    with _private_remote_git(record["task_id"] + "-default-branch", remote) as (run, _):
        return _advertised_default(run)


def _fetch_merged_parent(run: Callable[..., str], merge: str, record: dict) -> str:
    """The first parent of ``merge``, with the ancestry ``merge-base`` needs.

    A depth-limited fetch records that parent as a shallow boundary, and it cuts a
    complete repository back to shallow. ``merge-base`` with the task head then fails
    when the default branch has moved on its own, and a merged delivery is refused.
    A shallow repository is unshallowed; a complete one stays complete.
    """
    shallow = ("--unshallow",) if run("rev-parse", "--is-shallow-repository") == "true" else ()
    _ownership_fetch(run, record, *shallow, "--", "origin", merge, phase="merged-parent")
    return run("rev-parse", "--verify", merge + "^1")


def _supplemental_paths(record: dict, snapshot: str, start: str,
                        covered_commits: set[str]) -> list[str]:
    """Paths from an independently published snapshot beyond trusted or already verified history."""
    from lu_machinery.dispatcher import ownership

    with _private_remote_git(record["task_id"], record["worktree_remote_url"], snapshot) as (run, _):
        _, upstream = _advertised_default(run)
        other_bases = sorted(covered_commits)
        objects = tuple(dict.fromkeys((snapshot, start, upstream, *other_bases)))
        if any(not is_commit_id(sha) for sha in objects):
            raise ValueError("supplemental ownership requires full object names")
        _ownership_fetch(run, record, "--", "origin", *objects, phase="supplemental-history")
        if run("rev-parse", "--is-shallow-repository") != "false":
            raise ValueError("supplemental ownership requires complete history")
        # A reset onto upstream has no additional paths. The merged history was already checked.
        return ownership.delivered_paths(run, snapshot, upstream, start, other_bases=other_bases, record=record)


def merged_delivery(record: dict, *, covered: bool = False) -> dict | None:
    """The merged pull request that carries this task's delivery, or None when none is proven.

    A task that ends with its work merged has nothing left on its own branch to inspect: the
    PRs it accepted, those opened from its recorded branch, or commit-associated PRs carry the
    delivery, and a worker may have reset or deleted the branch after the merge. A candidate counts only when GitHub reports
    it MERGED after the task started into the task's recorded base branch or the remote's
    default branch (a stacked task's base is the parent branch, and the pull request is
    retargeted onto the default branch once that parent is gone), with a merge commit and a
    task-authored commit, an exact exit head on a recorded branch, an unchanged exit head on
    the recorded publish branch, or explicit task acceptance. All attributed
    candidates contribute paths, so an earlier valid split cannot hide a later ownership violation. Any lookup
    failure is None, so the caller falls back to refusing on the local evidence; the dispatcher asks again after
    exit, until a bounded deadline, for a refusal that merged proof can answer. ``paths`` is
    every path touched by commits since the task's recorded start, read from the PR's final head.
    The walk catches reverted edits and excludes inherited paths. The task's own head must be
    covered by the merged proof or independently published. A published snapshot outside the
    merged proof also needs its own path walk when the task has an ownership scope. ``covered`` accepts no published
    snapshot: the merged pull requests must contain it.
    """
    from lu_machinery.dispatcher import ownership

    record["merged_delivery_lookup"] = "no_match"
    record.pop("merged_delivery_exclusions", None)
    try:
        repo, base = _repo_and_base(record)
        if repo is None:
            return None
        started = datetime.fromisoformat(record["started_at"].replace("Z", "+00:00"))
        accepted_default = None
        deliveries = []
        paths: set[str] = set()
        covered_commits: set[str] = set()
        primary = None
        strong_delivery = False
        snapshot = record.get("head_sha")
        start = record.get("worktree_start_sha", record["worktree_base_sha"])
        merged_tip = record.get("placement_merged_tip")
        if (
            (snapshot is None or snapshot == start)
            and isinstance(merged_tip, str)
            and merged_tip != start
            and is_commit_id(merged_tip)
        ):
            snapshot = merged_tip
        # A reset to an ancestor can have zero commits ahead while leaving unpublished work.
        snapshot_covered = snapshot is not None and snapshot == start
        branches = {record["worktree_branch"], record.get("publish_branch")} - {None}
        accepted = set(_accepted_prs(record["task_id"], repo))

        def accepted_base(name: str) -> bool:
            nonlocal accepted_default
            if name == base:
                return True
            # One symref read per settlement. A stacked task's recorded base is the parent
            # branch; GitHub merges the pull request into the default branch after that parent is gone.
            if accepted_default is None:
                accepted_default, _ = remote_default(record)
            return name == accepted_default

        for number in _merged_delivery_candidates(record, repo):
            pr = json_depth.loads(_gh("pr", "view", str(number), "--repo", repo, "--json",
                                "state,baseRefName,mergedAt,headRefOid,headRefName,mergeCommit,isCrossRepository"), max_depth=512)
            if (pr["state"] != "MERGED" or pr["isCrossRepository"] or not pr["mergeCommit"]
                    or not is_commit_id(pr["mergeCommit"]["oid"])
                    or datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")) < started
                    or not accepted_base(pr["baseRefName"])):
                continue
            pr_head = pr["headRefOid"]
            recorded_branch = pr["headRefName"] in branches
            exact_snapshot = pr_head == snapshot
            # Some release tools supply their own trailer. An exact exit head on the recorded
            # branch can prove new commits through the same Git walk as a live branch.
            # A --branch takeover's publish branch is that existing PR head. Landing it
            # unchanged leaves commits_ahead at 0. The commits keep a predecessor's
            # trailer, or none when a bot authored the head, so the trailer check would
            # refuse the only PR the task was dispatched to land.
            # exact_delivery stays false: it requires commits, and an empty start..head
            # range must not raise "empty ownership range with recorded commits ahead".
            commits = record.get("commits_ahead")
            publish = record.get("publish_branch")
            exact_delivery = exact_snapshot and recorded_branch and (commits or 0) > 0
            unchanged_publish_head = (
                exact_snapshot and pr_head == start and type(commits) is int and commits == 0
                and isinstance(publish, str) and publish != "" and pr["headRefName"] == publish)
            strong = number in accepted or recorded_branch or exact_snapshot
            if number not in accepted and not exact_delivery and not unchanged_publish_head:
                trailer = f"X-Agent: {record['agent']}/{record['task_id']}"
                trailers = [line for message in _commit_messages(repo, number) for line in message.splitlines()
                            if line.startswith("X-Agent:")]
                if trailer not in trailers:
                    continue
                if not strong and any(line != trailer for line in trailers):
                    record["merged_delivery_lookup"] = "ambiguous_task_attribution"
                    record.setdefault("merged_delivery_exclusions", []).append(
                        {"repo": repo, "number": number, "reason": "ambiguous_task_attribution"})
                    continue  # inherited task commits do not establish custody of a successor's PR
            # Use the actual pre-merge base. The live base may now include the task's commits.
            merge_sha = pr["mergeCommit"]["oid"]
            with ownership_git(record, head=pr_head) as run:
                parent = _fetch_merged_parent(run, merge_sha, record)
                # The exit snapshot may be a reset to the squash merge. Count the PR head's own range.
                commits_expected = exact_delivery or bool(run("rev-list", "--max-count=1", f"{start}..{pr_head}"))
                history = ownership.delivered_paths(run, pr_head, parent, start, commits_expected=commits_expected,
                                                    record=record)
                # GitHub can merge the base into the PR after the worker's last push.
                snapshot_covered = (snapshot_covered or exact_snapshot or snapshot == merge_sha or
                                    snapshot in run("rev-list", pr_head, "--not", parent, start).splitlines())
            paths.update(history)
            covered_commits.update((pr_head, merge_sha))
            delivery = dict(repo=repo, number=number, merged_at=pr["mergedAt"], merge_sha=merge_sha,
                            head=pr_head, branch=pr["headRefName"])
            deliveries.append(delivery)
            strong_delivery = strong_delivery or strong
            if exact_snapshot:
                primary = delivery
        if deliveries:
            if record.get("merged_delivery_exclusions") and not strong_delivery:
                return None  # only family-prefix evidence cannot resolve the mixed-task ambiguity
            if not snapshot_covered:
                if covered or not snapshot:
                    return None
                tip, merged = _canonical_publication(
                    record, f"refs/heads/{record.get('publish_branch') or record['worktree_branch']}", snapshot)
                if not (merged or tip == snapshot):
                    return None  # merged splits cannot conceal further unpublished work
                if record.get("owned_paths"):
                    paths.update(_supplemental_paths(record, snapshot, start, covered_commits))
            record.pop("merged_delivery_lookup", None)
            return {**(primary or deliveries[0]), "pull_requests": deliveries, "paths": sorted(paths - {""})}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        # The refusal remains fail-closed, but a later investigation can distinguish an empty lookup
        # from an exception. Exception text can contain credentials or private paths, so keep only its type.
        record["merged_delivery_lookup"] = f"error:{type(exc).__name__}"
        return None
    return None


def open_scoped_pr_delivery(record: dict) -> dict | None:
    """Verify open ``--pr-scope`` PRs that carry this task's published ``X-Agent`` commits (#3167).

    Only considers explicit positive-integer PR numbers granted in ``record['pr_scope']`` (never
    ``'all'``), only when the task exited with a clean worktree at its start head and no unpushed
    branch commits, and only when pre-start remote tips (``task_start_remote_refs`` or
    ``ownership.given_prs``) establish a verified baseline. Fails closed for the whole delivery if
    any scoped PR is not OPEN, is a fork, targets an unaccepted base, does not advertise its
    ``headRefOid`` on the canonical remote, or has unattributed post-start commits. Walks every
    commit above ``upstream``, ``start``, and the verified pre-start bases through
    ``ownership.delivered_paths`` (whether or not a commit carries an ``X-Agent`` trailer) so
    no post-start edit can escape ``owned_paths``.
    """
    from lu_machinery.dispatcher import ownership

    if record.get("mode") != "workspace-write" or record.get("worktree_dirty_on_exit") is not False:
        return None
    raw_scope = record.get("pr_scope")
    if not isinstance(raw_scope, list) or not raw_scope:
        return None
    scoped_numbers = sorted({
        int(item) for item in raw_scope
        if isinstance(item, str) and re.fullmatch(r"[1-9][0-9]{0,8}", item)
    })
    if not scoped_numbers:
        return None
    start = record.get("worktree_start_sha", record.get("worktree_base_sha"))
    if (
        not is_commit_id(start)
        or record.get("head_sha") != start
        or (record.get("commits_ahead") or 0) != 0
    ):
        return None
    agent = record.get("agent")
    task_id = record.get("task_id")
    if not isinstance(agent, str) or not agent or not isinstance(task_id, str) or not task_id:
        return None
    raw_start_refs = record.get("task_start_remote_refs")
    inherited = {
        head for head in ownership.inherited_heads(record)
        if is_commit_id(head)
    }
    pre_start_tips: set[str] = {
        sha for sha in (raw_start_refs if isinstance(raw_start_refs, list) else ())
        if is_commit_id(sha)
    }
    if not pre_start_tips:
        pre_start_tips.update(inherited)
    if not pre_start_tips:
        return None
    trailer_re = rf"^X-Agent:[[:space:]]+{re.escape(agent)}/{re.escape(task_id)}[[:space:]]*$"
    try:
        repo, base = _repo_and_base(record)
        if repo is None:
            return None
        default_branch, default_tip = remote_default(record)
        if not is_commit_id(default_tip):
            return None

        deliveries: list[dict[str, Any]] = []
        paths: set[str] = set()
        for number in scoped_numbers:
            pr = json_depth.loads(_gh(
                "pr", "view", str(number), "--repo", repo, "--json",
                "state,baseRefName,headRefOid,headRefName,isCrossRepository",
            ), max_depth=512)  # not-a-parameter: JSON depth bound matching sibling gh parsers
            if (
                not isinstance(pr, dict)
                or pr.get("state") != "OPEN"
                or pr.get("isCrossRepository")
                or not isinstance(pr.get("baseRefName"), str)
                or pr["baseRefName"] not in (base, default_branch)
            ):
                return None
            pr_head = pr.get("headRefOid")
            head_ref = pr.get("headRefName")
            if (
                not is_commit_id(pr_head)
                or not isinstance(head_ref, str)
                or not head_ref
            ):
                return None
            advertised_tip, _ = _canonical_publication(record, f"refs/heads/{head_ref}", pr_head)
            if advertised_tip != pr_head:
                return None
            with ownership_git(record, head=pr_head) as run:
                shallow = ("--unshallow",) if run("rev-parse", "--is-shallow-repository") == "true" else ()
                _ownership_fetch(run, record, *shallow, "--", "origin", default_tip, phase="scoped-upstream")
                if run("rev-parse", "--is-shallow-repository") != "false":
                    return None
                upstream = run("rev-parse", "--verify", f"{default_tip}^{{commit}}")
                if pr_head in pre_start_tips:
                    continue
                walked = set(run("rev-list", pr_head, "--not", upstream, start).split())
                if not walked:
                    continue
                other_bases = sorted(pre_start_tips.intersection(walked))
                new_commits = run("rev-list", pr_head, "--not", upstream, start, *other_bases).split()
                if not new_commits:
                    continue
                attributed = run(
                    "rev-list", "--extended-regexp", f"--grep={trailer_re}",
                    pr_head, "--not", upstream, start, *other_bases,
                ).split()
                if not attributed:
                    if pr_head in inherited:
                        continue
                    return None
                paths.update(ownership.delivered_paths(
                    run, pr_head, upstream, start,
                    commits_expected=True, other_bases=other_bases, record=record,
                ))
            deliveries.append({"repo": repo, "number": number, "head_sha": pr_head, "branch": head_ref})
        if deliveries:
            return {
                "repo": deliveries[0]["repo"],
                "number": deliveries[0]["number"],
                "pull_requests": deliveries,
                "paths": sorted(paths - {""}),
            }
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError):
        return None
    return None


def _tree_changes(tree: Path) -> tuple[list[str], list[str]]:
    """Return the tree's uncommitted tracked changes and its untracked files; ignored files are neither.

    Removal's own read: plain Git with every config scope and the tree's filters, as before, plus controls that
    can only reveal more. core.trustctime and core.checkStat are forced to their defaults and core.fsmonitor and
    core.untrackedCache are off, so a worker's settings cannot hide an edit or a new file from it. Names are read
    as bytes (_porcelain): a text read folds CR and CRLF into LF, so removal would preserve names that do not
    exist. The exit snapshot's hidden-change check covers the index flags and submodule ignore settings status
    trusts.
    """
    # The argv is literal apart from the tree path and runs no shell; the environment is main's removal read's
    # (_git with isolate=True). It is called directly only to read the output as bytes.
    changed, untracked = _porcelain(subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        ["git", "-C", str(tree), *_REVEALING, "status", "--porcelain", "-z", "--untracked-files=all",
         "--ignore-submodules=none"],
        capture_output=True, check=True, timeout=30,
        # A dry run reads the tree too, so status never saves the index it refreshed.
        env={**sanitized_git_env(strip_config_injection=True), "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
    ).stdout)
    if _hidden_tracked_changes(tree):
        changed.append("hidden tracked changes")
    return changed, untracked


def _porcelain(output: bytes) -> tuple[list[str], list[str]]:
    """Tracked entries and untracked names from ``git status --porcelain -z`` output, decoded with os.fsdecode.

    In porcelain v1 -z, a rename or copy is followed by its source path as a separate field, which belongs to
    that entry.
    """
    fields = iter(output.split(b"\0"))
    changed, untracked = [], []
    for field in fields:
        if not field:
            continue
        if field.startswith(b"?? "):
            untracked.append(os.fsdecode(field[3:]))
            continue
        changed.append(os.fsdecode(field))
        if b"R" in field[:2] or b"C" in field[:2]:
            next(fields, None)
    return changed, untracked


# Config controls that only make Git look harder: every stat field counts, and neither a filesystem monitor nor
# the untracked cache can answer for the tree.
_REVEALING = ("-c", "core.trustctime=true", "-c", "core.checkStat=default", "-c", "core.fsmonitor=false",
              "-c", "core.untrackedCache=false")


def _canonical_publication(record: dict, ref: str, head: str) -> tuple[str | None, bool]:
    """Return the canonical remote's tip of ref and whether it holds head under another ref.

    Only the URL recorded at dispatch is read, in a private Git namespace, so neither the worktree's
    mutable origin nor a configured URL rewrite can redirect the proof. A merged branch may since have
    been deleted, so head also counts as published when a pull-request head ref advertises it exactly
    (GitHub keeps refs/pull/N/head after a squash merge), when, fetched commits-only, a live branch contains it,
    or when the final head of a merged pull request carrying the task's delivery contains it
    (_merged_pr_contains).
    """
    remote = record["worktree_remote_url"]
    if not remote:
        raise ValueError("no canonical remote URL was recorded at dispatch")
    with _private_remote_git(record["task_id"] + "-settle", remote, head) as (run, _):
        advertised = [line.split() for line in run("ls-remote", "--", "origin", ref, PULL_HEADS).splitlines()]
        tip = next((sha for sha, name in advertised if name == ref), None)
        if tip == head:
            return tip, False
        if any(sha == head and PULL_HEAD.fullmatch(name) for sha, name in advertised):
            return tip, True
        run("fetch", "--no-tags", "--no-write-fetch-head", "--filter=tree:0", "--", "origin",
            "+refs/heads/*:refs/heads/*", timeout=VERIFICATION_FETCH_TIMEOUT)
        if head in run("rev-list", "--branches").split():
            return tip, True
        return tip, _merged_pr_contains(record, run, {name: sha for sha, name in advertised}, head)


def _merged_pr_contains(record: dict, run, pull_heads: dict[str, str], head: str) -> bool:
    """Whether a merged pull request carrying the task's delivery (_delivery_prs) has head among its commits.

    The pull request's branch can gain commits after the worker's last push, such as GitHub's
    update-branch merge of the base, before a squash merge; head is then neither main's nor the
    pull head's exact commit. GitHub must report the pull request MERGED into the task's base with
    the final head that the recorded remote advertises at refs/pull/N/head, and that head, fetched
    commits-only, must contain head. Merged state alone, or the same changes in other commits, is
    not proof. A failed GitHub read raises, so the tree is kept as unknown.
    """
    repo, base = _repo_and_base(record)
    if repo is None:
        return False
    try:
        numbers = _delivery_prs(record, repo)
    except RuntimeError as exc:  # pr_ownership's unreadable or malformed state
        raise ValueError("pull-request ownership state unreadable") from exc
    for number in numbers:
        ref = f"refs/pull/{number}/head"
        if ref not in pull_heads:
            continue
        pr = json_depth.loads(_gh("pr", "view", str(number), "--repo", repo, "--json", "state,baseRefName,headRefOid"), max_depth=512)
        if pr["state"] != "MERGED" or pr["baseRefName"] != base or pr["headRefOid"] != pull_heads[ref]:
            continue
        run("fetch", "--no-tags", "--no-write-fetch-head", "--filter=tree:0", "--", "origin", f"+{ref}:{ref}",
            timeout=VERIFICATION_FETCH_TIMEOUT)
        if run("rev-parse", ref) == pull_heads[ref] and head in run("rev-list", ref, "--not", MAIN_REF).split():
            return True
    return False


# Branches the hourly hygiene run pushes a finished task's otherwise unpublished work to; only the operator
# deletes them.
SALVAGE_PREFIX = "refs/heads/salvage/"
# Fixed disposition detail when the public push gate refuses a salvage push, or cannot run.
# Scanner output stays out of the task record.
OPSEC_REFUSAL_DETAIL = "the public push gate refused this range"
# Meaningful ignored output (outside caches and provisioned links) above this keeps a tree for its owner: the
# removal chokepoint only records ignored output, and salvage does not push it.
SALVAGE_IGNORED_LIMIT = 100 * 1024 * 1024
_SALVAGE_AUTHOR = dict(GIT_AUTHOR_NAME="lu-worktree-gc", GIT_AUTHOR_EMAIL="worktree-gc@learn-ukrainian.invalid",
                       GIT_COMMITTER_NAME="lu-worktree-gc", GIT_COMMITTER_EMAIL="worktree-gc@learn-ukrainian.invalid")


class _Kept(Exception):
    """A tree salvage could not make safe to remove, with the disposition reason and detail to record."""

    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def _snapshot_tree(tree: Path, task_id: str) -> str:
    """The tree object of the checkout's tracked and untracked (not ignored) files.

    They are staged in a scratch copy of the checkout's index, so its own index, HEAD and branch stay as they were.
    The copy keeps the index's timestamps, so racily clean entries stay racy, and staging uses _REVEALING, as
    _tree_changes does, so a worker's settings cannot keep an edit it reports out of the snapshot.
    """
    index = _git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index", isolate=True)
    scratch = allocate(task_id + "-salvage")
    try:
        scratch.payload_dir.mkdir(exist_ok=True)
        env = {"GIT_INDEX_FILE": str(shutil.copy2(index, scratch.payload_dir / "index"))}
        _git(tree, *_REVEALING, "add", "--all", isolate=True, env=env)
        return _git(tree, "write-tree", isolate=True, env=env)
    finally:
        try:
            scratch.remove()
        finally:
            scratch.preserve()


def _salvage_hold(tree: Path, primary: Path, untracked: list[str]) -> tuple[str, str] | None:
    """Why the hourly run keeps a tree whatever its publication: a reason and detail, or None.

    Neither salvage nor removal keeps the content of a nested repository, tracked submodule or not (Git
    stages it as a bare commit pointer), so one with commits that are on none of its remotes, or with
    uncommitted work, keeps the tree. So does meaningful ignored output past SALVAGE_IGNORED_LIMIT. A file
    whose bytes equal the primary checkout's file at the same path, compared now, is no such output. The
    removal records ignored output without copying it, so this check alone protects the content.
    """
    from lu_machinery.fleet.regenerable_output import (
        committed_release_pins,
        copy_proof_run,
        is_regenerable_ignored_path,
    )
    from lu_machinery.orchestration.worktree_artifacts import is_disposable_path

    def listed(*args: str) -> list[str]:
        # Raw: with folded line breaks, one file's proof would cover another file. The user's own ignore rules apply,
        # as in the status check: what they hide there has to be listed here.
        return [name for name in _git(tree, "ls-files", "-z", *args, isolate=True, raw=True).split("\0") if name]

    ignored = listed("--others", "--ignored", "--exclude-standard")
    # Tracked submodules (mode 160000) are staged as a bare commit pointer too, so they are held the same way.
    gitlinks = [entry.partition("\t")[2] for entry in listed("--stage") if entry.startswith("160000 ")]
    for name in (*(n for n in (*untracked, *ignored) if n.endswith("/")), *gitlinks):
        nested = tree / name
        if os.path.lexists(nested / ".git"):
            # A nested repository is worker-controlled: its own configuration (core.fsmonitor, filters) must not run.
            probe = partial(execution_safe_git, cwd=nested, capture_output=True, text=True, check=True, timeout=30)
            if probe(["status", "--porcelain"]).stdout or probe(
                    ["rev-list", "-n1", "--all", "--not", "--remotes"]).stdout:
                return "nested_repository_unpushed", name
    tracked = set(listed("--cached"))
    ignored_names = set(ignored)
    release_pins = committed_release_pins(tree, tracked)
    dependency_locks: dict[str, bool] = {}  # one lock verdict per dependency directory, not per file
    total = 0
    with copy_proof_run(primary=primary, tasks=tasks_dir()):
        for name in ignored:
            if not is_disposable_path(Path(name), worktree=tree, primary=primary) and not is_regenerable_ignored_path(
                    name, worktree=tree, tracked=tracked, ignored=ignored_names, release_pins=release_pins,
                    dependency_locks=dependency_locks):
                total += os.lstat(tree / name).st_size
                if total > SALVAGE_IGNORED_LIMIT:
                    return "large_ignored_output", f"over {SALVAGE_IGNORED_LIMIT} bytes outside caches"
    return None


def _require_public_push(tree: Path, remote: str, ref: str, commit: str) -> None:
    """Refuse unless the public push gate would allow pushing ``commit`` to ``ref`` on ``remote``.

    Reuses ``git_push.scan_push`` (the pre-push message scan) and ``lint_opsec_leaks.py
    --commit-range`` (the pre-push gate's blob scan). A registered private repository reached on the route
    ``scan_push`` trusts needs neither: nothing public is sent. Any refusal or any failure to run either
    scan raises ``_Kept`` and does not push. The detail is a fixed phrase.
    """
    from lu_machinery.opsec import git_push
    from lu_machinery.opsec.prepublish import OVERRIDE, PublishBlocked, is_private

    def refuse() -> None:
        raise _Kept("opsec_refused", OPSEC_REFUSAL_DETAIL)

    snapshot = dict(os.environ)
    try:
        # The message scan excludes history already on the public default branch only when that
        # tip is in this object store. A missing tip makes it scan already-public commits.
        with suppress(OSError, subprocess.SubprocessError):
            _verification_git(tree, "fetch", "--no-tags", "--no-write-fetch-head", "--", remote,
                              "+refs/heads/main:refs/remotes/origin/main", credential_remote=remote,
                              timeout=VERIFICATION_FETCH_TIMEOUT)
        git_dir = _git(tree, "rev-parse", "--absolute-git-dir", isolate=True)
        base = _git(tree, "merge-base", "origin/main", commit, isolate=True)
        environment = dict(os.environ)
        environment.pop(OVERRIDE, None)
        environment.update(GIT_DIR=git_dir, GIT_WORK_TREE=str(tree))
        if GIT_BINARY:
            environment["LU_OPSEC_REAL_GIT"] = GIT_BINARY
        line = f"{commit} {commit} {ref} {'0' * len(commit)}\n".encode()
        try:
            with git_push.deadline(git_push.scan_timeout(environment)):
                git_push.scan_push([remote, remote], line, environment)
                if (GIT_BINARY and is_private(git_push.destination(remote))
                        and git_push.trusted_route(git_push.Repository(GIT_BINARY, environment), remote, remote)):
                    return
        except PublishBlocked:
            refuse()
        except git_push.ScanTimeout:
            refuse()
        # The checkout under salvage can replace its own linter. Run the product checkout's
        # copy (``product_root``'s choice, C-4746; refused when there is none), never one
        # inside the salvage tree, and point Git at the salvage objects.
        script = (product_root() / "scripts/audit/lint_opsec_leaks.py").resolve()
        try:
            script.resolve().relative_to(tree.resolve())
        except ValueError:
            inside = False
        else:
            inside = True
        if inside or not script.is_file():
            refuse()
        lint_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        lint_env.pop(OVERRIDE, None)
        lint_env.update(GIT_DIR=git_dir, GIT_WORK_TREE=str(tree), GIT_TERMINAL_PROMPT="0")
        # This interpreter under -I, the product linter path and literal flags in an argv list; no shell runs.
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [sys.executable, "-I", str(script), "--commit-range", f"{base}..{commit}"],
            cwd=product_root(), env=lint_env, capture_output=True, text=True, timeout=120, check=False,
        )
        if completed.returncode != 0:
            refuse()
    except _Kept:
        raise
    except Exception:
        refuse()
    finally:
        for key, value in snapshot.items():
            if key not in os.environ:
                os.environ[key] = value


def _salvage(record: dict, tree: Path, head: str, changed: list[str]) -> tuple[str, str]:
    """Push the tree's commits and uncommitted work to a new salvage branch; return the commit and its tree.

    The commit is head itself when nothing is uncommitted, else one commit on head holding the tracked
    and untracked files, with a fixed author and date so a retry builds the same commit. It goes to the
    URL recorded at dispatch only as a new branch: the push leases the branch as absent, so it never
    updates one that exists, even by fast-forward. It counts only once that remote advertises exactly it.
    """
    task_id, remote = record["task_id"], record["worktree_remote_url"]
    ref = SALVAGE_PREFIX + task_id
    if any(entry.startswith("hidden ") for entry in changed):
        raise _Kept("salvage_unverified", "an assume-unchanged or skip-worktree edit cannot be staged")
    try:
        _git(tree, "check-ref-format", ref, isolate=True)
        if not remote or verification_origin(tree) != remote:
            raise _Kept("salvage_unverified", "origin URL changed since dispatch")
        snapshot, commit = _snapshot_tree(tree, task_id), head
        if snapshot != _git(tree, "rev-parse", "HEAD^{tree}", isolate=True):
            when = record.get("finished_at") or record["started_at"]
            commit = _git(tree, "commit-tree", snapshot, "-p", head, "-m", f"salvage: unpublished work of {task_id}",
                          isolate=True, env={**_SALVAGE_AUTHOR, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise _Kept("salvage_unverified", f"salvage commit not built ({type(exc).__name__})") from None

    def advertised() -> str | None:
        listing = _verification_git(tree, "ls-remote", "--", remote, ref, credential_remote=remote,
                                    timeout=VERIFICATION_FETCH_TIMEOUT)
        return next((sha for sha, name in (line.split() for line in listing.splitlines()) if name == ref), None)

    try:
        if advertised() is None:
            # The same privacy scans an ordinary public push runs. A refusal is not a transport failure
            # and must not be retried.
            _require_public_push(tree, remote, ref, commit)
            # A refused push (the branch appeared meanwhile, or a transport failure) is judged by what
            # the remote advertises next.
            with suppress(subprocess.CalledProcessError):
                _verification_git(tree, "push", "--quiet", f"--force-with-lease={ref}:", "--", remote,
                                  f"{commit}:{ref}", credential_remote=remote, timeout=VERIFICATION_FETCH_TIMEOUT)
        verified = advertised()
    except _Kept:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise _Kept("salvage_failed", f"push of {ref} to the recorded remote failed") from None
    if verified is None:
        raise _Kept("salvage_failed", f"push of {ref} to the recorded remote failed")
    if verified != commit:
        raise _Kept("salvage_failed", f"{ref} already holds another commit")
    return commit, snapshot


class PlacedLandingRefused(ValueError):
    """Main did not land a placed write run's commits; ``code`` is the typed reason the run fails with.

    ``pushed`` names the ``{"ref", "tip"}`` a push was attempted for when the refusal came after it: the remote
    may hold the tip although the landing could not confirm it.
    """

    def __init__(self, code: str, pushed: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.code, self.pushed = code, pushed


def _open_stack(record: dict, parent: dict, tip: str, default: str) -> dict:
    """Prove one open task PR and its direct child, including exclusive ownership and both live refs."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.fleet_comms import peer_relay

    repo, base = _repo_and_base(record)
    branch = record["worktree_branch"]
    if (not repo or base != default or record.get("mode") != "workspace-write"
            or record.get("publish_branch") or ownership.given_prs(record) or not ownership.effective_scope(record)
            or branch != f"{record['agent']}/{record['task_id']}" or not _same_repo_pr(parent, repo)):
        raise ValueError("unverified stack scope")
    child, = _commit_pulls(repo, tip)
    if not _same_repo_pr(child, repo):
        raise ValueError("cross-repository stack")
    try:
        first = parent["head"]["sha"]
        second = child["head"]["ref"]
        if (not is_commit_id(first) or first in (tip, record["worktree_start_sha"])
                or record.get("pr") not in (None, parent["number"])
                or parent["base"]["ref"] != base or parent["head"]["ref"] != branch
                or child["base"]["ref"] != branch or child["base"]["sha"] != first
                or child["head"]["sha"] != tip or not isinstance(second, str)
                or second in (branch, default) or parent["number"] == child["number"]):
            raise ValueError("not a direct stack")
        for pr in (parent, child):
            if (pr["state"] != "open" or pr["merged_at"] is not None
                    or type(pr["number"]) is not int or pr["number"] <= 0
                    or not peer_relay._owns_branch(record, repo, pr["number"], pr["head"]["sha"], pr["head"]["ref"])):
                raise ValueError("unverified stack owner")
    except (KeyError, TypeError, peer_relay.Refused):
        raise ValueError("incomplete stack evidence") from None
    ref = f"refs/heads/{second}"
    expected = {f"refs/heads/{branch}": first, ref: tip}
    with _private_remote_git(record["task_id"], record["worktree_remote_url"], tip) as (run, _):
        run("check-ref-format", ref)
        rows = run("ls-remote", "--heads", "origin", *expected).splitlines()
    if sorted(rows) != sorted(f"{sha}\t{name}" for name, sha in expected.items()):
        raise ValueError("stack refs changed")
    return dict(repo=repo, parent=parent["number"], parent_sha=first, child=child["number"], ref=ref, tip=tip)


def _placed_task_commits(record: dict, run: Callable[..., str], tip: str, *bases: str) -> set[str]:
    """Every commit beyond the verified bases must name just this task."""
    author = f"{record['agent']}/{record['task_id']}"
    commits = run("log", "--format=%H %(trailers:key=X-Agent,valueonly,separator=%x2C)",
                  tip, "--not", *bases).splitlines()
    if not commits or any(row.partition(" ")[2] != author for row in commits):
        raise ValueError("unattributed placed commit")
    return {row.partition(" ")[0] for row in commits}


def verify_stack_history(record: dict, run: Callable[..., str], stack: dict) -> None:
    """Prove start → parent → child and attribute both legs from the original start."""
    start, first, tip = record["worktree_start_sha"], stack["parent_sha"], stack["tip"]
    run("merge-base", "--is-ancestor", start, first)
    if first not in _placed_task_commits(record, run, tip, start):
        raise ValueError("placed parent is not in the child's history")


def _published_pull_request(record: dict, branch: str, tip: str, default: str) -> dict | None:
    """Find an exact publication, or a single earlier merge or open parent for further verification."""
    repo, base = _repo_and_base(record)
    if repo is None:
        return None
    pulls = _branch_pulls(repo, branch)
    if not pulls:
        return None
    # As in merged_delivery, a stacked PR can be retargeted to the default after its parent lands.
    candidates = [pr for pr in pulls if _same_repo_pr(pr, repo) and pr["head"].get("ref") == branch
                  and pr["base"].get("ref") in (base, default)]
    matches = [pr for pr in candidates if pr["head"].get("sha") == tip]
    if not matches and len(pulls) == 1 and branch == record["worktree_branch"] and not record.get("publish_branch"):
        matches = [pr for pr in candidates if (pr.get("merged_at") or pr.get("state") == "open")
                   and pr["base"]["ref"] == default
                   and pr["head"].get("sha") != record["worktree_start_sha"]]
    if len(matches) != 1 or type(matches[0].get("number")) is not int or matches[0]["number"] <= 0:
        raise ValueError("ambiguous placed publication")
    return matches[0]


def _placed_followup_paths(record: dict, run: Callable[..., str], pr: dict, tip: str, upstream: str) -> list[str]:
    """Prove the earlier delivery and attribute every non-upstream commit before saving an extra tip."""
    start, head, merge = record["worktree_start_sha"], pr["head"]["sha"], pr["merge_commit_sha"]
    if not is_commit_id(head):
        raise ValueError("invalid earlier head")
    # A second merged PR has its own delivery and ownership walk (#3505). Leave that case to _tip_merged.
    probe = dict(record, head_sha=tip, commits_ahead=1)
    if merged_delivery(probe, covered=True) or probe.get("merged_delivery_lookup") != "no_match":
        raise ValueError("not a separate follow-up")
    delivery = merged_delivery(dict(record, head_sha=start, commits_ahead=0), covered=True)
    if (not delivery or len(delivery["pull_requests"]) != 1 or delivery["number"] != pr["number"]
            or delivery["merge_sha"] != merge or delivery["head"] != head or delivery["branch"] != pr["head"]["ref"]):
        raise ValueError("unverified earlier delivery")
    # A continuation can descend from the original PR head or from its squash on main.
    if head not in _placed_task_commits(record, run, tip, upstream, start):
        run("merge-base", "--is-ancestor", merge, tip)
    return list(delivery["paths"])


def _is_head_of(record: dict, given: dict, tip: str) -> bool:
    """Whether ``tip`` is the last head of the pull request main gave the run."""
    repo, _ = _repo_and_base(record)
    return repo is not None and any(
        pr.get("number") == given["number"] and _same_repo_pr(pr, repo) and pr["head"].get("sha") == tip
        for pr in _branch_pulls(repo, given["branch"]))


def _placed_upstream(record: dict, tree: Path, run: Callable[..., str], branch: str, tip: str,
                     held: str | None) -> tuple[str, bool, list[str] | None, dict | None]:
    """Bind the ownership walk to the advertised default, before this PR entered its history."""
    from lu_machinery.dispatcher import ownership

    base, start = ownership.task_base_and_start(record)
    ownership.verify_task_commits(run, base, start)
    ownership.verify_base_ancestry(run, base, start)
    default, upstream = remote_default(record)
    recorded = verifiable_origin_base(record["worktree_base_ref"]).removeprefix("origin/")
    if branch in (recorded, default) or (recorded == "main" and default != recorded):
        raise ValueError("unverified placed base")
    remote = record["worktree_remote_url"]
    # Fetch only the advertised object and leave shared tracking refs and FETCH_HEAD untouched.
    _verification_git(tree, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                      "--", remote, upstream, credential_remote=remote, timeout=VERIFICATION_FETCH_TIMEOUT)
    if run("rev-parse", "--is-shallow-repository") != "false" or run("rev-parse", upstream + "^{commit}") != upstream:
        raise ValueError("incomplete upstream history")

    def fork_point(commit: str) -> str:
        common = run("merge-base", "--all", tip, commit)
        if not is_commit_id(common):
            raise ValueError("ambiguous placed range")
        return common

    common = fork_point(upstream)
    pr = None
    earlier_paths = None
    stack = None
    if held != tip or common == tip:
        try:
            pr = _published_pull_request(record, branch, tip, default)
            if pr and pr.get("merged_at") is None and pr["head"]["sha"] != tip:
                if held != pr["head"]["sha"] or common != start:
                    raise ValueError("stack parent or base moved")
                stack = _open_stack(record, pr, tip, default)
                verify_stack_history(record, run, stack)
        except ValueError:
            raise PlacedLandingRefused("placement_landing_refused:publication_unverifiable") from None
    if pr is not None and pr.get("merged_at") is not None:
        merge = pr.get("merge_commit_sha")
        if (pr.get("state") != "closed" or not is_commit_id(merge)
                or datetime.fromisoformat(pr["merged_at"]) < datetime.fromisoformat(record["started_at"])):
            raise ValueError("unverified placed merge")
        if pr["base"]["ref"] == default:
            run("merge-base", "--is-ancestor", merge, upstream)
            if pr["head"]["sha"] != tip:
                try:
                    earlier_paths = _placed_followup_paths(record, run, pr, tip, upstream)
                except ValueError:
                    raise PlacedLandingRefused("placement_landing_refused:publication_unverifiable") from None
            else:
                # A fast-forward has no separate merge parent. Its tip's parent may be authored.
                common = start if merge == tip else fork_point(run("rev-parse", "--verify", merge + "^1"))
        else:
            # A stacked parent's later commits cannot extend the original reservation.
            common = start
    # delivered_paths(commits_expected=True) refuses an empty walk even if the tip is on main.
    if recorded == default:
        run("merge-base", "--is-ancestor", base, common)
    return common, pr is not None and earlier_paths is None, earlier_paths, stack


PLACED_UNFINISHED_REF = "refs/placed/unfinished"
PLACED_UNFINISHED_TRAILER = "X-Placed-Unfinished: true"

_RECOVERY_PRIVATE_COMPONENT = re.compile(
    r"\.git|\.gitconfig|\.env.*|.*\.env|\.?secrets?(\..*)?|\.ssh|\.gnupg|\.aws|\.docker|\.kube|\.netrc"
    r"|\.npmrc|\.pypirc|\.mcp\.json|\.git-credentials|\.?credentials(\..*)?|id_(rsa|dsa|ecdsa|ed25519)(\..*)?"
    r"|.*\.(pem|key|p12|pfx|jks|keystore|kdbx|gpg|asc)|auth\.json",
    re.IGNORECASE,
)
_RECOVERY_SECRET_CONTENT = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{60,}"
    rb"|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})"
)


class PlacedRecoveryError(RuntimeError):
    """Creating a recovery bundle for a placed write run failed or exceeded bounds."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _is_recovery_private_path(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    return not parts or any(part in {"", ".", ".."} or _RECOVERY_PRIVATE_COMPONENT.fullmatch(part) for part in parts)


def _uncommitted_porcelain_paths(output: bytes) -> tuple[list[str], list[str]]:
    """Return ``(tracked_paths, untracked_paths)`` from ``git status --porcelain -z`` bytes.

    For renames/copies both the destination and source path are included in ``tracked_paths`` so the
    temporary index records the removal of the old path alongside the new file.
    """
    fields = iter(output.split(b"\0"))
    tracked: list[str] = []
    untracked: list[str] = []
    for field in fields:
        if not field or len(field) < 4:
            continue
        if field.startswith(b"?? "):
            untracked.append(os.fsdecode(field[3:]))
            continue
        tracked.append(os.fsdecode(field[3:]))
        if b"R" in field[:2] or b"C" in field[:2]:
            source = next(fields, None)
            if source:
                tracked.append(os.fsdecode(source))
    return list(dict.fromkeys(tracked)), list(dict.fromkeys(untracked))


def _ignored_subset(worktree: Path, paths: list[str]) -> set[str]:
    """Paths among ``paths`` matched by Git ignore rules, never copied into a recovery bundle."""
    if not paths:
        return set()
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [GIT_BINARY or "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-C", str(worktree), "check-ignore", "-z", "--stdin"],
            input=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
            capture_output=True,
            check=False,
            timeout=VERIFICATION_FETCH_TIMEOUT,
            env={**sanitized_git_env(strip_config_injection=True), "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_CONFIG_NOSYSTEM": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PlacedRecoveryError("placement_recovery_failed", type(exc).__name__) from exc
    if proc.returncode not in (0, 1):
        raise PlacedRecoveryError("placement_recovery_failed", "check-ignore failed")
    return {os.fsdecode(item) for item in proc.stdout.split(b"\0") if item}


def _bundle_heads(tree: Path, bundle: Path) -> list[tuple[str, str]]:
    """Return ``[(oid, refname), ...]`` listed by ``git bundle list-heads``."""
    raw = _verification_git(tree, "bundle", "list-heads", str(bundle), timeout=VERIFICATION_FETCH_TIMEOUT)
    heads: list[tuple[str, str]] = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) != 2 or not is_commit_id(parts[0]):
            raise PlacedLandingRefused("placement_landing_refused:bundle_heads")
        heads.append((parts[0], parts[1]))
    return heads


def bundle_has_head(tree: Path, bundle_bytes: bytes) -> bool:
    """Whether a placed bundle carries a real ``HEAD`` commit ref (not only ``refs/placed/unfinished``)."""
    with tempfile.NamedTemporaryFile(dir=ensure_scratch_root(), suffix=".bundle") as stream:
        stream.write(bundle_bytes)
        stream.flush()
        try:
            heads = _bundle_heads(tree, Path(stream.name))
        except (PlacedLandingRefused, OSError, ValueError, subprocess.SubprocessError):
            return False
    return any(ref == "HEAD" for _, ref in heads)


def bundle_placed_work(
    worktree: Path,
    start: str,
    bundle: Path,
    *,
    max_bytes: int,
    include_unfinished: bool = True,
) -> dict[str, Any]:
    """Bundle a placed write run's commits and (optionally) non-ignored uncommitted files.

    Uncommitted files travel as one extra commit on ``refs/placed/unfinished`` (marked with
    ``X-Placed-Unfinished: true``) built in a temporary index so the checkout's ``HEAD``, index
    and working tree are never modified. Private/credential paths, secret contents and ignored
    files are excluded. Exceeding ``max_bytes`` raises ``PlacedRecoveryError("placement_recovery_too_large")``.
    """
    if max_bytes <= 0:
        raise PlacedRecoveryError("placement_recovery_too_large", "invalid recovery budget")
    try:
        head = _verification_git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
        status_bytes = execution_safe_git(
            ["status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none"],
            cwd=worktree,
            capture_output=True,
            check=True,
            stat_integrity=True,
            text=False,
            timeout=VERIFICATION_FETCH_TIMEOUT,
        ).stdout
        changed_lines, untracked_raw = _porcelain(status_bytes)
        tracked_paths, untracked_paths = _uncommitted_porcelain_paths(status_bytes)
        hidden = list(_hidden_paths(worktree))
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        raise PlacedRecoveryError("placement_recovery_failed", type(exc).__name__) from exc

    has_commits = head != start
    dirty = bool(changed_lines or untracked_raw or hidden)
    untracked_only = bool(untracked_raw) and not changed_lines and not hidden

    unbundled_count = len(hidden)  # hidden (assume-unchanged / skip-worktree) edits are never staged
    to_stage: list[tuple[str, str | None, bytes | None]] = []  # (rel_path, git_mode_or_None_for_delete, content_bytes)
    if include_unfinished and (tracked_paths or untracked_paths):
        ignored = _ignored_subset(worktree, untracked_paths)
        candidates = list(dict.fromkeys([*tracked_paths, *(p for p in untracked_paths if p not in ignored)]))
        total_bytes = 0
        worktree_root = worktree.resolve()
        for rel in candidates:
            if _is_recovery_private_path(rel):
                unbundled_count += 1
                continue
            target = worktree_root / rel
            try:
                resolved_parent = target.parent.resolve()
                if resolved_parent != worktree_root and worktree_root not in resolved_parent.parents:
                    unbundled_count += 1
                    continue
                info = os.lstat(target)
            except FileNotFoundError:
                to_stage.append((rel, None, None))
                continue
            except OSError as exc:
                raise PlacedRecoveryError("placement_recovery_failed", type(exc).__name__) from exc
            if stat.S_ISDIR(info.st_mode):
                unbundled_count += 1  # nested repository / submodule / dir replacing file stays unbundled
                continue
            if stat.S_ISLNK(info.st_mode):
                try:
                    link_bytes = os.fsencode(os.readlink(target))
                except OSError as exc:
                    raise PlacedRecoveryError("placement_recovery_failed", type(exc).__name__) from exc
                if _RECOVERY_SECRET_CONTENT.search(link_bytes):
                    unbundled_count += 1
                    continue
                total_bytes += len(link_bytes)
                if total_bytes > max_bytes:
                    raise PlacedRecoveryError("placement_recovery_too_large")
                to_stage.append((rel, "120000", link_bytes))
                continue
            if not stat.S_ISREG(info.st_mode):
                unbundled_count += 1
                continue
            if total_bytes + info.st_size > max_bytes:
                raise PlacedRecoveryError("placement_recovery_too_large")
            try:
                fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    opened = os.fstat(fd)
                    if not stat.S_ISREG(opened.st_mode) or total_bytes + opened.st_size > max_bytes:
                        raise PlacedRecoveryError("placement_recovery_too_large")
                    data = os.fdopen(fd, "rb").read(max_bytes - total_bytes + 1)
                except BaseException:
                    with suppress(OSError):
                        os.close(fd)
                    raise
            except PlacedRecoveryError:
                raise
            except OSError as exc:
                raise PlacedRecoveryError("placement_recovery_failed", type(exc).__name__) from exc
            if total_bytes + len(data) > max_bytes:
                raise PlacedRecoveryError("placement_recovery_too_large")
            if _RECOVERY_SECRET_CONTENT.search(data):
                unbundled_count += 1
                continue
            total_bytes += len(data)
            mode = "100755" if info.st_mode & stat.S_IXUSR else "100644"
            to_stage.append((rel, mode, data))

    has_unfinished = False
    unfinished_oid: str | None = None
    refs: list[str] = ["HEAD"] if has_commits else []
    tmp_bundle = bundle.with_name(f".{bundle.name}.{uuid.uuid4().hex}.tmp")
    try:
        if to_stage:
            with tempfile.TemporaryDirectory(prefix="lu-placed-recovery-") as idx_dir:
                idx_env = apply_git_durability_env({
                    **sanitized_git_env(strip_config_injection=True),
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_SYSTEM": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_INDEX_FILE": str(Path(idx_dir) / "index"),
                    "GIT_AUTHOR_NAME": "Placed Recovery",
                    "GIT_AUTHOR_EMAIL": "placed-recovery@local.invalid",  # not-a-parameter: synthetic commit author for unfinished recovery bundle
                    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
                    "GIT_COMMITTER_NAME": "Placed Recovery",
                    "GIT_COMMITTER_EMAIL": "placed-recovery@local.invalid",  # not-a-parameter: synthetic commit committer for unfinished recovery bundle
                    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
                })
                git_bin = GIT_BINARY or "git"

                def idx_git(*args: str, stdin_bytes: bytes | None = None) -> bytes:
                    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                        [git_bin, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                         "-C", str(worktree), *args],
                        input=stdin_bytes,
                        capture_output=True,
                        check=True,
                        timeout=VERIFICATION_FETCH_TIMEOUT,
                        env=idx_env,
                    ).stdout

                idx_git("read-tree", head)
                del_paths = [stage_rel for stage_rel, stage_mode, _ in to_stage if stage_mode is None]
                if del_paths:
                    idx_git("update-index", "--force-remove", "-z", "--stdin",
                            stdin_bytes=b"\0".join(os.fsencode(p) for p in del_paths) + b"\0")
                for stage_rel, stage_mode, stage_data in to_stage:
                    if stage_mode is None or stage_data is None:
                        continue
                    blob_oid = idx_git("hash-object", "-w", "--no-filters", "--stdin",
                                       stdin_bytes=stage_data).decode("ascii").strip()
                    idx_git("update-index", "--add", "--cacheinfo", f"{stage_mode},{blob_oid},{stage_rel}")
                tree_oid = idx_git("write-tree").decode("ascii").strip()
                head_tree = _verification_git(worktree, "rev-parse", "--verify", f"{head}^{{tree}}")
                if tree_oid != head_tree:
                    msg = f"WIP(placed-unfinished): uncommitted files from placed run\n\n{PLACED_UNFINISHED_TRAILER}\n"
                    unfinished_oid = idx_git("commit-tree", tree_oid, "-p", head, stdin_bytes=msg.encode("utf-8")).decode("ascii").strip()
                    has_unfinished = True
                    refs.append(PLACED_UNFINISHED_REF)

        if not refs:
            return {
                "bundled": False,
                "has_commits": has_commits,
                "has_unfinished": False,
                "dirty": dirty,
                "untracked_only": untracked_only,
                "unbundled_count": unbundled_count,
                "unfinished_count": 0,
            }

        if unfinished_oid is not None:
            _verification_git(worktree, "update-ref", PLACED_UNFINISHED_REF, unfinished_oid)
        try:
            _verification_git(worktree, "bundle", "create", "--quiet", str(tmp_bundle), *refs, f"^{start}",
                              timeout=VERIFICATION_FETCH_TIMEOUT)
        finally:
            if unfinished_oid is not None:
                with suppress(OSError, ValueError, subprocess.SubprocessError):
                    _verification_git(worktree, "update-ref", "-d", PLACED_UNFINISHED_REF)

        if tmp_bundle.stat().st_size > max_bytes:
            raise PlacedRecoveryError("placement_recovery_too_large")
        with tmp_bundle.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(tmp_bundle, bundle)
    except PlacedRecoveryError:
        tmp_bundle.unlink(missing_ok=True)
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        tmp_bundle.unlink(missing_ok=True)
        raise PlacedRecoveryError("placement_recovery_failed", type(exc).__name__) from exc

    return {
        "bundled": True,
        "has_commits": has_commits,
        "has_unfinished": has_unfinished,
        "dirty": dirty,
        "untracked_only": untracked_only,
        "unbundled_count": unbundled_count,
        "unfinished_count": len(to_stage) if has_unfinished else 0,
    }


def land_placed_commits(record: dict, tree: Path, bundle: Path,
                        refuse_paths: Callable[[list[str]], str | None], *,
                        allow_push: bool = True) -> str:
    """Land a placed write run's commits on its task branch, then fast-forward its worktree; return the commit.

    The worker publishes its own work from the peer: it pushes the task branch and opens its pull request. When
    the remote branch holds the bundle's tip, or a pull request of the repository has that branch at that tip as
    its head (merged, and its branch since deleted), main pushes nothing. Otherwise main pushes the tip itself,
    the fallback for a worker that did not publish. After a verified merge, preserve further work on a live
    task branch or a create-only salvage ref and leave the checkout at start for merged delivery settlement.

    ``bundle`` is the Git bundle the peer made of its commits on the start head. The task's own worktree, still
    clean at that head, fetches its objects (checked) and every check runs before anything moves or leaves:
    - the bundle's one tip descends from the start head;
    - ``refuse_paths`` sees the task's own paths beyond trusted upstream, including merges' own edits and
      reverted edits, through the same ``ownership.delivered_paths`` walk as settlement and pre-push;
    - no bundle path is an LFS path under the start's or any commit's attributes (the push runs no hooks, so
      ``git lfs pre-push`` would never upload the objects);
    - the remote branch still holds what it held at dispatch: the start head for a dispatched PR branch
      (``--branch`` resolved it from the remote), else nothing (a new task branch); a branch deleted meanwhile
      counts as moved, never as free;
    - the same privacy scans as an ordinary public push pass.
    The push leases the branch at that dispatch state, so it never overwrites or recreates other work. Only once
    the remote advertises the tip does the worktree fast-forward to it; a refusal before the push leaves the tree
    clean at the start head, and one after the push attempt is ``placement_landing_unknown:<reason>`` naming the ref
    and tip it attempted: only the remote's next advertisement, never Git's exit status, shows what it took.
    Settlement then checks the pushed branch and owned paths as it does for every write worker.
    """
    from lu_machinery.dispatcher import ownership

    def refuse(code: str) -> PlacedLandingRefused:
        return PlacedLandingRefused(f"placement_landing_refused:{code}")

    def run(*args: str, strip: bool = True) -> str:
        return _verification_git(tree, *args, strip=strip, timeout=VERIFICATION_FETCH_TIMEOUT)

    # The branch a write worker publishes: the dispatched PR head (``--branch``), else its own task branch.
    branch = record.get("publish_branch") or record.get("worktree_branch")
    start, remote = record.get("worktree_start_sha"), record.get("worktree_remote_url")
    if (not isinstance(start, str) or not isinstance(branch, str) or not isinstance(remote, str) or not remote
            or not isinstance(record.get("repo"), str) or not record["repo"]):
        raise refuse("record")
    ref = f"refs/heads/{branch}"

    def advertised(name: str | None = None) -> str | None:
        name = name or ref
        listing = _verification_git(tree, "ls-remote", "--", remote, name, credential_remote=remote,
                                    timeout=VERIFICATION_FETCH_TIMEOUT)
        return next((sha for sha, found in (line.split() for line in listing.splitlines()) if found == name), None)

    try:
        _git(tree, "check-ref-format", ref, isolate=True)
        if verification_origin(tree) != remote or remote not in canonical_origins(resolve_repo(record["repo"])[1]):
            raise refuse("origin")
        if run("rev-parse", "--verify", "HEAD^{commit}") != start or run("status", "--porcelain", "--untracked-files=all"):
            raise refuse("tree_moved")
        heads = _bundle_heads(tree, bundle)
        head_map = {ref: oid for oid, ref in heads}
        if (len(head_map) != len(heads) or not (set(head_map) <= {"HEAD", PLACED_UNFINISHED_REF})
                or "HEAD" not in head_map or head_map["HEAD"] == start):
            raise refuse("bundle_heads")
        tip = head_map["HEAD"]
        run("-c", "fetch.fsckObjects=true", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", str(bundle), "HEAD")
        try:
            run("merge-base", "--is-ancestor", start, tip)
        except subprocess.CalledProcessError:
            raise refuse("not_descendant") from None
        # Unfinished recovery commits carry X-Placed-Unfinished and must never land or be pushed.
        commit_bodies = run("log", "--format=%B", tip, "--not", start, strip=False)
        if PLACED_UNFINISHED_TRAILER in commit_bodies:
            raise refuse("unfinished_commit")
        held = advertised()
        # The worker may have pushed this tip to a pull request main gave it: that is the publication, not a second
        # branch. Once merged, its branch may be gone; ``_placed_upstream`` then checks the merged pull request.
        for given in ownership.given_prs(record) if held != tip else ():
            seen = advertised(f"refs/heads/{given['branch']}")
            if seen == tip or _is_head_of(record, given, tip):
                branch, ref, held = given["branch"], f"refs/heads/{given['branch']}", seen
                break
        try:
            upstream, published, earlier_paths, stack = _placed_upstream(record, tree, run, branch, tip, held)
            paths = sorted(set(ownership.delivered_paths(
                run, tip, upstream, start, commits_expected=True,
                record=record)).union(earlier_paths or ()) - {""})
            if refuse_paths(paths):
                raise refuse("outside_owned_paths")
            # Only ownership excludes upstream. Keep the original bundle-wide LFS check, including
            # inherited paths and any additional merge edits visible against the newer base.
            if upstream != start:
                paths = sorted(set(paths).union(ownership.delivered_paths(run, tip, start, start)) - {""})
        except PlacedLandingRefused:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, TaskScratchError, subprocess.SubprocessError):
            raise refuse("paths_unverifiable") from None
        if any(_lfs_paths(tree, commit, paths) for commit in (start, *run("rev-list", tip, "--not", start).split())):
            raise refuse("lfs_paths")
        if earlier_paths is not None:
            prefix = ref + "-"
            salvage = SALVAGE_PREFIX + record["task_id"]
            _git(tree, "check-ref-format", salvage, isolate=True)
            listing = _verification_git(tree, "ls-remote", "--heads", "--", remote, prefix + "*", salvage,
                                        credential_remote=remote, timeout=VERIFICATION_FETCH_TIMEOUT)
            refs = {name: sha for sha, name in (line.split() for line in listing.splitlines())}
            ref = next((name for name, sha in refs.items() if name.startswith(prefix) and sha == tip), salvage)
            held = refs.get(ref)
    except PlacedLandingRefused:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise refuse(f"git_{type(exc).__name__}") from None

    expected = start if record.get("publish_branch") else None
    attempted = {"ref": ref, "tip": tip}

    def unknown(reason: str) -> PlacedLandingRefused:
        return PlacedLandingRefused(f"placement_landing_unknown:{reason}", attempted)

    try:
        if held not in (expected, tip) and not published:
            raise refuse("remote_moved")
        if held != tip and not published and earlier_paths is None:
            # Work on top of a given pull request that is not on main yet belongs to that one. Its head may have moved
            # on since, and it may have merged with this tip in it: settlement then finds the same merge.
            given_work = set(ownership.inherited_heads(record)).intersection(
                run("rev-list", tip, "--not", start, upstream).split())
            published = bool(given_work) and merged_delivery(dict(record, head_sha=tip, commits_ahead=1), covered=True) is not None
            if given_work and not published:
                raise refuse("given_pr_differs")
        if held != tip and not published:
            if not allow_push:
                raise refuse("unpublished_commit")
            from lu_machinery.fleet_comms.authority import stop_refusal

            if reason := stop_refusal(record["task_id"], landing=True):
                raise refuse(reason)
            try:
                _require_public_push(tree, remote, ref, tip)
            except _Kept:
                raise refuse("opsec") from None
            # Whatever Git reports, the remote may or may not have taken the update (an acknowledgment can be lost
            # after the remote applied it): only what the remote advertises next decides.
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                _verification_git(tree, "push", "--quiet", f"--force-with-lease={ref}:{expected or ''}", "--", remote,
                                  f"{tip}:{ref}", credential_remote=remote, timeout=VERIFICATION_FETCH_TIMEOUT)
    except PlacedLandingRefused:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise refuse(f"push_{type(exc).__name__}") from None
    if not published:  # the worker's own pull request is the publication; its branch may be gone after the merge
        try:
            pushed = advertised()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise unknown(f"verify_{type(exc).__name__}") from None
        if pushed != tip:
            # The push may have published the tip although the remote shows otherwise now (a lost acknowledgment,
            # then another writer moving or deleting the branch): never a refusal, always the attempted ref and tip.
            raise unknown("remote_differs")
    if earlier_paths is not None:
        record["placement_followup"] = attempted
        return tip
    try:
        run("merge", "--quiet", "--ff-only", "--no-stat", tip)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # Pushed, but the tree did not follow: settlement reads the tree, finds it behind and refuses the delivery.
        raise unknown(f"worktree_{type(exc).__name__}") from None
    if stack is not None:
        record["placement_open_stack"] = stack
    return tip


def _lfs_paths(tree: Path, commit: str, paths: list[str]) -> bool:
    """Whether any of ``paths`` is an LFS path by the attributes ``commit`` itself carries."""
    if not paths:
        return False
    output = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [GIT_BINARY or "git", "-C", str(tree), "check-attr", "-z", "--stdin", f"--source={commit}", "filter"],
        input="\0".join(paths) + "\0", capture_output=True, text=True, check=True, timeout=30,
        env={**sanitized_git_env(strip_config_injection=True), "GIT_CONFIG_GLOBAL": os.devnull,
             "GIT_CONFIG_NOSYSTEM": "1"},
    ).stdout.split("\0")
    # -z output is path, attribute, value triples.
    return any(value == "lfs" for value in output[2::3])


def _retention_held(record: dict) -> bool:
    """Whether either copy holds the tree; refuse an unreadable or malformed copy.

    A supervisor can still be holding the record from before the hold was set.
    """
    from lu_machinery.dispatcher import store

    hold = store.retention_hold_disposition(record)
    if hold is None:
        return False
    if hold["worktree_disposition_reason"] == "retention_hold":
        return True
    raise _Kept(hold["worktree_disposition_reason"], hold["worktree_disposition_detail"])


def _archive_removed(repo: Path, tree: Path, record: dict, head: str) -> str | None:
    """Archive the removed worktree's entry in the repository's registry, if it declares one.

    A registry that cannot be written never blocks settlement: the failure is recorded and the audit
    reports the entry that stayed active. A repository without a registry leaves the record unchanged (None).
    """
    try:
        registry = registry_path(repo, resolve_repo(record.get("repo"))[1])
        if registry is None:
            return None
        reason = f"task {record['task_id']} settled; the dispatcher removed the worktree"
        return "archived" if archive_worktree(registry, tree, reason, head) else "no_entry"
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return f"failed: {type(exc).__name__}: {exc}"


# Settlement could not load its code (a dispatcher change merged while the worker ran). The tree stays and
# the scheduled cleanup, a fresh process, retries it (worker.RETRY_REASONS).
CODE_UNAVAILABLE = "settlement_code_unavailable"


def _code_load_failure(error: str | None) -> bool:
    """Whether a removal error names a failed import; the chokepoint reports ``<ExceptionType>: <message>``."""
    return (error or "").partition(":")[0] in {"ImportError", "ModuleNotFoundError"}


def interrupted_start(record: dict) -> bool:
    return (record.get("never_started_reason") == "setup_refusal"
            or record.get("returncode_reason") == "dispatch_died_after_admission")


def _broken_checkout_refusal(repo: Path, tree: Path, record: dict, head: str) -> str | None:
    """An interrupted reset can leave an empty index and *untracked* copies of HEAD files."""
    from lu_machinery.hygiene.tmp_sweep import liveness_snapshot
    from lu_machinery.orchestration import worktree_claims
    from lu_machinery.orchestration.worktree_git import _proven_linked_worktree_primary

    if _proven_linked_worktree_primary(tree) != repo:
        return "checkout or starting commit changed"
    local = partial(execution_safe_git, cwd=tree, capture_output=True, check=True)
    admin = Path(os.fsdecode(local(["rev-parse", "--absolute-git-dir"]).stdout.rstrip(b"\n")))
    if (admin.parent != repo / ".git/worktrees" or admin.resolve(strict=True) != admin
            or (tree / ".git").is_symlink() or (tree / ".git").read_bytes() != b"gitdir: " + os.fsencode(admin) + b"\n"
            or (admin / "gitdir").read_bytes() != os.fsencode(tree / ".git") + b"\n"):
        return "worktree registration mismatch"
    ref = local(["symbolic-ref", "-q", "HEAD"], check=False)
    if ref.returncode != 1 and (ref.returncode or ref.stdout != os.fsencode(f"refs/heads/{record['worktree_branch']}\n")):
        return "checkout branch changed"
    if not local(["for-each-ref", "--count=1", "--contains", head, "refs/heads", "refs/remotes"]).stdout:
        return "HEAD on no branch"
    if local(["rev-list", "-n1", head, "--not", "--remotes"]).stdout:
        return "commits on no remote"
    if head != record.get("worktree_start_sha"):
        return "checkout or starting commit changed"
    if local(["rev-parse", "HEAD"]).stdout != head.encode() + b"\n":
        return "HEAD moved"
    if local(["diff-index", "--cached", "--diff-filter=d", "--no-renames", head, "--"]).stdout:
        return "index contains more than deletions"
    lock_present, lock_why = worktree_claims.stale_index_lock_refusal(admin, repo)
    if lock_why is not None:
        return lock_why
    partial_allowed = lock_present and not any(p.name == "index" for p in admin.iterdir())

    expected = {}
    for entry in local(["ls-tree", "-rz", head]).stdout.split(b"\0")[:-1]:
        meta, name = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        if kind != b"blob":
            return "unsupported Git entry"
        expected[os.fsdecode(name)] = mode, oid.decode()
    present: list[tuple[Path, str, bool]] = []
    observed = {tree: tree.lstat().st_ctime_ns, admin: admin.lstat().st_ctime_ns}
    if lock_present:
        observed[admin / "index.lock"] = (admin / "index.lock").lstat().st_ctime_ns

    def visit(folder: Path) -> None:
        for path in folder.iterdir():
            if path == tree / ".git":
                continue
            info = path.lstat()
            observed[path] = info.st_ctime_ns
            mode = info.st_mode
            if stat.S_ISDIR(mode):
                visit(path)
                continue
            key = path.relative_to(tree).as_posix()
            git_mode = b"120000" if stat.S_ISLNK(mode) else b"100755" if mode & stat.S_IXUSR else b"100644"
            if (not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)) or key not in expected
                    or expected[key][0] != git_mode):
                raise ValueError("unexpected file or mode")
            present.append((path, expected.pop(key)[1], stat.S_ISLNK(mode)))

    visit(tree)
    if not expected:
        return "no missing files"
    partial_seen = False
    for start in range(0, len(present), 64):
        batch = present[start:start + 64]
        blobs = _batch_blobs(local, [oid for _, oid, _ in batch])
        for (path, _, link), blob in zip(batch, blobs, strict=True):
            data = os.fsencode(os.readlink(path)) if link else path.read_bytes()
            if data == blob:
                continue
            if partial_allowed and not link and not partial_seen and len(data) < len(blob) and blob.startswith(data):
                partial_seen = True
                continue
            return "file differs from HEAD"
    refs, complete, _ = liveness_snapshot(tree)
    if any(path.is_relative_to(tree) or path.is_relative_to(admin) for _, path in refs):
        return "checkout in use"
    if any(path.lstat().st_ctime_ns != stamp for path, stamp in reversed(observed.items())):
        return "checkout changed during inspection"
    return None if complete else "process scan incomplete"


def settle_worktree(record: dict, borrowed=lambda: False, salvage: bool = False, *,
                    verified_merged_head: str | None = None, preview: bool = False,
                    preview_interrupted: bool = False) -> dict:
    """Remove the task's own worktree when nothing in it can be lost; otherwise record why it stays.

    Runs from outside the worktree after the provider has exited. Uncommitted tracked changes keep the
    tree. A write task that committed keeps it until its HEAD is the publish branch's tip on the
    canonical remote recorded at dispatch (without --branch that is the task branch), a pull-request
    head there, or is already in that remote's main; a task that committed nothing needs no proof.
    A fresh merged-delivery proof also counts if it covers the worktree's current HEAD.
    borrowed() is asked under the worktree lock, right before removal, whether another task's
    provider may still work in this tree. Removal goes through the guarded chokepoint
    (worktree_claims.remove_unclaimed_worktree), which records ignored output and copies untracked
    files into the task's preserved archive before it removes the checkout.

    With salvage (the hourly hygiene run), a tree kept for uncommitted or unpublished work is pushed to
    a new salvage/<task-id> branch on that remote instead (_salvage), after borrowed() and the worktree
    claims admit it, and is removed only while its HEAD and content still equal what that branch holds;
    a failed or unproven salvage keeps it, and so does every hold _salvage_hold finds.

    With preview (a dry run) it only returns what it would decide, without salvage: nothing is written or removed.

    This task's dispatch created the tree, and refuses a path that already exists (create_worktree), so a record
    last written before the run started (store.run_cutoff) cannot name this tree and is not read for claims on it.
    """
    from lu_machinery.dispatcher.store import run_cutoff

    registry_note: list[str] = []  # what archiving the repository's registry entry did, once the tree is removed
    seen_head: list[str] = []  # the tree's HEAD once read: a retained tree's entry then records it (_refresh_at_settlement)

    def disposition(state: str, reason: str, detail: str | None = None) -> dict[str, str]:
        if (state == "retained" and not preview and seen_head and reason != "borrowed_worktree" and not registry_note
                and (note := _refresh_at_settlement(record, Path(record["worktree_path"]), seen_head[0])) is not None):
            registry_note.append(note)
        outcome: dict[str, str] = {
            "worktree_disposition": state,
            "worktree_disposition_reason": reason,
        }
        if detail:
            # A path's non-UTF-8 bytes (os.fsdecode surrogates) are escaped, so the record and receipts encode.
            outcome["worktree_disposition_detail"] = detail.encode("utf-8", "backslashreplace").decode("utf-8")
        if registry_note:
            outcome["worktree_registry"] = registry_note[0]
        return outcome

    # An owner hold is decided before any Git read, push, or removal. The disk
    # record wins when this copy is stale.
    try:
        if _retention_held(record):
            return disposition("retained", "retention_hold")
    except _Kept as kept:
        return disposition("retained", kept.reason, kept.detail)
    if record.get("options", {}).get("cwd"):
        return disposition("retained", "borrowed_worktree")
    try:
        repo, tree, branch = resolve_repo(record.get("repo"))[0], Path(record["worktree_path"]), record["worktree_branch"]
        if not (tree / ".git").is_file():
            # Not a linked worktree, e.g. a reservation whose dispatcher died in git worktree add: Git run there
            # would read the enclosing checkout, so nothing is inspected or removed.
            return disposition("retained", "unknown", "not a linked worktree")
        changed, untracked = _tree_changes(tree)
        head, remote, merged = _git(tree, "rev-parse", "HEAD", isolate=True), None, False
        seen_head.append(head)
        if ((changed or head != record.get("worktree_start_sha")) and interrupted_start(record)
                and (salvage or (preview and preview_interrupted))):
            from lu_machinery.orchestration import worktree_claims
            from lu_machinery.orchestration.dispatch_admission import is_unspawned_terminal_record

            if not is_unspawned_terminal_record(record) or not worktree_claims._created_worktree(record):
                return disposition("retained", "removal_refused", "unproven checkout creator")

            def checkout_refusal(path: Path) -> str | None:
                if borrowed():
                    return "borrowed by live task"
                try:
                    return _broken_checkout_refusal(repo, path, record, head)
                except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
                    return f"checkout proof failed ({type(exc).__name__}: {exc})"

            def removed() -> None:
                if (kept := _KEPT_BRANCHES.get()) is not None:
                    kept.setdefault(repo, set()).add(branch)
                if (note := _archive_removed(repo, tree, record, head)) is not None:
                    registry_note.append(note)

            result = worktree_claims.remove_unclaimed_worktree(
                tree, repo_root=repo, reason="interrupted checkout", owner_task_id=record["task_id"],
                force=True, interrupted_checkout=checkout_refusal,
                tasks_dir=tasks_dir(), task_record=record, after_removed=removed, check_only=preview,
                lock_timeout_s=0, not_before=run_cutoff(record))
            if result.action == "removed":
                return disposition("removed", "interrupted_checkout")
            return disposition("retained", "removal_refused", result.error or result.reason)
        if changed and not salvage:
            return disposition("retained", "dirty", "; ".join(changed[:5]))
        committed = head != record.get("worktree_start_sha", record["worktree_base_sha"])
        if not changed and record["mode"] != "read-only" and committed:
            merged = head == verified_merged_head
            if not merged:
                remote, merged = _canonical_publication(record, f"refs/heads/{record.get('publish_branch') or branch}", head)
        hold = _salvage_hold(tree, repo, untracked) if salvage else None
    except GitHubRefused:
        return disposition("retained", "github_deferred")
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError) as exc:
        # The scheduled cleanup retries it (worker.RETRY_REASONS); the detail says what this attempt hit.
        return disposition("retained", "unknown", f"{type(exc).__name__}: {exc}")
    published = head == remote or merged
    unpublished = not changed and record["mode"] != "read-only" and committed and not published
    if unpublished and not salvage:
        return disposition("retained", "unpublished" if remote is None else "remote_mismatch")
    if hold:
        return disposition("retained", *hold)

    from lu_machinery.orchestration import worktree_claims

    def branch_stays() -> bool:
        """The task branch goes when its tip is published, reachable from another ref, or a read-only task's
        own unchanged start (the task authored no commits of its own)."""
        unchanged_read_only = record["mode"] == "read-only" and not committed
        # ``--all`` counts every worktree's HEAD, and in a preview this tree still stands.
        standing = ("--single-worktree",) if preview else ()
        return bool(not published and not unchanged_read_only and _git(
            repo, "rev-list", "-n1", *standing, head, "--not", f"--exclude=refs/heads/{branch}", "--all", isolate=True))

    salvaged = None
    if changed or unpublished:
        # Claims are checked before the salvage push, and again under the lock before removal.
        if borrowed():
            return disposition("retained", "borrowed_by_live_task")
        refusal = worktree_claims.active_worktree_claim_refusal(
            tree, tasks_dir=tasks_dir(), repo_root=repo, owner_task_id=record["task_id"], not_before=run_cutoff(record))
        if refusal is not None:
            return disposition("retained", "removal_refused", refusal)
        try:
            salvaged = _salvage(record, tree, head, changed)
        except _Kept as kept:
            return disposition("retained", kept.reason, kept.detail)
        published = True
    salvage_detail = f"{SALVAGE_PREFIX}{record['task_id']} {salvaged[0]}" if salvaged else None

    def changed_since_inventory(path: Path) -> bool | None:
        with suppress(OSError, ValueError, RecursionError, subprocess.SubprocessError):
            now_changed, now_untracked = _tree_changes(path)
            if _git(path, "rev-parse", "HEAD", isolate=True) != head:
                return True
            if salvaged:
                moved = (_snapshot_tree(path, record["task_id"]) != salvaged[1]
                         or any(entry.startswith("hidden ") for entry in now_changed))
            else:
                moved = (now_changed, now_untracked) != ([], untracked)
            return moved or (salvage and _salvage_hold(path, repo, now_untracked) is not None)
        return None

    def _not_borrowed() -> tuple[bool, str]:
        return (False, "borrowed_by_live_task") if borrowed() else (True, "")

    def _on_removed() -> None:
        # Archived under the per-worktree lock the removal held, before any later dispatch can register this path again.
        if (note := _archive_removed(repo, tree, record, head)) is not None:
            registry_note.append(note)

    # Untracked files and salvaged edits block a plain removal; the forced one runs only after the dirty
    # probe, which salvage always runs so its HEAD, content and holds are checked again under the per-worktree lock.
    removal = worktree_claims.remove_unclaimed_worktree(
        tree, repo_root=repo, reason="dispatch settlement", owner_task_id=record["task_id"],
        releasable=_not_borrowed,
        force=bool(untracked or changed or salvage), dirty_probe=changed_since_inventory, tasks_dir=tasks_dir(),
        task_record=record, preserve_files=untracked or None, after_removed=_on_removed, check_only=preview,
        not_before=run_cutoff(record),
    )
    if removal.action == "skipped":
        if removal.reason == "borrowed_by_live_task":
            return disposition("retained", "borrowed_by_live_task")
        return disposition("retained", "removal_refused", removal.reason)
    if removal.action != "removed":
        if _code_load_failure(removal.error):
            return disposition("retained", CODE_UNAVAILABLE, removal.error)
        return disposition("error", "worktree_remove_failed", removal.error or removal.reason)
    try:
        if branch_stays():
            return disposition("removed", "branch_kept_unmerged")
        if not preview:
            _git(repo, "update-ref", "-d", f"refs/heads/{branch}", head, isolate=True)
    except (OSError, subprocess.SubprocessError):
        return disposition("removed", "branch_delete_failed", salvage_detail)
    return disposition("removed", "salvaged", salvage_detail) if salvaged else disposition("removed", "clean")


if __name__ == "__main__":  # the worktree hooks: refresh TREE REGISTRY
    if len(sys.argv) != 4 or sys.argv[1] != "refresh":
        sys.exit(f"usage: python -m {Path(__file__).absolute().parents[1].name}.dispatcher.git refresh TREE REGISTRY")
    refresh_worktree(Path(sys.argv[3]), Path(sys.argv[2]))
