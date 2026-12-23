"""Deterministic checks on submitted brief fields, before dispatch reserves a run."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from itertools import takewhile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from lu_machinery.common.nofollow_walk import ComponentOpenError, open_directory_component
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.config_layer import ConfigLayerError, load_config, load_config_data
from lu_machinery.dispatcher import git
from lu_machinery.guardrails.delegate_ownership import owned_path_matcher, sanitize_for_display
from lu_machinery.review.model_catalog import REVIEW_SELECTION_PROFILES, VALID_RISKS
from lu_machinery.review.security_paths import is_security_sensitive_change
from lu_machinery.review.verdict_parser import _without_code_fences
from lu_machinery.state_paths import TASKS_PARTS

if TYPE_CHECKING:
    from argparse import Namespace

    from markdown_it.token import Token

_HEADER = re.compile(
    r"^[ \t]*(?:[-*] )?(Card|Main-Probe|X-Agent|Task-ID|Delivery|New path|Delete path|Test path):[ \t]*(.*)$",
    re.I | re.M,
)
_FULL = re.compile(r"(?im)^[ \t]*/?full[- ](?:send|stop)\b")
# Match the requested object, not evidence such as "findings with file:line references".
_FILE_REQUEST = re.compile(
    r"^\s*(?:[-*] )?deliver(?:ables?:| )\s*(?:(?:the|a|an|one|two|\d+) +)?"
    r"(?:(?:full|complete|final|single|separate) +)?"
    r"(?:(?:[\w-]+ +)?(?:files?|directories|directory|folders?|archives?)(?=$|[.,;(]|: | +(?:of|with|for|and|in|to|containing)\b)"
    r"|(?:(?:[\w-]+ +)?(?:set|bundle|package) *[(:] *)?[`'\"(]?[\w./-]+\.[a-z][\w-]+\b)",
    re.I,
)
_INPUT = re.compile(r"""(?<![^\s`'"(,;:])(?P<root>[^\s`'"[\](){},;:]*\.inputs)(?P<path>/[^\s`'"\])},;:]*)?(?=$|[\s`'"\])},;:.])""")
_TEST_MANIFEST = "tests/machinery_tests.txt"
_REGISTRIES = ("MANIFEST.in", "lu_machinery/agent_deploy/release.v1.json")
_TERMINAL_GOAL_DELIVERY = {
    "merge": "full-send", "full-send": "full-send", "full send": "full-send",
    "pr": "full-stop", "ready": "full-stop", "full-stop": "full-stop", "full stop": "full-stop",
}


@dataclass
class Result:
    prompt: str
    instructions: str
    refusals: list[tuple[str, str]] = field(default_factory=list)
    appended: list[str] = field(default_factory=list)
    derived: dict[str, dict[str, str]] = field(default_factory=dict)
    structured_write: bool = False
    staged_inputs: bool = False

    def refuse(self, code: str, detail: str) -> None:
        self.refusals.append((code, sanitize_for_display(detail)))

    def require_valid(self) -> None:
        if self.refusals:
            raise ValueError(" | ".join(f"{code}: {detail}" for code, detail in dict.fromkeys(self.refusals)))


def _unsafe(text: str, *, prose: bool = False) -> bool:
    for i, char in enumerate(text):
        # Emoji joiners in prose are visible as part of the composed symbol.
        if (prose and char == "\u200d" and 0 < i < len(text) - 1
                and (unicodedata.category(text[i - 1]) in {"So", "Sk"} or text[i - 1] == "\ufe0f")
                and unicodedata.category(text[i + 1]) == "So"):
            continue
        if unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            return True
    return False


def _literal(path: str) -> bool:
    return bool(path and path == path.strip() and not _unsafe(path)
                and not any(c in path for c in "\\*?:")
                and not {"", ".", "..", ".git"}.intersection(path.split("/")))


def _readable(root: Path, relative: str) -> bool:
    """Open only the current task's input, without following a component or blocking on a FIFO."""
    try:
        fd = open_directory_component(None, str(root.parent))
        try:
            parts = [root.name, *relative.split("/")] if relative else [root.name]
            for part in parts[:-1]:
                new = open_directory_component(fd, part)
                os.close(fd)
                fd = new
            leaf = parts[-1]
            info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            if not info.st_mode & stat.S_IRUSR:
                return False
            if relative and stat.S_ISREG(info.st_mode):
                os.close(safe_open_below(fd, leaf, os.O_RDONLY))
                return True
            child = open_directory_component(fd, leaf)
            try:
                with os.scandir(child) as entries:
                    return any(entry.is_file(follow_symlinks=False) or entry.is_dir(follow_symlinks=False)
                               for entry in entries)
            finally:
                os.close(child)
        finally:
            os.close(fd)
    except (OSError, ComponentOpenError, ValueError):
        return False


