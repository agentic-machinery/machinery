"""Local, private, rolling count of what the GitHub client's admission did with each call.

Every call the shared client (:mod:`lu_machinery.common.github_client`) admits or refuses adds one
row: when, who called, which endpoint, the rate-limit pool it spends (:data:`POOLS`) and its outcome
(:data:`OUTCOMES`): ``sent`` reached GitHub, ``cache_hit`` was refused and answered from the cache,
``refused`` was refused with nothing to answer. The caller is the dispatched task id when there is
one, else the calling command (a module or script name, never its arguments). The endpoint is a
template: owner, repository, numbers, commit SHAs and every named account, branch, tag or label are
replaced. A ``304`` is sent but not charged, because GitHub does not charge a conditional request
that returns it; a native ``gh`` command has no status here and counts once, as charged, in its one
pool or in ``native`` when it may spend more than one. A refusal, and a sent call GitHub answered
with a limit, also records the limit's reason and how many seconds remained until its reset, never
the reset itself or any header. A landing call is never counted, so counting never adds a lock wait
to it.

The rows live in the client's own cache file, owner-only. Each is written in a short transaction of
its own, after the call's budget observation and cache writes committed, that waits at most a quarter
second to open and lock the file: a row SQLite refuses is dropped and never fails the call or costs an
observation. Each write drops rows older than :data:`RETENTION_SECONDS` and keeps at most
:data:`MAX_ROWS`.

Print the top core consumers, the per-pool outcomes and GitHub's limit responses of the last hour::

    .venv/bin/python -m lu_machinery.common.github_usage top
    .venv/bin/python -m lu_machinery.common.github_usage pools
    .venv/bin/python -m lu_machinery.common.github_usage limits
"""

from __future__ import annotations

import argparse
import fcntl
import functools
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import suppress
from pathlib import Path

RETENTION_SECONDS = 6 * 60 * 60
MAX_ROWS = 200_000
"""Most rows kept, whatever their age: a refusal loop cannot grow the file without bound."""
TASK_ENV = "LEARN_UKRAINIAN_DISPATCH_TASK_ID"
POOLS = frozenset({"core", "search", "code_search", "graphql", "native"})
"""GitHub's rate-limit pools a row names; ``native`` is a ``gh`` command that may spend more than one of them."""
OUTCOMES = frozenset({"sent", "cache_hit", "refused"})
_ATTRIBUTION = (("pool", "TEXT"), ("outcome", "TEXT"), ("reason", "TEXT"), ("reset_in", "INTEGER"))
"""Columns added after the first schema; a row written before them reads as a core send."""
SCHEMA = (
    "CREATE TABLE usage (at REAL, caller TEXT, endpoint TEXT, status INTEGER, "
    + ", ".join(f"{name} {kind}" for name, kind in _ATTRIBUTION)
    + ")",
    "CREATE INDEX usage_at ON usage(at)",
)
# This module's package directory. Workflows check this module out with a minimal file set, so it
# does not import repo_root; labels are relative to the package that is running, nothing else.
_PACKAGE = Path(__file__).resolve().parents[1]
# The ``gh`` shim's entry script, as the package-relative name ``_script_name`` reports.
_GH_ENTRY = f"{_PACKAGE.name}/opsec/gh_entry.py"
_PYTHON = re.compile(r"python[0-9.]*")
_SHELL = re.compile(r"bash|dash|sh|zsh")
_CORRUPT = frozenset({11, 26})
"""SQLite's primary result codes for a damaged file: ``SQLITE_CORRUPT`` and ``SQLITE_NOTADB``."""


def corrupt(error):
    """Whether a SQLite error says the database file itself is damaged."""
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(error, sqlite3.DatabaseError) and type(code) is int and code & 0xFF in _CORRUPT


