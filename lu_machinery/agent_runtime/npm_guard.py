"""Refuse unsafe npm/npx fetches and calls that could rewrite a shared node_modules (#9460, C-12064).

The ``npm`` shim (``npx`` links to it) runs this module before handing over to
the real binary:

    python -I -S npm_guard.py {npm|npx} ARGS...

Exit 0 lets the shim ``exec`` the real tool unchanged; for approved exec calls
(``npx`` / ``npm exec``) stdout emits ``NPM_GUARD_EXEC_ISOLATE_CACHE`` so the
shim isolates ``npm_config_cache`` without re-parsing arguments in bash. Exit 1
(message on stderr) refuses.

Two layered policies apply:

1. **Fetch guard (every directory, plain or linked).** ``npx``, ``npm exec``
   (including ``exe`` and ``x``) and ``npm init <name>`` (including ``create``,
   ``innit`` and npm's command abbreviations) must never fetch or execute a
   remote or cached foreign package. An exec call passes only when it sets
   ``--no`` or ``--no-install``, uses only harmless own options (at most one
   ``--prefix``/``-C DIR``), names a bare local binary matching
   ``[A-Za-z0-9][A-Za-z0-9._-]*``, and ``node_modules/.bin/<program>`` exists
   as a file in the start directory or an ancestor. Bare ``npm init`` /
   ``npm init -y`` and version/help early exits pass.
2. **Shared-link guard (linked worktrees or unreadable cwd).** Worktrees may
   share the primary checkout's ``node_modules`` and ``site/node_modules``
   through symlinks. ``npm ci`` deletes its target folder first, so running it
   in a worktree empties the primary's real folder through the link. When any
   protected path of the working directory or an ancestor resolves outside that
   ancestor (or the working directory cannot be read), only clearly read-only
   calls pass: a version/help early exit, an allowlisted read-only subcommand
   with no destructive command word anywhere in the arguments, or ``npx``/
   ``npm exec`` running a program on ``EXEC_PROGRAMS`` with no package-manager
   or install-word arguments.

Standard library only: the shim runs it with ``-I -S``.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

# The node_modules entries protected against writes through shared symlinks.
PROTECTED_PATHS = ("node_modules", "site/node_modules")

# npm prints its version or the command usage and exits before running anything.
EARLY_EXIT_FLAGS = frozenset({"--version", "-v", "--help", "-h"})

# The only options the guard knows for certain to consume the next argument
# (npm's ``prefix`` and ``workspace``, long and short). Any other bare option
# might take a value, so the word after it is treated as ambiguous.
VALUE_OPTIONS = frozenset({"--prefix", "-C", "--workspace", "-w"})

# npm commands and aliases (including npm's own typo aliases) that rewrite
# node_modules. Present anywhere in the arguments, they refuse the call.
DESTRUCTIVE_WORDS = frozenset(
    {
        "ci", "clean-install", "ic", "install-clean", "isntall-clean",
        "install", "i", "in", "ins", "inst", "insta", "instal", "add",
        "isnt", "isnta", "isntal", "isntall",
        "update", "up", "upgrade", "udpate",
        "prune", "dedupe", "ddp",
        "uninstall", "un", "unlink", "remove", "rm", "r",
        "rebuild", "rb", "link", "ln", "edit",
        "install-test", "it", "install-ci-test", "cit", "clean-install-test", "sit",
    }
)  # fmt: skip

# Subcommands that do not write node_modules, mapped to the words allowed as
# their next positional (None: any; an empty set: none). Scripts started by the
# run-script family call npm through PATH and so re-enter this guard.
READ_ONLY_COMMANDS: dict[str, frozenset[str] | None] = {
    "run": None, "run-script": None, "test": None, "t": None, "tst": None,
    "start": None, "stop": None, "restart": None,
    "ls": None, "list": None, "ll": None, "la": None,
    "view": None, "v": None, "info": None, "show": None,
    "search": None, "s": None, "find": None,
    "outdated": None, "explain": None, "why": None, "fund": None, "query": None,
    "audit": None,  # ``audit fix`` is refused separately
    "doctor": None, "help": None, "help-search": None,
    "root": None, "prefix": None, "whoami": None, "ping": None,
    "config": frozenset({"get", "list", "ls"}),
    "cache": frozenset({"ls", "verify"}),
    "version": frozenset(),  # bare ``npm version`` only prints versions
}  # fmt: skip

EXEC_COMMANDS = frozenset({"exec", "exe", "x"})

# Every npm subcommand alias and abbreviation that dereferences to ``init``
# (``npm init <name>`` fetches and runs ``create-<name>`` via libnpmexec).
INIT_COMMANDS = frozenset({"init", "ini", "inn", "inni", "innit", "create", "creat", "crea", "cre", "cr"})

# Fixed stdout signal emitted to the npm shim when an approved call is an exec
# call so the shim isolates npm_config_cache without re-parsing argv in bash.
EXEC_ISOLATE_CACHE_TOKEN = "NPM_GUARD_EXEC_ISOLATE_CACHE"

# Package managers and their entry scripts (compared without a script extension).
PACKAGE_MANAGERS = frozenset(
    {"npm", "npx", "npm-cli", "npx-cli", "pnpm", "pnpx", "yarn", "yarnpkg", "corepack", "bun", "bunx"}
)
SCRIPT_EXTENSIONS = frozenset({"js", "cjs", "mjs", "cmd", "exe", "ps1"})

# The only programs npx, npm exec and npm x may run in a protected worktree: the
# tools this repository runs that way. A shell, an interpreter or a package
# manager is deliberately absent, so it is refused like any other program.
EXEC_PROGRAMS = frozenset(
    {
        "vitest",  # site unit tests: docs/practice/K3-BUILD-SPEC.md, docs/runbooks/pronunciation-audio.md
        "tsc",  # site type check: docs/practice/K3-BUILD-SPEC.md
        "playwright",  # site e2e: .github/workflows/ui-policy-gate.yml, docs/practice/K3-BUILD-SPEC.md
        "markdownlint-cli2",  # docs lint: docs/prompts/orchestrators/shared/validation-checklist.md
    }
)

# Options npx/npm exec may carry where npm parses them (before the program, and
# for npm exec anywhere before ``--``), besides ``--`` and one ``--prefix``/``-C``.
# Any other option refuses, notably -y/--yes, -c/--call, -p/--package, --shell,
# --registry, --cache, -w/--workspace and --no=false.
EXEC_FLAGS = frozenset({"--no", "--no-install", "--no-fund", "--no-audit"})
EXEC_NO_FETCH_FLAGS = frozenset({"--no", "--no-install"})
EXEC_PREFIX_OPTIONS = frozenset({"--prefix", "-C"})
# Flags after which the next word might be read as their value rather than as
# the program: npx expands ``--no`` to ``--no-yes`` (not in its switch list),
# and ``--no-fund`` / ``--no-audit`` are similarly outside its switch list.
NPX_FLAGS_BEFORE_A_VALUE = frozenset({"--no", "--no-fund", "--no-audit"})
NPM_FLAGS_BEFORE_A_VALUE = frozenset({"--no"})

# Bare local binary name in node_modules/.bin/: refuses /, @, :, paths and specs.
_BARE_BINARY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class _ExecCall:
    program: str
    program_index: int
    prefix: str | None


def start_paths(cwd: Path | None = None) -> list[Path] | None:
    """The directories the walk starts from, or None when the working directory cannot be read.

    The physical working directory as the OS reports it, plus the logical one
    (``$PWD``, or ``cwd`` as given) when it is spelled differently but names the
    same directory: a link reached through a symlinked path is only visible from
    the logical spelling. Nothing is stripped or normalised beyond what
    :class:`~pathlib.Path` does, so names ending in whitespace stay intact.
    """
    if cwd is None:
        try:
            physical = os.getcwd()
        except OSError:
            return None
        logical = os.environ.get("PWD", "")
    else:
        physical, logical = os.path.realpath(cwd), os.fspath(cwd)
    paths = [Path(physical)]
    if logical and os.path.isabs(logical) and Path(logical) != paths[0]:
        try:
            if os.path.samefile(logical, physical):
                paths.append(Path(logical))
        except OSError:
            pass
    return paths


def outward_links(root: Path) -> list[tuple[Path, Path]]:
    """``(link, target)`` for each protected path of ``root`` resolving outside it.

    An inward link or a real directory is not reported; a path that cannot be
    inspected (permission denied, name too long) is skipped.
    """
    found = []
    try:
        real_root = Path(os.path.realpath(root))
    except (OSError, ValueError):
        return found
    for relative in PROTECTED_PATHS:
        path = root / relative
        try:
            if not os.path.lexists(path):
                continue
            resolved = Path(os.path.realpath(path))
            if resolved != real_root and real_root not in resolved.parents:
                found.append((_first_symlink(root, path), resolved))
        except (OSError, ValueError):
            continue
    return found


def protected_links(starts: Sequence[Path]) -> list[tuple[Path, Path, Path]]:
    """``(ancestor, link, target)`` for every outward link of every ancestor of ``starts``, by link path.

    Every ancestor up to the filesystem root is inspected, so a nested
    repository, ``core.worktree``, ``GIT_DIR`` or any other way of moving the
    git root cannot hide the enclosing dispatch worktree's links.
    """
    found: list[tuple[Path, Path, Path]] = []
    seen_ancestors: set[Path] = set()
    seen_links: set[Path] = set()
    for start in starts:
        for ancestor in (start, *start.parents):
            if ancestor in seen_ancestors:
                continue
            seen_ancestors.add(ancestor)
            for link, target in outward_links(ancestor):
                if link not in seen_links:
                    seen_links.add(link)
                    found.append((ancestor, link, target))
    return sorted(found, key=lambda entry: entry[1])


def _first_symlink(root: Path, path: Path) -> Path:
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if os.path.islink(current):
            return current
    return path


def _has_ambiguous_dash_value(args: Sequence[str]) -> str | None:
    """Return the first ``-opt=--`` (two or more dashes as ``=`` value) before ``--``, else None.

    In npm's ``nopt``, ``--opt=--`` can either be consumed by an earlier value
    option or split into ``--opt`` plus a ``--`` terminator depending on the
    preceding option's type, so refusing it before ``--`` fails closed.
    """
    for token in args:
        if len(token) >= 2 and set(token) == {"-"}:
            break
        if token.startswith("-") and token != "-" and "=" in token:
            val = token.partition("=")[2]
            if len(val) >= 2 and set(val) == {"-"}:
                return token
    return None


def _expand_npm_tokens(args: Sequence[str]) -> list[str]:
    """Expand ``--opt=val`` tokens the way npm's nopt splits them before ``--``.

    ``nopt`` splits every option containing ``=`` at the first ``=`` into two
    tokens ``[opt, val]`` and re-parses ``val`` on the next iteration if ``opt``
    is a boolean option. Tokens already consumed by a preceding certain
    ``value-option`` (such as ``--prefix --yes=ls``) and ``=`` values of
    ``VALUE_OPTIONS`` are kept intact; every other ``--opt=val`` is split so
    ``val`` is still inspected as a possible subcommand, initializer name, or
    nested option.
    """
    expanded: list[str] = []
    queue = list(args)
    ended = False
    index = 0
    while index < len(queue):
        token = queue[index]
        index += 1
        if ended:
            expanded.append(token)
            continue
        if len(token) >= 2 and set(token) == {"-"}:
            ended = True
            expanded.append(token)
            continue
        if expanded and _kinds(expanded)[-1] == "value-option":
            expanded.append(token)
            continue
        if token.startswith("-") and token != "-" and "=" in token:
            opt, _, val = token.partition("=")
            if opt in VALUE_OPTIONS:
                expanded.append(token)
                continue
            expanded.append(opt)
            queue.insert(index, val)
            continue
        expanded.append(token)
    return expanded


def _kinds(args: Sequence[str]) -> list[str]:
    """Classify each argument without knowing npm's option table.

    ``flag``: a version/help flag that cannot be another option's value;
    ``option``/``value-option``/``bare-option``: an option token (a bare one may
    take the next word as its value, unless it may itself be a value);
    ``value``: certainly a value (including ``true``/``false`` after any option
    or flag, matching nopt's boolean lookahead); ``maybe-value``: follows a bare
    option; ``positional``: certainly not a value; ``end``: npm's ``--``
    terminator.
    """
    kinds: list[str] = []
    previous = ""
    ended = False
    for token in args:
        if ended:
            kind = "positional"
        elif len(token) >= 2 and set(token) == {"-"}:
            kind, ended = "end", True
        elif previous == "value-option" or (previous == "flag" and token in ("true", "false")):
            kind = "value"
        elif token.startswith("-") and token != "-":
            certain = previous not in ("bare-option", "value-option")
            if "=" in token:
                kind = "option"
            elif certain and token in VALUE_OPTIONS:
                kind = "value-option"
            elif certain and token in EARLY_EXIT_FLAGS:
                kind = "flag"
            else:
                kind = "bare-option"
        elif previous == "bare-option":
            kind = "maybe-value"
        else:
            kind = "positional"
        kinds.append(kind)
        previous = kind
    return kinds


def _early_exit(tool: str, args: Sequence[str], kinds: Sequence[str]) -> bool:
    """True when npm/npx certainly prints its version or usage and stops.

    Only exact 1-argument forms (``npx --version``, ``npm -v``, ``npm --help``)
    and exact 2-argument ``npm`` help/version forms with one non-boolean,
    non-option command word (``npm exec --help``, ``npm -h ci``) qualify, so
    nopt boolean lookahead (``--version false``), ``=`` splitting, or
    case/dash-insensitive ``-no-version``/``--NO-usage`` negations can never
    disable the flag and proceed to execution.
    """
    if tool == "npx":
        return len(args) == 1 and kinds[0] == "flag"
    if len(args) == 1:
        return args[0] in EARLY_EXIT_FLAGS
    if len(args) == 2:
        first, second = args
        if first in EARLY_EXIT_FLAGS and not second.startswith("-") and second not in ("true", "false"):
            return True
        if second in EARLY_EXIT_FLAGS and not first.startswith("-") and first not in ("true", "false"):
            return True
    return False


def _names_package_manager(word: str) -> bool:
    """True for a package-manager name, spec, scope or path (``npm@10``, ``@pnpm/exe``, ``/usr/bin/npm``).

    Text with whitespace (a prompt passed to the launched tool) names nothing.
    """
    if not word or any(char.isspace() for char in word):
        return False
    for part in re.split(r"[/\\:]", word.lower()):
        name = part.lstrip("@").split("@", 1)[0]
        stem, dot, extension = name.rpartition(".")
        if (stem if dot and extension in SCRIPT_EXTENSIONS else name) in PACKAGE_MANAGERS:
            return True
    return False


def _npm_subcommand_candidates(args: Sequence[str], kinds: Sequence[str]) -> tuple[list[int], list[int]]:
    """Return ``(words, candidates)`` indices for npm positional/maybe-value tokens."""
    words = [index for index, kind in enumerate(kinds) if kind in ("positional", "maybe-value")]
    # Any word npm might take as the subcommand: everything up to the first certain one.
    candidates = words[: next((n + 1 for n, index in enumerate(words) if kinds[index] == "positional"), None)]
    return words, candidates


def _is_exec_call(tool: str, args: Sequence[str]) -> bool:
    """True when ``tool ARGS`` is an ``npx`` or ``npm exec``/``exe``/``x`` invocation (excluding early exits)."""
    if tool == "npx":
        return not _early_exit(tool, args, _kinds(args))
    if _early_exit(tool, args, _kinds(args)):
        return False
    expanded = _expand_npm_tokens(args)
    _, candidates = _npm_subcommand_candidates(expanded, _kinds(expanded))
    return any(expanded[index] in EXEC_COMMANDS for index in candidates)


def _find_local_bin(program: str, start: Path) -> Path | None:
    """Return ``<ancestor>/node_modules/.bin/<program>`` when it exists as a file, else None."""
    for ancestor in (start, *start.parents):
        candidate = ancestor / "node_modules" / ".bin" / program
        try:
            if candidate.is_file():
                return candidate
        except (OSError, ValueError):
            continue
    return None


def _parse_exec(launcher: str, args: Sequence[str]) -> tuple[_ExecCall | None, str | None]:
    """Parse and validate an ``npx`` or ``npm exec`` argument list without contacting any registry.

    Returns ``(parsed, None)`` when options, ``--no``/``--no-install`` and the
    bare local binary name are valid; otherwise ``(None, refusal_reason)``.
    """
    npx = launcher == "npx"
    flags_before_a_value = NPX_FLAGS_BEFORE_A_VALUE if npx else NPM_FLAGS_BEFORE_A_VALUE
    words: list[int] = []
    ended = False
    saw_no_fetch = False
    prefix: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        following = args[index + 1] if index + 1 < len(args) else None
        if ended or not token.startswith("-") or token == "-":
            words.append(index)
            ended = ended or npx
        elif token == "--":
            ended = True
        elif token in EXEC_PREFIX_OPTIONS:
            if prefix is not None:
                return (
                    None,
                    f"at most one `--prefix`/`-C` option is allowed with {launcher}; "
                    "run `node_modules/.bin/<tool>` or `npx --no -- <tool>` instead.",
                )
            if following is None or not following or following.startswith("-"):
                return (
                    None,
                    f"`{token}` must be followed by a directory that does not start with `-`.",
                )
            prefix = following
            index += 1
        elif token.partition("=")[0] in EXEC_PREFIX_OPTIONS:
            opt, _, value = token.partition("=")
            if prefix is not None:
                return (
                    None,
                    f"at most one `--prefix`/`-C` option is allowed with {launcher}; "
                    "run `node_modules/.bin/<tool>` or `npx --no -- <tool>` instead.",
                )
            if not value or value.startswith("-"):
                return (
                    None,
                    f"`{opt}` must be given a directory that does not start with `-`.",
                )
            prefix = value
        elif token in EXEC_FLAGS:
            if token in EXEC_NO_FETCH_FLAGS:
                saw_no_fetch = True
            if token in flags_before_a_value and following is not None and not following.startswith("-"):
                return (
                    None,
                    f"could not tell whether `{following}` is the program or the value of `{token}`; "
                    f"write `{token} -- {following}` or run `node_modules/.bin/{following}`.",
                )
        else:
            return (
                None,
                f"`{token.partition('=')[0]}` is refused: as its own options {launcher} here takes only "
                "--no, --no-install, --no-fund, --no-audit, one --prefix/-C DIR and --; "
                "-y/--yes, -p/--package, -c/--call, --shell, --registry, --cache, -w and every other "
                "option are refused (put the program's own options after `--`, or run "
                "`node_modules/.bin/<tool>` or `npx --no -- <tool>`).",
            )
        index += 1

    position = 0 if npx else 1
    if not npx and (not words or args[words[0]] not in EXEC_COMMANDS):
        return None, "could not tell which word is the npm subcommand; put options after `exec`."
    if len(words) <= position:
        return (
            None,
            f"{launcher} names no program; without one it runs a shell or the configured `call` command. "
            "Run `node_modules/.bin/<tool>` or `npx --no -- <tool>` instead.",
        )
    program_index = words[position]
    program = args[program_index]
    if not _BARE_BINARY.fullmatch(program):
        return (
            None,
            f"`{program}` is not a bare local binary name (must match `[A-Za-z0-9][A-Za-z0-9._-]*`; "
            "`/`, `@`, `:` and package specs are refused). Run `node_modules/.bin/<tool>` or "
            "`npx --no -- <tool>` instead.",
        )
    if not saw_no_fetch:
        return (
            None,
            f"{launcher} for `{program}` requires `--no` or `--no-install` to prevent remote package "
            f"fetching; run `node_modules/.bin/{program}` or `npx --no -- {program}` instead.",
        )
    return _ExecCall(program=program, program_index=program_index, prefix=prefix), None


# Exact npm shorthand whose nopt expansion already supplies its own value
# (``--silent`` -> ``--loglevel silent``), so an exact standalone ``--``
# immediately following it still terminates option parsing rather than being
# consumed as a value.
TERMINATOR_SAFE_BARE_OPTIONS = frozenset({"--silent"})


def _ambiguous_end_after_bare_option(expanded: Sequence[str], kinds: Sequence[str]) -> str | None:
    """Return a refusal reason when the first ``--`` terminator directly follows a ``bare-option`` with no prior ``positional``.

    In npm's ``nopt``, options such as ``--browser`` (``[null, Boolean, String]``)
    and ``--no-<list>`` (e.g. ``--no-ca``) consume a standalone ``--`` as their
    value rather than terminating option parsing, so subsequent tokens are still
    parsed as npm options and subcommands. The exact ``--silent`` shorthand
    expands to ``--loglevel silent``, so an exact ``--`` directly after it still
    ends option parsing when no earlier bare option could alter it.
    """
    if "end" not in kinds:
        return None
    end_index = kinds.index("end")
    if end_index > 0 and kinds[end_index - 1] == "bare-option" and "positional" not in kinds[:end_index]:
        if expanded[end_index] == "--" and all(
            kinds[index] != "bare-option" or expanded[index] in TERMINATOR_SAFE_BARE_OPTIONS
            for index in range(end_index)
        ):
            return None
        return (
            f"could not tell whether `{expanded[end_index]}` terminates options or is the value of "
            f"`{expanded[end_index - 1]}`; put options after the subcommand."
        )
    return None


def fetch_refusal(tool: str, args: Sequence[str], cwd: Path | None = None) -> str | None:
    """Refuse remote-fetching ``npx``, ``npm exec``/``exe``/``x`` or ``npm init <name>`` in any directory."""
    if _early_exit(tool, args, _kinds(args)):
        return None
    if tool == "npm":
        ambiguous = _has_ambiguous_dash_value(args)
        if ambiguous is not None:
            return (
                f"`{ambiguous}` uses `--` as an option value before `--`, which is ambiguous under "
                "npm's option parser; put program arguments after a standalone `--`."
            )
        expanded = _expand_npm_tokens(args)
        expanded_kinds = _kinds(expanded)
        ambiguous_end = _ambiguous_end_after_bare_option(expanded, expanded_kinds)
        if ambiguous_end is not None:
            return ambiguous_end
    if _is_exec_call(tool, args):
        launcher = "npx" if tool == "npx" else "npm exec"
        parsed, error = _parse_exec(launcher, args)
        if error is not None:
            return error
        assert parsed is not None
        starts = start_paths(cwd)
        if starts is None:
            return (
                f"cannot verify local `node_modules/.bin/{parsed.program}` because the working "
                f"directory cannot be read; cd into an existing directory and run "
                f"`node_modules/.bin/{parsed.program}` or `npx --no -- {parsed.program}`."
            )
        base = starts[0]
        if parsed.prefix is None:
            search_dir = base
        else:
            try:
                search_dir = Path(os.path.abspath(base / parsed.prefix))
            except (OSError, ValueError):
                return (
                    f"invalid prefix `{parsed.prefix}` while searching for local "
                    f"`node_modules/.bin/{parsed.program}`; run `node_modules/.bin/{parsed.program}` "
                    f"or `npx --no -- {parsed.program}`."
                )
        if _find_local_bin(parsed.program, search_dir) is None:
            return (
                f"no local `node_modules/.bin/{parsed.program}` found in `{search_dir}` or any "
                f"ancestor directory; remote package fetching is disabled. Run "
                f"`node_modules/.bin/{parsed.program}` or `npx --no -- {parsed.program}` from the "
                "directory owning `node_modules`."
            )
        return None
    if tool == "npm":
        expanded = _expand_npm_tokens(args)
        expanded_kinds = _kinds(expanded)
        words, candidates = _npm_subcommand_candidates(expanded, expanded_kinds)
        init_candidates = [index for index in candidates if expanded[index] in INIT_COMMANDS]
        if init_candidates and len(words) > 1:
            cmd = expanded[init_candidates[0]]
            extra = next(expanded[index] for index in words if index != init_candidates[0])
            hint = (
                " (if running a local script such as `npm run create`, put options after the subcommand)"
                if init_candidates[0] != words[0] or expanded_kinds[init_candidates[0]] == "maybe-value"
                else ""
            )
            return (
                f"`npm {cmd} {extra}` fetches and executes a remote initializer package (`create-*`); "
                f"only bare `npm init` or `npm init -y` is allowed without fetching{hint}."
            )
    return None


def _exec_refusal(launcher: str, args: Sequence[str]) -> str | None:
    """Why ``npx ARGS`` or the exec call ``npm ARGS`` is refused in a linked worktree, or None when it runs."""
    parsed, error = _parse_exec(launcher, args)
    if error is not None:
        return error
    assert parsed is not None
    if parsed.program not in EXEC_PROGRAMS:
        return (
            f"`{parsed.program}` is not on the allowlist of programs {launcher} may run here "
            f"({', '.join(sorted(EXEC_PROGRAMS))}); shells, interpreters and package managers never are."
        )
    for word in args[parsed.program_index + 1 :]:
        _, equals, value = word.partition("=")
        for candidate in (word, value) if word.startswith("-") and equals else (word,):
            if _names_package_manager(candidate):
                return (
                    f"`{candidate}` names a package manager; {launcher} is refused when an argument of "
                    "the program does."
                )
            if candidate in DESTRUCTIVE_WORDS:
                return (
                    f"`{candidate}` is an install word; {launcher} is refused when an argument of the "
                    "program is one rather than guess whether the program installs."
                )
    return None


def refusal_reason(tool: str, args: Sequence[str]) -> str | None:
    """Why ``tool ARGS`` is not clearly read-only, or None when it is."""
    if _early_exit(tool, args, _kinds(args)):
        return None
    if tool == "npx":
        return _exec_refusal("npx", args)
    ambiguous = _has_ambiguous_dash_value(args)
    if ambiguous is not None:
        return (
            f"`{ambiguous}` uses `--` as an option value before `--`, which is ambiguous under "
            "npm's option parser; put program arguments after a standalone `--`."
        )
    expanded = _expand_npm_tokens(args)
    kinds = _kinds(expanded)
    ambiguous_end = _ambiguous_end_after_bare_option(expanded, kinds)
    if ambiguous_end is not None:
        return ambiguous_end
    words, candidates = _npm_subcommand_candidates(expanded, kinds)
    if any(expanded[index] in EXEC_COMMANDS for index in candidates):
        return _exec_refusal("npm exec", args)
    destructive = [token for token in expanded if token in DESTRUCTIVE_WORDS]
    if destructive:
        return (
            f"`{destructive[0]}` is an npm command that rewrites node_modules; the guard refuses it "
            "wherever it appears in the arguments rather than guess which word is the subcommand."
        )
    if "audit" in expanded and "fix" in expanded:
        return "`audit fix` rewrites node_modules."
    for position, index in enumerate(words):
        word = expanded[index]
        if word not in READ_ONLY_COMMANDS:
            if kinds[index] == "maybe-value" or position > 0:
                return (
                    f"could not tell whether `{word}` is the subcommand or an option's value; put "
                    "options after the subcommand or write them as --key=value."
                )
            return f"`{word}` is not on the guard's read-only allowlist."
        allowed = READ_ONLY_COMMANDS[word]
        following = expanded[words[position + 1]] if position + 1 < len(words) else None
        if allowed is not None and following is not None and following not in allowed:
            return f"`{word} {following}` is not on the guard's read-only allowlist."
        if kinds[index] == "positional":
            return None
    return None


def fetch_refusal_message(tool: str, args: Sequence[str], reason: str) -> str:
    shown = " ".join([tool, *args])
    return "\n".join(
        [
            f"error: agent {tool} shim refused `{shown}` (C-12064).",
            f"       Reason: {reason}",
        ]
    )


def refusal_message(tool: str, args: Sequence[str], links: Sequence[tuple[Path, Path, Path]], reason: str) -> str:
    shown = " ".join([tool, *args])
    lines = [f"error: agent {tool} shim refused `{shown}` (#9460).", f"       Reason: {reason}"]
    for ancestor, link, target in links:
        lines.append(f"       {link} resolves to {target}, outside {ancestor}.")
    if links:
        unlinks = " && ".join(f"unlink {link}" for _, link, _ in links)
        lines += [
            "       While such a link exists only clearly read-only npm commands run here, and npx or",
            "       npm exec only run allowlisted programs; installs, global installs (-g) and every",
            "       other program are refused because they could empty the shared folder through the link.",
            f"       Safe alternative: remove the link inside this worktree first (`{unlinks}`",
            "       deletes only the link, never its target), then install here so npm creates a",
            "       worktree-local node_modules; or run the command outside this worktree.",
        ]
    else:
        lines += [
            "       The working directory cannot be read, so the guard cannot rule out a shared",
            "       node_modules link above it and allows only clearly read-only calls.",
            "       Safe alternative: cd into an existing directory and run the command again.",
        ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None, *, cwd: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ("npm", "npx"):
        print("usage: npm_guard.py {npm|npx} ARGS...", file=sys.stderr)
        return 2
    tool, rest = args[0], args[1:]
    fetch_reason = fetch_refusal(tool, rest, cwd)
    if fetch_reason is not None:
        print(fetch_refusal_message(tool, rest, fetch_reason), file=sys.stderr)
        return 1
    starts = start_paths(cwd)
    # A working directory that cannot be read (deleted, say) could lie inside a
    # protected worktree. npm cannot run there either, so treating it as
    # protected costs no legitimate call and never guesses in the unsafe direction.
    links = [] if starts is None else protected_links(starts)
    if starts is None or links:
        reason = refusal_reason(tool, rest)
        if reason is not None:
            print(refusal_message(tool, rest, links, reason), file=sys.stderr)
            return 1
    if _is_exec_call(tool, rest):
        print(EXEC_ISOLATE_CACHE_TOKEN)
    return 0


if __name__ == "__main__":
    sys.exit(main())