def _inputs(result: Result, args: Namespace, record_path: Path, mounts: frozenset[str]) -> None:
    root = record_path.with_suffix(".inputs")
    allowed = {root.name, str(PurePosixPath(*TASKS_PARTS, root.name)), str(root), f"$LU_TASKS_DIR/{root.name}"}
    if args.mode == "read-only":
        # Host-only files are not visible through a read-only worker's mounts.
        in_inputs = False
        for line in result.instructions.splitlines():
            if line.startswith("#"):
                in_inputs = bool(re.fullmatch(r"#+ +inputs?(?: +\([^)]*\))?:?\s*", line, re.I))
                continue
            if in_inputs or re.match(r"^\s*[-*]?\s*inputs?:", line, re.I):
                tokens = line.split()
                for index, token in enumerate(tokens):
                    source = token.strip("()`'\",").removesuffix(".")
                    if source == "/" or (index and tokens[index - 1] in {
                        "GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "CONNECT", "TRACE",
                    }):
                        continue
                    if source.startswith(("/", "~/", "$HOME/")) and source not in mounts:
                        if _INPUT.fullmatch(source):
                            continue  # Validated against this task below.
                        result.refuse("brief_input_unreadable", "stage host inputs under this task's .inputs directory")
    for ref in _INPUT.finditer(result.instructions):
        # A bare filename with this suffix can also be a checksum manifest.
        if not ref["path"] and "/" not in ref["root"] and ref["root"] != root.name:
            continue
        result.staged_inputs = True
        # A reference to another task must never cause a probe of its directory.
        relative = (ref["path"] or "").removeprefix("/").removesuffix("/")
        if relative.endswith(".") and not relative.endswith(".."):
            relative = relative[:-1]
        if ref["root"] not in allowed or (relative and not _literal(relative)):
            result.refuse("brief_input_unreadable", "use a literal path under this task's .inputs directory")
        elif args.review_attempt:
            result.refuse("brief_input_unreadable", "staged inputs require a non-isolated task")
        elif not _readable(root, relative):
            result.refuse("brief_input_unreadable", relative or "empty or unavailable staging directory")


def standard_clauses() -> dict[str, str]:
    return dict(load_config_data("brief_clauses.yaml")["clauses"])


def _clauses(result: Result) -> None:
    try:
        clauses = standard_clauses()
    except (ConfigLayerError, OSError):
        result.refuse("brief_clause_invalid", "cannot load standard clauses")
        return
    seen = set()
    for line in result.instructions.splitlines():
        marker = re.match(r"^\s*(?:[-*#]+\s*)?([A-Za-z][A-Za-z-]+)(?:\s*\([^)]*\))?\s*:", line)
        if marker and (key := marker[1].upper()) in clauses:
            if key in seen or line[marker.end():].strip() != clauses[key]:
                result.refuse("brief_clause_invalid", f"remove the duplicate or changed {key} clause")
            seen.add(key)
    result.appended = [key for key in clauses if key not in seen]
    if result.appended:
        result.prompt = result.prompt.rstrip("\r\n") + "\n\n" + "".join(
            f"- {key}: {clauses[key]}\n" for key in result.appended
        )