def file_identity(path):
    """The file ``path`` names now, as ``(device, inode)``, else ``None``."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino


def set_aside(path, identity):
    """Move the damaged file ``identity`` (:func:`file_identity`) to its one ``.corrupt`` slot.

    Only while ``path`` still names that file: once another process has set it aside and a
    fresh file replaced it, the replacement is left alone. The check and the move happen under
    one exclusive lock on the directory, so two clients that found the same damage cannot
    interleave them; a client that finds the lock taken leaves the move to the holder. One slot per file keeps disk use bounded. A journal is left in place:
    SQLite discards a journal beside an empty database, and moving it could take a live
    transaction's journal from a process that still has the old file open.
    """
    if identity is None:
        return
    with suppress(OSError):
        directory = os.open(os.path.dirname(os.fspath(path)) or ".", os.O_RDONLY)
        try:
            # Contended: another client is moving the file, so this one never waits for it.
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if file_identity(path) == identity:
                os.replace(path, f"{path}.corrupt")
        finally:
            os.close(directory)


def _script_name(arg):
    """A script path as the package-relative path, else as given when relative, else its name."""
    path = Path(arg)
    if not path.is_absolute():
        return arg
    try:
        return f"{_PACKAGE.name}/{path.resolve().relative_to(_PACKAGE).as_posix()}"
    except (OSError, RuntimeError, ValueError):
        return path.name


def _python_target(options, program):
    """The module or script of a Python command line, read in the interpreter's own option grammar."""
    for arg in options:
        if arg == "--":
            return _script_name(next(options, program))
        if arg == "-" or not arg.startswith("-"):
            return _script_name(arg)
        if arg.startswith("--"):
            if arg == "--check-hash-based-pycs":
                next(options, None)
            continue
        for index, flag in enumerate(arg[1:], 1):
            if flag == "c":
                return f"{program} -c"
            if flag == "m":
                return arg[index + 1 :] or next(options, program)
            if flag in "WX":
                if index + 1 == len(arg):
                    next(options, None)
                break
    return program


def _shell_target(options, program):
    """The script of a shell command line; ``-c``'s inline text and ``-s``'s positional arguments are never read."""
    for arg in options:
        if arg == "--":
            return _script_name(next(options, program))
        if arg.startswith("--"):
            if arg in ("--rcfile", "--init-file"):
                next(options, None)
        elif arg[:1] in ("-", "+") and len(arg) > 1:
            if arg[0] == "-" and "c" in arg:
                return f"{program} -c"
            if arg[0] == "-" and "s" in arg:
                return f"{program} -s"
            if arg[-1] in "oO":
                next(options, None)
        else:
            return _script_name(arg)
    return program


def _command_name(argv):
    """A command's module or script, read only from the interpreter's own position in ``argv``.

    Arguments after the module or script, and inline code, belong to the application and are
    never read.
    """
    argv = [str(arg) for arg in argv]
    if not argv:
        return "unknown"
    program = Path(argv[0]).name
    if _PYTHON.fullmatch(program):
        return _python_target(iter(argv[1:]), program)
    if _SHELL.fullmatch(program):
        return _shell_target(iter(argv[1:]), program)
    return _script_name(argv[0])


