"""Raw gh exposure controls. Public writes belong to scripts.publish.github.

Read endpoints, flags and operands belong to gh. Only write admission and
credential, file-upload and external-host protections belong here.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from lu_machinery.opsec.prepublish import (
    PublishBlocked,
    check_texts,
    internal_environment,
    is_private,
    normalize_repository,
)

# The publisher's import name, as ``python -m`` runs it: the machinery package's own publish
# package, named from this file's unresolved location (a short ``opsec.gh_snapshot`` import
# would shorten ``__name__``).
_PUBLISHER = f"{Path(os.path.abspath(__file__)).parents[1].name}.publish"
_PR_MERGE_REFUSAL = f"OPSEC: raw PR merge or queue write refused; use python -m {_PUBLISHER} pr-merge."
_PR_REVIEW_REFUSAL = f"OPSEC: raw PR review approval refused; use python -m {_PUBLISHER} pr-review."
_PR_DISARM_REFUSAL = f"OPSEC: raw public write refused; use python -m {_PUBLISHER} pr-disarm."
_RAW_API_REFUSAL = (
    f"OPSEC: raw API refused; use python -m {_PUBLISHER} issue-comment-json"
    f" or python -m {_PUBLISHER} read <name>."
)

_READ_SUBCOMMANDS = {
    "pr": frozenset({"checks", "diff", "list", "ls", "status", "view"}),
    "issue": frozenset({"list", "ls", "status", "view"}),
    "release": frozenset({"download", "list", "ls", "verify", "verify-asset", "view"}),
    "label": frozenset({"list", "ls"}),
    "run": frozenset({"download", "list", "ls", "view", "watch"}),
    "workflow": frozenset({"list", "ls", "view"}),
    "repo": frozenset({"list", "ls", "view"}),
    "auth": frozenset({"status"}),
    "gist": frozenset({"list", "ls", "view"}),
    "search": frozenset({"code", "commits", "issues", "prs", "repos"}),
    "ruleset": frozenset({"check", "list", "ls", "view"}),
}
_NESTED_READ_SUBCOMMANDS = {
    ("repo", "autolink"): frozenset({"list", "ls", "view"}),
    ("repo", "deploy-key"): frozenset({"list", "ls"}),
    ("repo", "custom-property"): frozenset({"list", "ls"}),
    ("repo", "gitignore"): frozenset({"list", "ls", "view"}),
    ("repo", "license"): frozenset({"list", "ls", "view"}),
    ("issue", "type"): frozenset({"list", "ls"}),
}
_PR_MERGE_SUBCOMMANDS = frozenset({"enqueue", "queue", "auto-merge", "automerge", "land"})
_PR_REVIEW_SUBCOMMANDS = frozenset({"approve"})
_RAW_SUBCOMMAND_REFUSAL = (
    f"OPSEC: raw write or unknown/executable gh command refused; use a typed publisher (python -m {_PUBLISHER} <verb>)."
)
_GRAPHQL_MERGE_MUTATIONS = frozenset({"mergePullRequest", "enqueuePullRequest", "enablePullRequestAutoMerge"})
_GRAPHQL_REVIEW_MUTATIONS = frozenset({"addPullRequestReview", "submitPullRequestReview"})
_ALLOWED_REVIEW_EVENTS = frozenset({"COMMENT", "REQUEST_CHANGES"})

_API_REPO_PREFIX = r"(?:repos/[^/]+/[^/]+|repositories/[^/]+)"
_API_PR_MERGE_RE = re.compile(
    rf"^(?:api/v3/)?{_API_REPO_PREFIX}/pulls/[^/]+/(?:merge|merge-queue|enqueue|auto-merge|automerge)$"
)
_API_PR_REVIEW_SUBMIT_RE = re.compile(
    rf"^(?:api/v3/)?{_API_REPO_PREFIX}/pulls/[^/]+/(?:reviews(?:/[^/]+/events)?|approve)$"
)
_PRIVATE_PULLS_ALLOWED_RE = re.compile(
    r"^repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pulls"
    r"(?:"
    r"|/[1-9][0-9]*"
    r"|/[1-9][0-9]*/comments"
    r"|/[1-9][0-9]*/comments/[1-9][0-9]*/replies"
    r"|/comments/[1-9][0-9]*"
    r"|/comments/[1-9][0-9]*/reactions"
    r"|/comments/[1-9][0-9]*/reactions/[1-9][0-9]*"
    r"|/[1-9][0-9]*/requested_reviewers"
    r"|/[1-9][0-9]*/reviews"
    r"|/[1-9][0-9]*/reviews/[1-9][0-9]*"
    r"|/[1-9][0-9]*/reviews/[1-9][0-9]*/events"
    r"|/[1-9][0-9]*/reviews/[1-9][0-9]*/dismissals"
    r"|/[1-9][0-9]*/update-branch"
    r")(?:\?[A-Za-z0-9_=&-]+)?$"
)

# Write grammars retain their closed fields and private-destination proof.
REPO = {"--repo": True, "-R": True}
READ_HEADERS = {"accept", "if-none-match", "x-github-api-version"}


def _normalized_api_path(path: str) -> str:
    """Percent-decode and collapse dot/empty segments for fail-closed API classification."""
    decoded = path
    for _ in range(3):
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    parts: list[str] = []
    for segment in decoded.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if parts:
                parts.pop()
            continue
        parts.append(segment)
    return "/".join(parts).lower()


def _has_stdin_source(flags: dict) -> bool:
    return any(src == "-" for src in flags.get("input", [])) or any(
        value.partition("=")[2] == "@-" for value in flags.get("field", [])
    )


def _graphql_document_from_call(call, github_client, *, cwd, allow_file_read: bool):
    """Extract the decoded GraphQL payload from a parsed ``gh api`` call without reading stdin."""
    if _has_stdin_source(call.flags):
        return None
    if call.method in {"GET", "HEAD", "OPTIONS"}:
        raw = call.flags.get("raw-field", [])
        typed = call.flags.get("field", [])
        if not raw and not typed:
            return None
        if not allow_file_read and any(v.partition("=")[2].startswith("@") for v in typed):
            return None

        def _read_source(src: str) -> str:
            if not allow_file_read:
                return ""
            try:
                raw_bytes = github_client._source_bytes(src, github_client._Stdin(None), cwd)
                return raw_bytes.decode(errors="replace") if isinstance(raw_bytes, bytes) else ""
            except (github_client.GitHubUnpreparedRequest, OSError, ValueError):
                return ""

        params = github_client._gh_fields(raw, typed, lambda text: github_client._gh_typed(text, _read_source))
        if params is None or github_client._gh_contains_unresolved(params):
            return None
        return github_client._gh_group(params)
    if not allow_file_read and (
        call.flags.get("input") or any(v.partition("=")[2].startswith("@") for v in call.flags.get("field", []))
    ):
        return None
    try:
        body = call.body()
    except (github_client.GitHubUnpreparedRequest, OSError, ValueError):
        return None
    return github_client._json_body(body) if isinstance(body, bytes) else None


def _graphql_query_refusal(document, github_client, *, endpoint: str = "") -> str | None:
    """Return the exact typed-publisher refusal for PR merge, queue, or review GraphQL mutations."""
    items = document if isinstance(document, list) else [document]
    queries: list[str] = []
    fields: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        query = item.get("query")
        if isinstance(query, str):
            queries.append(query)
        op = github_client._graphql_operation(query, item.get("operationName"), item.get("variables"))
        if op is not None and op[0] == "mutation" and op[1]:
            fields.update(op[1])
    if fields & _GRAPHQL_MERGE_MUTATIONS:
        return _PR_MERGE_REFUSAL
    if fields & _GRAPHQL_REVIEW_MUTATIONS:
        return _PR_REVIEW_REFUSAL
    if "?" in endpoint or "#" in endpoint:
        queries.append(unquote(endpoint))
    for query in queries:
        if any(name in query for name in _GRAPHQL_MERGE_MUTATIONS):
            return _PR_MERGE_REFUSAL
        if any(name in query for name in _GRAPHQL_REVIEW_MUTATIONS):
            return _PR_REVIEW_REFUSAL
    return None


def _is_safe_private_review_post(call, sources, github_client) -> bool:
    """Admit raw private REST review writes only when inline fields prove COMMENT or REQUEST_CHANGES."""
    if call.method != "POST" or sources or call.unresolved:
        return False
    if "?" in call.endpoint or "#" in call.endpoint:
        return False
    try:
        body = call.body()
    except (github_client.GitHubUnpreparedRequest, OSError, ValueError):
        return False
    if not isinstance(body, bytes):
        return False
    payload = github_client._json_body(body)
    if not isinstance(payload, dict):
        return False
    if any(isinstance(key, str) and key.lower() == "event" and key != "event" for key in payload):
        return False
    event = payload.get("event")
    return isinstance(event, str) and event in _ALLOWED_REVIEW_EVENTS


def _refuse_unparsed_api_write(tokens: list[str], host: str, github_client) -> None:
    """Fail closed on unreadable or malformed ``gh api`` write forms; allow native read usage errors."""
    parsed = github_client._gh_api_argv(tokens)
    if parsed is not None:
        flags, positional, _ = parsed
        has_write = bool(
            flags.get("input")
            or flags.get("field")
            or flags.get("raw-field")
            or any(str(method).upper() not in {"GET", "HEAD", "OPTIONS"} for method in flags.get("method", []))
        )
        if not has_write:
            return
        candidates = positional
        field_values = [*flags.get("raw-field", []), *flags.get("field", [])]
    else:
        candidates = [token for token in tokens if not token.startswith("-")]
        field_values = tokens
    for candidate in candidates:
        _, raw_path = github_client._canonical_endpoint(candidate, host)
        if not raw_path:
            continue
        norm = _normalized_api_path(raw_path)
        if _API_PR_MERGE_RE.fullmatch(norm):
            raise PublishBlocked(_PR_MERGE_REFUSAL)
        if _API_PR_REVIEW_SUBMIT_RE.fullmatch(norm):
            raise PublishBlocked(_PR_REVIEW_REFUSAL)
        if norm in {"graphql", "api/graphql"}:
            joined = " ".join(field_values)
            if any(name in joined for name in _GRAPHQL_MERGE_MUTATIONS):
                raise PublishBlocked(_PR_MERGE_REFUSAL)
            if any(name in joined for name in _GRAPHQL_REVIEW_MUTATIONS):
                raise PublishBlocked(_PR_REVIEW_REFUSAL)
    raise PublishBlocked("OPSEC: unresolved API request; use a typed publisher for writes.")


def _has_dot_only_segment(value: str) -> bool:
    cleaned = re.sub(r"%(?:2e|2E)", ".", value)
    return any(re.fullmatch(r"\.+", seg) for seg in re.split(r"[/?#\\]", cleaned))


def _validate_read_repo(repo_str: str) -> None:
    if not isinstance(repo_str, str) or not repo_str.isascii():
        raise PublishBlocked("OPSEC: non-ASCII repository selector refused for reads.")
    if _has_dot_only_segment(repo_str):
        raise PublishBlocked("OPSEC: dot-only segments refused in repository selector.")
    val = repo_str.strip().removesuffix(".git")
    val = re.sub(r"^git@([^:]+):", r"\1/", val)
    val = re.sub(r"^https?://", "", val)
    parts = [p for p in val.split("/") if p]
    if len(parts) >= 3:
        host = parts[0]
        if host.lower() != "github.com":
            raise PublishBlocked("OPSEC: non-github.com repository host refused for reads.")
    elif len(parts) == 2 and ("." in parts[0] or ":" in parts[0]) and parts[0].lower() != "github.com":
        raise PublishBlocked("OPSEC: non-github.com repository host refused for reads.")


def _validate_read_environment(environment: dict[str, str]) -> None:
    gh_host = environment.get("GH_HOST")
    if gh_host and (not gh_host.isascii() or gh_host.strip().lower() != "github.com"):
        raise PublishBlocked("OPSEC: non-github.com GH_HOST refused for reads.")
    gh_repo = environment.get("GH_REPO")
    if gh_repo:
        _validate_read_repo(gh_repo)


def _set_default_view(argv: list[str]) -> bool:
    """View mode returns before either set-default mutation in native gh."""
    view = False
    true_values = {"1", "t", "T", "TRUE", "true", "True"}
    # This command's flags are boolean. Last occurrence wins; '=' applies to
    # the last shorthand in a cluster. Operands after '--' are never flags.
    for token in argv:
        if token == "--":
            break
        flag, equal, value = token.partition("=")
        if flag == "--view":
            view = not equal or value in true_values
        elif flag.startswith("-") and not flag.startswith("--"):
            shorthands = flag[1:]
            for index, short in enumerate(shorthands):
                if short == "v":
                    view = index < len(shorthands) - 1 or not equal or value in true_values
    return view


# Raw writes are only forwarded for a proven private destination. Closed flags
# prevent an unknown option/value from manufacturing that proof.
WRITE_GRAMMARS = {
    ("issue", "create"): (
        0,
        0,
        {
            **REPO,
            "--title": True,
            "-t": True,
            "--body": True,
            "-b": True,
            "--body-file": True,
            "-F": True,
            "--label": True,
            "-l": True,
            "--assignee": True,
            "-a": True,
            "--milestone": True,
            "-m": True,
        },
    ),
    ("issue", "comment"): (1, 1, {**REPO, "--body": True, "-b": True, "--body-file": True, "-F": True}),
    ("issue", "edit"): (
        1,
        1,
        {
            **REPO,
            "--title": True,
            "-t": True,
            "--body": True,
            "-b": True,
            "--body-file": True,
            "-F": True,
            "--add-label": True,
            "--remove-label": True,
            "--milestone": True,
            "-m": True,
            "--remove-milestone": False,
        },
    ),
    ("issue", "close"): (1, 1, {**REPO, "--comment": True, "-c": True, "--reason": True, "-r": True}),
    ("pr", "create"): (
        0,
        0,
        {
            **REPO,
            "--title": True,
            "-t": True,
            "--body": True,
            "-b": True,
            "--body-file": True,
            "-F": True,
            "--base": True,
            "-B": True,
            "--head": True,
            "-H": True,
            "--draft": False,
            "-d": False,
        },
    ),
    ("pr", "edit"): (
        0,
        1,
        {
            **REPO,
            "--title": True,
            "-t": True,
            "--body": True,
            "-b": True,
            "--body-file": True,
            "-F": True,
            "--add-label": True,
            "--remove-label": True,
        },
    ),
    ("pr", "comment"): (0, 1, {**REPO, "--body": True, "-b": True, "--body-file": True, "-F": True}),
    ("pr", "review"): (
        0,
        1,
        {
            **REPO,
            "--body": True,
            "-b": True,
            "--body-file": True,
            "-F": True,
            "--comment": False,
            "-c": False,
            "--request-changes": False,
            "-r": False,
        },
    ),
    ("pr", "merge"): (
        0,
        1,
        {
            **REPO,
            "--disable-auto": False,
        },
    ),
}


WRITE_GRAMMARS.update(
    {
        ("release", "create"): (
            1,
            1000,
            {
                **REPO,
                "--title": True,
                "-t": True,
                "--notes": True,
                "-n": True,
                "--notes-file": True,
                "-F": True,
                "--target": True,
                "--draft": False,
                "--prerelease": False,
            },
        ),
        ("release", "edit"): (
            1,
            1,
            {**REPO, "--title": True, "-t": True, "--notes": True, "-n": True, "--notes-file": True, "-F": True},
        ),
        ("release", "upload"): (2, 1000, {**REPO, "--clobber": False}),
        ("label", "create"): (
            1,
            1,
            {**REPO, "--description": True, "-d": True, "--color": True, "-c": True, "--force": False, "-f": False},
        ),
        ("label", "edit"): (
            1,
            1,
            {**REPO, "--description": True, "-d": True, "--color": True, "-c": True, "--name": True, "-n": True},
        ),
    }
)
PRIVATE_API = (
    1,
    1,
    {
        "--method": True,
        "-X": True,
        "--field": True,
        "-F": True,
        "--raw-field": True,
        "-f": True,
        "--input": True,
        "--hostname": True,
    },
)


@dataclass
class FrozenCommand:
    argv: list[str]
    destination: str
    write: bool


def parse(argv: list[str], grammar):
    """Consume every token with known arity; return option pairs and positionals."""
    low, high, flags = grammar
    found, positional = [], []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("-"):
            key, sep, value = token.partition("=")
            if key not in flags:
                raise PublishBlocked("OPSEC: unknown raw gh flag; use a typed publisher verb.")
            if flags[key]:
                if not sep:
                    i += 1
                    if i >= len(argv) or (argv[i].startswith("-") and argv[i] != "-"):
                        raise PublishBlocked("OPSEC: missing raw gh flag value; use a typed publisher verb.")
                    value = argv[i]
                if not value:
                    raise PublishBlocked("OPSEC: empty raw gh flag value; use a typed publisher verb.")
            elif sep:
                raise PublishBlocked("OPSEC: boolean raw gh flags take no value.")
            found.append((key, value))
        else:
            positional.append(token)
        i += 1
    if not low <= len(positional) <= high:
        raise PublishBlocked("OPSEC: unexpected raw gh positional; use a typed publisher verb.")
    return found, positional


def repository(cwd, environment, explicit=None, reader=subprocess.run, *, normalize_origin=normalize_repository):
    """Explicit selection wins over GH_REPO, then the unambiguous Git origin."""
    selected = explicit or environment.get("GH_REPO")
    if selected:
        return normalize_repository(selected, environment.get("GH_HOST", "github.com"))
    try:
        result = reader(
            ["git", "remote", "get-url", "origin"],
            cwd=cwd,
            env=internal_environment(environment),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return (
            normalize_origin(result.stdout.strip())
            if result.returncode == 0 and result.stdout.isascii()
            else "unknown"
        )
    except Exception:
        return "unknown"


def admit(argv, *, cwd, environment, reader=subprocess.run):
    """Pass native reads without endpoint/flag inventories; retain write and exposure controls."""
    if tuple(argv) in {("--version",), ("version",)}:
        return FrozenCommand(list(argv), "unknown", False)
    if len(argv) < 2:
        raise PublishBlocked(f"OPSEC: use python -m {_PUBLISHER} <verb>; raw gh command refused.")
    if argv[0] == "api":
        from lu_machinery.common import github_client

        _validate_read_environment(environment)
        call = github_client._gh_api_call(argv[1:], stdin=None, cwd=cwd)
        if call is None:
            # The shared native parser models gh's argument checks. A parsed
            # read-only command that cannot build a request makes no HTTP call;
            # gh owns its original usage diagnostic (for example --slurp alone).
            # Any write-shaped or unreadable form fails closed.
            _refuse_unparsed_api_write(argv[1:], environment.get("GH_HOST", "github.com"), github_client)
            return FrozenCommand(list(argv), "unknown", False)
        host = call.host or environment.get("GH_HOST", "github.com")
        if not isinstance(host, str) or not host.isascii() or host.lower() != "github.com":
            raise PublishBlocked("OPSEC: non-github.com API host refused.")
        host_class, path = github_client._canonical_endpoint(call.endpoint, host)
        if host_class == "rejected":
            raise PublishBlocked("OPSEC: external or malformed API host refused.")
        # Preview values become Accept header content even when -p consumes a
        # following apparent field flag. Keep the existing no-exposure scan.
        if call.flags.get("preview"):
            check_texts("unknown", call.flags["preview"], environment=environment)
        for value in call.flags.get("header", []):
            name, separator, _ = value.partition(":")
            if (not separator or name.lower() not in READ_HEADERS
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise PublishBlocked("OPSEC: credential, method-override or malformed API header refused.")
        # A GET can still upload a file or stdin. Preserve that exposure control.
        sources = call.flags.get("input", []) or [
            value for value in call.flags.get("field", []) if value.partition("=")[2].startswith("@")
        ]
        norm_path = _normalized_api_path(path or "")
        # Real gh treats an empty --method/-X value as unset (defaulting to POST when fields or
        # input exist), while _gh_api_call falls back to GET. Always fail closed on empty methods.
        if any(not str(method).strip() for method in call.flags.get("method", [])):
            if _API_PR_MERGE_RE.fullmatch(norm_path):
                raise PublishBlocked(_PR_MERGE_REFUSAL)
            if _API_PR_REVIEW_SUBMIT_RE.fullmatch(norm_path):
                raise PublishBlocked(_PR_REVIEW_REFUSAL)
            if norm_path in {"graphql", "api/graphql"}:
                doc = _graphql_document_from_call(call, github_client, cwd=cwd, allow_file_read=True)
                raise PublishBlocked(_graphql_query_refusal(doc, github_client, endpoint=call.endpoint) or _RAW_API_REFUSAL)
            raise PublishBlocked(_RAW_API_REFUSAL)
        if norm_path in {"graphql", "api/graphql"}:
            if not sources and path == "graphql" and "?" not in call.endpoint and "#" not in call.endpoint:
                if call.method == "POST":
                    body = call.body()
                    if (
                        isinstance(body, bytes)
                        and github_client._graphql_request(github_client._json_body(body))[0] == "query"
                    ):
                        return FrozenCommand(list(argv), "unknown", False)
                elif call.method in {"GET", "HEAD", "OPTIONS"}:
                    if not call.flags.get("field") and not call.flags.get("raw-field"):
                        return FrozenCommand(list(argv), "unknown", False)
                    doc = _graphql_document_from_call(call, github_client, cwd=cwd, allow_file_read=False)
                    if doc is not None and github_client._graphql_request(doc)[0] == "query":
                        return FrozenCommand(list(argv), "unknown", False)
            doc = _graphql_document_from_call(call, github_client, cwd=cwd, allow_file_read=True)
            refusal = _graphql_query_refusal(doc, github_client, endpoint=call.endpoint)
            raise PublishBlocked(refusal or _RAW_API_REFUSAL)
        if not sources and call.method in {"GET", "HEAD", "OPTIONS"}:
            return FrozenCommand(list(argv), "unknown", False)
        if _API_PR_MERGE_RE.fullmatch(norm_path):
            raise PublishBlocked(_PR_MERGE_REFUSAL)
        is_review_submit = _API_PR_REVIEW_SUBMIT_RE.fullmatch(norm_path) is not None
        if is_review_submit and (
            norm_path.endswith("/approve") or not _is_safe_private_review_post(call, sources, github_client)
        ):
            raise PublishBlocked(_PR_REVIEW_REFUSAL)
        found, positional = parse(argv[1:], PRIVATE_API)
        endpoint = positional[0]
        match = re.fullmatch(
            r"repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(?:issues|pulls|releases|statuses|milestones|labels)(?:/[A-Za-z0-9_-]+)*(?:\?[A-Za-z0-9_=&-]+)?",
            endpoint,
        )
        if (
            match
            and norm_path.startswith(f"repos/{match[1].lower()}/{match[2].lower()}/pulls")
            and not _PRIVATE_PULLS_ALLOWED_RE.fullmatch(endpoint)
        ):
            raise PublishBlocked("OPSEC: unknown pulls API endpoint refused; use a typed publisher verb.")
        hosts = [value for flag, value in found if flag == "--hostname"]
        host = hosts[-1] if hosts else environment.get("GH_HOST", "github.com")
        dest = normalize_repository(f"{host}/{match[1]}/{match[2]}") if match else "unknown"
        if not is_private(dest):
            if is_review_submit:
                raise PublishBlocked(_PR_REVIEW_REFUSAL)
            raise PublishBlocked(_RAW_API_REFUSAL)
        pinned = [arg for arg in argv]
        pinned += ["--hostname", dest.split("/", 1)[0]]
        return FrozenCommand(pinned, dest, True)
    # Globals can precede a builtin; only the two repository selector forms.
    start, globals_ = 0, []
    while start < len(argv) and argv[start] in REPO:
        if start + 1 >= len(argv) or argv[start + 1].startswith("-"):
            raise PublishBlocked("OPSEC: missing repository selector.")
        globals_.extend(argv[start : start + 2])
        start += 2
    key = tuple(argv[start : start + 2])
    if key == ("pr", "checkout"):
        _validate_read_environment(environment)
        found, positional = parse(
            globals_ + argv[start + 2 :],
            (1, 1, {**REPO, "--branch": True, "-b": True, "--detach": False, "--force": False}),
        )
        for flag, value in found:
            if flag in REPO:
                _validate_read_repo(value)
            elif value and _has_dot_only_segment(value):
                raise PublishBlocked("OPSEC: dot-only segments refused in read command.")
        if any(_has_dot_only_segment(arg) for arg in positional):
            raise PublishBlocked("OPSEC: dot-only segments refused in read command.")
        for arg in positional:
            if arg.startswith(("http://", "https://")) or "://" in arg:
                _validate_read_repo(arg)
        import unicodedata
        from pathlib import Path

        supplied = Path(cwd).absolute()
        resolved = supplied.resolve()
        if (
            supplied != resolved
            or any(unicodedata.category(c).startswith("C") for c in str(supplied))
            or not re.search(r"/\.worktrees/dispatch/[^/]+/[^/]+(?:/|$)", str(resolved))
        ):
            raise PublishBlocked("OPSEC: pr checkout requires a dispatch worktree.")
        try:
            root = reader(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=cwd,
                env=internal_environment(environment),
                text=True,
                capture_output=True,
                check=False,
                timeout=5,
            )
            top = Path(root.stdout.strip()).resolve()
            if (
                root.returncode
                or not re.search(r"/\.worktrees/dispatch/[^/]+/[^/]+$", str(top))
                or not resolved.is_relative_to(top)
            ):
                raise ValueError
        except Exception:
            raise PublishBlocked("OPSEC: pr checkout requires a verified dispatch repository.") from None
        return FrozenCommand(list(argv), "unknown", False)
    if key not in WRITE_GRAMMARS:
        # Keep executable aliases/extensions and credential commands outside this
        # boundary. Only explicitly allowlisted read subcommands reach native gh,
        # so unknown or nested-alias subcommands in any group always fail closed.
        if len(key) == 2 and key[0] == "pr":
            if key[1] in _PR_MERGE_SUBCOMMANDS:
                raise PublishBlocked(_PR_MERGE_REFUSAL)
            if key[1] in _PR_REVIEW_SUBCOMMANDS:
                raise PublishBlocked(_PR_REVIEW_REFUSAL)
        nested_allowed = _NESTED_READ_SUBCOMMANDS.get(key)
        nested_action = None
        if nested_allowed is not None:
            # Only skip the parent command's own persistent flags (--repo/-R and --help/-h)
            # before the nested action; any unknown flag before the action fails closed so a
            # child boolean flag cannot shift which token we inspect as nested_action.
            index = start + 2
            while index < len(argv):
                token = argv[index]
                if token == "--":
                    break
                if token and not token.startswith("-"):
                    nested_action = token
                    break
                flag, equal, _ = token.partition("=")
                if flag in REPO:
                    index += 1 if equal else 2
                elif (token.startswith("-R") and token != "-R") or flag in {"--help", "-h"}:
                    index += 1
                else:
                    break
        allowed_read = (
            len(key) == 2
            and not key[1].startswith("-")
            and (
                key[1] in _READ_SUBCOMMANDS.get(key[0], frozenset())
                or (key == ("repo", "set-default") and _set_default_view(argv[start + 2 :]))
                or (nested_allowed is not None and nested_action in nested_allowed)
            )
            and not (
                key[0] == "auth"
                and any(
                    arg.startswith("--show-token") or (arg.startswith("-") and not arg.startswith("--") and "t" in arg)
                    for arg in argv[start + 2 :]
                )
            )
        )
        if not allowed_read:
            raise PublishBlocked(_RAW_SUBCOMMAND_REFUSAL)
        _validate_read_environment(environment)
        tokens = globals_ + argv[start + 2 :]
        for index, token in enumerate(tokens):
            flag, equal, value = token.partition("=")
            if flag in REPO:
                if not equal:
                    value = tokens[index + 1] if index + 1 < len(tokens) else ""
                _validate_read_repo(value)
            elif token.startswith("-R") and token != "-R":
                _validate_read_repo(token[2:].removeprefix("="))
            elif "://" in token:
                _validate_read_repo(token)
        if key[0] == "repo" and len(argv) > start + 2 and not argv[start + 2].startswith("-"):
            _validate_read_repo(argv[start + 2])
        return FrozenCommand(list(argv), "unknown", False)
    if key == ("pr", "merge"):
        try:
            found, positional = parse(globals_ + argv[start + 2 :], WRITE_GRAMMARS[key])
        except PublishBlocked:
            raise PublishBlocked(_PR_MERGE_REFUSAL) from None
        if not any(flag == "--disable-auto" for flag, _ in found):
            raise PublishBlocked(_PR_MERGE_REFUSAL)
    elif key == ("pr", "review"):
        try:
            found, positional = parse(globals_ + argv[start + 2 :], WRITE_GRAMMARS[key])
        except PublishBlocked:
            raise PublishBlocked(_PR_REVIEW_REFUSAL) from None
        verdicts = {
            "comment" if flag in {"--comment", "-c"} else "request-changes"
            for flag, _ in found
            if flag in {"--comment", "-c", "--request-changes", "-r"}
        }
        if len(verdicts) != 1:
            raise PublishBlocked(_PR_REVIEW_REFUSAL)
    else:
        found, positional = parse(globals_ + argv[start + 2 :], WRITE_GRAMMARS[key])
    selectors = [value for flag, value in found if flag in REPO]
    dest = repository(cwd, environment, selectors[-1] if selectors else None, reader)
    if key[0] in {"issue", "pr"} and positional:
        reference = positional[0]
        if re.fullmatch(r"https://[\w.-]+/[\w.-]+/[\w.-]+/(issues|pull)/[1-9][0-9]*", reference, re.ASCII):
            dest = normalize_repository("/".join(reference.removeprefix("https://").split("/")[:3]))
        elif re.fullmatch(r"[1-9][0-9]*", reference) or (
            key[0] == "pr" and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", reference)
        ):
            pass
        else:
            dest = "unknown"
    if not is_private(dest):
        if key == ("pr", "merge"):
            raise PublishBlocked(_PR_DISARM_REFUSAL)
        raise PublishBlocked(f"OPSEC: raw public write refused; use python -m {_PUBLISHER} {key[0]}-{key[1]}.")
    # Pin the same repository and host whose private exemption was proven.
    pinned = [*key, *positional]
    for flag, value in found:
        if flag not in REPO:
            pinned.append(flag + "=" + value if WRITE_GRAMMARS[key][2][flag] else flag)
    pinned += ["--repo", dest]
    return FrozenCommand(pinned, dest, True)