def _review_words(result: Result, args: Namespace) -> None:
    # Validate instructions and actual option values, never classify a task from narrative mentions.
    for flag, label, values, arg in (
        ("review-profile", "profile", REVIEW_SELECTION_PROFILES, args.review_profile),
        ("risk", "risk", VALID_RISKS, args.risk),
    ):
        words = [arg] if arg is not None else []
        for line in result.instructions.splitlines():
            if (re.match(r"^\s*(?:[-*] )?(?:review:|run +--)", line, re.I)
                    or re.search(r"\b(?:dispatch|resolve-reviewer)\s+--", line, re.I)
                    or re.fullmatch(r"\s*(?:--[\w-]+[ =][\w-]+\s*)+", line)):
                words.extend(re.findall(rf"""--{flag}[ \t=]+[`'"]?([\w-]+)""", line, re.I))
            if re.search(r"\b(?:risk [\w-]+,? +profile|profile [\w-]+,? +risk)\b", line, re.I):
                words.extend(re.findall(rf"\b{label} +([\w-]+)", line, re.I))
            elif single := re.fullmatch(rf"\s*(?:[-*] )?(?:review: +)?{label}[: ]+([\w-]+)\.?\s*", line, re.I):
                words.append(single[1])
        for word in words:
            normalized = word.strip().casefold()
            if normalized not in values:
                result.refuse(f"brief_review_{label}_invalid", f"{word!r}, expected {', '.join(sorted(values))}")
            elif (result.structured_write and label == "profile" and normalized == "code"
                  and is_security_sensitive_change((), args.owned_path)):
                result.refuse("brief_review_profile_invalid", "use infra for protected tooling")


def _words(text: str) -> str:
    """Lower-case words of ``text``, without punctuation or invisible characters."""
    visible = "".join(ch for ch in unicodedata.normalize("NFKC", text) if unicodedata.category(ch) != "Cf")
    return " ".join(re.sub(r"[\W_]+", " ", visible).casefold().split())


def _rendered(inline: Token) -> str:
    """The text a reader sees in one inline token: no markup, tags or comments."""
    return "".join(child.content if child.type in {"text", "code_inline", "image"} else " "
                   for child in inline.children or []
                   if child.type in {"text", "code_inline", "image", "softbreak", "hardbreak"})


def _is_comment(html: str) -> bool:
    """Whether *html* holds complete comments and white space only."""
    while html.startswith("<!--"):
        _, closed, html = html[4:].partition("-->")
        if not closed:
            return False
        html = html.lstrip()
    return not html


def derive_delivery(card_text: str) -> tuple[str, str] | None:
    """``(delivery, terminal goal)`` from a card's only ``Terminal goal`` section; None unless it is unambiguous.

    One heading of the whole card may mention a terminal goal, quoted ones included. It must stand at the top level
    and hold one source line, plain or as a list of one item, that names a known goal. A card with a raw HTML heading gives none.
    """
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(card_text)
    html = [token.content for parent in tokens for token in (parent, *(parent.children or []))
            if token.type in {"html_block", "html_inline"}]
    headings = [at for at, token in enumerate(tokens)
                if token.type == "heading_open" and "terminal goal" in _words(_rendered(tokens[at + 1]))]
    if len(headings) != 1 or any(
            re.search(r"<h[1-6]\b", re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL), re.I) for text in html):
        return None
    start = headings[0]
    if tokens[start].level != 0 or _words(_rendered(tokens[start + 1])) != "terminal goal":
        return None
    section = list(takewhile(lambda token: token.type != "heading_open", tokens[start + 3:]))
    blocks = [token for token in section if token.type != "html_block" or not _is_comment(token.content.strip())]
    if [token.type for token in blocks if "list" not in token.type] != ["paragraph_open", "inline", "paragraph_close"]:
        return None
    if sum(token.type == "list_item_open" for token in blocks) > 1:
        return None
    line = next(token for token in blocks if token.type == "inline")
    if line.map is None or line.map[1] - line.map[0] != 1:
        return None
    text = _rendered(line)
    goal = re.sub(r"^\[[ xX]\]\s+", "", text.strip()).rstrip(".").strip()
    delivery = _TERMINAL_GOAL_DELIVERY.get(goal.casefold())
    return None if delivery is None else (delivery, goal)