@functools.cache
def _command():
    """This process's calling command; for the ``gh`` shim, the command that ran ``gh``."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    if spec is not None and spec.name:
        name = spec.name
    else:
        script = sys.argv[0] if sys.argv else ""
        name = "python -c" if script == "-c" else _script_name(script) if script else "unknown"
    if name != _GH_ENTRY:
        return name
    try:
        parent = Path(f"/proc/{os.getppid()}/cmdline").read_bytes().split(b"\0")
        return "gh via " + _command_name([part.decode(errors="replace") for part in parent if part])
    except OSError:
        return "gh via unknown"


def _text(value):
    """``value`` as text SQLite can store: an undecodable byte becomes a replacement character."""
    return str(value).encode("utf-8", "replace").decode("utf-8")


def caller():
    """The dispatched task id with its command, else the calling command."""
    task = os.environ.get(TASK_ENV, "").strip()
    return _text(f"{task} ({_command()})" if task else _command())


_ROUTES = {
    "": (
        "rate_limit", "notifications", "notifications/threads/:n", "gists", "gists/:name", "repositories", "meta",
        "graphql", "app", "app/installations", "app/installations/:n/access_tokens", "installation/repositories",
        "search/code", "search/commits", "search/issues", "search/labels", "search/repositories", "search/topics",
        "search/users", "teams/:n", "teams/:n/members", "teams/:n/repos", "user", "user/blocks", "user/blocks/:name",
        "user/emails", "user/followers", "user/following", "user/following/:name", "user/installations",
        "user/issues", "user/keys", "user/memberships/orgs", "user/memberships/orgs/:name", "user/orgs",
        "user/repos", "user/starred", "user/starred/:repo", "user/subscriptions", "user/teams",
    ),
    "users/:name": (
        "", "events", "followers", "following", "following/:name", "gists", "keys", "orgs", "received_events",
        "repos", "starred",
    ),
    "orgs/:name": (
        "", "actions/runners", "actions/secrets", "actions/secrets/:name", "actions/variables",
        "actions/variables/:name", "events", "hooks", "hooks/:n", "installations", "invitations", "members",
        "members/:name", "memberships/:name", "outside_collaborators", "outside_collaborators/:name",
        "properties/schema", "repos", "rulesets", "rulesets/:n", "teams", "teams/:name", "teams/:name/members",
        "teams/:name/memberships/:name", "teams/:name/repos", "teams/:name/repos/:repo",
    ),
    "repos/:repo": (
        "", "actions/artifacts", "actions/artifacts/:n", "actions/artifacts/:n/:name", "actions/caches",
        "actions/caches/:n", "actions/jobs/:n", "actions/jobs/:n/logs", "actions/jobs/:n/rerun",
        "actions/permissions", "actions/runners", "actions/runs", "actions/runs/:n", "actions/runs/:n/approve",
        "actions/runs/:n/artifacts", "actions/runs/:n/attempts/:n", "actions/runs/:n/attempts/:n/jobs",
        "actions/runs/:n/attempts/:n/logs", "actions/runs/:n/cancel", "actions/runs/:n/force-cancel",
        "actions/runs/:n/jobs", "actions/runs/:n/logs", "actions/runs/:n/pending_deployments",
        "actions/runs/:n/rerun", "actions/runs/:n/rerun-failed-jobs", "actions/runs/:n/timing",
        "actions/secrets", "actions/secrets/:name", "actions/variables", "actions/variables/:name",
        "actions/workflows", "actions/workflows/:name", "actions/workflows/:name/dispatches",
        "actions/workflows/:name/disable", "actions/workflows/:name/enable", "actions/workflows/:name/runs",
        "actions/workflows/:name/timing", "assignees", "assignees/:name", "branches", "branches/:ref",
        "check-runs/:n", "check-runs/:n/annotations", "check-suites/:n", "check-suites/:n/check-runs",
        "check-suites/:n/rerequest", "code-scanning/alerts", "code-scanning/alerts/:n", "collaborators",
        "collaborators/:name", "collaborators/:name/permission", "comments", "comments/:n", "community/profile",
        "compare/:ref", "contents", "contents/:ref", "contributors", "dependabot/alerts", "dependabot/alerts/:n",
        "deployments", "deployments/:n", "deployments/:n/statuses", "dispatches", "environments",
        "environments/:name", "events", "forks", "git/blobs/:sha", "git/commits/:sha", "git/matching-refs/:ref",
        "git/ref/:ref", "git/refs", "git/refs/:ref", "git/tags/:sha", "git/trees/:ref", "hooks", "hooks/:n",
        "invitations", "issues", "issues/:n", "issues/:n/comments", "issues/:n/events", "issues/:n/labels",
        "issues/:n/labels/:name", "issues/:n/timeline", "issues/comments", "issues/comments/:n", "issues/events",
        "keys", "labels", "labels/:name", "languages", "license", "merge-upstream", "merges", "milestones",
        "milestones/:n", "pages", "pulls", "pulls/:n", "pulls/:n/comments", "pulls/:n/commits", "pulls/:n/files",
        "pulls/:n/merge", "pulls/:n/requested_reviewers", "pulls/:n/reviews", "pulls/:n/reviews/:n",
        "pulls/:n/reviews/:n/comments", "pulls/:n/update-branch", "pulls/comments", "pulls/comments/:n",
        "readme", "readme/:ref", "releases", "releases/:n", "releases/:n/assets", "releases/assets/:n",
        "releases/latest", "releases/tags/:ref", "rules/branches/:ref", "rulesets", "rulesets/:n",
        "secret-scanning/alerts", "secret-scanning/alerts/:n", "stargazers", "stats/contributors",
        "statuses/:ref", "subscribers", "subscription", "tags", "tarball", "tarball/:ref", "topics",
        "traffic/clones", "traffic/views", "zipball", "zipball/:ref", "commits", "commits/:sha",
        "commits/:sha/branches-where-head", "commits/:sha/check-runs", "commits/:sha/check-suites",
        "commits/:sha/comments", "commits/:sha/pulls", "commits/:sha/status", "commits/:sha/statuses",
        "commits/:ref",
    ),
}  # fmt: skip
"""The REST routes a template may name; ``:n`` is a number, ``:sha`` a hex SHA, ``:name`` one segment,
``:repo`` an owner and repository, and ``:ref`` the rest of the path (a ref may hold slashes)."""
_KINDS = {":n": r"\d+", ":sha": r"[0-9a-f]{7,64}", ":name": r"[^/]+", ":repo": r"[^/]+/[^/]+", ":ref": r".+"}
_ROOTS = frozenset({"repos", "orgs", "users", "user", "teams", "search", "notifications", "gists", "app", "installation"})


def _compile(route):
    return re.compile("/".join(_KINDS.get(part, re.escape(part)) for part in route.split("/")))


_PATTERNS = sorted(
    (
        (f"{prefix}/{rest}".strip("/"), _compile(f"{prefix}/{rest}".strip("/")))
        for prefix, rests in _ROUTES.items()
        for rest in rests
    ),
    key=lambda route: (":ref" in route[0], -len(route[0])),
)


def endpoint_template(method, path):
    """``METHOD route`` for a request path, where the route names the endpoint and nothing else.

    A path is matched against :data:`_ROUTES`, so a name is replaced by the position it holds in
    the route, however it is spelled and however deep it sits: an account called ``actions`` is
    still a name. A path no route matches keeps only its root and is ``:other`` after it.
    """
    path = _text(path or "").split("?", 1)[0].strip("/")
    for route, pattern in _PATTERNS:
        if pattern.fullmatch(path):
            return f"{_text(method).upper()} {route}"
    root = path.split("/", 1)[0]
    shape = "repos/:repo/:other" if root == "repos" and path.count("/") >= 2 else f"{root}/:other"
    return f"{_text(method).upper()} {shape if root in _ROOTS else ':other'}"


_GH_COMMANDS = {
    "api": (),
    "auth": ("login", "logout", "refresh", "setup-git", "status", "switch", "token"),
    "browse": (),
    "cache": ("delete", "list"),
    "gist": ("clone", "create", "delete", "edit", "list", "rename", "view"),
    "issue": (
        "close", "comment", "create", "delete", "develop", "edit", "list", "lock", "pin", "reopen",
        "status", "transfer", "unlock", "unpin", "view",
    ),
    "label": ("clone", "create", "delete", "edit", "list"),
    "pr": (
        "checkout", "checks", "close", "comment", "create", "diff", "edit", "list", "lock", "merge",
        "ready", "reopen", "revert", "review", "status", "unlock", "update-branch", "view",
    ),
    "release": ("create", "delete", "delete-asset", "download", "edit", "list", "upload", "verify", "view"),
    "repo": (
        "archive", "clone", "create", "delete", "edit", "fork", "list", "rename", "set-default", "sync",
        "unarchive", "view",
    ),
    "ruleset": ("check", "list", "view"),
    "run": ("cancel", "delete", "download", "list", "rerun", "view", "watch"),
    "search": ("code", "commits", "issues", "prs", "repos"),
    "secret": ("delete", "list", "set"),
    "status": (),
    "variable": ("delete", "get", "list", "set"),
    "workflow": ("disable", "enable", "list", "run", "view"),
}
"""The ``gh`` commands a native count may name; any other word on the command line is an argument."""


def command_label(args):
    """The ``gh`` command a count names: a known command and subcommand, never an argument or flag value."""
    words = [_text(arg) for arg in args[1:3]]
    subcommands = _GH_COMMANDS.get(words[0] if words else "")
    if subcommands is None:
        return "gh"
    return f"gh {words[0]} {words[1]}" if len(words) > 1 and words[1] in subcommands else f"gh {words[0]}"


def record(db, *, endpoint, status, pool="core", outcome="sent", reason=None, reset_in=None, now=None):
    """Count one call on a cache connection the client opened.

    ``pool`` is one of :data:`POOLS`, ``outcome`` one of :data:`OUTCOMES`; ``reason`` is the
    client's typed refusal or limit reason and ``reset_in`` the whole seconds until that limit's
    reset, both ``None`` for an ordinary call. The table is created, and a table from before the
    attribution columns given them, here, on the counting connection only: the client's ordinary
    cache access (admission, budget storage, landing calls) never touches it. A statement SQLite
    refuses, a table that is not the expected one, or text it cannot store drops the row and never
    fails the call or the writes beside it. Damage to the file is the exception: it reaches the
    client's handling of that transaction, which sets the file aside.
    """
    if pool not in POOLS or outcome not in OUTCOMES or not (reset_in is None or type(reset_in) is int):
        raise AssertionError(f"untyped GitHub usage row: {pool!r} {outcome!r} {reset_in!r}")
    now = time.time() if now is None else now
    try:
        for statement in SCHEMA:
            db.execute(
                statement.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ").replace(
                    "CREATE INDEX ", "CREATE INDEX IF NOT EXISTS "
                )
            )
        present = {row[1] for row in db.execute("PRAGMA table_info(usage)")}
        for name, kind in _ATTRIBUTION:
            if name not in present:
                # The f-string interpolates only the module constant _ATTRIBUTION.
                db.execute(f"ALTER TABLE usage ADD COLUMN {name} {kind}")  # nosemgrep: python.lang.security.audit.formatted-sql-query
        db.execute(
            "INSERT INTO usage (at, caller, endpoint, status, pool, outcome, reason, reset_in) VALUES(?,?,?,?,?,?,?,?)",
            (now, caller(), _text(endpoint), status, pool, outcome, reason if reason is None else _text(reason), reset_in),
        )
        db.execute("DELETE FROM usage WHERE at<?", (now - RETENTION_SECONDS,))
        db.execute("DELETE FROM usage WHERE rowid<=(SELECT max(rowid) FROM usage)-?", (MAX_ROWS,))
    except (sqlite3.Error, ValueError) as error:
        if corrupt(error):
            raise


def _report(directory, names, query, parameters):
    """Rows of a read-only ``query`` over the usage table, as dicts keyed by ``names``.

    The query names ``{pool}``, ``{outcome}``, ``{reason}`` and ``{reset_in}``: a table written
    before those columns existed reads as core sends with no limit. A missing file or table is
    no rows.
    """
    from lu_machinery.lib.readonly_sqlite import open_readonly

    path = Path(directory) / "cache.sqlite3"
    if not path.is_file():
        return []
    db = open_readonly(path)
    try:
        present = {row[1] for row in db.execute("PRAGMA table_info(usage)")}
        if not present:
            return []
        defaults = {"pool": "'core'", "outcome": "'sent'", "reason": "NULL", "reset_in": "NULL"}
        columns = {
            name: (f"coalesce({name},{default})" if default != "NULL" else name) if name in present else default
            for name, default in defaults.items()
        }
        rows = db.execute(query.format(**columns), parameters).fetchall()
    finally:
        db.close()
    return [dict(zip(names, row, strict=True)) for row in rows]


def top(directory, *, hours=1.0, limit=20, now=None):
    """The heaviest callers and endpoints of the last ``hours`` that may spend core, most charged first.

    Only calls GitHub received count: a refusal or cache hit spent nothing.
    """
    now = time.time() if now is None else now
    return _report(
        directory,
        ("caller", "endpoint", "requests", "charged"),
        """SELECT caller, endpoint, count(*) AS requests, sum(status IS NOT 304) AS charged
        FROM usage WHERE at>=? AND {outcome}='sent' AND {pool} IN ('core','native') GROUP BY caller, endpoint
        ORDER BY charged DESC, requests DESC, caller, endpoint LIMIT ?""",
        (now - hours * 3600, limit),
    )


def pools(directory, *, hours=1.0, now=None):
    """Per pool for the last ``hours``: calls sent (of them ``304``s and limit responses), cache hits and refusals."""
    now = time.time() if now is None else now
    return _report(
        directory,
        ("pool", "sent", "not_modified", "limited", "cache_hit", "refused"),
        """SELECT {pool}, sum({outcome}='sent'), sum({outcome}='sent' AND status IS 304),
        sum({outcome}='sent' AND {reason} IS NOT NULL), sum({outcome}='cache_hit'), sum({outcome}='refused')
        FROM usage WHERE at>=? GROUP BY {pool} ORDER BY {pool}""",
        (now - hours * 3600,),
    )


def limits(directory, *, hours=1.0, limit=20, now=None):
    """GitHub's limit responses of the last ``hours``, oldest first: the first is the one that started a hold.

    Each names its caller, endpoint, status, pool, reason and the seconds that remained until its reset.
    """
    now = time.time() if now is None else now
    return _report(
        directory,
        ("at", "caller", "endpoint", "status", "pool", "reason", "reset_in"),
        """SELECT at, caller, endpoint, status, {pool}, {reason}, {reset_in} FROM usage
        WHERE at>=? AND {outcome}='sent' AND {reason} IS NOT NULL ORDER BY at, rowid LIMIT ?""",
        (now - hours * 3600, limit),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("top", "print the top consumers of the core pool"),
        ("pools", "print sends, cache hits and refusals per rate-limit pool"),
        ("limits", "print GitHub's limit responses, oldest first"),
    ):
        report = commands.add_parser(name, help=help_text)
        report.add_argument("--hours", type=float, default=1.0, help="window to count (default: 1, at most 6)")
        if name != "pools":
            report.add_argument("--limit", type=int, default=20, help="rows to print (default: 20)")
        report.add_argument("--dir", type=Path, help="cache directory (default: the GitHub client's)")
        report.add_argument("--json", action="store_true", help="print JSON rows")
    args = parser.parse_args(argv)
    directory = args.dir
    if directory is None:
        from lu_machinery.common.github_client import _cache_directory

        directory = _cache_directory()
    reader = {"top": top, "pools": pools, "limits": limits}[args.command]
    options = {"hours": args.hours} | ({"limit": args.limit} if args.command != "pools" else {})
    rows = reader(directory, **options) if directory is not None else []
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if args.command == "top":
        print(f"{'charged':>8} {'requests':>8}  caller  endpoint")
        for row in rows:
            print(f"{row['charged']:>8} {row['requests']:>8}  {row['caller']}  {row['endpoint']}")
    elif args.command == "pools":
        print(f"{'pool':<12} {'sent':>8} {'304':>8} {'limited':>8} {'cache_hit':>9} {'refused':>8}")
        for row in rows:
            print(
                f"{row['pool']:<12} {row['sent']:>8} {row['not_modified']:>8} {row['limited']:>8}"
                f" {row['cache_hit']:>9} {row['refused']:>8}"
            )
    else:
        print("at  status  pool  reason  reset_in  caller  endpoint")
        for row in rows:
            print(
                f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(row['at']))}  {row['status']}  {row['pool']}"
                f"  {row['reason']}  {row['reset_in']}  {row['caller']}  {row['endpoint']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