def inspect(args: Namespace, brief: str, agent: str, record_path: Path, *,
            mounts: frozenset[str] = frozenset(), card_text: str | None = None) -> Result:
    # Examples quoted for review are data, including any trailers and clauses they contain.
    result = Result(brief, _without_code_fences(brief, keep_unclosed=False))
    fields: dict[str, list[str]] = {}
    for key, value in _HEADER.findall(result.instructions):
        fields.setdefault(key.casefold(), []).append(value.strip())
    full = _FULL.search(result.instructions)
    result.structured_write = (
        args.mode == "workspace-write" and not getattr(args, "stream", None)
        and bool(fields or full or (args.task_card and args.owned_path))
    )
    if _unsafe(brief.replace("\r\n", "").replace("\n", "").replace("\t", ""), prose=True):
        result.refuse("brief_text_invalid", "control or formatting character in prompt")
    for path in args.owned_path:
        if (_unsafe(path) or owned_path_matcher(path) is None
                or (result.structured_write and not _literal(path.removesuffix("/")))):
            result.refuse("brief_path_invalid", f"invalid owned path {path!r}")
    task_id = record_path.stem
    if result.structured_write and (
            any(value != f"{agent}/{task_id}" for value in fields.get("x-agent", []))
            or len(fields.get("x-agent", [])) > 1
            or any(value != task_id for value in fields.get("task-id", []))):
        result.refuse("brief_identity_mismatch", "X-Agent and Task-ID must match the dispatch agent and task id")
    if getattr(args, "conflicting_account", False):
        result.refuse("brief_account_refused", "conflicting account flags")
    _inputs(result, args, record_path, mounts)
    _review_words(result, args)
    if args.mode == "read-only" and not any(fields.get("delivery", [])):
        if "delivery" in fields:
            result.refuse("brief_delivery_missing", "name the reply or task artifacts as the destination")
        for line in result.instructions.splitlines():
            if _FILE_REQUEST.match(line) and not re.search(
                r"\b(?:artifacts?|inline|final (?:answer|message)|in (?:the |your )?reply)\b", line, re.I
            ):
                result.refuse("brief_delivery_missing", "name the reply or task artifacts as the destination")
    if result.structured_write:
        if not args.owned_path:
            result.refuse("brief_scope_missing", "declare the files to edit with --owned-path")
        if args.pr is not None and not args.branch:
            result.refuse("brief_delivery_missing", "a write to an existing PR needs its publish branch")
        if not (args.branch or full or any(fields.get("delivery", []))):
            derived = derive_delivery(card_text) if card_text is not None else None
            if derived is None:
                result.refuse("brief_delivery_missing", "specify Delivery, Full-send, Full-stop or a publish branch")
            else:
                delivery, goal = derived
                result.derived["delivery"] = {"value": delivery, "source": "task_card", "terminal_goal": goal}
                result.prompt = result.prompt.rstrip("\r\n") + f"\n\nDelivery: {delivery}\n"
    if result.structured_write or getattr(args, "rules", None) == "short":
        _clauses(result)
    # Legacy single account failures retain their operational refusal audit record.
    if result.structured_write or result.refusals:
        from lu_machinery.agent_runtime.agy_accounts import resolve_agy_account_label
        from lu_machinery.agent_runtime.attempt_boundary import resolve_claude_account_label
        from lu_machinery.agent_runtime.codex_accounts import resolve_codex_account_label

        for route, resolve in (("agy", resolve_agy_account_label), ("claude", resolve_claude_account_label),
                               ("codex", resolve_codex_account_label)):
            pin = getattr(args, f"{route}_account")
            if pin is None:
                continue
            if route != agent:
                result.refuse("brief_account_refused", f"{route}_account_seat_unsupported")
            else:
                try:
                    resolve(pin)
                except ValueError:
                    result.refuse("brief_account_refused", f"{route}_account_unknown")
    return result


def _warn_broad_scope(repo: Path, sha: str, directories: list[str]) -> None:
    """Say when the owned directories hold far more files than one small PR changes. Never refuses."""
    try:
        budget = load_config("review_size_budget.yaml").data
        rows = git._verification_git(repo, "--literal-pathspecs", "ls-tree", "-rz", "--name-only", "--full-tree", sha,
                                     "--", *directories, strip=False)
    except (ConfigLayerError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"dispatcher: owned-path breadth not checked ({type(exc).__name__})", file=sys.stderr)
        return
    files = [path for path in rows.split("\0")
             if path and not any(fnmatchcase(path, pattern) for pattern in budget["exclude"])]
    if len(files) > budget["warn_owned_files"]:
        print(f"dispatcher: broad brief: its owned directories hold {len(files)} files (warn above "
              f"{budget['warn_owned_files']}). Own the files the outcome changes, or split it into several briefs: "
              f"{sanitize_for_display(', '.join(directories))}", file=sys.stderr)


def check_scope(result: Result, args: Namespace, repo: Path, sha: str) -> None:
    """Inspect the planned start commit, including ancestors of files that do not exist yet."""
    owned = {path.removesuffix("/") for path in args.owned_path if _literal(path.removesuffix("/"))}
    new: set[str] = set()
    deleted: set[str] = set()
    tests: set[str] = set()
    declarations = {"new path": new, "delete path": deleted, "test path": tests}
    for name, value in _HEADER.findall(result.instructions):
        if (kind := name.casefold()) in declarations:
            path = value.strip()
            if not _literal(path):
                result.refuse("brief_path_invalid", f"invalid {kind} {path!r}")
            else:
                declarations[kind].add(path)
                if not any(path == claim or path.startswith(claim + "/") for claim in owned):
                    result.refuse("brief_scope_incomplete", f"missing --owned-path {path}")
    for path in sorted(new & deleted):
        result.refuse("brief_path_invalid", f"cannot add and delete the same path: {path}")
    paths = owned | new | deleted | tests
    if not paths:
        return
    companions = set()
    for item in paths:
        source = PurePosixPath(item)
        if source.suffix == ".py" and source.parts[0] != "tests":
            base = source.relative_to("lu_machinery") if source.parts[0] == "lu_machinery" else source
            companions.add(f"tests/{base.with_name('test_' + base.name)}")
    probes = paths | companions | set(_REGISTRIES) | {_TEST_MANIFEST}
    probes.update(str(parent) for item in paths for parent in PurePosixPath(item).parents if parent.parts)
    try:
        rows = git._verification_git(repo, "--literal-pathspecs", "ls-tree", "-zt", "--full-tree", sha,
                                     "--", *sorted(probes), strip=False)
    except (ValueError, OSError, subprocess.SubprocessError):
        result.refuse("brief_base_unreadable", "cannot inspect the planned Git tree")
        return
    modes = {row.split("\t", 1)[1]: row.split(" ", 1)[0] for row in rows.split("\0") if row}
    if directories := sorted(path for path in owned if modes.get(path) == "040000"):
        _warn_broad_scope(repo, sha, directories)
    if getattr(args, "rules", None) == "short":
        # A literal ownership claim also covers descendants. Even a name ending in .py can be a tree.
        from lu_machinery.dispatcher.store import RefusalError, RefusalReason

        if paths != owned or any(modes.get(path) not in {None, "100644", "100755"} for path in owned):
            raise RefusalError(RefusalReason.SHORT_SCOPE, "short_rules_scope: own each source file explicitly")
    for path in sorted(paths):
        if (modes.get(path) in {"120000", "160000"}
                or any(modes.get(str(p), "040000") != "040000" for p in PurePosixPath(path).parents)):
            result.refuse("brief_path_invalid", f"symlink, submodule or non-directory component in {path}")
        elif path not in modes and ("[" in path or "]" in path) and not (
            path in new and re.fullmatch(r"(?:[^\[\]]|\[(?:\.\.\.)?\w+\])+\.[\w-]+", path)
        ):
            result.refuse("brief_path_invalid", f"unresolved bracket pattern: {path}")
        elif path not in modes and path not in new:
            result.refuse("brief_path_missing", f"{path} absent at start, declare New path if intentional")
        elif path in modes and path in new:
            result.refuse("brief_path_invalid", f"New path already exists at start: {path}")
    required = companions.intersection(modes)
    changed_names = new | deleted | (owned - modes.keys())
    if _TEST_MANIFEST in modes and any(
        path.startswith("tests/") and PurePosixPath(path).match("test_*.py") for path in changed_names
    ):
        required.add(_TEST_MANIFEST)
    if any(path.startswith("agents_extensions/shared/") for path in changed_names):
        required.update(set(_REGISTRIES).intersection(modes))
    for target in sorted(required):
        if not any(target == claim or target.startswith(claim + "/") for claim in owned):
            result.refuse("brief_scope_incomplete", f"missing --owned-path {target}")
