#!/usr/bin/env python3
"""PreToolUse guard — block write tools from dirtying the primary checkout.

The branch-switch guard (``guard-branch-switch-in-main.py``) stops an agent from
*switching branches* in the primary checkout, but a direct write tool can dirty
tracked files from repo root without ever running a git command. That was the
observed Codex failure chain (issue #4448): the agent investigated from repo
root and then edited from the same cwd.

This hook closes that gap for providers whose PreToolUse hooks expose structured
write payloads. It reads the hook payload on stdin and blocks a write when its
target resolves to a protected file inside the primary checkout while that
checkout sits on a protected branch (``main`` / ``master``). Everything else —
writes into a ``.worktrees/**`` dispatch worktree, any other registered
worktree, gitignored local/runtime state, or paths outside the repo — is
allowed. Recognized read-only commands (``git status``, ``git log``, ``rg``,
``cat`` …) expose no write target.

Containment is **not** re-derived here: every decision defers to
``scripts.guardrails.worktree_containment`` (issue #4444), the single source of
truth shared with the monitor (#4449) and git shim (#4450). This hook only maps
each provider payload onto the target path(s) that module classifies.

Covered write surfaces
----------------------
* ``Write`` / ``Edit`` / ``MultiEdit`` — ``tool_input.file_path``.
* ``apply_patch`` and Codex ``Edit`` / ``Write`` aliases — file paths parsed from
  the ``*** Add/Update/Delete File:`` / ``*** Move to:`` headers of the patch
  body (issue #4447 verified Codex CLI fires PreToolUse for ``apply_patch``).
* ``Bash`` / Cursor ``Shell`` — write-capable redirection (including ``>&`` file operands and
  ``<>``), ``tee``, ``dd of=``, copy/move/link/install/rsync destinations,
  removed ``mv`` / ``rsync --remove-source-files`` sources, direct filesystem
  mutators (``rm``, ``unlink``, ``rmdir``, ``truncate``, ``shred``, ``chmod``,
  ``chown``, ``touch``), and in-place editors (``sed -i`` / ``perl -i``).
  Quote-aware tokenization keeps a
  ``>`` inside a quoted string (e.g. a commit message) from reading as a
  redirect. Literal ``cd``/``pushd`` change the base of following relative
  targets; uncertain navigation blocks those targets. Common command wrappers,
  ``find -exec`` writers, and executable substitutions in unquoted heredocs
  feed the same writer parser. Decidable ``eval`` strings are parsed
  recursively; undecidable ones always block. Literal ``trap`` actions and
  simple ``coproc`` commands use the same nested writer and Git walks. Trap
  cwd is unknown because execution is deferred; compound coprocess scopes
  fail closed. ``xargs`` / ``parallel`` writers block when their
  generated arguments can supply a primary target.
* ``Bash`` / Cursor ``Shell`` git-mediated working-tree writes (issues #5396 / #5517) — ``git apply`` /
  ``git am``, ``git add``, ``git stash pop|apply``, ``git mv`` / ``git rm``,
  ``git checkout <ref> -- <path>``, ``git checkout <ref> <path>`` (no ``--``),
  ``git clean`` / destructive ``reset`` / ``read-tree -u`` / forced ``checkout``,
  and ``git restore --source=…`` when the effective git worktree (payload cwd
  or ``git -C``) is the protected primary checkout. Rescue clean forms
  ``git checkout -- <path>`` and plain ``git restore <path>`` (no ``--source``)
  remain allowed so operators can discard accidental dirt.
* AGY (Antigravity CLI) ``toolCall`` payloads — ``write_file`` / ``edit_file``
  ``args.Path`` and ``run_command`` ``args.CommandLine`` map onto the Write /
  Bash rules above. AGY reads a denial only as ``{"decision": "deny", "reason"}``
  on stdout, so an AGY payload exits 0 with that object; an allow prints nothing,
  which leaves AGY's own permission flow unchanged.
* Precise transfer parsing for rsync and git archive; conservative positional
  classification for long-tail writers (curl, wget, sort, SQLite, tar, unzip,
  patch, tee, truncate, split, csplit, ffmpeg, convert). Known short-option
  values are parsed by command. Curl ``-K``/``-T`` and patch ``-i`` are read
  inputs; curl ``-O`` and wget default output use a cwd-relative remote
  filename. cp/mv ``--backup`` and
  ``--suffix`` modify the classified destination; rsync ``--compare-dest`` and
  ``--link-dest`` only read their paths.

Shell values in Bash paths (issues #5404 / #8500)
-------------------------------------------------
Every Bash word is expanded before classification, in command order.
``$NAME`` / ``${NAME}`` take a value only when the variable is **known**, and
``~`` / ``$HOME`` expand as the shell would; ``$TMPDIR`` and ``$LU_TASK_SCRATCH`` take the
hook's own value when it is an absolute path (#2111). Quoted or backslash-escaped ``$``/``~``
stay literal.

A variable is KNOWN only when its sole assignment before the use is an
unconditional, top-level, literal assignment with no redirections: it starts a
statement (after start-of-command, ``;`` or a newline — never after
``&&``/``||``/``|``/``&``) and no ``|``/``&`` follows it. The first element of
an ``&&``/``||`` chain (``S=/tmp/x && …``, ``S=/tmp/x || true``) qualifies
because it always runs; plain ``export NAME=literal`` without options counts as
an assignment. A value with whitespace is not known (an unquoted use would
word-split).

A top-level literal assignment (or plain ``export NAME=literal``) between two
``&&`` operators (``a && S=/tmp/x && cp f "$S/"``) is known for the rest of
that ``&&`` chain, pipelines included (#2497): a later element runs only after
the assignment ran. It becomes unknown again at the first other top-level
control operator (``||``, ``;``, a newline, ``&``), because a later statement
may run after the chain stopped short of it. A negated element
(``! export S=x``) never binds: the chain then goes on when the assignment
failed.

Single-assignment and opaque-barrier invariants (#2497): once a variable name
has been touched by any assignment, declaration, or clobberer, it is never
re-bound to a known value (re-assigned variables stay refused). Once any
opaque command runs — ``source``/``.``/``eval``/``trap``/``alias``/``enable``/
``shopt``, ``readonly``/``declare``/``typeset``/``local``, any command wrapper
(``command``, ``builtin``, ``exec``, ``env``, ``sudo``, ``xargs``, ``nice``,
``timeout``, ``nohup``, ``stdbuf``, ``time``, ``uv``, ``uvx``, …), or any
dynamic command word other than a fully known plain executable path containing
``/`` whose basename is not a command wrapper — every variable becomes unknown
and no later assignment can bind a known value for the rest of the command.

Everything else makes the variable UNKNOWN for the rest of the command, and
UNKNOWN shadows the inherited environment (no fallback — ``HOME``, ``TMPDIR`` and
``LU_TASK_SCRATCH`` included):
any other assignment inside an ``&&``/``||`` branch, ``if``/``case``/loop body, ``{ }``
group, subshell / ``$(...)``, pipeline stage, background job or function;
``NAME+=``, ``NAME[i]=``, ``S=x cmd`` prefix assignments, ``${NAME:=x}``,
``$((…))`` / ``$[…]`` arithmetic; a
value from ``$(...)``/backticks/another unknown; ``read``, ``for``/``select``,
``unset``, ``mapfile``/``readarray``, ``getopts``, ``printf -v``, ``let``,
``(( … ))``; ``IFS`` changes; and any wrapper, declaration builtin or opaque
command above. Inside loop, function or subshell bodies — which can run again
or later — a variable is usable only if it never became unknown and only ever
held one literal value in the whole command.

A path containing any unknown expansion is BLOCKED as
``unresolved_shell_variable``: the unknown value may be absolute, empty or hold
``..``, so no literal prefix proves it stays out of the primary. Every refusal
names the first unknown expansion (for a relative target after ``cd``/``pushd``/
``git -C`` to an unresolved directory, the expansion in that directory) and one
accepted way to write the same file (#2497). ``git -C``
directories and git pathspecs follow the same rule. Inherited variables that the
command never assigns (other than ``HOME``, ``TMPDIR`` and ``LU_TASK_SCRATCH``) are
unknown too.

ANSI-C quoting is refused, not decoded (#10633). This guard does not model how
Bash expands ``$'...'`` escapes, so a Bash command holding an unquoted marker
``$'`` — raw, or after backslash-newline removal (Bash joins ``$\\<newline>'``
into ``$'``) — is blocked before parsing, target inference or any allowlisted
early return, and so is every nested command string the parser re-reads
(``eval`` / ``sh -c`` / ``trap`` / ``coproc``). Bash performs ANSI-C quoting
only for an unquoted
``$'``: inside single quotes every character is literal and inside double quotes
``'`` is literal (bash(1), QUOTING), so ``grep -v '^\\s*$'`` and ``"end$'"`` are
plain text and allowed. Quotes are tracked only when the command holds none of
the constructs the check does not model — a backslash-newline, ``#``, ``<<``,
backticks, ``$(``, ``${`` (Bash's default ``extquote`` decodes ``$'`` inside
``"${...}"``), ``$[`` or ``((`` — and when no quote is left open; otherwise the
marker alone decides, as before. Every command string this hook parses has
passed that check first. Nothing in this module decodes ANSI-C escapes: a direct
caller of the parser (``bash_write_targets``, ``guard-reviewer-publish.py``)
gets each ``$'...'`` span as undecoded literal text whose value is unknown (the
word keeps ``unresolved_at`` set), so a path containing one is
``unresolved_shell_variable``. A command word is still reduced to its basename:
a span spelled as a plain path keeps naming that program (``$'/usr/bin/tee'``
reads as ``tee``), while one holding escapes stays undecoded text that names no
known program (``$'\\564ee'`` reads as ``$\\564ee``). Because nothing is
decoded, ``guard-reviewer-publish.py`` applies the same refusal check as well.

Coverage limitations (documented, by design)
--------------------------------------------
* Codex Desktop direct-edit interception is unverified (#4447). Where a provider
  does not emit a hookable write event, this hook cannot enforce that path; the
  enforcement layer is #4445/#4446/#4449 instead. See
  ``docs/runbooks/codex-hooks.md``.

Known residuals
---------------
This command parser does not model arbitrary interpreters (for example,
``python -c``, ``node -e``, or ``perl -e`` writing files), ``$EDITOR``, or
binaries that write without path arguments. Long-tail writers conservatively
classify every path-like argument, including read-only inputs such as
``sort PRIMARY/file -o /tmp/out``. Unknown ``--name=value`` options are not
assumed to name output paths; newly added output options need explicit table
entries. ``zsh --emulate sh -c`` is not modeled. Targets supplied only through
stdin or an external file list with unknown contents remain invisible: for
example, ``find -files0-from /tmp/list -delete`` and
``cat /tmp/list | xargs -I{} sh -c 'echo x > {}'`` are allowed from a dispatch
worktree. This is the same rule as ``cat /tmp/list | xargs tee``: fail closed
only when a command literal names the primary checkout or the effective cwd
is the primary checkout. Secret-value flow through external file lists
(``xargs cat < list``) or copies (``cp .env x; cat x``) is not modeled here;
values loaded by ``source .env`` or ``. .env`` and printed later are also
outside this command parser's data-flow model; the ``cp`` destination is still
classified as a write target. Config files
such as curl ``-K`` may themselves
direct writes; their contents are not inspected. Unlisted writers and shell
features not parsed here remain residuals. This is defense-in-depth, not a
sandbox; physical worktree isolation and the monitor remain necessary.

Unresolved write targets and exhausted parser recursion block. Physical
worktree isolation remains the repository safety boundary.

Emergency override (explicit operator only): set
``LEARN_UK_ALLOW_PRIMARY_GIT_WRITE=1`` to skip the git-mediated primary block
for one shell invocation. Prefer fixing the cwd / using a worktree instead.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, Optional

# Don't write __pycache__ next to deployed hooks (#9108).
sys.dont_write_bytecode = True
try:
    from agents_extensions.shared.hooks.shell_shlex import (
        ShellPreprocessLimit,
        normalize_io_descriptors,
        preprocess_shell_command,
        skippable_heredoc_delimiters,
        split_operator_run,
        strip_skippable_heredoc_bodies,
    )
except Exception as exc:
    print(f"guard dependency unavailable: shell_shlex ({exc})", file=sys.stderr)
    raise SystemExit(2) from exc
try:
    from agents_extensions.shared.hooks.tool_names import is_shell_tool
except Exception as exc:
    print(f"guard dependency unavailable: tool_names ({exc})", file=sys.stderr)
    raise SystemExit(2) from exc
try:
    from lu_machinery.common import json_depth
except Exception as exc:
    print(f"guard dependency unavailable: json_depth ({exc})", file=sys.stderr)
    raise SystemExit(2) from exc
# Hook payloads carry free-form tool input; deeper JSON is refused, not parsed (json_depth).
_PAYLOAD_MAX_DEPTH = 512

# ---------------------------------------------------------------------------
# shared containment predicate (issue #4444) — imported, never re-derived
# ---------------------------------------------------------------------------

# Machinery modules by import name. This hook is outside the machinery package; under the checkout
# that owns it, a module's file is at the same dotted path.
_CONTAINMENT_MODULE = "lu_machinery.guardrails.worktree_containment"
_SIBLING_GIT_MODULE = "lu_machinery.fleet.sibling_git"
_MACHINERY = _CONTAINMENT_MODULE.partition(".")[0]


def _module_file(module: str) -> Path:
    """The checkout-relative file of a machinery module named by its import name."""
    return Path(*module.split(".")).with_suffix(".py")


def _package_init_files(module: str) -> tuple[str, ...]:
    """Checkout-relative files Python executes to import ``module``: each package's, then its own."""
    parts = module.split(".")
    packages = ["/".join([*parts[:depth], "__init__.py"]) for depth in range(1, len(parts))]
    return (*packages, _module_file(module).as_posix())


def _load_containment():
    """Load the installed containment implementation, never product-owned code."""
    try:
        from lu_machinery.guardrails import worktree_containment as wc
    except Exception:  # pragma: no cover - defensive import failure
        return None
    return wc


def _protected_repo_anchor() -> Path:
    """The configured product, never the release directory containing this hook."""
    from lu_machinery.common.repo_root import product_root

    return product_root()


def _protected_repo_roots(wc) -> tuple[Path, ...]:
    """Pin the explicit primary first; product metadata can only add protection."""
    from lu_machinery.common.repo_root import configured_primary_root

    configured = configured_primary_root()
    anchor = (configured if configured is not None else _protected_repo_anchor()).resolve(strict=True)
    primary = wc.resolve_main_root_without_git(anchor)
    if primary != anchor or wc.resolve_main_root(primary) != primary:
        raise ValueError("configured authority is not a physical primary checkout")
    # A product may be a worktree of a different repository than shared state.
    # Its gitfile is inspected only after the mandatory authority is pinned.
    product = _protected_repo_anchor().resolve(strict=True)
    try:
        product_primary = wc.resolve_main_root(product)
    except wc.NotAGitRepositoryError:
        # A non-Git product snapshot still has the explicit primary authority.
        return (primary,)
    if wc.resolve_main_root_without_git(product_primary) != product_primary:
        raise ValueError("product primary metadata is inconsistent")
    return tuple(dict.fromkeys((primary, product_primary)))


def _evaluate_write(target: Path, wc, main_root: Path) -> object:
    """A target-selected checkout may add a denial, never replace the pinned one."""
    decision = wc.evaluate_write(target, cwd=main_root)
    if not decision.allowed:
        return decision
    try:
        target_root = wc.resolve_main_root(target.parent)
    except wc.NotAGitRepositoryError:
        return decision
    if target_root != main_root and wc.is_protected_branch(target_root):
        return wc.evaluate_write(target, cwd=target_root)
    return decision


# ---------------------------------------------------------------------------
# payload plumbing
# ---------------------------------------------------------------------------


def _read_payload() -> dict | None:
    try:
        payload = json_depth.loads(sys.stdin.read() or "{}", max_depth=_PAYLOAD_MAX_DEPTH)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _tool_name(payload: dict) -> str:
    return str(payload.get("tool_name") or payload.get("tool") or payload.get("name") or "")


def _tool_input(payload: dict) -> dict:
    for key in ("tool_input", "arguments", "input", "params"):
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _payload_cwd(payload: dict) -> str:
    # A tool-specific working directory is the execution cwd and therefore
    # outranks the session-level cwd carried by the hook envelope. Unified
    # exec calls commonly keep the session cwd at the primary checkout while
    # placing the dispatch worktree in tool_input.workdir.
    tool_input = _tool_input(payload)
    cwd = (
        tool_input.get("cwd")
        or tool_input.get("workdir")
        or tool_input.get("working_directory")
        or payload.get("cwd")
        or payload.get("working_directory")
    )
    return str(cwd) if cwd else os.getcwd()


# ---------------------------------------------------------------------------
# target extraction — structured write tools
# ---------------------------------------------------------------------------

# Headers in an apply_patch body that name a file the patch writes to. The path
# is the remainder of the line. ``Move from`` is a delete of the old location,
# ``Move to`` a create of the new one — both dirty the tree, so both count.
_APPLY_PATCH_HEADERS = (
    "*** Add File:",
    "*** Update File:",
    "*** Delete File:",
    "*** Move to:",
    "*** Move from:",
)


def _apply_patch_targets(patch_text: str) -> list[str]:
    """File paths a ``*** Begin Patch`` body writes to, in order of appearance."""
    targets: list[str] = []
    for raw in patch_text.splitlines():
        line = raw.strip()
        for header in _APPLY_PATCH_HEADERS:
            if line.startswith(header):
                path = line[len(header) :].strip()
                if path:
                    targets.append(path)
                break
    return targets


def _strings_in(value: object) -> list[str]:
    """Every string reachable inside a (possibly nested) tool_input value."""
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_strings_in(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_strings_in(item))
    return out


def write_tool_targets(tool_input: dict) -> list[str]:
    """Candidate target paths for a structured write tool.

    ``Write``/``Edit``/``MultiEdit`` expose ``file_path`` directly.
    ``apply_patch`` (and Codex ``Edit``/``Write`` aliases) carry the patch body
    somewhere in ``tool_input``; scan every string for apply_patch headers and,
    failing that, honor an explicit ``file_path``/``path`` key.
    """
    targets: list[str] = []

    # Direct single-file path keys used by Write/Edit/MultiEdit (and some
    # provider aliases). ``file_path`` is canonical; the rest are defensive.
    for key in ("file_path", "path", "filepath", "target_file", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            targets.append(value)

    # apply_patch / patch-style payloads: parse file headers from any string.
    for text in _strings_in(tool_input):
        if "*** Begin Patch" in text or any(h in text for h in _APPLY_PATCH_HEADERS):
            targets.extend(_apply_patch_targets(text))

    # De-dup while preserving order.
    seen: set[str] = set()
    ordered: list[str] = []
    for path in targets:
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    return ordered


# ---------------------------------------------------------------------------
# target extraction — write-capable Bash
# ---------------------------------------------------------------------------

_CASE_TERMINATORS = frozenset({";;", ";&", ";;&"})
# Control operators that separate one logical command from the next.
_CONTROL_OPS = frozenset({"&&", "||", ";", "|", "|&", "&", "(", ")", "\n"}) | _CASE_TERMINATORS

# ``>&`` duplicates a descriptor only for a numeric operand (or closes it for
# ``-``); otherwise it opens a file. ``<>`` opens read-write and can create.
_FILE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", ">&", "<>"})
_REDIRECT_OPS = _FILE_REDIRECTS | {"<", "<<", "<<-", "<<<", "<&"}


def _heredoc_delimiters(line: str) -> list[tuple[str, bool, bool]] | None:
    """Keep only the shared parser's unambiguous here-doc delimiters."""
    return skippable_heredoc_delimiters(line)


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc BODY lines before tokenizing (#4538 / #4855).

    Content between ``<<'MARKER'`` and ``MARKER`` is document DATA, not shell
    syntax. Without this, body text like ``>15%`` or markdown backtick spans
    is tokenized as redirects and misread as write targets — the recurring
    false-positive class. Pattern shared with guard-secret-print.py.

    Fail-CLOSED on an unclosed heredoc (#4877): if a delimiter never appears
    before EOF, the buffered lines were NOT a real body — a crafted or
    malformed opener must not make trailing REAL writes vanish from the
    tokenized view. Those lines are kept; only a heredoc that actually
    closes has its body + closer dropped.
    """
    return strip_skippable_heredoc_bodies(
        command, opener_transform=_strip_shell_comments, body_substitutions=_heredoc_substitutions
    )


def _heredoc_substitutions(line: str) -> list[str]:
    """Executable substitutions in one unquoted heredoc body line."""
    found: list[str] = []
    i = 0
    while i < len(line):
        if line[i] == "\\":
            i += 2
            continue
        if line.startswith("$((", i):
            i += 3
            continue
        if line.startswith("$(", i):
            start = i
            depth = 1
            i += 2
            while i < len(line) and depth:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == "(":
                    depth += 1
                elif line[i] == ")":
                    depth -= 1
                i += 1
            found.append(line[start:i])
            continue
        if line[i] == "`":
            start = i
            i += 1
            while i < len(line) and line[i] != "`":
                i += 2 if line[i] == "\\" else 1
            i = min(i + 1, len(line))
            found.append("$(" + line[start + 1 : i - 1] + ")")
            continue
        i += 1
    return found


def _collapse_shell_line_continuations(command: str) -> str:
    """Remove shell ``\\`` + newline continuations outside single quotes.

    The shell removes these pairs before parsing command boundaries, including
    inside double quotes. Leaving them in the guard's token stream turns one
    mutating command into two apparent segments and can hide the target of an
    in-place editor. Backslash-newline remains literal inside single quotes.
    """
    collapsed: list[str] = []
    in_single = False
    in_double = False
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and not in_single and i + 1 < len(command):
            following = command[i + 1]
            if following == "\n":
                i += 2
                continue
            collapsed.extend((char, following))
            i += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        collapsed.append(char)
        i += 1
    return "".join(collapsed)


class _AnsiCQuotingRefused(Exception):
    """A nested command string holds ANSI-C ``$'...'`` quoting (#10633)."""


# Constructs whose quoting this check does not model: inside them an apostrophe
# may not quote (comments, here-document bodies, arithmetic), a new quoting
# context opens (command substitution, backticks), Bash decodes ``$'`` even
# within double quotes (``"${x:-$'...'}"`` under the default ``extquote``), or a
# backslash-newline joins ``$`` and ``'``. With any of them present, the marker
# alone still decides.
_ANSI_C_UNMODELED = ("\\\n", "#", "<<", "`", "$(", "${", "$[", "((")


def _has_ansi_c_quoting(command: str) -> bool:
    """Whether ``command`` may hold Bash ANSI-C quoting ``$'...'`` (#10633).

    Nothing is decoded. Without the marker ``$'`` — in the raw text, or after
    every backslash-newline pair is removed, including pairs that a removal
    brings together, since Bash deletes those pairs before tokenizing — there is
    none. Bash performs ANSI-C quoting only for an unquoted ``$'``: inside
    single quotes every character is literal and inside double quotes ``'`` is
    literal (bash(1), QUOTING). When the command holds none of
    ``_ANSI_C_UNMODELED``, single quotes, double quotes and backslash escapes
    are tracked and only an unquoted marker counts; otherwise, or when a quote
    is left open, the marker alone decides. The stack keeps the removal linear
    on any input.
    """
    joined: list[str] = []
    for char in command:
        if char == "\n" and joined and joined[-1] == "\\":
            joined.pop()
        else:
            joined.append(char)
    if "$'" not in command and "$'" not in "".join(joined):
        return False
    if any(construct in command for construct in _ANSI_C_UNMODELED):
        return True
    quote = ""
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if char == "'" and quote != '"':
            quote = "" if quote else "'"
        elif char == '"' and quote != "'":
            quote = "" if quote else '"'
        elif char == "$" and not quote and command.startswith("'", i + 1):
            return True
        i += 1
    return bool(quote)


def _refuse_nested_ansi_c_quoting(command: str, depth: int) -> None:
    """Stop the parse when a re-read command string holds ``$'`` (#10633).

    ``main`` refuses a top-level command before parsing it. A nested string
    (``eval`` arguments, ``sh -c`` script) is text the parser produced by quote
    removal and expansion, which can newly join ``$`` and ``'`` (``eval \\$\\'…\\'``),
    so it is checked again before it is parsed.
    """
    if depth and _has_ansi_c_quoting(command):
        raise _AnsiCQuotingRefused


# Preserve literal expansion characters and redirect punctuation through shlex,
# which otherwise strips quotes before redirect tokens can be distinguished from
# argv words. Restore each sentinel in the expanded word (#8500, #8887).
_LITERAL_SENTINELS = {
    "$": "",
    "`": "",
    "~": "",
    "=": "",
    "<": "",
    ">": "",
    "&": "",
    "(": "\ue008",
    ")": "\ue009",
    "|": "\ue00a",
    ";": "\ue00b",
    "\n": "\ue00c",
}
# The ``$`` of an unquoted ANSI-C ``$'`` opener (#10633): the span stays
# undecoded literal text, and ``_expand_word`` marks its value unknown there.
_ANSI_C_OPENER = "\ue007"
# Zero-width quote provenance marker injected inside non-empty quoted/escaped
# words so reserved-word matching distinguishes ``"esac"`` from ``esac`` (#2497).
_QUOTED_WORD_MARKER = "\ue00d"
# Marker injected directly after a bare ``)`` when no whitespace/operator separates it
# from the following token, distinguishing word-attached substitution suffixes
# (``< "$(echo /dev/null)/sub" tee f``, ``X=a$(echo 1)b tee f``) from a new command word (#2497 F21).
_SUBST_SUFFIX_MARKER = "\ue00e"
# Reversible escape prefix so literal PUA input characters never collide with
# internal sentinels through tokenization and containment checks (#2497 F17).
_SENTINEL_ESC = "\ue00f"
_SENTINEL_TO_CHAR = {**{v: k for k, v in _LITERAL_SENTINELS.items()}, _ANSI_C_OPENER: "$"}
_WORD_MARKERS = frozenset({_QUOTED_WORD_MARKER, _SUBST_SUFFIX_MARKER})
_ALL_SENTINELS = frozenset(_SENTINEL_TO_CHAR) | _WORD_MARKERS | {_SENTINEL_ESC}
_ESCAPED_SENTINEL_RE = re.compile(rf"{_SENTINEL_ESC}.", re.DOTALL)


def _unmask(text: str) -> str:
    """Restore internal sentinels while preserving escaped literal PUA input characters."""
    if not any(ch in text for ch in _ALL_SENTINELS):
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == _SENTINEL_ESC and i + 1 < n:
            out.append(text[i + 1])
            i += 2
            continue
        if ch in _WORD_MARKERS:
            i += 1
            continue
        out.append(_SENTINEL_TO_CHAR.get(ch, ch))
        i += 1
    return "".join(out)


def _strip_quote_marker(text: str, *, markers: frozenset[str] = _WORD_MARKERS) -> str:
    """Remove bare internal word markers while keeping escaped PUA input and sentinels."""
    if not any(m in text for m in markers):
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == _SENTINEL_ESC and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch in markers:
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _replace_bare_sentinel(text: str, sentinel: str, replacement: str) -> str:
    """Replace only unescaped occurrences of ``sentinel`` with ``replacement``."""
    if sentinel not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == _SENTINEL_ESC and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        out.append(replacement if ch == sentinel else ch)
        i += 1
    return "".join(out)


def _strip_escaped_sentinels(text: str) -> str:
    """Drop escaped literal PUA pairs before scanning for internal sentinels."""
    return _ESCAPED_SENTINEL_RE.sub("", text) if _SENTINEL_ESC in text else text

# Shared shell_shlex.split_operator_run separates punctuation runs before
# this guard tracks scopes and redirections.
_MAX_SHELL_DEPTH = 8


def _strip_shell_comments(command: str) -> str:
    """Remove Bash comments at word boundaries, retaining each newline.

    Keep hashes inside words, quotes, command substitutions, and backticks for
    the existing tokenizer. Heredoc bodies are removed before this is called
    on the complete command.
    """
    out: list[str] = []
    quote = ""
    in_backticks = False
    substitution_depth = 0
    substitution_outer_quote = ""
    word_start = True
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'" and i + 1 < len(command):
            out.append(command[i : i + 2])
            if command[i + 1] != "\n":
                word_start = False
            i += 2
            continue
        if char == "'" and quote != '"' and not in_backticks:
            quote = "" if quote == "'" else "'"
            word_start = False
        elif char == '"' and quote != "'" and not in_backticks:
            quote = "" if quote == '"' else '"'
            word_start = False
        elif char == "`" and quote != "'":
            in_backticks = not in_backticks
            word_start = False
        elif quote != "'" and not in_backticks and command.startswith("$(", i):
            if not substitution_depth:
                substitution_outer_quote = quote
                quote = ""
            substitution_depth += 1
            out.append("$(")
            word_start = False
            i += 2
            continue
        elif substitution_depth and not quote and not in_backticks and char == "(":
            substitution_depth += 1
        elif substitution_depth and not quote and not in_backticks and char == ")":
            substitution_depth -= 1
            if not substitution_depth:
                quote = substitution_outer_quote
        elif not quote and not in_backticks and not substitution_depth:
            if char == "#" and word_start:
                end = command.find("\n", i)
                if end < 0:
                    break
                i = end
                continue
            # Bash blanks are ASCII; keep # after redirects as a filename for the guard.
            word_start = char in " \t\n;&|()"
        out.append(char)
        i += 1
    return "".join(out)


def _mask_quoted_literals(command: str) -> str:
    """Preserve quote- or backslash-protected expansion and redirect characters.

    Inside single quotes expansion characters are literal; inside double quotes
    ``~`` and ``=`` are literal (``$`` and backtick still expand). Redirect
    characters are literal inside either quote style or after a backslash.
    An unquoted ``$'`` opener keeps its ``$`` as ``_ANSI_C_OPENER``, so the span
    is never read as a ``$NAME`` reference to its first characters (#10633).
    """
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and not in_single and i + 1 < len(command):
            following = command[i + 1]
            if not in_double:
                out.append(_QUOTED_WORD_MARKER)
            if following in _ALL_SENTINELS:
                if in_double:
                    out.extend((char, _SENTINEL_ESC, following))
                else:
                    out.extend((_SENTINEL_ESC, following))
            elif following in "$`<>&" or (not in_double and following in "~=()|;"):
                out.append(_LITERAL_SENTINELS[following])
            else:
                out.extend((char, following))
            i += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
            out.append(char)
            if in_single and i + 1 < len(command) and command[i + 1] != "'":
                out.append(_QUOTED_WORD_MARKER)
            i += 1
            continue
        if char == '"' and not in_single:
            in_double = not in_double
            out.append(char)
            if in_double and i + 1 < len(command) and command[i + 1] != '"':
                out.append(_QUOTED_WORD_MARKER)
            i += 1
            continue
        if char in _ALL_SENTINELS:
            out.extend((_SENTINEL_ESC, char))
            i += 1
            continue
        if char == "$" and not in_single and not in_double and command.startswith("'", i + 1):
            char = _ANSI_C_OPENER
        elif char in _LITERAL_SENTINELS and (in_single or (in_double and char in "~=<>&()|;\n")):
            char = _LITERAL_SENTINELS[char]
        out.append(char)
        i += 1
    return "".join(out)


def _normalize_backtick_substitutions(command: str) -> str:
    """Expose executable backtick bodies to the existing ``$(...)`` parser.

    Backticks in single quotes or escaped with a backslash are literal. A
    substitution inside double quotes still executes, so temporarily close
    the quote around its body to let shlex return its command operators.
    """
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            out.append(command[index : index + 2])
            index += 2
            continue
        if char == "'" and quote != '"':
            quote = "" if quote else "'"
        elif char == '"' and quote != "'":
            quote = "" if quote else '"'
        elif char == "`" and quote != "'":
            end = index + 1
            while end < len(command) and command[end] != "`":
                end += 2 if command[end] == "\\" else 1
            if end < len(command):
                if quote == '"':
                    out.append('"')
                out.extend(("$(", command[index + 1 : end], ")"))
                if quote == '"':
                    out.append('"')
                index = end + 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _normalize_quoted_command_substitutions(command: str, depth: int = 0) -> str:
    """Expose $(...) bodies inside double quotes to the command tokenizer."""
    if depth >= _MAX_SHELL_DEPTH:
        raise RecursionError("quoted shell substitution limit")
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'" and i + 1 < len(command):
            out.append(command[i : i + 2])
            i += 2
            continue
        if char == "'" and quote != '"':
            quote = "" if quote else "'"
        elif char == '"' and quote != "'":
            quote = "" if quote else '"'
        elif quote == '"' and command.startswith("$(", i) and not command.startswith("$((", i):
            paren_depth = 1
            quotes = [""]
            end = i + 2
            while end < len(command) and paren_depth:
                current = command[end]
                if current == "\\" and quotes[-1] != "'":
                    end += 2
                    continue
                if command.startswith("$(", end) and not command.startswith("$((", end) and quotes[-1] != "'":
                    quotes.append("")
                    paren_depth += 1
                    end += 2
                    continue
                if current == "'" and quotes[-1] != '"':
                    quotes[-1] = "" if quotes[-1] else "'"
                elif current == '"' and quotes[-1] != "'":
                    quotes[-1] = "" if quotes[-1] else '"'
                elif not quotes[-1]:
                    if current == "(":
                        paren_depth += 1
                        quotes.append("")
                    elif current == ")":
                        paren_depth -= 1
                        quotes.pop()
                end += 1
            if paren_depth == 0:
                out.extend(('"', _normalize_quoted_command_substitutions(command[i:end], depth + 1), '"'))
                i = end
                continue
        out.append(char)
        i += 1
    return "".join(out)


class _AdjacentOp(str):
    """A parenthesis operator adjacent to an identical operator in one punctuation run."""


_PLAIN_INT_RE = re.compile(r"[+-]?[0-9]+")
# Strict allowlist for Bash arithmetic expressions proven free of both direct mutations
# (`=`, `++`, `--`, compound assignments, subscripts) and indirect variable evaluation:
# only whitespace, pure read-only operators, integer literals, `${#NAME}` length reads,
# and variables whose current binding is a known plain decimal integer (#2497 F11/F19).
_PURE_ARITH_SPACE_RE = re.compile(r"[ \t\n]+")
_PURE_ARITH_OP_RE = re.compile(r"==|!=|<=|>=|<<|>>|&&|\|\||\*\*|[+\-*/%<>!&|^~?:(),]")
_PURE_ARITH_OPERAND_RE = re.compile(
    r"0[xX][0-9A-Fa-f]+|[0-9]+"
    r"|\$\{#(?:[A-Za-z_][A-Za-z0-9_]*|[@*])\}"
    r"|\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})"
    r"|([A-Za-z_][A-Za-z0-9_]*)"
)


def _is_pure_arith_expr(text: str, lookup: Lookup, _depth: int = 0) -> bool:
    """Whether ``text`` is a Bash arithmetic expression proven free of direct or indirect side effects.

    Validates nested ``$((...))`` and ``$[...]`` recursively and rejects adjacent operands without
    whitespace or an operator (preventing expansion token-pasting such as ``n$((0))`` or ``n$n``
    from synthesizing an indirect variable name) (#2497 F11/F19/F20).
    """
    if _depth > _MAX_SHELL_DEPTH or "++" in text or "--" in text:
        return False
    pos = 0
    length = len(text)
    prev_operand = False
    while pos < length:
        if space := _PURE_ARITH_SPACE_RE.match(text, pos):
            pos = space.end()
            prev_operand = False
            continue
        if op := _PURE_ARITH_OP_RE.match(text, pos):
            pos = op.end()
            prev_operand = False
            continue
        if text.startswith("$((", pos):
            if prev_operand:
                return False
            start = pos + 3
            j = start
            pdepth = 0
            closed = False
            while j < length:
                cj = text[j]
                if cj == "(":
                    pdepth += 1
                elif cj == ")":
                    if pdepth > 0:
                        pdepth -= 1
                    elif j + 1 < length and text[j + 1] == ")":
                        if not _is_pure_arith_expr(text[start:j], lookup, _depth + 1):
                            return False
                        pos = j + 2
                        prev_operand = True
                        closed = True
                        break
                    else:
                        return False
                j += 1
            if not closed:
                return False
            continue
        if text.startswith("$[", pos):
            if prev_operand:
                return False
            start = pos + 2
            j = start
            bdepth = 1
            while j < length and bdepth > 0:
                cj = text[j]
                if cj == "[":
                    bdepth += 1
                elif cj == "]":
                    bdepth -= 1
                j += 1
            if bdepth != 0 or not _is_pure_arith_expr(text[start : j - 1], lookup, _depth + 1):
                return False
            pos = j
            prev_operand = True
            continue
        match = _PURE_ARITH_OPERAND_RE.match(text, pos)
        if match is None or prev_operand:
            return False
        name = match.group(1) or match.group(2) or match.group(3)
        if name is not None:
            value = lookup(name)
            if value is None or _PLAIN_INT_RE.fullmatch(value) is None:
                return False
        pos = match.end()
        prev_operand = True
    return True


def _is_pure_arith_tokens(tokens: list[str], lookup: Lookup) -> bool:
    """Apply ``_is_pure_arith_expr`` to tokenized arithmetic words (rejoining ``<=``/``>=`` only)."""
    joined: list[str] = []
    for tok in tokens:
        if joined and joined[-1] in ("<", ">") and tok.startswith("="):
            joined[-1] = joined[-1] + tok
        else:
            joined.append(tok)
    return _is_pure_arith_expr(" ".join(joined), lookup)


def _extract_quoted_arith_bodies(token: str) -> list[str] | None:
    """Extract inner expressions of ``$((...))`` / ``$[...]`` inside one masked token, or None if unclosed."""
    bodies: list[str] = []
    i = 0
    n = len(token)
    lparen = _LITERAL_SENTINELS["("]
    rparen = _LITERAL_SENTINELS[")"]
    while i < n:
        ch = token[i]
        if ch == _SENTINEL_ESC and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 2 < n and token[i + 1] in ("(", lparen) and token[i + 2] in ("(", lparen):
            start = i + 3
            j = start
            depth = 0
            found_close = False
            while j < n:
                cj = token[j]
                if cj == _SENTINEL_ESC and j + 1 < n:
                    j += 2
                    continue
                if cj in ("(", lparen):
                    depth += 1
                elif cj in (")", rparen):
                    if depth > 0:
                        depth -= 1
                    elif j + 1 < n and token[j + 1] in (")", rparen):
                        bodies.append(_unmask(token[start:j]))
                        i = j + 2
                        found_close = True
                        break
                    else:
                        return None
                j += 1
            if not found_close:
                return None
            continue
        if ch == "$" and i + 1 < n and token[i + 1] == "[":
            start = i + 2
            j = start
            depth = 1
            while j < n and depth > 0:
                cj = token[j]
                if cj == _SENTINEL_ESC and j + 1 < n:
                    j += 2
                    continue
                if cj == "[":
                    depth += 1
                elif cj == "]":
                    depth -= 1
                j += 1
            if depth != 0:
                return None
            bodies.append(_unmask(token[start : j - 1]))
            i = j
            continue
        i += 1
    return bodies


_BRACE_PARAM_HEAD_RE = re.compile(r"([#!])?(?:([A-Za-z_][A-Za-z0-9_]*)|([0-9]+|[@*#?$!-]))")
_SAFE_INDIRECT_RE = re.compile(r"!(?:[A-Za-z_][A-Za-z0-9_]*[*@]|[A-Za-z_][A-Za-z0-9_]*\[[@*]\])")
_SAFE_PARAM_TRANSFORM_OPS = frozenset({"Q", "E", "U", "u", "L", "A", "a", "K", "k"})


def _find_balanced_bracket_end(text: str, start: int) -> int:
    """Return index of the matching ``]`` for ``text[start] == '['``, or -1 if unclosed."""
    bdepth = 1
    brace_depth = 0
    paren_depth = 0
    j = start + 1
    n = len(text)
    lparen = _LITERAL_SENTINELS["("]
    rparen = _LITERAL_SENTINELS[")"]
    while j < n and bdepth > 0:
        cj = text[j]
        if cj == _SENTINEL_ESC and j + 1 < n:
            j += 2
            continue
        if cj == "{":
            brace_depth += 1
        elif cj == "}":
            brace_depth = max(0, brace_depth - 1)
        elif cj in ("(", lparen):
            paren_depth += 1
        elif cj in (")", rparen):
            paren_depth = max(0, paren_depth - 1)
        elif brace_depth == 0 and paren_depth == 0:
            if cj == "[":
                bdepth += 1
            elif cj == "]":
                bdepth -= 1
                if bdepth == 0:
                    return j
        j += 1
    return -1


def _extract_brace_arith_exprs(
    token: str,
    _depth: int = 0,
    *,
    assigned_names: set[str] | None = None,
) -> list[str] | None:
    """Extract arithmetic expressions inside ``${...}`` recursively in a masked token, or None if unsafe/unclosed.

    Inspects outer array subscripts, substring slices, and every nested parameter expansion inside
    defaults/alternates/patterns/subscripts/slices; records any parameter name assigned by
    ``=``/``:=`` (including balanced nested subscripts such as ``${S[$[0]]:=x}``) in
    ``assigned_names``; fails closed (``None``) on unclosed braces, excessive nesting, indirect
    dereferences (``${!ref}``), and prompt transforms (``${var@P}``) (#2497 F19).
    """
    if _depth > _MAX_SHELL_DEPTH:
        return None
    exprs: list[str] = []
    i = 0
    n = len(token)
    lparen = _LITERAL_SENTINELS["("]
    rparen = _LITERAL_SENTINELS[")"]
    while i < n:
        ch = token[i]
        if ch == _SENTINEL_ESC and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and token[i + 1] == "{":
            start = i + 2
            j = start
            depth = 1
            while j < n and depth > 0:
                cj = token[j]
                if cj == _SENTINEL_ESC and j + 1 < n:
                    j += 2
                    continue
                if cj == "{":
                    depth += 1
                elif cj == "}":
                    depth -= 1
                j += 1
            if depth != 0:
                return None
            inner_masked = token[start : j - 1]
            # Strip bare word markers when inspecting the outer parameter head while preserving
            # escaped literal PUA characters and active/masked `$` sentinels.
            inner_clean = _strip_quote_marker(inner_masked)
            inner_eq = _replace_bare_sentinel(inner_clean, _LITERAL_SENTINELS["="], "=")
            # Plain `${NAME}` / `${1}` / `${@}` and plain length `${#NAME}` / `${#@}` / `${#*}` / `${#1}`.
            if not re.fullmatch(r"#?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])", inner_eq):
                if inner_eq.startswith("!"):
                    if not _SAFE_INDIRECT_RE.fullmatch(inner_eq):
                        return None
                else:
                    m = _BRACE_PARAM_HEAD_RE.match(inner_eq)
                    if m is None:
                        return None
                    prefix, ident, _special = m.groups()
                    rest = inner_eq[m.end() :]
                    if rest.startswith("["):
                        if ident is None:
                            return None
                        close_b = _find_balanced_bracket_end(rest, 0)
                        if close_b < 0:
                            return None
                        sub_masked = rest[1:close_b]
                        sub_unmasked = _unmask(sub_masked)
                        if sub_unmasked not in ("@", "*"):
                            exprs.append(sub_unmasked)
                            nested_sub = _extract_brace_arith_exprs(
                                sub_masked, _depth + 1, assigned_names=assigned_names
                            )
                            if nested_sub is None:
                                return None
                            exprs.extend(nested_sub)
                        rest = rest[close_b + 1 :]
                    if prefix == "#" and rest:
                        return None
                    if assigned_names is not None and ident is not None and rest.startswith((":=", "=")):
                        assigned_names.add(ident)
                    if rest.startswith("@"):
                        if len(rest) != 2 or rest[1] not in _SAFE_PARAM_TRANSFORM_OPS:
                            return None
                    elif rest.startswith(":") and (len(rest) == 1 or rest[1] not in "-+=?"):
                        # Slice `${var:offset[:length]}` evaluates offset and length in arithmetic context.
                        slice_body = rest[1:]
                        parts: list[str] = []
                        buf: list[str] = []
                        bdepth = 0
                        pdepth = 0
                        k = 0
                        sn = len(slice_body)
                        while k < sn:
                            sc = slice_body[k]
                            if sc == _SENTINEL_ESC and k + 1 < sn:
                                buf.append(slice_body[k : k + 2])
                                k += 2
                                continue
                            if sc == "{":
                                bdepth += 1
                            elif sc == "}":
                                bdepth = max(0, bdepth - 1)
                            elif sc in ("(", lparen):
                                pdepth += 1
                            elif sc in (")", rparen):
                                pdepth = max(0, pdepth - 1)
                            elif sc == ":" and bdepth == 0 and pdepth == 0:
                                parts.append("".join(buf))
                                buf = []
                                k += 1
                                continue
                            buf.append(sc)
                            k += 1
                        parts.append("".join(buf))
                        for part_masked in parts:
                            nested_part = _extract_brace_arith_exprs(
                                part_masked, _depth + 1, assigned_names=assigned_names
                            )
                            if nested_part is None:
                                return None
                            exprs.extend(nested_part)
                            exprs.append(_unmask(part_masked))
                    elif rest:
                        # Default/alternate/assign/error/pattern/case operands are expanded by Bash:
                        # recursively inspect every nested `${...}` they contain.
                        nested = _extract_brace_arith_exprs(
                            rest, _depth + 1, assigned_names=assigned_names
                        )
                        if nested is None:
                            return None
                        exprs.extend(nested)
            i = j
            continue
        i += 1
    return exprs


def _find_arith_openers(tokens: list[str]) -> set[int]:
    """Return token indices of the second ``(`` in positively matched ``(( ... ))`` forms.

    Bash parses ``((`` as arithmetic only when the first ``)`` closing its inner ``(`` is
    immediately adjacent to a second ``)`` (``))``); otherwise Bash backtracks and runs nested
    subshells (for example ``((cmd1); (cmd2))`` or ``((cmd1); true)``). Requiring both adjacent
    ``((`` and matching adjacent ``))`` (and no depth-0 ``;`` outside ``for ((...))``) ensures
    nested subshells are never misclassified as arithmetic (#2497).
    """
    arith_openers: set[int] = set()
    n = len(tokens)
    i = 0
    while i < n - 1:
        if (
            tokens[i] == "("
            and i not in arith_openers
            and isinstance(tokens[i + 1], _AdjacentOp)
            and tokens[i + 1] == "("
        ):
            is_for_arith = i > 0 and tokens[i - 1] == "for"
            depth = 0
            has_top_semi = False
            j = i + 2
            while j < n:
                tok = tokens[j]
                if tok == "(":
                    depth += 1
                elif tok == ")":
                    if depth > 0:
                        depth -= 1
                    else:
                        if (
                            not has_top_semi
                            and j + 1 < n
                            and isinstance(tokens[j + 1], _AdjacentOp)
                            and tokens[j + 1] == ")"
                        ):
                            arith_openers.add(i + 1)
                        break
                elif depth == 0 and tok in (";", ";;", ";&", ";;&") and not is_for_arith:
                    has_top_semi = True
                j += 1
        i += 1
    return arith_openers


def _mark_post_paren_attachments(masked: str) -> str:
    """Insert ``_SUBST_SUFFIX_MARKER`` immediately after a bare ``)`` attached to the next word.

    Preserves whether the token following a closed substitution was adjacent to ``)`` (such as
    ``< "$(echo /dev/null)/sub" tee f`` or ``X=a$(echo 1)b tee f``) rather than a whitespace-
    separated command word (#2497 F21).
    """
    if ")" not in masked:
        return masked
    out: list[str] = []
    i = 0
    n = len(masked)
    while i < n:
        ch = masked[i]
        if ch == _SENTINEL_ESC and i + 1 < n:
            out.append(masked[i : i + 2])
            i += 2
            continue
        out.append(ch)
        if ch == ")" and i + 1 < n and masked[i + 1] not in " \t\n();<>|&":
            out.append(_SUBST_SUFFIX_MARKER)
        i += 1
    return "".join(out)


def _tokenize(command: str) -> list[str]:
    """Quote-aware tokens with redirection/control operators kept separate.

    ``punctuation_chars`` makes shlex split ``();<>|&`` runs into their own
    tokens while still respecting quotes, so ``echo a>b`` yields
    ``['echo','a','>','b']`` but ``echo "a>b"`` keeps ``a>b`` intact — the whole
    reason this is Python and not a grep. Heredoc bodies are stripped first:
    document text carries no write targets (#4538). Quote-protected expansion
    characters come back masked (see ``_mask_quoted_literals``); only
    ``_expand_word`` turns tokens into the text the guard classifies.
    """
    try:
        lexer = shlex.shlex(
            _mark_post_paren_attachments(
                _mask_quoted_literals(
                    normalize_io_descriptors(
                        _normalize_quoted_command_substitutions(
                            _normalize_backtick_substitutions(preprocess_shell_command(command))
                        )
                    )
                )
            ),
            posix=True,
            punctuation_chars="();<>|&\n",
        )
        lexer.whitespace_split = True
        # Keep newline out of whitespace so shlex returns it as a control
        # operator. Otherwise adjacent lines collapse into one segment: a later
        # command's option (for example `find -print`) can be mistaken for an
        # earlier `sed` invocation's `-i` flag and produce bogus write targets.
        lexer.whitespace = " \t"
        lexer.commenters = ""
        tokens: list[str] = []
        for token in lexer:
            parts = split_operator_run(token)
            for idx, part in enumerate(parts):
                if idx > 0 and part in ("(", ")") and parts[idx - 1] == part:
                    tokens.append(_AdjacentOp(part))
                else:
                    tokens.append(part)
        return tokens
    except RecursionError:
        # A nested executable form cannot be proven harmless after this limit.
        return ["tee", "$__UNDECIDABLE_SHELL_PARSE__"]
    except ValueError:
        return ["tee", "$__UNDECIDABLE_SHELL_PARSE__"]


# ---------------------------------------------------------------------------
# same-command shell variable expansion (issues #5404 / #8500)
# ---------------------------------------------------------------------------

# Variables the guard reads from its own environment while the command never binds them:
# ``HOME`` as the shell would, and the session's temp roots (#2111) only as absolute paths.
# Only the hook's own shell inherits them; a nested script (``sh -c``, ``eval``, ``find -exec``,
# ``xargs``) may run under rebound values, so there they are unknown. The containment check
# still decides every expanded path.
_INHERITED_VARIABLES = ("HOME", "TMPDIR", "LU_TASK_SCRATCH")
_VAR_REF_RE = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})")
# ``NAME=``, ``NAME+=`` and ``NAME[i]=`` (group 2 subscript, group 3 ``+``).
_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?(\+?)=", re.DOTALL)
# The identifier a token starts with when an operator or the end follows it.
_LEADING_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?=$|[ \t\n=+\[\-*/%<>^|&!,:])")
# ``${NAME=x}`` / ``${NAME:=x}`` (including indexed ``${NAME[i]:=x}``) assign as a side effect.
_ASSIGNING_EXPANSION_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?:?=")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_WHITESPACE_RE = re.compile(r"[ \t\n]")
# A dynamic command word stays non-opaque only when it expands to a known plain executable
# path containing ``/`` (never starting with ``-``, never a bare builtin/wrapper/keyword name,
# and never holding quotes, expansions, patterns, assignments or tilde) (#2497).
_PLAIN_EXEC_PATH_RE = re.compile(r"[A-Za-z0-9_./@%+,:][A-Za-z0-9_./@%+,:-]*")
_COND_ARITH_OPS = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge", "-v"})


def _is_dynamic_word(token: str) -> bool:
    """Whether ``token`` undergoes expansion/globbing/ANSI-C/tilde that decides its value."""
    clean = _strip_escaped_sentinels(token)
    return _DYNAMIC_NAME_RE.search(clean) is not None or clean.startswith("~")

# Builtins that mutate implicit shell variables in addition to (or without) explicit operands (#2497).
_IMPLICIT_DESTINATIONS: dict[str, tuple[str, ...]] = {
    "read": ("REPLY",),
    "mapfile": ("MAPFILE",),
    "readarray": ("MAPFILE",),
    "getopts": ("OPTARG", "OPTIND"),
    "coproc": ("COPROC",),
    "cd": ("PWD", "OLDPWD"),
    "pushd": ("PWD", "OLDPWD", "DIRSTACK"),
    "popd": ("PWD", "OLDPWD", "DIRSTACK"),
}
# Bash dynamic/special variables that change spontaneously on commands or reads; never bind as literals.
_UNBINDABLE_SHELL_VARS = frozenset(
    {
        "_",
        "IFS",
        "PIPESTATUS",
        "RANDOM",
        "SRANDOM",
        "SECONDS",
        "LINENO",
        "EPOCHSECONDS",
        "EPOCHREALTIME",
        "HISTCMD",
    }
)
# Bash directory-state tilde prefixes (~+, ~-, ~0, ~+0, ~-1, ...) depend on shell PWD/OLDPWD/DIRSTACK.
_STATEFUL_TILDE_RE = re.compile(r"[+-][0-9]*|[0-9]+")

# Builtins whose ``NAME=value`` operands assign in the current shell.
_DECLARATION_BUILTINS = frozenset({"export", "declare", "typeset", "local", "readonly"})
# Declaration builtins that always fail closed in ``_Expander``: ``readonly``/``declare``/
# ``typeset``/``local`` can freeze variables, set value-transforming attributes (-i/-l/-u/-n/-r)
# or shadow outer scope; treating the whole class as opaque makes readonly/attribute bypasses
# impossible by construction (#2497).
_OPAQUE_DECLARATIONS = frozenset({"declare", "typeset", "local", "readonly"})
# Of those, the ones that bind a variable in the current (top-level) shell (used by CDPATH check).
_BINDING_DECLARATIONS = frozenset({"export", "declare", "typeset", "readonly"})
# Commands that can reassign any variable or alter builtin/alias resolution behind the parser's back.
_OPAQUE_ASSIGNERS = frozenset({"source", ".", "eval", "trap", "alias", "enable", "shopt", "fc"})
# Commands whose operands name the variables they overwrite.
_CLOBBERERS = frozenset({"read", "unset", "mapfile", "readarray", "getopts", "printf", "let", "wait", "coproc"})
# Command wrappers (shell builtins and external command launchers). In ``_Expander``, every
# wrapper fails closed via ``_opaque()`` rather than attempting to emulate wrapper options,
# making wrapper/redirect/option-interleaving bypasses impossible by construction (#2497).
_COMMAND_WRAPPERS = frozenset(
    {
        "env",
        "nice",
        "nohup",
        "stdbuf",
        "sudo",
        "time",
        "timeout",
        "uv",
        "uvx",
        "builtin",
        "command",
        "exec",
        "xargs",
        "parallel",
        "su",
        "doas",
        "runuser",
        "chroot",
        "setsid",
        "ionice",
        "taskset",
        "watch",
        "flock",
        "bwrap",
        "unshare",
        "nsenter",
        "strace",
        "ltrace",
        "systemd-run",
    }
)
# Reserved words that open / close a compound command, and that only prefix one.
_COMPOUND_OPENERS = frozenset({"if", "while", "until", "for", "select", "case", "{"})
_COMPOUND_CLOSERS = frozenset({"fi", "done", "esac", "}"})
_COMPOUND_PREFIXES = frozenset({"!", "then", "else", "elif", "do", "time"})
# An assignment is unconditional only when it runs whenever the command does: it
# starts a statement (not after ``&&`` / ``||`` / a pipe) and no pipe or
# background operator follows it. ``S=x && cmd`` and ``S=x || cmd`` qualify
# because their first element always runs.
_STATEMENT_START = frozenset({"", ";", "\n"})
_STATEMENT_END = frozenset({";", "\n", "&&", "||"})
# After these a newline continues the list rather than starting a new statement.
_CONTINUING_OPS = frozenset({"&&", "||", "|", "|&"})
# Operators that keep an ``&&`` chain going: a command after them runs only if every
# earlier ``&&`` element of the chain succeeded (a pipeline binds tighter than ``&&``).
_CHAIN_OPS = frozenset({"&&", "|", "|&"})


class ShellWord(str):
    """A Bash word after same-command expansion; compares equal to its text.

    The string value is the word as the shell would see it. ``unresolved_at`` is
    the offset of the first expansion whose value the guard cannot know
    (``None`` when the word resolved completely); from that offset on the text
    is the raw, unexpanded remainder, kept for messages. ``raw`` is the word as
    written. ``shell_redirect`` records an unquoted redirect operator before
    expansion restores any quote-protected punctuation.
    """

    unresolved_at: Optional[int]  # noqa: UP045 - Python 3.9 parser
    raw: str
    base: str | None
    decision_reason: str | None
    cwd_source: Optional[ShellWord]  # noqa: UP045 - the unresolved cd/-C word behind an unknown base
    unresolved_source: Optional[ShellWord]  # noqa: UP045 - the unresolved eval/sh -c word for refusal hints
    shell_redirect: bool

    def __new__(
        cls,
        text: str,
        unresolved_at: Optional[int] = None,  # noqa: UP045 - Python 3.9 parser
        raw: Optional[str] = None,  # noqa: UP045 - Python 3.9 parser
        shell_redirect: bool = False,
    ) -> ShellWord:
        word = super().__new__(cls, text)
        word.unresolved_at = unresolved_at
        word.raw = text if raw is None else raw
        word.base = None
        word.decision_reason = None
        word.cwd_source = None
        word.unresolved_source = None
        word.shell_redirect = shell_redirect
        return word

    def tail(self, start: int) -> ShellWord:
        """``self[start:]`` keeping the unresolved offset (``-C<path>`` form)."""
        at = self.unresolved_at
        return ShellWord(str(self)[start:], None if at is None else max(0, at - start), self.raw)


class ShellSegment(list):
    """Expanded words with their shell scope and neighboring control operators."""

    def __init__(
        self,
        words: list[ShellWord],
        scope: tuple[int, ...],
        prev_op: str,
        next_op: str,
        uv_dir_bound: bool = False,
        uv_env_file_bound: bool = False,
        refusal: Optional[str] = None,  # noqa: UP045 - Python 3.9 parser
        *,
        simple_command: bool = False,
    ) -> None:
        super().__init__(words)
        self.scope = scope
        self.prev_op = prev_op
        self.next_op = next_op
        self.simple_command = simple_command
        # The command may have bound ``UV_WORKING_DIR`` or ``UV_ENV_FILE`` before this segment runs.
        self.uv_dir_bound = uv_dir_bound
        self.uv_env_file_bound = uv_env_file_bound
        # Set when the segment's command is undecidable before any wrapper is read (`_timed_refusal`).
        self.refusal = refusal
        self.command_uv_env: str | None = None
        # The unresolved ``cd``/``pushd`` word that left this segment's shell cwd unknown (#2497).
        self.cwd_source: ShellWord | None = None


Bindings = dict[str, Optional[str]]  # noqa: UP045 - Python 3.9 parser
Lookup = Callable[[str], Optional[str]]  # noqa: UP045 - Python 3.9 parser


def _expand_word(token: str, lookup: Lookup) -> ShellWord:
    """Expand ``~``, ``$NAME`` and ``${NAME}`` in one masked token.

    ``lookup`` returns a variable's known value or ``None``. Anything else that
    expands — ``$(...)``, backticks, ``${NAME:-x}``, positional/special
    parameters, a name without a known value, an undecoded ANSI-C ``$'...'``
    span — stops the expansion there and marks the word unresolved at that
    offset.
    """
    raw = _unmask(token)
    shell_redirect = token in _REDIRECT_OPS
    out: list[str] = []
    i = 0
    if token.startswith("~"):
        end = token.find("/")
        end = len(token) if end < 0 else end
        user = token[1:end]
        if not user:
            home = lookup("HOME")
            if home is None:
                return ShellWord(raw, 0, raw, shell_redirect=shell_redirect)
            out.append(home)
            i = end
        elif _STATEFUL_TILDE_RE.fullmatch(user):
            # ``~+`` ($PWD), ``~-`` ($OLDPWD), ``~0``/``~+N``/``~-N`` (DIRSTACK) depend on live
            # shell directory state and can never be treated as literal relative paths (#2497).
            return ShellWord(raw, 0, raw, shell_redirect=shell_redirect)
        elif re.fullmatch(r"[A-Za-z0-9._-]+", user):
            home = os.path.expanduser(token[:end])
            if home != token[:end]:  # unknown user: bash keeps ~user literal
                out.append(home)
                i = end
    while i < len(token):
        char = token[i]
        if char == _SENTINEL_ESC and i + 1 < len(token):
            out.append(token[i + 1])
            i += 2
            continue
        if char in _WORD_MARKERS:
            i += 1
            continue
        if char in "$`" or char == _ANSI_C_OPENER:
            match = _VAR_REF_RE.match(token, i) if char == "$" else None
            value = lookup(match.group(1) or match.group(2)) if match else None
            if match is None or value is None:
                prefix = "".join(out)
                return ShellWord(prefix + _unmask(token[i:]), len(prefix), raw, shell_redirect=shell_redirect)
            out.append(value)
            i = match.end()
            continue
        out.append(_SENTINEL_TO_CHAR.get(char, char))
        i += 1
    return ShellWord("".join(out), None, raw, shell_redirect=shell_redirect)


class _Expander:
    """Walks the tokens once, tracking which variables hold a *known* value.

    A variable is known only while its last assignment is an unconditional,
    top-level literal one (see the module docstring). Every other way a value
    can change — an assignment in a branch, compound command, subshell, pipeline
    stage or function; ``read``/``for``/``unset``/…; ``$(...)``; ``source`` — makes
    it unknown *from that point on*, and an unknown value shadows the
    inherited environment (``$HOME``, ``$TMPDIR`` and ``$LU_TASK_SCRATCH`` included).

    The walk runs twice. The first pass only collects which names are ever
    assigned and how; the second uses that for code that can run again or later
    (loop bodies, function bodies, subshells): a variable is usable there only
    if it was never made unknown and only ever held one literal value.
    """

    def __init__(
        self, tokens: list[str], first: Optional[_Expander] = None, *, inherit: bool  # noqa: UP045
    ) -> None:
        self.tokens = tokens
        self.arith_openers = _find_arith_openers(tokens)
        self.inherit = inherit  # the shell inherits the hook's environment (top level only)
        self.bindings: Bindings = {}
        self.values: dict[str, set[str]] = {}
        self.tainted: set[str] = set()
        # Names bound by a literal assignment inside the current ``&&`` chain (#2497).
        self.chain_bound: set[str] = set()
        # Names bound in the current top-level AND-OR list; a trailing ``&`` runs the whole
        # list in a background subshell, so those bindings never reach later commands (#2497).
        self.list_bound: set[str] = set()
        self.frames: list[str] = []  # "paren:N" | "subst:N" | "arith:N" | "compound" | "loop:var|list|expect_do" | "case:selector|pattern|pattern_paren|body"
        self.paren_serial = 0
        # 1:1 with open ``subst:`` frames: whether the enclosing simple command already had a
        # real non-wrapper, non-dynamic command word before ``$(`` / ``$((`` opened (#2497 F21).
        self.subst_has_cmd: list[bool] = []
        self.after_subst_has_cmd: Optional[bool] = None  # noqa: UP045
        self.segment_has_cmd = False
        self.poisoned = False  # unbalanced scope: nothing after is unconditional
        self.ifs_changed = False  # unquoted values may split anywhere: none is known
        self.assigned: Optional[set[str]] = None  # noqa: UP045
        self.stable: Optional[set[str]] = None  # noqa: UP045
        self.opaque_seen = False  # some command could have bound/frozen any variable
        self.first_opaque = False
        self.uv_dir_bound = False  # the segment being built may see a bound UV_WORKING_DIR
        self.uv_env_file_bound = False  # ... or a bound UV_ENV_FILE
        self.timed = False  # the segment being built started with a ``time`` the expander removed
        self.negated = False  # ... or with a ``!`` the expander removed
        self.refusal: Optional[str] = None  # noqa: UP045 - why that segment is undecidable
        if first is not None:
            self.first_opaque = first.opaque_seen
            self.assigned = set(first.values) | first.tainted
            self.stable = {name for name, seen in first.values.items() if name not in first.tainted and len(seen) == 1}

    # -- variable state ------------------------------------------------------

    def _lookup(self, name: str) -> Optional[str]:  # noqa: UP045
        replayable = self.assigned is not None and (self.frames or self.poisoned)
        if replayable and name in self.assigned:
            return self.bindings.get(name) if name in (self.stable or ()) else None
        if name in self.bindings:
            return self.bindings[name]
        if self.inherit and name in _INHERITED_VARIABLES:
            value = os.environ.get(name) or None
            if value is not None and name != "HOME" and not os.path.isabs(value):
                return None
            return value
        return None

    def _forget(self, name: str) -> None:
        self.bindings[name] = None
        self.tainted.add(name)
        if name == "IFS":
            self.ifs_changed = True
            self._opaque()

    def _bound(self, name: str) -> bool:
        """Whether the command may have bound ``name`` before this point, in any way."""
        replayable = self.assigned is not None and (self.frames or self.poisoned)
        return (
            self.opaque_seen
            or name in self.bindings
            or bool(replayable and (name in (self.assigned or ()) or self.first_opaque))
        )

    def _opaque(self) -> None:
        self.opaque_seen = True
        for name in {*self.bindings, *_INHERITED_VARIABLES}:
            self.bindings[name] = None
            self.tainted.add(name)

    def _assign(
        self,
        token: str,
        *,
        unconditional: bool,
        chained: bool = False,
        pre_expanded: Optional[ShellWord] = None,  # noqa: UP045
    ) -> None:
        """Bind ``token``'s literal value once when it always runs or sits in an ``&&`` chain.

        Single-assignment and opaque-barrier invariants (#2497): never re-bind a name that
        was already touched earlier in the command, and never bind after any opaque command
        (which may have frozen names via ``readonly``/``declare`` or altered shell state).
        """
        match = _ASSIGN_RE.match(token)
        assert match is not None
        name = match.group(1)
        rhs = token[match.end() :]
        if (
            self.opaque_seen
            or self.ifs_changed
            or name in self.bindings
            or name in self.tainted
            or match.group(2)
            or match.group(3)
            or ":~" in rhs
            or not (unconditional or chained)
        ):
            self._forget(name)
            return
        word = self._expand(rhs) if pre_expanded is None else pre_expanded
        if word.unresolved_at is not None:
            self._forget(name)
            return
        if name in _UNBINDABLE_SHELL_VARS:
            self._forget(name)
            return
        self.values.setdefault(name, set()).add(str(word))
        self.bindings[name] = str(word)
        self.list_bound.add(name)
        if not unconditional:
            self.chain_bound.add(name)

    def _end_chain(self) -> None:
        """A chain-scoped value is unknown once the chain ends: later code may run without it.

        Not a taint: the value never changes inside the chain, and every later read already
        sees the cleared binding (`_lookup` returns the current binding for stable names).
        Keeping ``name`` in ``self.bindings`` (mapped to ``None``) still prevents re-binding.
        """
        for name in self.chain_bound:
            self.bindings[name] = None
        self.chain_bound.clear()

    def _forget_leading_names(self, tokens: list[str]) -> None:
        for tok in tokens:
            match = _LEADING_NAME_RE.match(_unmask(tok))
            if match:
                self._forget(match.group(1))

    def _expand(self, token: str, *, eval_arg: bool = False) -> ShellWord:
        # Unmask bare ``=`` so double-quoted ``"${S:=x}"`` / ``"${S=x}"`` cannot hide side-effect
        # assignments behind the literal-equals sentinel (#2497).
        unmasked_eq = _replace_bare_sentinel(token, _LITERAL_SENTINELS["="], "=")
        for match in _ASSIGNING_EXPANSION_RE.finditer(unmasked_eq):
            self._forget(match.group(1))
        # Double-quoted arithmetic expansions (``"$((...))"`` / ``"$[...]"``) and complex parameter
        # subscripts/slices (``${a[expr]}``, ``${x:offset:len}``) evaluate arithmetic expressions
        # that can mutate arbitrary variables directly or indirectly; preserve bindings only when
        # every arithmetic expression is proven read-only and free of indirect evaluation (#2497 F11/F19).
        arith_bodies = _extract_quoted_arith_bodies(token)
        if arith_bodies is None or any(not _is_pure_arith_expr(expr, self._lookup) for expr in arith_bodies):
            self._opaque()
        assigned_in_brace: set[str] = set()
        brace_exprs = _extract_brace_arith_exprs(token, assigned_names=assigned_in_brace)
        for name in assigned_in_brace:
            self._forget(name)
        if brace_exprs is None or any(not _is_pure_arith_expr(expr, self._lookup) for expr in brace_exprs):
            self._opaque()
        # A quoted command string may contain spaces. Other uses of such a
        # binding are undecidable because unquoted expansion may word-split.
        lookup = (
            self._lookup
            if eval_arg
            else lambda name: (
                value if (value := self._lookup(name)) is not None and not _WHITESPACE_RE.search(value) else None
            )
        )
        return _expand_word(token, lookup)

    # -- scope tracking ------------------------------------------------------

    def _operator(
        self,
        op: str,
        *,
        is_arith_open: bool = False,
        last_raw: str = "",
        subst_has_cmd: bool = False,
    ) -> None:
        top = self.frames[-1] if self.frames else ""
        if op not in ("(", ")"):
            self.after_subst_has_cmd = None
        if op == "(":
            self.after_subst_has_cmd = None
            # Optional POSIX ``case`` pattern opener ``(pat)`` only directly after ``in``/``;;``/newline.
            if top == "case:pattern" and not is_arith_open and last_raw in ("", "in"):
                self.frames[-1] = "case:pattern_paren"
                return
            self.paren_serial += 1
            in_arith_group = top.startswith("arith:") and not last_raw.endswith("$")
            if is_arith_open or in_arith_group:
                kind = "arith"
            elif last_raw.endswith("$"):
                kind = "subst"
                self.subst_has_cmd.append(subst_has_cmd)
            else:
                kind = "paren"
            self.frames.append(f"{kind}:{self.paren_serial}")
        elif op == ")":
            if top.startswith(("paren:", "subst:", "arith:")):
                popped = self.frames.pop()
                if popped.startswith("subst:"):
                    self.after_subst_has_cmd = self.subst_has_cmd.pop() if self.subst_has_cmd else False
                else:
                    self.after_subst_has_cmd = None
            elif top in ("case:pattern", "case:pattern_paren"):
                self.frames[-1] = "case:body"
                self.after_subst_has_cmd = None
            else:
                self.poisoned = True
                self.after_subst_has_cmd = None
        elif op in _CASE_TERMINATORS:
            if top == "case:body":
                self.frames[-1] = "case:pattern"
            elif top.startswith("case:"):
                self.frames[-1] = "case:body"
                self.poisoned = True
        elif (top == "case:selector" and op != "\n") or (
            top in ("case:pattern", "case:pattern_paren") and op not in ("|", "\n")
        ):
            self.frames[-1] = "case:body"
            self.poisoned = True
        elif (top == "loop:var" and op == ";") or (top == "loop:list" and op in (";", "\n")):
            self.frames[-1] = "loop:expect_do"
        elif top in ("loop:var", "loop:list", "loop:expect_do") and op != "\n":
            self.frames[-1] = "compound"
            self.poisoned = True

    def _strip_reserved(self, tokens: list[str]) -> tuple[list[str], str]:
        """Drop leading reserved words (tracking scope); return rest + loop/case header."""
        header = ""
        self.timed = False
        self.negated = False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "!":
                self.negated = True
            if tok in _COMPOUND_OPENERS:
                if tok == "case":
                    self.frames.append("case:selector")
                elif tok in ("for", "select"):
                    self.frames.append("loop:var")
                else:
                    self.frames.append("compound")
                if tok in ("for", "select", "case"):
                    header = tok
                    if tok == "select":
                        self._forget("REPLY")
                    i += 1
                    break
            elif tok == "do":
                if self.frames and self.frames[-1].startswith("loop:"):
                    self.frames[-1] = "compound"
            elif tok in _COMPOUND_CLOSERS:
                if self.frames and (
                    self.frames[-1].startswith("case:") if tok == "esac" else self.frames[-1] == "compound"
                ):
                    self.frames.pop()
                else:
                    self.poisoned = True
            elif tok == "function":
                i += 1  # its name
            elif _strip_quote_marker(tok) == "time":
                # Bash reads ``time [-p] [--] command``: at most one of each. Keep ``"time"`` and
                # ``\time`` routed through the same refusal path when followed by a builtin or
                # assignment (``_timed_refusal``), and leave it as the executable when another
                # option follows so ``_command_walk`` checks its flags.
                j = i + 1
                for option in ("-p", "--"):
                    if j < len(tokens) and _strip_quote_marker(tokens[j]) == option:
                        j += 1
                if j < len(tokens) and _strip_quote_marker(tokens[j]).startswith("-"):
                    break
                self.timed = True
                i = j - 1
            elif tok not in _COMPOUND_PREFIXES:
                break
            i += 1
        return tokens[i:], header

    # -- segments ------------------------------------------------------------

    def _segment(
        self,
        tokens: list[str],
        prev_op: str,
        next_op: str,
        *,
        next_is_arith_subst: bool = False,
    ) -> list[ShellWord]:
        was_after_subst_has_cmd = self.after_subst_has_cmd
        self.after_subst_has_cmd = None
        self.segment_has_cmd = False
        pre_top = self.frames[-1] if self.frames else ""
        # When a substitution closed before any command word (e.g. ``< "$(echo /dev/null)/sub" tee f``
        # or ``X=a$(echo 1)b tee f``), a leading attached suffix token belongs to that redirect/assignment
        # word rather than the command word: expand it for side effects, then drop it before parsing the
        # real command that follows (#2497 F21).
        if was_after_subst_has_cmd is False and tokens and tokens[0].startswith(_SUBST_SUFFIX_MARKER):
            self._expand(tokens[0])
            tokens = tokens[1:]
        tokens = [_strip_quote_marker(tok, markers=frozenset({_SUBST_SUFFIX_MARKER})) for tok in tokens]
        if not tokens:
            self.uv_dir_bound = self._bound("UV_WORKING_DIR")
            self.uv_env_file_bound = self._bound("UV_ENV_FILE")
            self.refusal = None
            return []
        # Classify active non-command grammar phases BEFORE stripping reserved words so literal
        # ``do``/``done``/``for``/``if`` inside ``for``/``select`` lists and quoted/alternated
        # ``esac`` or keyword patterns inside ``case`` are kept as data (#2497 F14).
        skip_reserved = (
            pre_top.startswith("arith:")
            or pre_top in ("loop:list", "case:selector", "case:pattern_paren")
            or (pre_top == "case:pattern" and not (tokens and tokens[0] == "esac" and prev_op != "|" and next_op != ")"))
            or (pre_top == "loop:var" and bool(tokens) and tokens[0] == "in")
        )
        if skip_reserved:
            self.timed = False
            self.negated = False
            body, header = tokens, ""
        else:
            body, header = self._strip_reserved(tokens)
        self.uv_dir_bound = self._bound("UV_WORKING_DIR")
        # ``UV_ENV_FILE`` names a dotenv file a nested uv reads ``UV_WORKING_DIR`` from.
        self.uv_env_file_bound = self._bound("UV_ENV_FILE")
        self.refusal = None
        if not body:
            return []
        top_level = not self.frames and not self.poisoned and not self.negated
        unconditional = top_level and prev_op in _STATEMENT_START and next_op in _STATEMENT_END
        # ``a && S=x && b``: every later element of this ``&&`` chain runs only after S=x ran.
        chained = top_level and prev_op == "&&" and next_op == "&&"

        # Separate non-redirect argv indices first so interleaved redirections (``> /dev/null S=x``,
        # ``command > /dev/null -p export S=x``) can never mask assignments or commands (#2497).
        argv_indices: list[int] = []
        i = 0
        while i < len(body):
            if body[i] in _REDIRECT_OPS:
                i += 2
            else:
                argv_indices.append(i)
                i += 1
        argv_raw = [body[idx] for idx in argv_indices]
        has_redirects = len(argv_indices) != len(body)

        top_frame = self.frames[-1] if self.frames else ""
        in_arith = top_frame.startswith("arith:")
        in_case_header = False
        if top_frame == "case:selector":
            in_case_header = True
            search_in = argv_raw[1:] if header == "case" else argv_raw
            if "in" in search_in:
                self.frames[-1] = "case:pattern"
                top_frame = "case:pattern"
                after_in = search_in[search_in.index("in") + 1 :]
                if after_in == ["esac"] and next_op != ")":
                    self.frames.pop()
                    top_frame = self.frames[-1] if self.frames else ""
                    if has_redirects:
                        # ``case x in esac > out`` has real redirects on the closed compound command.
                        in_case_header = False
                        for idx in argv_indices:
                            self._expand(body[idx])
                        argv_set = set(argv_indices)
                        body = [tok for idx, tok in enumerate(body) if idx not in argv_set]
                        argv_indices = []
                        argv_raw = []
        elif top_frame in ("case:pattern", "case:pattern_paren"):
            in_case_header = True

        in_loop_header = False
        if header in ("for", "select"):
            in_loop_header = True
            if "in" in argv_raw[1:] and self.frames and self.frames[-1] == "loop:var":
                self.frames[-1] = "loop:list"
                top_frame = "loop:list"
        elif top_frame == "loop:var" and argv_raw and argv_raw[0] == "in":
            in_loop_header = True
            self.frames[-1] = "loop:list"
            top_frame = "loop:list"
        elif top_frame == "loop:list":
            in_loop_header = True

        # Non-command syntax (arithmetic spans, case selectors/patterns, and for/select headers)
        # still runs expansion and side-effect checks, but emits no command segment so
        # comparison operators or writer-named words never reach the write/cwd/Git scanners (#2497).
        is_non_command = not self.timed and (
            in_arith or ((in_loop_header or in_case_header) and not has_redirects)
        )
        if is_non_command:
            for tok in body:
                self._expand(tok)
            if header in ("for", "select"):
                self._forget_leading_names(argv_raw[:1])
            if in_arith:
                unmasked_body = [_unmask(tok) for tok in body]
                # A bare trailing ``$`` before a positively matched nested ``$((...))`` (with no
                # identifier character immediately preceding ``$``) is the nested arithmetic opener,
                # not an invalid operand; the inner arithmetic segment is checked separately (#2497 F11).
                if next_is_arith_subst and unmasked_body and unmasked_body[-1].endswith("$"):
                    last = unmasked_body[-1]
                    if len(last) == 1 or not (last[-2].isalnum() or last[-2] == "_"):
                        stripped = last[:-1]
                        if stripped:
                            unmasked_body[-1] = stripped
                        else:
                            unmasked_body.pop()
                # Bash arithmetic recursively evaluates variable operands; preserve bindings only
                # when the expression and all its operands are proven read-only (#2497 F19).
                if not _is_pure_arith_tokens(unmasked_body, self._lookup):
                    self._opaque()
            return []
        # A word tail immediately after a closed ``$(...)`` / ``$((...))`` belongs to the enclosing
        # command's argument list ONLY when that command already had a real non-wrapper, non-dynamic
        # command word before the substitution opened (#2497 F21).
        if was_after_subst_has_cmd is True and not self.timed:
            self.segment_has_cmd = True
            words = [self._expand(tok) for tok in body]
            for tok in argv_raw:
                if _ASSIGN_RE.match(tok):
                    self._assign(tok, unconditional=False, chained=False)
            if not has_redirects:
                return []
            argv_set = set(argv_indices)
            return [word for idx, word in enumerate(words) if idx not in argv_set]

        lead = 0
        while lead < len(argv_raw) and _ASSIGN_RE.match(argv_raw[lead]):
            lead += 1
        if lead == len(argv_raw):
            if not has_redirects:
                if self.timed:
                    # ``time X=1`` binds X only when ``time`` is the keyword, not the executable.
                    self.refusal = str(body[0])
                # Pure assignment statement: bash assigns left to right.
                words = []
                for tok in body:
                    words.append(self._expand(tok))
                    self._assign(tok, unconditional=unconditional and not self.timed, chained=chained and not self.timed)
                if self.timed:
                    self._opaque()
                return words
            # Pure assignment with redirections (e.g. ``> /dev/null S=<primary>``): expand all
            # words (preserving redirect targets) and invalidate every assigned name because a
            # redirect can fail or hide a reassignment.
            words = [self._expand(tok) for tok in body]
            if self.timed:
                self.refusal = _timed_refusal(words)
                self._opaque()
            for tok in argv_raw:
                self._assign(tok, unconditional=False, chained=False)
            return words

        # Determine whether this simple command already has a real, non-wrapper, non-dynamic command
        # word before any trailing ``$(`` / ``$((`` substitution (#2497 F21).
        if not self.timed:
            last_is_argv = bool(argv_indices) and argv_indices[-1] == len(body) - 1
            has_complete_cmd = (lead < len(argv_raw) - 1) if (next_op == "(" and last_is_argv) else (lead < len(argv_raw))
            if has_complete_cmd:
                cmd_tok = _strip_quote_marker(argv_raw[lead])
                cmd_base = "." if cmd_tok == "." else Path(cmd_tok).name
                if (
                    not _is_dynamic_word(cmd_tok)
                    and cmd_tok not in _COMMAND_WRAPPERS
                    and cmd_base not in _COMMAND_WRAPPERS
                    and cmd_tok not in _OPAQUE_ASSIGNERS
                    and cmd_tok not in _OPAQUE_DECLARATIONS
                    and cmd_tok != "export"
                ):
                    self.segment_has_cmd = True

        # Expansion sees the state from before this command's own effects.
        cmd_for_eval, cmd_argv_idx = _command_word(argv_raw)
        eval_cmd_body_idx = argv_indices[cmd_argv_idx] if cmd_argv_idx < len(argv_indices) else len(body)
        argv_index_set = set(argv_indices)
        words = [
            self._expand(tok, eval_arg=cmd_for_eval == "eval" and idx > eval_cmd_body_idx and idx in argv_index_set)
            for idx, tok in enumerate(body)
        ]
        if self.timed:
            self.refusal = _timed_refusal(words)
        if header in ("for", "select"):
            self._forget_leading_names(argv_raw[:1])
        for tok in argv_raw[:lead]:  # ``S=x cmd``: cmd's environment, never a binding
            self._forget(_ASSIGN_RE.match(tok).group(1))
        if any(frame.startswith(("paren:", "subst:", "arith:")) for frame in self.frames):
            self._forget_leading_names(argv_raw[lead:])
        can_bind = lead == 0 and not has_redirects
        self._command_effects(
            argv_raw[lead:],
            [words[idx] for idx in argv_indices[lead:]],
            unconditional=unconditional and can_bind,
            chained=chained and can_bind,
        )
        return words

    def _command_effects(
        self,
        argv_raw: list[str],
        argv_words: list[ShellWord],
        *,
        unconditional: bool,
        chained: bool,
    ) -> None:
        """Apply a command's variable side-effects on redirect-free, prefix-free argv (#2497).

        Fails closed (``_opaque()``) on every command wrapper, every ``readonly``/``declare``/
        ``typeset``/``local``, every opaque builtin, and every dynamic command word that does not
        resolve to a known plain executable path containing ``/`` whose basename is not a wrapper.
        """
        if not argv_raw:
            return
        if self.timed:
            self._opaque()
            return
        raw_cmd, word_cmd = _strip_quote_marker(argv_raw[0]), argv_words[0]
        args = [_strip_quote_marker(tok) for tok in argv_raw[1:]]
        if _is_dynamic_word(raw_cmd):
            resolved_name = Path(word_cmd).name
            if (
                word_cmd.unresolved_at is not None
                or "/" not in word_cmd
                or not resolved_name
                or not _PLAIN_EXEC_PATH_RE.fullmatch(word_cmd)
                or resolved_name in _COMMAND_WRAPPERS
            ):
                self._opaque()
            return
        basename = "." if raw_cmd == "." else Path(raw_cmd).name
        if (
            raw_cmd in _COMMAND_WRAPPERS
            or basename in _COMMAND_WRAPPERS
            or Path(word_cmd).name in _COMMAND_WRAPPERS
        ):
            self._opaque()
            return
        if "/" in raw_cmd:
            return
        for implicit_name in _IMPLICIT_DESTINATIONS.get(raw_cmd, ()):
            self._forget(implicit_name)
        if raw_cmd in _OPAQUE_ASSIGNERS or raw_cmd in _OPAQUE_DECLARATIONS:
            self._opaque()
        elif raw_cmd == "let":
            # Apply the shared arithmetic purity checker to ``let`` operands (#2497 F20).
            let_args = args[1:] if args and args[0] == "--" else args
            if any(not _is_pure_arith_expr(_unmask(tok), self._lookup) for tok in let_args):
                self._opaque()
        elif raw_cmd == "export":
            self._export(args, unconditional=unconditional, chained=chained)
        elif raw_cmd == "[[":
            if "=~" in args:
                self._forget("BASH_REMATCH")
            for idx, tok in enumerate(args):
                if tok == "-v":
                    if idx + 1 < len(args) and "[" in _unmask(args[idx + 1]):
                        self._opaque()
                        break
                elif tok in _COND_ARITH_OPS:
                    lhs = _unmask(args[idx - 1]) if idx > 0 else ""
                    rhs = _unmask(args[idx + 1]) if idx + 1 < len(args) else ""
                    if not (lhs and rhs and _is_pure_arith_expr(lhs, self._lookup) and _is_pure_arith_expr(rhs, self._lookup)):
                        self._opaque()
                        break
        elif raw_cmd == "printf":
            # Only ``printf -v VAR ...`` (or a dynamic/tilde option word) writes a shell variable.
            if args and (
                _is_dynamic_word(args[0]) or (args[0].startswith("-") and args[0] != "--")
            ):
                self._opaque()
        elif raw_cmd in _CLOBBERERS:
            if any(_is_dynamic_word(tok) for tok in args):
                self._opaque()
                return
            for tok in args:
                unmasked = _unmask(tok)
                if unmasked.startswith("-"):
                    if unmasked.startswith(("-a", "-p", "-v")) and len(unmasked) > 2:
                        for match in _IDENT_RE.finditer(unmasked[2:]):
                            self._forget(match.group(0))
                    continue
                for match in _IDENT_RE.finditer(unmasked):
                    self._forget(match.group(0))

    def _export(self, args: list[str], *, unconditional: bool, chained: bool) -> None:
        """Apply plain ``export NAME=value`` operands; fail closed on options or computed forms.

        Bash expands every ``export`` operand before mutating any variable, so all RHS values
        are expanded against the pre-``export`` state before any binding is committed (#2497).
        """
        planned: list[tuple[str, str, Optional[ShellWord]]] = []  # noqa: UP045
        for tok in args:
            if tok.startswith("-"):
                self._opaque()
                return
            match = _ASSIGN_RE.match(tok)
            if match:
                rhs = tok[match.end() :]
                expanded = None if ":~" in rhs else self._expand(rhs)
                planned.append(("assign", tok, expanded))
                continue
            if _IDENT_RE.fullmatch(tok):
                planned.append(("forget", tok, None))
                continue
            self._opaque()
            return
        for kind, tok, expanded in planned:
            if kind == "assign":
                self._assign(tok, unconditional=unconditional, chained=chained, pre_expanded=expanded)
            else:
                self._forget(tok)

    def run(self) -> list[ShellSegment]:
        segments: list[ShellSegment] = []
        current: list[str] = []
        prev_op = ""
        for idx, tok in enumerate([*self.tokens, ";"]):
            if tok not in _CONTROL_OPS:
                current.append(tok)
                continue
            last_raw = current[-1] if current else ""
            next_is_arith_subst = tok == "(" and (idx + 1) in self.arith_openers and last_raw.endswith("$")
            subst_has_cmd = False
            if current:
                # Reserved words and compound frames can defer or repeat this command.
                simple_command = not self.frames and not self.poisoned
                words = self._segment(current, prev_op, tok, next_is_arith_subst=next_is_arith_subst)
                subst_has_cmd = self.segment_has_cmd
                if words:
                    scope = tuple(
                        int(frame.split(":", 1)[1])
                        for frame in self.frames
                        if frame.startswith(("paren:", "subst:", "arith:"))
                    )
                    segments.append(
                        ShellSegment(
                            words,
                            scope,
                            prev_op,
                            tok,
                            self.uv_dir_bound,
                            self.uv_env_file_bound,
                            self.refusal,
                            simple_command=simple_command and not self.frames and len(words) == len(current),
                        )
                    )
                current = []
            elif tok == "\n" and prev_op in _CONTINUING_OPS:
                continue
            self._operator(
                tok,
                is_arith_open=idx in self.arith_openers,
                last_raw=last_raw,
                subst_has_cmd=subst_has_cmd,
            )
            # A compound command or subshell opened inside the chain is one element of it:
            # only an operator back at the top level ends the chain.
            if self.poisoned or (not self.frames and tok not in _CHAIN_OPS and tok not in ("(", ")")):
                self._end_chain()
            if not self.frames:
                if tok == "&":
                    for name in self.list_bound:
                        self._forget(name)
                    self.list_bound.clear()
                elif tok in (";", "\n"):
                    self.list_bound.clear()
            prev_op = tok
        return segments


def _expanded_segments(command: str, *, inherit: bool = True) -> list[ShellSegment]:
    """Per-command segments of expanded words, in command order.

    Variable values come only from the command itself — earlier unconditional
    top-level literal assignments — plus ``$HOME``/``~``, ``$TMPDIR`` and
    ``$LU_TASK_SCRATCH`` from the environment while nothing in the command
    touches them and ``inherit`` says the hook's own shell runs it. Words whose value is unknown
    carry ``unresolved_at``; ``_bash_path_decision`` blocks those.
    """
    tokens = _tokenize(command)
    first = _Expander(tokens, inherit=inherit)
    first.run()
    return _Expander(tokens, first=first, inherit=inherit).run()


def _redirect_targets(tokens: list[str]) -> list[str]:
    """Files opened for writing by shell redirections."""
    targets: list[str] = []
    for i, tok in enumerate(tokens):
        if isinstance(tok, ShellWord) and tok.shell_redirect and tok in _FILE_REDIRECTS and i + 1 < len(tokens):
            dest = tokens[i + 1]
            # ``>&1`` duplicates a descriptor; ``>&-`` closes it. Ordinary
            # ``> 123`` writes a file named 123, so only ``>&`` gets this rule.
            if tok == ">&" and (dest.isdigit() or dest == "-"):
                continue
            if tok != ">&" and dest.startswith("&"):
                continue
            # The null device discards output; it cannot dirty a checkout.
            if dest == "/dev/null":
                continue
            targets.append(dest)
    return targets


def _without_redirects(segment: list[str]) -> list[str]:
    """Return argv while retaining the original words' quote/expansion metadata."""
    words: list[str] = []
    index = 0
    while index < len(segment):
        token = segment[index]
        if getattr(token, "shell_redirect", token in _REDIRECT_OPS):
            index += 2
        else:
            words.append(token)
            index += 1
    return words


# uv's options for ``uv run``, ``uv tool run``/``uvx`` and its global options, exactly as uv
# 0.13.1 ``--help`` lists them. Any other spelling is undecidable (`_UvLaunch.undecidable`):
# a hidden or unknown option, an abbreviation, a bundle (``-qm``), an attached value
# (``-p3.12``) or a flag given a value (``--no-sync=1``). The guard cannot tell which word uv
# runs after one of those, so it refuses the command instead of guessing.
_UV_VALUE_OPTIONS = frozenset(
    {
        "--allow-insecure-host",
        "--build-constraints",
        "--cache-dir",
        "--color",
        "--config-file",
        "--config-setting",
        "--config-settings-package",
        "--constraints",
        "--default-index",
        "--directory",
        "--env-file",
        "--exclude-newer",
        "--exclude-newer-package",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--fork-strategy",
        "--from",
        "--group",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--link-mode",
        "--no-binary-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-editable-package",
        "--no-extra",
        "--no-group",
        "--no-sources-package",
        "--only-group",
        "--overrides",
        "--package",
        "--prerelease",
        "--prerelease-package",
        "--project",
        "--python",
        "--python-platform",
        "--refresh-package",
        "--reinstall-package",
        "--resolution",
        "--torch-backend",
        "--upgrade-group",
        "--upgrade-package",
        "--with",
        "--with-editable",
        "--with-requirements",
    }
)
_UV_FLAG_OPTIONS = frozenset(
    {
        "--active",
        "--all-extras",
        "--all-groups",
        "--all-packages",
        "--compile-bytecode",
        "--exact",
        "--frozen",
        "--gui-script",
        "--help",
        "--isolated",
        "--lfs",
        "--locked",
        "--managed-python",
        "--module",
        "--no-binary",
        "--no-build",
        "--no-build-isolation",
        "--no-cache",
        "--no-config",
        "--no-default-groups",
        "--no-dev",
        "--no-editable",
        "--no-env-file",
        "--no-index",
        "--no-managed-python",
        "--no-progress",
        "--no-project",
        "--no-python-downloads",
        "--no-require-build-hashes",
        "--no-sources",
        "--no-sync",
        "--offline",
        "--only-dev",
        "--quiet",
        "--refresh",
        "--reinstall",
        "--require-build-hashes",
        "--script",
        "--system-certs",
        "--upgrade",
        "--verbose",
        "--version",
    }
)
_UV_SHORT_VALUE_OPTIONS = frozenset({"-b", "-c", "-C", "-f", "-i", "-p", "-P", "-w"})
_UV_SHORT_FLAGS = frozenset({"-h", "-m", "-n", "-q", "-s", "-U", "-v", "-V"})
# Executables that run the rest of their argv as a command. A wrapper spelled as a path
# (``/usr/bin/timeout``) still wraps; shell builtins (``command``, ``exec``) have no path.
_PATH_WRAPPERS = frozenset({"env", "nice", "nohup", "stdbuf", "sudo", "time", "timeout", "uv", "uvx"})


# A pathname pattern (``*``, ``?``, ``[...]``) or a brace expansion (``{a,b}``, ``{1..3}``).
_PATTERN_RE = re.compile(r"[*?]|\[[^\]]*\]|\{[^}]*(?:,|\.\.)[^}]*\}")
# A raw (unexpanded) command word whose name the expansion decides (including ANSI-C ``$'...'``).
_DYNAMIC_NAME_RE = re.compile(rf"[$`*?{_ANSI_C_OPENER}]|\[[^\]]*\]|\{{[^}}]*(?:,|\.\.)[^}}]*\}}")


def _unclassifiable(word: str) -> bool:
    """Whether the guard cannot tell which arguments ``word`` becomes after a wrapper.

    That is an unknown expansion (unquoted, it may split into options, bindings or the
    command), an empty word (an unquoted empty expansion is removed, shifting the next word
    into its place), a pathname or brace pattern (it may become several words), or a lone
    ``-`` (``env -`` clears the environment).
    """
    return (
        getattr(word, "unresolved_at", None) is not None
        or not word
        or word == "-"
        or _PATTERN_RE.search(word) is not None
    )


class _UvLaunch(NamedTuple):
    """What ``uv run``, ``uv tool run`` or ``uvx`` runs.

    ``index`` is the wrapped command, or ``len(segment)`` when there is none. ``module`` is set
    by ``-m``/``--module``: uv then runs ``python -m <target>``. ``directory`` is the last
    ``--directory`` value, the directory uv changes to before it runs the command.
    ``env_file`` is set by ``--env-file``: the command inherits an environment the guard
    cannot read. ``undecidable`` is set at the first word the guard cannot classify.
    """

    index: int
    module: bool
    directory: Optional[str]  # noqa: UP045 - Python 3.9 parser
    env_file: bool = False
    undecidable: bool = False


def _uv_launch(segment: list[str], i: int) -> _UvLaunch | None:
    """Parse the uv launcher at ``segment[i]``; None when it is a uv command that runs nothing."""
    name = Path(segment[i]).name
    if name not in {"uv", "uvx"}:
        return None
    stage = "run" if name == "uvx" else "uv"
    module = env_file = False
    directory: str | None = None
    i += 1
    while i < len(segment):
        tok = segment[i]
        if _unclassifiable(tok):
            return _UvLaunch(i, module, directory, env_file, undecidable=True)
        if tok == "--":
            if stage != "run":
                return _UvLaunch(i, module, directory, env_file, undecidable=True)
            i += 1
            break
        if tok.startswith("--"):
            option, eq, _ = tok.partition("=")
            if option in _UV_VALUE_OPTIONS:
                if eq:
                    value: str | None = tok[len(option) + 1 :]
                else:
                    i += 1
                    value = segment[i] if i < len(segment) else None
                    if value is not None and _unclassifiable(value):
                        return _UvLaunch(i, module, directory, env_file, undecidable=True)
                if option == "--directory":
                    directory = value
                env_file = env_file or option == "--env-file"
            elif option in _UV_FLAG_OPTIONS and not eq:
                module = module or option == "--module"
            else:
                return _UvLaunch(i, module, directory, env_file, undecidable=True)
            i += 1
            continue
        if tok.startswith("-"):
            if tok in _UV_SHORT_VALUE_OPTIONS:
                i += 1
                if i < len(segment) and _unclassifiable(segment[i]):
                    return _UvLaunch(i, module, directory, env_file, undecidable=True)
            elif tok in _UV_SHORT_FLAGS:
                module = module or tok == "-m"
            else:
                return _UvLaunch(i, module, directory, env_file, undecidable=True)
            i += 1
            continue
        if stage == "run":
            break
        if stage == "uv" and tok in {"run", "tool"}:
            stage = "run" if tok == "run" else "tool"
        elif stage == "tool" and tok == "run":
            stage = "run"
        else:
            return None  # another uv command, which runs no command of the agent's
        i += 1
    if stage != "run":
        return None
    return _UvLaunch(min(i, len(segment)), module, directory, env_file)


# The only options the guard reads on each wrapper, spelled exactly: each spelling maps to its
# meaning and whether its value is the next word. A long option that takes a value also takes
# ``--name=VALUE``; stdbuf also takes its mode attached (``-oL``). Every other option is
# undecidable and refused: ``env -S``/``-a``/``--argv0``, ``exec -a``/``-c``/``-l``,
# ``time -f``, a bundle such as ``-iu`` or ``-pf``, an abbreviated long option, and anything
# else. Their exact semantics are not modelled, so they cannot hide a command or a binding.
_WRAPPER_OPTIONS: dict[str, dict[str, tuple[str, bool]]] = {
    "env": {
        "-i": ("ignore-environment", False),
        "--ignore-environment": ("ignore-environment", False),
        "-0": ("null", False),
        "--null": ("null", False),
        "-u": ("unset", True),
        "--unset": ("unset", True),
        "-C": ("chdir", True),
        "--chdir": ("chdir", True),
    },
    "nice": {"-n": ("adjustment", True), "--adjustment": ("adjustment", True)},
    "timeout": {
        "-s": ("signal", True),
        "--signal": ("signal", True),
        "-k": ("kill-after", True),
        "--kill-after": ("kill-after", True),
        "-v": ("verbose", False),
        "--verbose": ("verbose", False),
        "--preserve-status": ("preserve-status", False),
        "--foreground": ("foreground", False),
    },
    "stdbuf": {
        "-i": ("input", True),
        "--input": ("input", True),
        "-o": ("output", True),
        "--output": ("output", True),
        "-e": ("error", True),
        "--error": ("error", True),
    },
    "sudo": {
        "-u": ("user", True),
        "--user": ("user", True),
        "-n": ("non-interactive", False),
        "--non-interactive": ("non-interactive", False),
        "-E": ("preserve-env", False),
        "--preserve-env": ("preserve-env", False),
    },
    "time": {"-p": ("portability", False), "--portability": ("portability", False)},
    "nohup": {},
    "exec": {},  # the bash builtin; its -a, -c and -l are refused
}
# Wrappers that read ``NAME=VALUE`` operands after their options and pass them to the command.
_ASSIGNING_WRAPPERS = frozenset({"env", "sudo"})


def _wrapper_options(wrapper: str, segment: list[str], i: int) -> tuple[int, list[tuple[str, object]], bool]:
    """Read ``wrapper``'s options from ``segment[i]``.

    Returns the index after them, each option read as ``(meaning, value)`` (the value is the
    word or None) and whether an option outside `_WRAPPER_OPTIONS` made the rest undecidable.
    """
    table = _WRAPPER_OPTIONS[wrapper]
    read: list[tuple[str, object]] = []
    while i < len(segment):
        tok = segment[i]
        if _unclassifiable(tok):
            return i, read, True
        if tok == "--":
            return i + 1, read, False
        if not tok.startswith("-"):
            break
        spelling, eq, _ = tok.partition("=") if tok.startswith("--") else (tok, "", "")
        entry = table.get(spelling)
        value: object = None
        if entry is None and wrapper == "stdbuf" and not tok.startswith("--") and tok[:2] in table:
            entry, value, eq = table[tok[:2]], tok[2:], "="  # ``-oL``
        if entry is None or (eq and not entry[1]):
            return i, read, True
        meaning, takes_value = entry
        if eq:
            if value is None:
                value = tok[len(spelling) + 1 :]
            i += 1
        elif takes_value:
            value = segment[i + 1] if i + 1 < len(segment) else None
            if value is not None and _unclassifiable(value):
                return i + 1, read, True
            i += 2
        else:
            i += 1
        read.append((meaning, value))
    return min(i, len(segment)), read, False


class _CommandWalk(NamedTuple):
    """How a segment reaches its real command (`_command_walk`)."""

    index: int  # the real command, or len(segment) when there is none or it is undecidable
    launch: Optional[_UvLaunch]  # noqa: UP045 - set when the command is uv's own target
    child: bool  # an executable wrapper runs the command as a child process
    # In order: ("assign", word) for a binding the command receives, ("env", (option, value)) for an
    # env option, ("sudo", None) for sudo's environment reset, ("uv", launch) for a uv launcher.
    events: list[tuple[str, object]]
    # A wrapper word the guard cannot classify: an option outside the allowlist or an unknown
    # expansion before the command. Both guards refuse such a command.
    undecidable: Optional[str] = None  # noqa: UP045 - Python 3.9 parser


def _command_walk(segment: list[str]) -> _CommandWalk:
    """Walk a segment to its real command through assignments, redirections and wrappers.

    The launch is set only when the command is the target of ``uv run``, ``uv tool run`` or
    ``uvx`` itself, not of a wrapper uv runs. A child cannot change the shell's directory or
    variables: ``env cd x`` and ``uv run export X=1`` leave the shell as it was. The ``time``
    keyword is already gone from a segment, so a remaining ``time`` is the executable.
    ``command -v``/``-V`` only describe their operand, so no command runs.
    """
    i = 0
    launch: _UvLaunch | None = None
    child = False
    wrapped = False  # a wrapper precedes this word, so its options and expansions matter
    events: list[tuple[str, object]] = []
    prefix = True  # leading NAME=VALUE words bind for the command

    def undecidable(at: int) -> _CommandWalk:
        return _CommandWalk(len(segment), None, child, events, str(segment[at]) if at < len(segment) else "")

    while i < len(segment):
        tok = segment[i]
        if getattr(tok, "shell_redirect", tok in _REDIRECT_OPS):
            i += 2
            continue
        if prefix and _ASSIGN_RE.match(tok):
            events.append(("assign", tok))
            i += 1
            continue
        prefix = False
        if wrapped and _unclassifiable(tok):
            return undecidable(i)
        name = Path(tok).name if Path(tok).name in _PATH_WRAPPERS else tok
        if name in _PATH_WRAPPERS or name in {"builtin", "command", "exec"}:
            launch = None  # a wrapper after the launcher runs the command, not uv
            wrapped = True
        child = child or name in _PATH_WRAPPERS
        if name in {"uv", "uvx"}:
            launch = _uv_launch(segment, i)
            if launch is None:
                break
            if launch.undecidable:
                return undecidable(launch.index)
            events.append(("uv", launch))
            i = launch.index
            continue
        if name == "builtin":
            i += 1
            if i < len(segment) and segment[i].startswith("-"):
                return undecidable(i)
            continue
        if name == "command":
            i += 1
            while i < len(segment) and segment[i].startswith("-") and segment[i] != "-":
                option = segment[i]
                if option == "--":
                    i += 1
                    break
                if option in {"-v", "-V"}:
                    return _CommandWalk(len(segment), None, child, events)
                if option != "-p":
                    return undecidable(i)
                i += 1
            continue
        if name in _WRAPPER_OPTIONS:
            i, read, refused = _wrapper_options(name, segment, i + 1)
            if refused:
                return undecidable(i)
            if name == "sudo":
                events.append(("sudo", None))  # sudo resets the environment by default
            if name in {"env", "sudo"}:
                events.extend(("env", option) for option in read)
            if name == "timeout" and i < len(segment):
                if _unclassifiable(segment[i]):
                    return undecidable(i)
                i += 1  # duration
            if name in _ASSIGNING_WRAPPERS:
                while i < len(segment) and _ASSIGN_RE.match(segment[i]):
                    if _unclassifiable(segment[i]):
                        return undecidable(i)  # an unquoted value may split into a command
                    events.append(("assign", segment[i]))
                    i += 1
            continue
        break
    return _CommandWalk(min(i, len(segment)), launch, child, events)


class _UndecidableWrapper(Exception):
    """A wrapper option the guard does not model hides the command (`_command_walk`)."""


def _command_position(segment: list[str]) -> tuple[int, _UvLaunch | None, bool]:
    """`_command_walk` without its events: command index, uv launch and child flag."""
    walk = _command_walk(segment)
    return walk.index, walk.launch, walk.child


def _command_word(segment: list[str]) -> tuple[str, int]:
    """First real command word of a segment and its index, skipping wrappers.

    Skips leading ``VAR=val`` assignments and common wrappers (``sudo``,
    ``env``, ``time``, ``nohup``, ``command``, ``uv run``) so ``sudo tee x`` still reads as
    a ``tee``. A wrapper that is an executable also counts when spelled as a path
    (``/usr/bin/timeout``). The word is reduced to its basename without decoding, so an
    ANSI-C span spelled as a plain path (``$'/usr/bin/tee'``) yields ``tee``
    while the token keeps ``unresolved_at`` set; the hook entry refuses every
    unquoted ``$'`` command before this parser runs (#10633).

    ``uv run -m M`` runs ``python -m M``, so it reads as ``python`` at the index of ``M``;
    ``_command_argvs`` gives the argv uv runs. An undecidable wrapper yields no command; the
    guards refuse it on their own (`_command_walk`).
    """
    i, launch, _ = _command_position(segment)
    if i >= len(segment):
        return "", i
    if launch is not None and launch.module:
        return "python", i
    if segment[i] == ".":
        return ".", i  # the source builtin; a path's name would be empty
    return Path(segment[i]).name, i


def _command_argvs(segment: list[str]) -> list[list[str]]:
    """Every argv a segment's real command may run, program first; empty when there is none.

    One argv, the segment from its command word, except behind ``uv run``. uv runs
    ``-m M`` as ``python -m M``, and runs a ``.py`` file, a directory or a zip application
    with Python. Whether a target is a directory depends on the directory the command runs
    in, which the guard cannot always know, so a ``uv run`` target is read both ways.
    """
    i, launch, _ = _command_position(segment)
    if i >= len(segment):
        return []
    argv = list(segment[i:])
    if launch is None:
        return [argv]
    if launch.module:
        return [["python", "-m", *argv]]
    return [argv, ["python", *argv]]


# Builtins that change this shell's directory or variables. After ``time`` they run in this shell
# when ``time`` is the keyword, and not at all when it is the executable (`_timed_refusal`).
_SHELL_STATE_BUILTINS = frozenset(
    {"cd", "pushd", "popd", "set", "shopt"} | _OPAQUE_ASSIGNERS | _DECLARATION_BUILTINS | _CLOBBERERS
)


def _timed_refusal(words: list[str]) -> str | None:
    """Why the command after a removed ``time`` is undecidable, else None.

    Quotes are gone when the expander removes a leading ``time``, so the keyword (``time``)
    and the executable (``"time"``, ``\\time``) look the same, and both are read through it.
    They agree on an ordinary command, but not on a first word that expands to an option,
    to nothing, to unknown text or to a pattern (the executable reads it as an option or
    skips it), nor on a builtin that changes this shell or a statement of bindings only (the
    keyword runs them here; the executable cannot run them). Each of those is refused.
    """
    argv = _without_redirects(words)
    if not argv:
        return None
    first = argv[0]
    if _unclassifiable(first) or first.startswith("-"):
        return str(first)
    walk = _command_walk(argv)
    if walk.undecidable is not None:
        return walk.undecidable
    if walk.index >= len(argv):
        return str(first)  # ``time >f X=1``: only bindings, which only the keyword makes here
    if _unclassifiable(argv[walk.index]):
        return str(argv[walk.index])  # ``time X=1 $EMPTY tee f``
    cmd, _ = _command_word(argv)
    return cmd if cmd in _SHELL_STATE_BUILTINS else None


def _inplace_edit_targets(segment: list[str], cmd_index: int) -> list[str]:
    """File operands of an in-place ``sed -i`` / ``perl -i`` invocation.

    Only fires when an in-place flag is present. The editor's *script* is
    excluded so it is never mistaken for a file path: with an explicit
    ``-e``/``-f`` script every positional is a file; otherwise the first
    positional is the script and the rest are files.
    """
    args = segment[cmd_index + 1 :]
    has_inplace = False
    has_explicit_script = False
    files: list[str] = []
    skip_next = False
    first_positional_seen = False

    for tok in args:
        if skip_next:
            skip_next = False
            has_explicit_script = True  # value of -e/-f was the script, not a file
            continue
        if tok.startswith("--"):
            long = tok[2:]
            if long.startswith("in-place"):  # --in-place / --in-place=.bak
                has_inplace = True
            if long in ("expression", "file"):
                skip_next = True
            continue
        if tok.startswith("-") and len(tok) > 1:
            # Short-flag cluster (``-i``, ``-i.bak``, ``-Ei``, perl ``-pi``).
            # Among sed/perl short switches only ``-i`` carries an ``i``.
            if "i" in tok[1:]:
                has_inplace = True
            if tok in ("-e", "-f"):
                skip_next = True
            continue
        # BSD sed's ``-i ''`` has an empty backup suffix. It is neither a
        # script nor a file, and must not consume the real inline script.
        if tok == "":
            continue
        # Positional token.
        if not has_explicit_script and not first_positional_seen:
            first_positional_seen = True  # inline script (no -e); never a file
            continue
        files.append(tok)

    return files if has_inplace else []


_DESTINATION_WRITERS = frozenset({"cp", "mv", "install", "ln", "rsync"})
# GNU getopt operands: an option's value is never a source or destination.
# Keep the short options per command; a value can follow a cluster (-at DIR)
# or be attached to its final option (-atDIR). Long options accept =VALUE.
_VALUE_OPTIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "cp": (frozenset("St"), frozenset({"suffix", "target-directory"})),
    "mv": (frozenset("St"), frozenset({"suffix", "target-directory"})),
    "ln": (frozenset("St"), frozenset({"suffix", "target-directory"})),
    "install": (
        frozenset("gmoSt"),
        frozenset({"group", "mode", "owner", "suffix", "target-directory", "strip-program"}),
    ),
    "rsync": (
        frozenset("e"),
        frozenset(
            {
                "rsh",
                "exclude",
                "include",
                "filter",
                "files-from",
                "exclude-from",
                "include-from",
                "chmod",
                "backup-dir",
                "temp-dir",
                "partial-dir",
                "log-file",
                "write-batch",
                "only-write-batch",
                "out-format",
                "bwlimit",
                "port",
                "address",
                "iconv",
                "usermap",
                "groupmap",
                "sockopts",
                "rsync-path",
            }
        ),
    ),
    "rm": (frozenset(), frozenset()),
    "unlink": (frozenset(), frozenset()),
    "rmdir": (frozenset(), frozenset()),
    "shred": (frozenset("ns"), frozenset({"iterations", "size"})),
    "chmod": (frozenset(), frozenset({"reference"})),
    "chown": (frozenset(), frozenset({"reference", "from"})),
    "touch": (frozenset("drt"), frozenset({"date", "reference", "time"})),
    "git-archive": (frozenset("o"), frozenset({"output"})),
}

# Only these option values name additional write destinations. cp/mv --backup
# takes a control word, and --suffix takes a filename suffix; their output is
# still under the already-classified destination. rsync --compare-dest and
# --link-dest are read inputs, not write locations.
_PATH_WRITING_OPTIONS: dict[str, frozenset[str]] = {
    "rsync": frozenset({"backup-dir", "log-file", "write-batch", "only-write-batch", "partial-dir", "temp-dir"}),
    "git-archive": frozenset({"o", "output"}),
}

# Commands without a complete source/destination grammar are intentionally
# conservative. Adding a writer here covers future output options as well as
# current ones, without maintaining another table of flags.
_LONG_TAIL_WRITERS = frozenset(
    {
        "curl",
        "wget",
        "sort",
        "sqlite3",
        "tar",
        "unzip",
        "patch",
        "tee",
        "truncate",
        "split",
        "csplit",
        "ffmpeg",
        "convert",
    }
)


# Short options that consume a value. True means the value may name a write
# location; False means it is an input or a non-path control value. Positional
# inputs remain conservatively classified by the long-tail rule above.
_LONG_TAIL_SHORT_VALUES: dict[str, dict[str, bool]] = {
    "curl": {**dict.fromkeys("oDc", True), **dict.fromkeys("KT", False)},
    "wget": dict.fromkeys("OoaP", True),
    "sort": {**dict.fromkeys("oT", True), **dict.fromkeys("kt", False)},
    "tar": dict.fromkeys("fC", True),
    "unzip": {"d": True},
    "patch": {**dict.fromkeys("orBd", True), "i": False},
    "split": dict.fromkeys("aCbln", False),
}
_LONG_TAIL_LONG_VALUES: dict[str, dict[str, bool]] = {
    "curl": {
        "output": True,
        "output-dir": True,
        "dump-header": True,
        "cookie-jar": True,
        "config": False,
        "upload-file": False,
    },
    "wget": {"output-document": True, "output-file": True, "append-output": True, "directory-prefix": True},
    "sort": {"output": True, "temporary-directory": True, "key": False, "field-separator": False},
    "tar": {"file": True, "directory": True},
    "unzip": {"directory": True},
    "patch": {"output": True, "reject-file": True, "prefix": True, "directory": True, "input": False},
}


# tar options proven not to write in list mode: verbosity and decompression filters.
# Any other option keeps the conservative long-tail classification.
_TAR_LIST_SHORT = frozenset("vzjJZ")
_TAR_LIST_LONG = frozenset(
    {"verbose", "gzip", "gunzip", "ungzip", "bzip2", "xz", "lzma", "lzip", "lzop", "zstd", "compress", "uncompress"}
)
# Bash brace, pathname and extended-glob syntax: such a word can expand into other words,
# including options outside the allowlist (``{--checkpoint=1,x}``, ``*``). Quoted or not,
# a word holding one is not proven literal.
_TAR_EXPANDABLE = frozenset("*?[]{}()")


def _tar_lists_only(args: list[str]) -> bool:
    """Whether tar only lists an archive (``-t``/``--list``), which reads ``-f`` and writes nothing.

    tar takes a dash-less first word as bundled options (``tar tzf a.tgz``),
    each value-taking letter consuming the next word. Positional words in list
    mode are member names, not paths. Every word must be provably literal: an
    expansion, brace or glob syntax, or any option outside the list-mode
    allowlist is not proven read-only.
    """
    if any(
        getattr(arg, "unresolved_at", None) is not None
        or not _TAR_EXPANDABLE.isdisjoint(str(arg))
        or not _TAR_EXPANDABLE.isdisjoint(str(getattr(arg, "raw", "")))
        for arg in args
    ):
        return False
    words = [str(arg) for arg in args]
    listed = False
    i = 0
    if words and not words[0].startswith("-"):
        if not words[0].isascii() or not words[0].isalpha():
            return False
        i = 1
        for flag in words[0]:
            if flag == "f":
                i += 1
            elif flag == "t":
                listed = True
            elif flag not in _TAR_LIST_SHORT:
                return False
    while i < len(words):
        arg = words[i]
        i += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            name, sep, _ = arg[2:].partition("=")
            if name == "file":
                i += 0 if sep else 1
            elif name == "list" and not sep:
                listed = True
            elif name not in _TAR_LIST_LONG or sep:
                return False
        elif arg.startswith("-") and arg != "-":
            for offset, flag in enumerate(arg[1:], 1):
                if flag == "f":
                    i += 0 if offset + 1 < len(arg) else 1
                    break
                if flag == "t":
                    listed = True
                elif flag not in _TAR_LIST_SHORT:
                    return False
    return listed


def _long_tail_targets(args: list[str], command: str) -> list[str]:
    """Path-like argv words, including values attached to options and dot commands."""
    targets: list[str] = []
    short_values = _LONG_TAIL_SHORT_VALUES.get(command, {})
    long_values = _LONG_TAIL_LONG_VALUES.get(command, {})
    i = 0
    options_done = False
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            options_done = True
            continue
        words: list[str] = []
        if not options_done and arg.startswith("--"):
            name, sep, attached = str(arg[2:]).partition("=")
            if sep:
                value = arg.tail(len(name) + 3) if isinstance(arg, ShellWord) else attached
                if long_values.get(name, False):
                    words.append(value)
            elif name in long_values and i < len(args):
                value = args[i]
                i += 1
                if long_values[name]:
                    words.append(value)
        elif not options_done and arg.startswith("-") and arg != "-":
            for offset, flag in enumerate(arg[1:], 1):
                if flag not in short_values:
                    continue
                if offset + 1 < len(arg):
                    value = arg.tail(offset + 1) if isinstance(arg, ShellWord) else arg[offset + 1 :]
                elif i < len(args):
                    value = args[i]
                    i += 1
                else:
                    break
                if short_values[flag]:
                    words.append(value)
                break
        elif command not in {"curl", "wget"}:
            words.append(arg)
        # Absolute embedded values and SQLite dot commands.
        for word in tuple(words):
            for match in re.finditer(r"(?:^|[ \t\n]|=|-[A-Za-z]+)(/[^ \t\n]+)", word):
                words.append(
                    ShellWord(match.group(1), getattr(word, "unresolved_at", None), getattr(word, "raw", word))
                )
            if any(char in " \t\n" for char in word):
                words.extend(
                    ShellWord(part, getattr(word, "unresolved_at", None))
                    for part in re.split(r"[ \t\n]+", str(word))
                    if part
                )
        targets.extend(word for word in words if word and not str(word).startswith("-") and "://" not in word)
    return list(dict.fromkeys(targets))


def _has_short_option(args: list[str], command: str, flag: str) -> bool:
    """Find a short flag before a value ends its option cluster."""
    value_options = _LONG_TAIL_SHORT_VALUES.get(command, {})
    for arg in args:
        if arg == "--":
            break
        if not arg.startswith("-") or arg.startswith("--"):
            continue
        for letter in arg[1:]:
            if letter == flag:
                return True
            if letter in value_options:
                break
    return False


_INPLACE_FIXERS = frozenset(
    {
        "ruff",
        "black",
        "isort",
        "prettier",
        "eslint",
        "clang-format",
        "gofmt",
        "rustfmt",
        "shfmt",
        "markdownlint",
        "markdownlint-cli2",
    }
)


def _inplace_fixer_targets(command: str, args: list[str]) -> list[str]:
    """Primary file operands of formatters and linters in write mode."""
    if command == "ruff":
        if not args or args[0] not in {"format", "check"}:
            return []
        writing = args[0] == "format" and "--check" not in args and "--diff" not in args
        writing |= args[0] == "check" and any(a in {"--fix", "--fix-only"} for a in args)
        args = args[1:]
    elif command in {"black", "isort"}:
        writing = not any(a in {"--check", "--check-only", "--diff"} for a in args)
    elif command == "rustfmt":
        writing = (
            "--check" not in args
            and "--emit=stdout" not in args
            and not any(args[i : i + 2] == ["--emit", "stdout"] for i in range(len(args) - 1))
        )
    else:
        write_flags = {
            "prettier": {"--write", "-w"},
            "eslint": {"--fix"},
            "clang-format": {"-i"},
            "gofmt": {"-w"},
            "shfmt": {"-w"},
            "markdownlint": {"--fix"},
            "markdownlint-cli2": {"--fix"},
        }
        writing = any(a in write_flags.get(command, ()) for a in args)
        if command in {"gofmt", "shfmt"}:
            writing |= any(a.startswith("-") and not a.startswith("--") and "w" in a[1:] for a in args)
    if not writing:
        return []
    # These options consume a non-target value; the rest of the positional
    # words are paths. The guard's containment layer decides which are primary.
    value_options = {
        "--config",
        "--ignore-path",
        "--stdin-filepath",
        "--extension",
        "--target-version",
        "--line-length",
        "--output-format",
        "--range",
        "--emit",
        "--edition",
        "--config-path",
        "-c",
    }
    targets: list[str] = []
    skip = False
    options_done = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == "--":
            options_done = True
            continue
        if not options_done and arg in value_options:
            skip = True
            continue
        if not options_done and command == "shfmt" and arg in {"-i", "-ln"}:
            skip = True
            continue
        if not options_done and command == "gofmt" and arg == "-r":
            skip = True
            continue
        if not options_done and arg.startswith("-"):
            continue
        targets.append(arg)
    return targets


def _shell_command_script(args: list[str]) -> str | None:
    """Return the script after a shell -c cluster, stepping over option values."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return None
        if arg in {"-o", "-O", "+O", "--rcfile", "--init-file"}:
            i += 2
            continue
        if arg.startswith(("--rcfile=", "--init-file=")):
            i += 1
            continue
        if arg.startswith("--"):
            i += 1
            continue
        if arg.startswith("-") and not arg.startswith("--"):
            script_index = i + 1
            for flag in arg[1:]:
                if flag in {"o", "O"}:
                    script_index += 1
            if "c" in arg[1:]:
                if script_index < len(args) and args[script_index] == "--":
                    script_index += 1
                return args[script_index] if script_index < len(args) else None
            i = script_index
            continue
        if arg.startswith(("+O", "-O")):
            i += 1
            continue
        return None
    return None


def _operands(args: list[str], command: str) -> tuple[list[str], str | None, set[str], list[str]]:
    """Return getopt operands, target directory, seen options and written option paths."""
    short_values, long_values = _VALUE_OPTIONS[command]
    positionals: list[str] = []
    target_dir: str | None = None
    seen: set[str] = set()
    option_targets: list[str] = []
    options_done = False
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if options_done or arg == "-" or not arg.startswith("-"):
            positionals.append(arg)
            continue
        if arg == "--":
            options_done = True
            continue
        if arg.startswith("--"):
            name, sep, attached = str(arg[2:]).partition("=")
            seen.add(name)
            if name in long_values:
                if sep:
                    value = arg.tail(len(name) + 3) if isinstance(arg, ShellWord) else attached
                elif i < len(args):
                    value = args[i]
                    i += 1
                else:
                    continue
                if name == "target-directory":
                    target_dir = value
                if name in _PATH_WRITING_OPTIONS.get(command, ()):
                    option_targets.append(value)
            continue
        for offset, flag in enumerate(arg[1:], 1):
            seen.add(flag)
            if flag not in short_values:
                continue
            if offset + 1 < len(arg):
                value = arg.tail(offset + 1) if isinstance(arg, ShellWord) else arg[offset + 1 :]
            elif i < len(args):
                value = args[i]
                i += 1
            else:
                break
            if flag == "t" and command in _DESTINATION_WRITERS:
                target_dir = value
            if flag in _PATH_WRITING_OPTIONS.get(command, ()):
                option_targets.append(value)
            break
    return positionals, target_dir, seen, option_targets


def _destination_targets(segment: list[str], cmd_index: int, command: str) -> list[str]:
    """Destination and removed sources of a filesystem transfer."""
    args = segment[cmd_index + 1 :]
    positionals, target_dir, seen, option_targets = _operands(args, command)
    if command == "install" and ("d" in seen or "directory" in seen):
        return [*positionals, *option_targets]
    sources = positionals if target_dir is not None else positionals[:-1]
    removed_sources = command == "mv" or (command == "rsync" and "remove-source-files" in seen)
    targets = sources if removed_sources else []
    if target_dir is not None:
        return [*targets, target_dir, *option_targets]
    return [*targets, positionals[-1], *option_targets] if len(positionals) >= 2 else [*targets, *option_targets]


def _mutation_targets(segment: list[str], cmd_index: int, command: str) -> list[str]:
    positionals, _, seen, _ = _operands(segment[cmd_index + 1 :], command)
    if command in {"chmod", "chown"} and "reference" not in seen:
        positionals = positionals[1:]  # mode or owner, then paths
    return positionals


def _dd_targets(segment: list[str], cmd_index: int) -> list[str]:
    return [
        arg.tail(3) if isinstance(arg, ShellWord) else arg[3:]
        for arg in segment[cmd_index + 1 :]
        if arg.startswith("of=")
    ]


def _find_start_paths(args: list[str]) -> list[str]:
    """Parse find globals before start paths; files0 input hides start paths."""
    i = 0
    while i < len(args):
        if args[i] in {"-H", "-L", "-P"} or re.fullmatch(r"-O[0-9]+", args[i]):
            i += 1
        elif args[i] == "-D" and i + 1 < len(args):
            i += 2
        else:
            break
    if i < len(args) and args[i] == "--":
        i += 1
    starts: list[str] = []
    for arg in args[i:]:
        if arg == "-files0-from":
            break
        if arg.startswith("-") or arg in {"!", "(", ")"}:
            break
        starts.append(arg)
    return starts or ["."]


def _find_targets(
    args: list[str], *, cwd: str | None, main_root: Path | None, depth: int, uv_env: str | None = None
) -> list[str]:
    starts = _find_start_paths(args)
    targets: list[str] = []
    if "-delete" in args:
        targets.extend(starts)
    for i, tok in enumerate(args):
        if tok in {"-fprint", "-fprint0", "-fprintf", "-fls"} and i + 1 < len(args):
            targets.append(args[i + 1])
        # The input is read, but its contents can name any start path.
        if (
            tok == "-files0-from"
            and i + 1 < len(args)
            and main_root is not None
            and (
                cwd is None
                or _names_primary_literal(str(args[i + 1]), cwd, main_root)
                or _names_primary_literal(".", cwd, main_root)
            )
        ):
            unknown = ShellWord("find files0 start paths")
            unknown.decision_reason = "undecidable_find_start_paths"
            targets.append(unknown)
        if tok not in {"-exec", "-execdir", "-ok", "-okdir"}:
            continue
        template: list[str] = []
        for arg in args[i + 1 :]:
            if arg in {";", "+"}:
                break
            template.append(arg)
        exec_cwd = None if tok.endswith("dir") else cwd
        if "{}" in template:
            for start in starts:
                instantiated = [start if word == "{}" else word for word in template]
                nested = _writer_targets(
                    instantiated,
                    cwd=exec_cwd,
                    redirect_cwd=exec_cwd,
                    main_root=main_root,
                    depth=depth + 1,
                    uv_env=uv_env,
                    template=True,
                )
                for target in nested:
                    if exec_cwd is None and not Path(target).is_absolute():
                        target = target if isinstance(target, ShellWord) else ShellWord(str(target))
                        target.decision_reason = "undecidable_find_execdir_target"
                    targets.append(target)
        else:
            nested = _writer_targets(
                template,
                cwd=exec_cwd,
                redirect_cwd=exec_cwd,
                main_root=main_root,
                depth=depth + 1,
                uv_env=uv_env,
                template=True,
            )
            for target in nested:
                if exec_cwd is None and not Path(target).is_absolute():
                    target = target if isinstance(target, ShellWord) else ShellWord(str(target))
                    target.decision_reason = "undecidable_find_execdir_target"
                targets.append(target)
    return targets


def _trap_coproc_script(segment: list[str]) -> str | None:
    """Expose literal deferred/async actions to both existing nested walks."""
    cmd, idx = _command_word(segment)
    args = segment[idx + 1 :]
    if cmd == "trap":
        if args[:1] == ["--"]:
            args = args[1:]
        if not args or args[0] in {"", "-", "-p", "-l"}:
            return None
        action = args[0]
        if getattr(action, "unresolved_at", None) is not None or action.startswith("-"):
            raise ShellPreprocessLimit("trap action cannot be read safely")
        # The action inherits future shell bindings, including HOME. Quoted
        # literal dollars/tildes are masked by the existing tokenizer.
        if any("$" in word or "~" in word or "`" in word for word in _tokenize(str(action))):
            raise ShellPreprocessLimit("deferred trap expansion cannot be read safely")
        # Cwd is deliberately unknown when this script is walked: a trap runs
        # later, after arbitrary cwd changes. Absolute targets remain decidable.
        return str(action)
    if not args or any(getattr(arg, "unresolved_at", None) is not None for arg in args):
        raise ShellPreprocessLimit("coproc command cannot be read safely")
    compound_starts = _COMPOUND_OPENERS | _COMPOUND_PREFIXES | {"function"}
    if args[0] in compound_starts or (len(args) > 1 and args[1] in compound_starts):
        # Named and compound coprocesses need a subshell scope the bounded
        # parser cannot attribute. Never let their cd/assignments affect the parent.
        raise ShellPreprocessLimit("compound coproc scope cannot be read safely")
    return shlex.join(args)


def _writer_targets(
    segment: list[str],
    *,
    cwd: str | None,
    redirect_cwd: str | None,
    main_root: Path | None,
    depth: int,
    uv_env: str | None = None,
    template: bool = False,
) -> list[str]:
    """Targets of the writer in one expanded segment, including exec wrappers.

    ``uv_env`` is the ``UV_WORKING_DIR`` the command inherits; a nested shell inherits it.
    A ``template`` (a find ``-exec`` or xargs command) applies its own wrappers' directory and
    environment (`_command_context`), which the shell's segment walk never saw.
    """
    refused = getattr(segment, "refusal", None)
    if refused is not None:
        raise _UndecidableWrapper(refused)
    # The unresolved cd word behind an unknown cwd, inherited by a nested shell (#2497).
    nested_source = getattr(segment, "cwd_source", None) if cwd is None else None
    # GNU tar also reads options from TAR_OPTIONS (a --checkpoint-action can run a program), so
    # list mode is proven read-only only where nothing can have set it: the command's first
    # simple top-level segment, outside compound syntax, nested shells or templates,
    # and an unset harness value.
    tar_environment_fixed = (
        depth == 0
        and getattr(segment, "simple_command", False)
        and not template
        and getattr(segment, "prev_op", None) == ""
        and getattr(segment, "scope", None) == ()
        and getattr(segment, "next_op", None) != "("  # ``tar tf A @(x)``: an extended glob
        and "TAR_OPTIONS" not in os.environ
    )
    targets = _redirect_targets(segment)
    for target in targets:
        if isinstance(target, ShellWord):
            target.base = redirect_cwd
            if redirect_cwd is None and not Path(target).is_absolute():
                target.decision_reason = "undecidable_write_target_after_cd"
                target.cwd_source = getattr(segment, "redirect_cwd_source", getattr(segment, "cwd_source", None))
    # A shell redirect is not an argv operand of tee/cp/etc. The redirected
    # file was already classified above; leaving `>` in argv makes a harmless
    # `tee /tmp/file >/dev/null` look like a write to a file named `>`.
    segment = _without_redirects(segment)
    template_cwd_source = nested_source
    if template:
        cwd, uv_env, template_cwd_source = _command_context(segment, cwd, uv_env, nested_source)
        nested_source = template_cwd_source if cwd is None else None
        own = len(targets)
    refused = _command_walk(segment).undecidable
    if refused is not None:
        raise _UndecidableWrapper(refused)
    cmd, idx = _command_word(segment)
    if cmd == "tar" and idx == 0 and tar_environment_fixed and _tar_lists_only(segment[1:]):
        pass  # List mode reads the archive and writes nothing; -x/-c/-r/-u/-A stay below.
    elif cmd in _LONG_TAIL_WRITERS:
        targets.extend(_long_tail_targets(segment[idx + 1 :], cmd))
        if cmd == "curl" and (_has_short_option(segment[idx + 1 :], cmd, "O") or "--remote-name" in segment[idx + 1 :]):
            targets.extend(
                ShellWord(Path(str(arg).split("?", 1)[0]).name) for arg in segment[idx + 1 :] if "://" in arg
            )
        if cmd == "wget" and not (
            _has_short_option(segment[idx + 1 :], cmd, "O")
            or _has_short_option(segment[idx + 1 :], cmd, "P")
            or any(
                arg in {"--output-document", "--directory-prefix"}
                or arg.startswith(("--output-document=", "--directory-prefix="))
                for arg in segment[idx + 1 :]
            )
        ):
            targets.extend(
                ShellWord(Path(str(arg).split("?", 1)[0]).name) for arg in segment[idx + 1 :] if "://" in arg
            )
    elif cmd in ("sed", "perl"):
        targets.extend(_inplace_edit_targets(segment, idx))
    elif cmd in _INPLACE_FIXERS:
        targets.extend(_inplace_fixer_targets(cmd, segment[idx + 1 :]))
    elif cmd in _DESTINATION_WRITERS:
        targets.extend(_destination_targets(segment, idx, cmd))
    elif cmd in {"rm", "unlink", "rmdir", "shred", "chmod", "chown", "touch"}:
        targets.extend(_mutation_targets(segment, idx, cmd))
    elif cmd == "dd":
        targets.extend(_dd_targets(segment, idx))
    elif _is_git_binary(cmd):
        c_path, _git_options, rest = _git_global_prefix(segment[idx + 1 :])
        if rest and rest[0] == "archive":
            _, _, _, option_targets = _operands(rest[1:], "git-archive")
            git_base = _resolve(c_path, cwd, expand_user=False) if c_path and cwd else cwd
            for target in option_targets:
                word = target if isinstance(target, ShellWord) else ShellWord(str(target))
                if c_path and getattr(c_path, "unresolved_at", None) is not None and not Path(word).is_absolute():
                    word.decision_reason = "unresolved_shell_variable"
                    word.cwd_source = c_path
                word.base = str(git_base) if git_base is not None else None
                targets.append(word)
    elif cmd in {"trap", "coproc"}:
        script = _trap_coproc_script(segment)
        if script is not None:
            targets.extend(
                bash_write_targets(
                    script,
                    cwd=None if cmd == "trap" else cwd,
                    main_root=main_root,
                    depth=depth + 1,
                    uv_env=_UV_DIR_ENV_FILE if cmd == "trap" else uv_env,
                    cwd_source=None if cmd == "trap" else nested_source,
                )
            )
    elif cmd == "eval":
        args = segment[idx + 1 :]
        unresolved_args = [arg for arg in args if getattr(arg, "unresolved_at", None) is not None]
        if unresolved_args:
            unknown = ShellWord("eval dynamic target")
            unknown.decision_reason = "undecidable_eval_primary_target"
            unknown.unresolved_source = unresolved_args[0]
            targets.append(unknown)
        else:
            targets.extend(
                bash_write_targets(
                    " ".join(args),
                    cwd=cwd,
                    main_root=main_root,
                    depth=depth + 1,
                    uv_env=uv_env,
                    cwd_source=nested_source,
                )
            )
    elif cmd in {"sh", "bash", "zsh", "dash"}:
        script = _shell_command_script(segment[idx + 1 :])
        if script is not None:
            if getattr(script, "unresolved_at", None) is not None:
                unknown = ShellWord("dynamic shell script")
                unknown.decision_reason = "undecidable_shell_script_target"
                unknown.unresolved_source = script
                targets.append(unknown)
            else:
                targets.extend(
                    bash_write_targets(
                        str(script),
                        cwd=cwd,
                        main_root=main_root,
                        depth=depth + 1,
                        uv_env=uv_env,
                        cwd_source=nested_source,
                    )
                )
    elif cmd == "find":
        targets.extend(_find_targets(segment[idx + 1 :], cwd=cwd, main_root=main_root, depth=depth, uv_env=uv_env))
    if template:
        for index, target in enumerate(targets[own:], start=own):
            word = target if isinstance(target, ShellWord) else ShellWord(str(target))
            if not Path(word).is_absolute() and word.base is None and word.decision_reason is None:
                if cwd is None:
                    word.decision_reason = "undecidable_write_target_after_cd"
                    word.cwd_source = template_cwd_source
                else:
                    word.base = cwd
            targets[index] = word
    return targets


def _xargs_template(segment: list[str]) -> list[str]:
    cmd, idx = _command_word(segment)
    if cmd not in {"xargs", "parallel"}:
        return []
    args = segment[idx + 1 :]
    i = 0
    value_opts = {
        "-n",
        "--max-args",
        "-L",
        "--max-lines",
        "-P",
        "--max-procs",
        "-j",
        "--jobs",
        "-I",
        "--replace",
        "-s",
        "--max-chars",
        "-d",
        "--delimiter",
    }
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in value_opts else 1
    template = args[i:]
    return template[: template.index(":::")] if ":::" in template else template


def _xargs_writer(template: list[str]) -> bool:
    writer, _ = _command_word(template)
    return writer in {
        "tee",
        "sed",
        "perl",
        "dd",
        "rm",
        "unlink",
        "rmdir",
        "truncate",
        "shred",
        "chmod",
        "chown",
        "touch",
        *_DESTINATION_WRITERS,
        *_LONG_TAIL_WRITERS,
        "find",
        "sh",
        "bash",
        "zsh",
        "dash",
        "eval",
        *_INPLACE_FIXERS,
    }


def _names_primary_literal(word: str, cwd: str, main_root: Path) -> bool:
    """Whether a path-looking pipeline word identifies the primary tree."""
    if "/" not in word and not word.startswith("."):
        return False
    path = _resolve(word, cwd, expand_user=False).resolve()
    try:
        relative = path.relative_to(main_root)
    except ValueError:
        return False
    return relative.parts[:2] != (".worktrees", "dispatch")


def _changed_cwd(cwd: str | None, path: str) -> str | None:
    """The directory a command changes to; None when the guard cannot know it.

    A ``~`` anywhere is unknown: Bash expands it in an assignment value (``UV_WORKING_DIR=~``)
    with the shell's own ``HOME``.
    """
    if getattr(path, "unresolved_at", None) is not None or re.search(r"[*?\[\]{}~]", path):
        return None
    if Path(path).is_absolute():
        return str(Path(path).resolve())
    if cwd is not None:
        return str(_resolve(path, cwd, expand_user=False).resolve())
    return None


# uv's working directory from the environment, ``UV_WORKING_DIR``: a value, None when unset, or
# this unresolved word when the command may have changed it (it then makes the cwd unknown).
_UV_DIR_UNKNOWN = ShellWord("$UV_WORKING_DIR", unresolved_at=0)
# Unknown because a dotenv file (``UV_ENV_FILE``, ``uv run --env-file``) may set it for a nested
# uv. Unsetting or binding ``UV_WORKING_DIR`` does not clear this; only ``env -i`` does, and
# ``env -u UV_ENV_FILE`` leaves the value unknown.
_UV_DIR_ENV_FILE = ShellWord("$UV_ENV_FILE", unresolved_at=0)
# ``bash_write_targets`` default: the hook's own environment, which the agent's shell inherits.
_UV_DIR_INHERITED = object()


def _inherited_uv_env() -> str | None:
    """``UV_WORKING_DIR`` from the hook's environment; unknown when ``UV_ENV_FILE`` may set it."""
    if os.environ.get("UV_ENV_FILE"):
        return _UV_DIR_ENV_FILE
    return os.environ.get("UV_WORKING_DIR") or None


def _command_context(
    segment: list[str],
    cwd: str | None,
    uv_env: str | None,
    cwd_source: ShellWord | None = None,
) -> tuple[str | None, str | None, ShellWord | None]:
    """The cwd a segment's command runs in, its ``UV_WORKING_DIR``, and unresolved cwd source.

    Replays the command's walk (`_command_walk`): ``env -C``/``--chdir`` moves the cwd; uv
    moves it to ``--directory``, else to ``UV_WORKING_DIR``. ``uv_env`` is the shell's value;
    a leading ``NAME=`` binding, an ``env`` or ``sudo`` operand, ``env -u`` and ``env -i``
    change it. sudo's environment reset makes it unknown; a ``UV_ENV_FILE`` binding and uv's
    ``--env-file`` make it unknown for every later command (`_UV_DIR_ENV_FILE`).
    """
    for kind, payload in _command_walk(_without_redirects(segment)).events:
        if kind == "assign":
            match = _ASSIGN_RE.match(payload)
            if match and match.group(1) == "UV_ENV_FILE":
                uv_env = _UV_DIR_ENV_FILE  # a nested uv reads its directory from that file
            elif match and match.group(1) == "UV_WORKING_DIR" and uv_env is not _UV_DIR_ENV_FILE:
                # ``+=`` and an array index build on a value the guard does not track; retain an
                # unresolved RHS operand so refusals still name the unknown variable (#2497 F18).
                start = match.end()
                exact = not (match.group(2) or match.group(3))
                value = payload.tail(start) if isinstance(payload, ShellWord) else str(payload)[start:]
                if exact or (isinstance(value, ShellWord) and value.unresolved_at is not None):
                    uv_env = value
                else:
                    uv_env = _UV_DIR_UNKNOWN
        elif kind == "sudo":
            if uv_env is not None and uv_env is not _UV_DIR_ENV_FILE:
                uv_env = _UV_DIR_UNKNOWN
        elif kind == "env":
            option, value = payload
            if option == "chdir":
                prev_cwd = cwd
                cwd = _changed_cwd(cwd, value) if value is not None else None
                if cwd is None:
                    if isinstance(value, ShellWord) and value.unresolved_at is not None:
                        cwd_source = value
                    elif prev_cwd is not None:
                        cwd_source = None
                else:
                    cwd_source = None
            elif option == "ignore-environment" or (
                option == "unset" and value == "UV_WORKING_DIR" and uv_env is not _UV_DIR_ENV_FILE
            ):
                uv_env = None
            elif option == "unset" and value == "UV_ENV_FILE" and uv_env is _UV_DIR_ENV_FILE:
                uv_env = _UV_DIR_UNKNOWN  # the value the dotenv file hid is not tracked
        elif kind == "uv":
            directory = payload.directory if payload.directory is not None else uv_env
            if directory:
                prev_cwd = cwd
                cwd = _changed_cwd(cwd, directory)
                if cwd is None:
                    if isinstance(directory, ShellWord) and directory.unresolved_at is not None:
                        cwd_source = directory
                    elif prev_cwd is not None:
                        cwd_source = None
                else:
                    cwd_source = None
            if payload.env_file:
                uv_env = _UV_DIR_ENV_FILE
    return cwd, uv_env, cwd_source


def _uv_dir_assignment_source(segment: list[str]) -> tuple[bool, bool, ShellWord | None]:
    """Return ``(touched, appended, unresolved_value)`` for a persistent ``UV_WORKING_DIR`` binding.

    Preserves an unresolved right-hand operand even for ``+=`` / subscript assignments so AC-02
    refusals name the variable that left ``UV_WORKING_DIR`` unknown (#2497 F18).
    """
    touched = False
    appended = False
    source: ShellWord | None = None
    for word in _without_redirects(segment):
        match = _ASSIGN_RE.match(word)
        if not match or match.group(1) != "UV_WORKING_DIR":
            continue
        touched = True
        is_append = bool(match.group(3)) and not match.group(2)
        if isinstance(word, ShellWord):
            value = word.tail(match.end())
            if value.unresolved_at is not None:
                source = value
                appended = False
            elif not is_append:
                source = None
                appended = False
            else:
                appended = True
        elif not is_append:
            source = None
            appended = False
        else:
            appended = True
    return touched, appended, source


def _cdpath_binding(segment: list[str]) -> bool | None:
    """Return an explicit CDPATH binding, or None when untouched."""
    cmd, idx = _command_word(segment)
    if cmd == "unset" and "CDPATH" in segment[idx + 1 :]:
        return True
    for word in segment:
        if word.startswith("CDPATH="):
            return word == "CDPATH="
    return None


def _segments_with_cwd(
    command: str,
    cwd: str | None,
    uv_env: object = _UV_DIR_INHERITED,
    *,
    inherit: bool,
    cwd_source: ShellWord | None = None,
):
    """Yield expanded segments with the cwd they execute from.

    ``uv_env`` is the ``UV_WORKING_DIR`` the shell inherits. Each segment records the
    value its command inherits as ``command_uv_env``. By default the shell inherits the
    hook's own environment. ``cwd_source`` is the unresolved word behind an unknown ``cwd``
    that a nested shell inherits; it only shapes refusal messages.
    """
    if uv_env is _UV_DIR_INHERITED:
        uv_env = _inherited_uv_env()
    scope_cwds: dict[tuple[int, ...], str | None] = {(): cwd}
    scope_dirs: dict[tuple[int, ...], list[str | None]] = {(): []}
    scope_cdpath_empty: dict[tuple[int, ...], bool] = {(): False}
    # For refusal messages only: the unresolved word behind each unknown cwd, and the pushd stack's.
    scope_sources: dict[tuple[int, ...], ShellWord | None] = {(): cwd_source if cwd is None else None}
    scope_dir_sources: dict[tuple[int, ...], list[ShellWord | None]] = {(): []}
    scope_uv_sources: dict[tuple[int, ...], ShellWord | None] = {(): None}
    for segment in _expanded_segments(command, inherit=inherit):
        scope = segment.scope
        if scope not in scope_cwds:
            scope_cwds[scope] = scope_cwds.get(scope[:-1], cwd)
            scope_dirs[scope] = list(scope_dirs.get(scope[:-1], []))
            scope_cdpath_empty[scope] = scope_cdpath_empty.get(scope[:-1], False)
            scope_sources[scope] = scope_sources.get(scope[:-1])
            scope_dir_sources[scope] = list(scope_dir_sources.get(scope[:-1], []))
            scope_uv_sources[scope] = scope_uv_sources.get(scope[:-1])
        effective_cwd = scope_cwds[scope]
        shell_cwd_source = scope_sources[scope] if effective_cwd is None else None
        segment.redirect_cwd_source = shell_cwd_source
        argv = _without_redirects(segment)
        cmd, idx = _command_word(argv)
        isolated = segment.prev_op in {"|", "|&"} or segment.next_op in {"|", "|&", "&"} or _command_position(argv)[2]
        cdpath_binding = _cdpath_binding(segment)
        cdpath_empty_here = cdpath_binding if cdpath_binding is not None else scope_cdpath_empty[scope]
        stack_only = cmd in {"pushd", "popd"} and "-n" in argv[idx + 1 :]
        if cmd in {"cd", "pushd"} and not isolated:
            args = [word for word in argv[idx + 1 :] if not word.startswith("-")]
            path = args[0] if args else None
            if cmd == "pushd":
                scope_dirs[scope].append(path if stack_only else effective_cwd)
                scope_dir_sources[scope].append(None if stack_only else scope_sources[scope])
            if stack_only:
                pass  # pushd -n changes the stack, never the process cwd.
            elif (
                path is None
                or path.unresolved_at is not None
                or re.search(r"[*?\[\]{}]", path)
                or (not Path(path).is_absolute() and effective_cwd is None)
                or (not Path(path).is_absolute() and not str(path).startswith(("./", "../")) and not cdpath_empty_here)
            ):
                scope_cwds[scope] = None
                if path is not None and path.unresolved_at is not None:
                    scope_sources[scope] = path
                elif effective_cwd is not None:
                    scope_sources[scope] = None  # a relative move from an unknown cwd keeps its source
            else:
                scope_cwds[scope] = str(_resolve(path, effective_cwd or "/", expand_user=False).resolve())
                scope_sources[scope] = None
        elif cmd == "popd" and not isolated:
            popped = scope_dirs[scope].pop() if scope_dirs[scope] else None
            popped_source = scope_dir_sources[scope].pop() if scope_dir_sources[scope] else None
            if not stack_only:
                scope_cwds[scope] = popped
                scope_sources[scope] = popped_source if popped is None else None
        # Prefix assignments (``CDPATH= cmd``) affect only that command.
        # Conditional assignment may not run, so it can only invalidate a
        # known-empty binding; it cannot establish one for later commands.
        persists = cmd == "" or cmd in _BINDING_DECLARATIONS or cmd == "unset"
        if cdpath_binding is not None and persists and not isolated:
            if segment.prev_op in _STATEMENT_START:
                scope_cdpath_empty[scope] = cdpath_binding
            elif not cdpath_binding:
                scope_cdpath_empty[scope] = False
        if persists and not isolated:
            if cmd == "unset" and "UV_WORKING_DIR" in argv[idx + 1 :]:
                scope_uv_sources[scope] = None
            else:
                uv_touched, uv_appended, uv_src = _uv_dir_assignment_source(segment)
                if uv_touched and (uv_src is not None or not uv_appended):
                    scope_uv_sources[scope] = uv_src
        # Once the command may have bound the variable, the shell's value is unknown.
        if uv_env is _UV_DIR_ENV_FILE or segment.uv_env_file_bound:
            shell_uv_env = _UV_DIR_ENV_FILE
        elif segment.uv_dir_bound:
            shell_uv_env = scope_uv_sources[scope] or _UV_DIR_UNKNOWN
        else:
            shell_uv_env = uv_env
        command_cwd, segment.command_uv_env, command_cwd_source = _command_context(
            segment, effective_cwd, shell_uv_env, shell_cwd_source
        )
        segment.cwd_source = command_cwd_source if command_cwd is None else None
        yield segment, command_cwd, effective_cwd


def bash_write_targets(
    command: str,
    *,
    cwd: str | None = None,
    main_root: Path | None = None,
    depth: int = 0,
    uv_env: object = _UV_DIR_INHERITED,
    cwd_source: ShellWord | None = None,
) -> list[str]:
    """Best-effort list of files a Bash command would create/modify.

    Covers redirection and the writer commands listed above. Other write
    vectors are intentionally out of scope (see module docstring); they rely on
    physical worktree isolation and the monitor/git-shim layers. ``uv_env`` is the
    ``UV_WORKING_DIR`` the command's shell inherits; by default the hook's environment.
    ``cwd_source`` names the unresolved word behind an unknown ``cwd`` (messages only).
    """
    if uv_env is _UV_DIR_INHERITED:
        uv_env = _inherited_uv_env()
    _refuse_nested_ansi_c_quoting(command, depth)
    if depth >= _MAX_SHELL_DEPTH:
        unknown = ShellWord("shell recursion limit")
        unknown.decision_reason = "undecidable_shell_recursion_target"
        return [unknown]
    targets: list[str] = []
    pipeline: list[str] = []
    for segment, effective_cwd, shell_cwd in _segments_with_cwd(
        command, cwd, uv_env, inherit=depth == 0, cwd_source=cwd_source
    ):
        if segment.prev_op not in {"|", "|&"}:
            pipeline = []
        pipeline.extend(segment)
        segment_targets = _writer_targets(
            segment,
            cwd=effective_cwd,
            redirect_cwd=shell_cwd,
            main_root=main_root,
            depth=depth,
            uv_env=segment.command_uv_env,
        )
        template = _xargs_template(segment)
        if (
            _xargs_writer(template)
            and main_root is not None
            and (
                _names_primary_literal(".", effective_cwd or "/", main_root)
                or any(
                    not word.startswith("-")
                    and _names_primary_literal(str(word), effective_cwd or cwd or "/", main_root)
                    for word in pipeline
                )
            )
        ):
            unknown = ShellWord("xargs stdin write target")
            unknown.decision_reason = "undecidable_xargs_stdin_target"
            segment_targets.append(unknown)
        if template:
            segment_targets.extend(
                _writer_targets(
                    template,
                    cwd=effective_cwd,
                    redirect_cwd=effective_cwd,
                    main_root=main_root,
                    depth=depth + 1,
                    uv_env=segment.command_uv_env,
                    template=True,
                )
            )
        for target in segment_targets:
            word = target if isinstance(target, ShellWord) else ShellWord(str(target))
            if (
                not Path(word).is_absolute()
                and effective_cwd is None
                and word.decision_reason is None
                and word.base is None
            ):
                word.decision_reason = "undecidable_write_target_after_cd"
                word.cwd_source = segment.cwd_source
            if word.base is None and word.decision_reason is None:
                word.base = effective_cwd
            targets.append(word)
    return targets


# ---------------------------------------------------------------------------
# git-mediated working-tree writes (issue #5396)
# ---------------------------------------------------------------------------


def _git_global_prefix(
    args: list[str],
) -> tuple[Optional[str], list[str], list[str]]:  # noqa: UP045 - Python 3.9 parser
    """Retain Git target options and return the remaining subcommand arguments.

    Handles ``-C <path>``, ``-C<path>``, and common no-arg globals (``-c`` is
    two-token). Unknown long options with ``=`` are skipped; bare long options
    that take a value are not fully modeled — fail-open if we cannot parse.
    """
    c_path: Optional[str] = None  # noqa: UP045 - Python 3.9 parser
    target_options: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "-C" and i + 1 < n:
            c_path = args[i + 1]
            target_options.extend(args[i:i + 2])
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            c_path = tok.tail(2) if isinstance(tok, ShellWord) else tok[2:]
            target_options.append(tok)
            i += 1
            continue
        if tok in {"--git-dir", "--work-tree"} and i + 1 < n:
            target_options.extend(args[i:i + 2])
            i += 2
            continue
        if tok.startswith(("--git-dir=", "--work-tree=")):
            target_options.append(tok)
            i += 1
            continue
        if (
            tok
            in {
                "-c",
                "--config-env",
                "--exec-path",
                "--namespace",
                "--super-prefix",
                "--list-cmds",
            }
            and i + 1 < n
        ):
            i += 2
            continue
        if tok.startswith("-c") and len(tok) > 2 and "=" in tok:
            i += 1
            continue
        if tok.startswith("--") and "=" in tok:
            i += 1
            continue
        if tok in {
            "--bare",
            "--no-replace-objects",
            "--literal-pathspecs",
            "--glob-pathspecs",
            "--noglob-pathspecs",
            "--icase-pathspecs",
            "--no-optional-locks",
            "-p",
            "--paginate",
            "-P",
            "--no-pager",
        }:
            i += 1
            continue
        # Subcommand or unknown option starts the remainder.
        break
    return c_path, target_options, args[i:]


def _long_option(tok: str, name: str) -> bool:
    """Whether ``tok`` names the Git long option ``name``, abbreviations included.

    Git's option parser accepts any unique prefix (``--har`` for ``--hard``).
    Any prefix matches here, so use this only where a match blocks a write.
    """
    word = tok.split("=", 1)[0]
    return len(word) > 2 and word.startswith("--") and name.startswith(word)


def _git_process_cwd(segment_cwd: str, options: list[str]) -> str:
    """Process working directory after Git's ``-C`` options (independent of ``--work-tree``)."""
    current = segment_cwd
    i = 0
    while i < len(options):
        tok = options[i]
        if tok == "-C" and i + 1 < len(options):
            current = str(_resolve(options[i + 1], current, expand_user=False))
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            current = str(_resolve(tok[2:], current, expand_user=False))
        i += 1
    return current


def _is_git_binary(cmd: str) -> bool:
    return cmd in {"git", "git.exe"} or cmd.endswith("/git")


# The only Git writes a foreign repository may receive (issue #11381, AC-01),
# with the only options they may carry. Any other option can run a command,
# write outside the target or select another target.
_PLAIN_FOREIGN_GIT_WRITES = {
    "merge": {"--ff-only", "--ff", "--no-ff", "--no-edit", "--stat", "--no-stat", "-q", "--quiet", "-v", "--verbose"},
    "pull": {
        "--ff-only", "--ff", "--no-ff", "--no-edit", "--rebase", "--no-rebase", "-q", "--quiet", "-v", "--verbose",
    },
    "add": {"-A", "--all", "-u", "--update", "-N", "--intent-to-add", "-n", "--dry-run", "-v", "--verbose"},
    "apply": {"--index", "--cached", "-3", "--3way", "--check", "--stat", "-R", "--reverse", "-v", "--verbose"},
    "checkout": {"-q", "--quiet"},
    "restore": {"-q", "--quiet", "-W", "--worktree", "-S", "--staged"},
}


def _is_plain_foreign_git_write(command: str) -> bool:
    """Whether the whole command is one plain AC-01 Git write (issue #11381).

    Only such a command may use the foreign-repository exemption. Operators,
    groups, substitutions, redirections, wrappers, environment assignments,
    Git configuration options and any option outside the allowlist can change
    the probed target or act outside it, so they keep the fail-closed decision.
    """
    tokens = _tokenize(command)
    while tokens and tokens[-1] == "\n":
        tokens.pop()
    segments = _expanded_segments(command)
    if len(segments) != 1 or len(segments[0]) != len(tokens):
        return False
    words = segments[0]
    if not _is_git_binary(words[0]) or any(
        word in _CONTROL_OPS or word.shell_redirect or word.unresolved_at is not None for word in words
    ):
        return False
    _, _, rest = _git_global_prefix(words[1:])
    if not rest or rest[0] not in _PLAIN_FOREIGN_GIT_WRITES:
        return False
    if any(word.startswith(("-c", "--config-env", "--exec-path")) for word in words[1 : len(words) - len(rest)]):
        return False
    if rest[0] == "pull":
        # pull hands the words after `--` to fetch, which still parses them as
        # options (`pull -- --upload-pack=<cmd>`), so no `--` ends the check.
        options = [word for word in rest[1:] if word != "--"]
    else:
        options = rest[1 : rest.index("--")] if "--" in rest else rest[1:]
    return all(word in _PLAIN_FOREIGN_GIT_WRITES[rest[0]] for word in options if word.startswith("-"))


def bash_git_write_intents(
    command: str,
    *,
    cwd: str | None = None,
    depth: int = 0,
    git_environment: frozenset[str] = frozenset(),
    cwd_source: ShellWord | None = None,
) -> list[dict[str, object]]:
    """Parse Bash for git-mediated working-tree mutations (issue #5396).

    Each intent is a dict::

        {
          "kind": "apply"|"add"|"stash_apply"|"path_checkout"|"restore_source",
          "c_path": str|None,          # from git -C
          "git_options": list[str],    # -C/--git-dir/--work-tree
          "git_environment": set[str], # GIT_* names the command binds
          "git_config_redirected": bool,
          "segment_cwd": str|None,     # after literal cd/pushd
          "paths": list[str],          # pathspecs when known (may be empty)
          "summary": str,              # human-readable for the block message
          "allowlisted": bool,         # True → never block (rescue clean)
        }

    Allowlisted: ``git checkout -- <paths>`` and ``git restore <paths>`` without
    ``--source`` (discard dirt / restore from index — rescue pattern).
    """
    _refuse_nested_ansi_c_quoting(command, depth)
    intents: list[dict[str, object]] = []
    segments = list(_segments_with_cwd(command, cwd, inherit=depth == 0, cwd_source=cwd_source))
    # The target probe sees neither the command's own environment nor its Git
    # configuration, so record every override the command names at any scope.
    words = [word for segment, _, _ in segments for word in segment]
    git_environment = git_environment | {
        match.group(1) for word in words if (match := re.match(r"(GIT_[A-Za-z0-9_]*)(?:\+?=|$)", word))
    }
    config_redirected = any(
        re.match(r"(?i)(?:-c|--config-env=)?(?:core\.(?:worktree|bare)|include(?:if\.[^=]+)?\.path)(?:=|$)", word)
        for word in words
    )

    pathspec_from_file = False

    def record(intent: dict[str, object]) -> None:
        if pathspec_from_file:
            # Paths read from a file are unknown here: treat the write as whole-tree.
            intent["paths"] = []
            intent["allowlisted"] = False
        intent["segment_cwd"] = effective_cwd
        intent["cwd_source"] = seg_cwd_source  # the unresolved cd word when segment_cwd is unknown
        intent["git_options"] = git_options
        intent["git_environment"] = git_environment
        intent["git_config_redirected"] = config_redirected
        intents.append(intent)

    for segment, effective_cwd, _shell_cwd in segments:
        pathspec_from_file = False
        seg_cwd_source = getattr(segment, "cwd_source", None) if effective_cwd is None else None
        segment = _without_redirects(segment)
        cmd, idx = _command_word(segment)
        if cmd in {"trap", "coproc"}:
            script = _trap_coproc_script(segment)
            if script is not None:
                if depth >= _MAX_SHELL_DEPTH:
                    raise ShellPreprocessLimit("nested trap/coproc recursion limit")
                intents.extend(
                    bash_git_write_intents(
                        script,
                        cwd=None if cmd == "trap" else effective_cwd,
                        depth=depth + 1,
                        git_environment=git_environment,
                        cwd_source=None if cmd == "trap" else seg_cwd_source,
                    )
                )
            continue
        if cmd == "eval" and depth < _MAX_SHELL_DEPTH:
            args = segment[idx + 1 :]
            if all(getattr(arg, "unresolved_at", None) is None for arg in args):
                intents.extend(
                    bash_git_write_intents(
                        " ".join(args),
                        cwd=effective_cwd,
                        depth=depth + 1,
                        git_environment=git_environment,
                        cwd_source=seg_cwd_source,
                    )
                )
            continue
        if cmd in {"sh", "bash", "zsh", "dash"} and depth < _MAX_SHELL_DEPTH:
            script = _shell_command_script(segment[idx + 1 :])
            if script is not None and getattr(script, "unresolved_at", None) is None:
                intents.extend(
                    bash_git_write_intents(
                        str(script),
                        cwd=effective_cwd,
                        depth=depth + 1,
                        git_environment=git_environment,
                        cwd_source=seg_cwd_source,
                    )
                )
            continue
        if not _is_git_binary(cmd):
            continue
        c_path, git_options, rest = _git_global_prefix(segment[idx + 1 :])
        if not rest:
            continue
        sub = rest[0]
        if sub.startswith("-"):
            # An unmodeled global option hides the subcommand and the target.
            if sub not in {"--version", "-v", "--help", "-h", "--exec-path", "--html-path", "--man-path", "--info-path"}:
                record({"kind": "unparsed_option", "paths": [], "summary": f"git {sub}", "allowlisted": False})
            continue
        sub_args = rest[1:]
        option_args = sub_args[: sub_args.index("--")] if "--" in sub_args else sub_args
        pathspec_from_file = any(_long_option(tok, "--pathspec-from-file") for tok in option_args)

        if sub in {"apply", "am"}:
            unsafe_paths = False
            output_paths: list[str] = []
            if sub == "apply":
                i = 0
                while i < len(option_args):
                    tok = option_args[i]
                    if _long_option(tok, "--unsafe-paths"):
                        unsafe_paths = True
                    elif _long_option(tok, "--build-fake-ancestor"):
                        if "=" in tok:
                            eq = tok.index("=")
                            value = tok.tail(eq + 1) if isinstance(tok, ShellWord) else tok[eq + 1 :]
                            if value:
                                output_paths.append(value)
                            else:
                                unsafe_paths = True
                        elif i + 1 < len(option_args):
                            value = option_args[i + 1]
                            if value:
                                output_paths.append(value)
                            else:
                                unsafe_paths = True
                            i += 1
                        else:
                            unsafe_paths = True
                    i += 1
            record(
                {
                    "kind": "apply" if sub == "apply" else "am",
                    "c_path": c_path,
                    "paths": [],
                    "output_paths": output_paths,
                    "unsafe_paths": unsafe_paths,
                    "summary": f"git {sub}",
                    "allowlisted": False,
                }
            )
            continue

        if sub in {"merge", "pull", "rebase", "cherry-pick", "revert"}:
            record({"kind": sub, "c_path": c_path, "paths": [], "summary": f"git {sub}", "allowlisted": False})
            continue

        # This hook owns git mutations targeted at the protected worktree via
        # effective cwd or -C. The branch-switch hook retains its separate
        # direct-command policy for all primary checkouts.
        if sub == "switch":
            record({"kind": "switch", "c_path": c_path, "paths": [], "summary": "git switch", "allowlisted": False})
            continue

        if sub == "worktree" and sub_args[:1] == ["remove"]:
            paths = [arg for arg in sub_args[1:] if not arg.startswith("-")]
            record(
                {
                    "kind": "worktree_remove",
                    "c_path": c_path,
                    "paths": paths,
                    "summary": "git worktree remove",
                    "allowlisted": False,
                }
            )
            continue

        if sub == "add":
            # Drop flags; remaining positionals are pathspecs (may be empty = all).
            paths: list[str] = []
            i = 0
            while i < len(sub_args):
                tok = sub_args[i]
                if tok == "--":
                    paths.extend(sub_args[i + 1 :])
                    break
                if tok.startswith("-"):
                    # Value-taking short options we care about: -u is flag-only.
                    if tok in {"-C"}:  # not expected after subcommand
                        i += 2
                        continue
                    i += 1
                    continue
                paths.append(tok)
                i += 1
            record(
                {
                    "kind": "add",
                    "c_path": c_path,
                    "paths": paths,
                    "summary": "git add" + (f" {' '.join(paths)}" if paths else ""),
                    "allowlisted": False,
                }
            )
            continue

        if sub == "stash":
            if not sub_args:
                continue
            action = sub_args[0]
            if action in {"pop", "apply"}:
                record(
                    {
                        "kind": "stash_apply",
                        "c_path": c_path,
                        "paths": [],
                        "summary": f"git stash {action}",
                        "allowlisted": False,
                    }
                )
            continue

        if sub == "clean":
            dry_run = False
            i = 0
            while i < len(option_args):
                tok = option_args[i]
                if _long_option(tok, "--exclude") and "=" not in tok:
                    i += 2  # the following exclude pattern may itself be "-n"
                    continue
                if tok == "--dry-run":
                    dry_run = True
                elif tok.startswith("-") and not tok.startswith("--"):
                    # In a short cluster, everything after `e` is the exclude pattern.
                    flags, has_exclude, pattern = tok[1:].partition("e")
                    dry_run = dry_run or "n" in flags
                    if has_exclude and not pattern:
                        i += 2
                        continue
                i += 1
            if not dry_run:
                record({"kind": "clean", "c_path": c_path, "paths": [], "summary": "git clean", "allowlisted": False})
            continue

        if sub == "reset" and any(
            _long_option(tok, name) for tok in option_args for name in ("--hard", "--merge", "--keep")
        ):
            record({"kind": "reset", "c_path": c_path, "paths": [], "summary": "git reset", "allowlisted": False})
            continue

        if sub == "read-tree" and any(
            _long_option(tok, "--update") or (tok.startswith("-") and not tok.startswith("--") and "u" in tok[1:])
            for tok in option_args
        ):
            record(
                {"kind": "read-tree", "c_path": c_path, "paths": [], "summary": "git read-tree", "allowlisted": False}
            )
            continue

        if sub == "checkout":
            # Allowlist: `git checkout -- <paths>` (restore from index/HEAD).
            # Block: `git checkout <tree-ish> -- <paths>` and the no-dashdash
            # form `git checkout <tree-ish> <path>…` (#5517).
            # Branch-only checkouts are primary worktree mutations too; the
            # rescue targets below remain available.
            if pathspec_from_file:
                record(
                    {
                        "kind": "path_checkout",
                        "c_path": c_path,
                        "paths": [],
                        "summary": "git checkout --pathspec-from-file",
                        "allowlisted": False,
                    }
                )
                continue
            if any(
                _long_option(tok, "--force") or (tok.startswith("-") and not tok.startswith("--") and "f" in tok[1:])
                for tok in option_args
            ):
                record(
                    {
                        "kind": "forced_checkout",
                        "c_path": c_path,
                        "paths": [],
                        "summary": "git checkout -f",
                        "allowlisted": False,
                    }
                )
                continue
            if "--" in sub_args:
                dd = sub_args.index("--")
                before = sub_args[:dd]
                after = sub_args[dd + 1 :]
                treeish = [t for t in before if not t.startswith("-")]
                if not treeish and not before:
                    record(
                        {
                            "kind": "path_checkout",
                            "c_path": c_path,
                            "paths": after,
                            "summary": "git checkout -- " + " ".join(after),
                            "allowlisted": True,
                        }
                    )
                else:
                    record(
                        {
                            "kind": "path_checkout",
                            "c_path": c_path,
                            "paths": after,
                            "summary": f"git checkout {treeish[0]} -- " + " ".join(after),
                            "allowlisted": False,
                        }
                    )
            else:
                positionals = [t for t in sub_args if not t.startswith("-")]
                if len(positionals) >= 2:
                    # tree-ish + one or more pathspecs (no `--` separator).
                    record(
                        {
                            "kind": "path_checkout",
                            "c_path": c_path,
                            "paths": positionals[1:],
                            "summary": (f"git checkout {positionals[0]} " + " ".join(positionals[1:])),
                            "allowlisted": False,
                        }
                    )
                elif len(positionals) == 1 and positionals[0] not in {"main", "master", "HEAD", "-"}:
                    record(
                        {
                            "kind": "branch_checkout",
                            "c_path": c_path,
                            "paths": [],
                            "summary": "git checkout " + str(positionals[0]),
                            "allowlisted": False,
                        }
                    )
            continue

        if sub == "restore":
            source = None
            paths: list[str] = []
            i = 0
            while i < len(sub_args):
                tok = sub_args[i]
                if tok == "--":
                    paths.extend(sub_args[i + 1 :])
                    break
                if _long_option(tok, "--source") and "=" in tok:
                    source = tok.split("=", 1)[1]
                    i += 1
                    continue
                if _long_option(tok, "--source") and i + 1 < len(sub_args):
                    source = sub_args[i + 1]
                    # An abbreviation keeps its value among the checked paths: matching may only add blocks.
                    i += 2 if tok == "--source" else 1
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                paths.append(tok)
                i += 1
            if source is None and paths and all(not tok.startswith("-") for tok in sub_args):
                record(
                    {
                        "kind": "restore_source",
                        "c_path": c_path,
                        "paths": paths,
                        "summary": "git restore " + " ".join(paths),
                        "allowlisted": True,
                    }
                )
            else:
                record(
                    {
                        "kind": "restore_source",
                        "c_path": c_path,
                        "paths": paths,
                        "summary": f"git restore --source={source} " + " ".join(paths),
                        "allowlisted": False,
                    }
                )
            continue

        if sub in {"mv", "rm"}:
            # Both mutate the index and the working tree (#5517).
            paths: list[str] = []
            i = 0
            while i < len(sub_args):
                tok = sub_args[i]
                if tok == "--":
                    paths.extend(sub_args[i + 1 :])
                    break
                if tok.startswith("-"):
                    i += 1
                    continue
                paths.append(tok)
                i += 1
            record(
                {
                    "kind": "mv" if sub == "mv" else "rm",
                    "c_path": c_path,
                    "paths": paths,
                    "summary": f"git {sub}" + (f" {' '.join(paths)}" if paths else ""),
                    "allowlisted": False,
                }
            )
            continue

    return intents


def _block_git_mediated(summary: str, main_root: Path, reason: str, hint: str = "") -> int:
    if reason == _UnresolvedWrite.reason or reason.startswith("undecidable_"):
        sys.stderr.write(
            f"BLOCKED by guard-primary-checkout-write: cannot resolve the Git write target "
            f"[{reason}] (issue #5396). Use a literal target and a known working directory.\n"
            + (f"\n{hint}\n" if hint else "")
        )
        return 2
    sys.stderr.write(
        f"BLOCKED by guard-primary-checkout-write: git-mediated write "
        f"'{summary}' would mutate the protected primary checkout "
        f"({main_root}) [{reason}] (issue #5396).\n\n"
        "Silent shell cwd resets have applied worker patches into primary "
        "before — never run git apply/add/stash-pop or path-checkout against "
        "the primary tree. Use an explicit worktree:\n\n"
        "  git -C .worktrees/dispatch/<agent>/<task> apply /tmp/worker.diff\n"
        "  # or: cd .worktrees/dispatch/<agent>/<task> && git apply …\n\n"
        "Rescue clean (allowed): git checkout -- <path>  or  git restore <path>\n"
        "Emergency override (one-shot): LEARN_UK_ALLOW_PRIMARY_GIT_WRITE=1\n\n"
        "Hook source: agents_extensions/shared/hooks/"
        "guard-primary-checkout-write.py\n"
    )
    return 2


# ---------------------------------------------------------------------------
# decision
# ---------------------------------------------------------------------------


_PARSE_FAILURE = "$__UNDECIDABLE_SHELL_PARSE__"  # `_tokenize` could not read the command
_UNRESOLVED_REF_RE = re.compile(r"\$\{[^}]*\}?|\$[A-Za-z_][A-Za-z0-9_]*|\$[0-9@*#?$!-]|\$\(|`|\$\[|~[^/]*")


def _unresolved_ref(word: str) -> tuple[str, str]:
    """The first unknown expansion in ``word`` as text to show, and as written."""
    rest = str(word)[word.unresolved_at :]
    match = _UNRESOLVED_REF_RE.match(rest)
    ref = match.group(0) if match else rest[:2]
    if ref in ("$", "$(", "`", "$["):
        # The parser keeps only a bare ``$`` for a quoted ``"$(...)"`` it reads separately.
        return "a command substitution ($(...) or backticks) or another computed value", ref
    return ref, ref


def _unknown_cwd_hint(source: Optional[ShellWord], subject: str, accepted: str) -> str:  # noqa: UP045
    """Name what left ``subject``'s working directory unknown, and an accepted form (#2497)."""
    if source is not None and getattr(source, "unresolved_at", None) is not None:
        cause = (
            f"an earlier cd, pushd, env -C, uv --directory, UV_WORKING_DIR or git -C went to '{source.raw}', "
            f"and the guard cannot resolve {_unresolved_ref(source)[0]} in it"
        )
    else:
        cause = "an earlier cd, pushd, popd, env -C or uv --directory left it unknown"
    return (
        f"The working directory for {subject} is unknown: {cause}. The guard cannot prove the write "
        f"stays outside the protected primary checkout.\nAccepted: {accepted}."
    )


def _unresolved_hint(word: str) -> str:
    """Name a word's first unknown expansion and one accepted way to write the same file (#2497)."""
    text = str(word)
    at = getattr(word, "unresolved_at", None)
    if at is None:
        return ""
    rest = text[at:]
    if rest.startswith(_PARSE_FAILURE):
        return (
            "The guard could not parse this command (an unbalanced quote, or nesting deeper than it "
            "reads), so it cannot tell which file the command writes. Fix the quoting or split the "
            "command, and write to a literal path inside your task worktree or task scratch."
        )
    ref, raw_ref = _unresolved_ref(word)
    if ref != raw_ref:
        example = ""
    else:
        plain = _VAR_REF_RE.fullmatch(ref)
        value = f"<value of ${plain.group(1) or plain.group(2)}>" if plain else f"<value of {ref}>"
        example = f", for example '{text[:at]}{value}{rest[len(ref) :]}'"
    return (
        f"The guard cannot resolve {ref} in this write target, so it cannot prove the file stays "
        "outside the protected primary checkout. It knows a variable only when assigned once in "
        'this same command to a literal value as its own statement (S=/abs/dir; ... > "$S/out") '
        'or earlier in one && chain (S=/abs/dir && ... > "$S/out"), plus $LU_TASK_SCRATCH, '
        "$TMPDIR and $HOME while unchanged. Re-assigned variables, readonly/declare/typeset/local, "
        "loop variables, $(...) output, conditional assignments, other inherited variables, and "
        "every variable after a command wrapper (env, command, builtin, exec, sudo, xargs, nice, "
        "timeout, ...) or eval/source/unknown command stay unknown.\n"
        f"Accepted: spell the path literally inside your task worktree or task scratch{example}."
    )


class _UnresolvedWrite:
    """Decision for a path whose location depends on an unknown shell value."""

    allowed = False
    reason = "unresolved_shell_variable"

    def __init__(self, word: str) -> None:
        self.message = _unresolved_hint(word)


class _UndecidableWrite:
    allowed = False

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message


def _resolve(path_str: str, cwd: str, *, expand_user: bool = True) -> Path:
    """Resolve a possibly-relative target against the payload cwd.

    Bash words arrive already tilde-expanded (``_expand_word``), so they pass
    ``expand_user=False``: a ``~`` still present there was quoted and is literal.
    """
    path = Path(path_str).expanduser() if expand_user else Path(path_str)
    if not path.is_absolute():
        path = Path(cwd) / path
    return path


def _final_component_matches(pattern: str, name: str) -> bool:
    """Match a shell final-component pattern, including brace alternatives."""
    for start, char in enumerate(pattern):
        if char != "{":
            continue
        depth = 0
        alternatives: list[str] = []
        part_start = start + 1
        for end in range(start, len(pattern)):
            if pattern[end] == "{":
                depth += 1
            elif pattern[end] == "}":
                depth -= 1
                if depth == 0:
                    alternatives.append(pattern[part_start:end])
                    if len(alternatives) > 1:
                        return any(
                            _final_component_matches(pattern[:start] + alternative + pattern[end + 1 :], name)
                            for alternative in alternatives
                        )
                    break
            elif pattern[end] == "," and depth == 1:
                alternatives.append(pattern[part_start:end])
                part_start = end + 1
    # Bash globs do not match a leading dot unless the pattern starts with it.
    return (not name.startswith(".") or pattern.startswith(".")) and fnmatch.fnmatchcase(name, pattern)


def _bash_path_decision(word: str, base: str, wc, main_root: Path) -> object:
    """Containment decision for one expanded Bash path word.

    A word holding any unknown expansion is blocked outright: the unknown value
    may be absolute, empty or contain ``..``, so no literal prefix proves the
    path stays out of the primary checkout.
    """
    if getattr(word, "unresolved_at", None) is not None:
        return _UnresolvedWrite(word)
    reason = getattr(word, "decision_reason", None)
    if reason is not None:
        if reason == "undecidable_write_target_after_cd" or getattr(word, "cwd_source", None) is not None:
            accepted = (
                "write to an absolute path inside your task worktree or task scratch, for example "
                f"'<absolute task directory>/{word}'"
            )
            subject = f"the relative write target '{word}'"
            return _UndecidableWrite(reason, _unknown_cwd_hint(getattr(word, "cwd_source", None), subject, accepted))
        unresolved_src = getattr(word, "unresolved_source", None)
        if unresolved_src is not None and getattr(unresolved_src, "unresolved_at", None) is not None:
            ref = _unresolved_ref(unresolved_src)[0]
            return _UndecidableWrite(
                reason,
                f"The guard cannot resolve {ref} in the nested command string '{unresolved_src.raw}', "
                "so it cannot prove writes stay outside the protected primary checkout.\n"
                "Accepted: run the command directly with literal paths inside your task worktree or task scratch.",
            )
        return _UndecidableWrite(reason, "Use a literal target and a known working directory.")
    if re.search(r"[*?\[\]{}]", word):
        parts = Path(word).parts
        first = next(i for i, part in enumerate(parts) if re.search(r"[*?\[\]{}]", part))
        prefix = Path(*parts[:first]) if first else Path(".")
        prefix = _resolve(str(prefix), getattr(word, "base", None) or base, expand_user=False).resolve()
        # Directory globs and ** can descend from an ancestor. A final-component
        # glob reaches the primary only if it matches the next path component.
        directory_glob = first < len(parts) - 1 or "**" in word
        may_reach_primary = prefix == main_root
        if prefix in main_root.parents:
            may_reach_primary = directory_glob or _final_component_matches(
                parts[-1], main_root.relative_to(prefix).parts[0]
            )
        if main_root in prefix.parents:
            may_reach_primary = not _evaluate_write(prefix / "__guard_glob_probe__", wc, main_root).allowed
        if may_reach_primary:
            return _UndecidableWrite(
                "undecidable_glob_write_target",
                "A glob or brace target may resolve inside the primary checkout. Use a literal path.",
            )
    base = getattr(word, "base", None) or base
    target = _resolve(word, base, expand_user=False)
    # Cwd resolves relative words only. Its Git metadata is worker-controlled
    # and must never select the checkout whose files are protected.
    return _evaluate_write(target, wc, main_root)


def _label(word: str) -> str:
    raw = getattr(word, "raw", word)
    return word if raw == word else f"{raw}→{word}"


def _block_uncertain(reason: str, hint: str = "") -> int:
    sys.stderr.write(
        f"BLOCKED by guard-primary-checkout-write: cannot classify a possible primary write [{reason}]. "
        "Use a literal target from a known dispatch worktree cwd.\n" + (f"\n{hint}\n" if hint else "")
    )
    return 2


def _block_wrapper_option(word: str) -> int:
    sys.stderr.write(
        "BLOCKED by guard-primary-checkout-write: cannot classify the command behind a wrapper "
        f"[undecidable_wrapper_option] at {word!r}.\n\n"
        "This guard reads env, exec, nice, nohup, stdbuf, sudo, time, timeout and uv run only "
        "through a small set of plain options. Any other option (env -S or --argv0, exec -a, -c "
        "or -l, time -f, bundled or abbreviated options) or an unknown $expansion between the "
        "wrapper and its command can change which command runs, where and with which "
        "environment, so the command is refused wherever it runs.\n\n"
        "Run the command without that option, or spell its words literally.\n"
        "Hook source: agents_extensions/shared/hooks/guard-primary-checkout-write.py\n"
    )
    return 2


def _block_ansi_c_quoting() -> int:
    sys.stderr.write(
        "BLOCKED by guard-primary-checkout-write: Bash ANSI-C quoting ($'...') is refused "
        "[ansi_c_quoting] (issue #10633).\n\n"
        "This guard does not model how Bash decodes $'...' escapes, so it cannot tell which file "
        "such a command writes. An unquoted $ directly followed by ' is refused, also across a "
        "backslash-newline and in nested eval / sh -c strings. Inside single or double quotes "
        "$' is plain text, unless the command also holds a backslash-newline, a comment (#), a "
        "here-document (<<), a command substitution ($( or backticks), $[, (( or ${...}; then "
        "any $' is refused.\n\n"
        "Write command words, options and paths as plain literal text.\n"
        "Only to generate escape-decoded file CONTENT inside your dispatch worktree, printf %b "
        "is available there:\n\n"
        "  cd .worktrees/dispatch/<agent>/<task> && printf '%b' 'a\\tb\\n' > data.txt\n\n"
        "That is for data only: never use it to build command words, options or paths. "
        "It does not make protected paths writable.\n"
        "Hook source: agents_extensions/shared/hooks/guard-primary-checkout-write.py\n"
    )
    return 2


def _sibling_git_invocation(command: str, cwd: str) -> bool:
    """Usability rail for literal argv in the root owning this hook (#9309).

    This intentionally does not extend the shell parser. It runs before that
    parser; the module's primary-root and effect checks provide the boundary.
    """
    if any(c in command for c in "\n\r;$`&|<>(){}[]*?~\\"):
        return False
    if any(key in os.environ for key in (
        "PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONSTARTUP", "PYTHONINSPECT", "PYTHONSAFEPATH",
    )):
        return False
    # Python loads the package before this module executes: preventing cache
    # writes must be a session setting, not something the module sets too late.
    if os.environ.get("PYTHONDONTWRITEBYTECODE") != "1":
        return False
    try:
        words = shlex.split(command)
        from lu_machinery.common.repo_root import product_root

        root = product_root().resolve(strict=True)
        execution = Path(cwd)
        if not execution.is_absolute() or execution.resolve(strict=True) != root:
            return False
        from lu_machinery.common.repo_root import machinery_root

        for relative in _package_init_files(_SIBLING_GIT_MODULE):
            source = machinery_root().parent / relative
            if not source.is_file() or source.resolve(strict=True) != source:
                return False
        marker = root / ".git"
        if marker.is_dir():
            primary = root
        else:
            pointer = marker.read_text().strip()
            if not pointer.startswith("gitdir: "):
                return False
            git_dir = Path(pointer[8:])
            git_dir = git_dir if git_dir.is_absolute() else root / git_dir
            common_raw = Path((git_dir / "commondir").read_text().strip())
            common = common_raw if common_raw.is_absolute() else git_dir / common_raw
            primary = common.resolve(strict=True).parent
        interpreter = str(primary / ".venv/bin/python")
        interpreters = {interpreter}
        if root == primary:
            interpreters.add(".venv/bin/python")
        if len(words) < 4 or words[0] not in interpreters or words[1:3] != ["-m", _SIBLING_GIT_MODULE]:
            return False
        if not Path(interpreter).is_file():
            return False
        args = words[3:]
        if args == ["--help"]:
            return True
        if len(args) not in (3, 4) or args[0] not in {"status", "sync-main", "worktree-remove"}:
            return False
        if args[1] != "--repo" or not re.fullmatch(r"[A-Za-z0-9_-]+", args[2]):
            return False
        return len(args) == (4 if args[0] == "worktree-remove" else 3) and (
            len(args) == 3 or Path(args[3]).is_absolute()
        )
    except (OSError, RuntimeError, StopIteration, ValueError):
        return False


def _sibling_git_refusal() -> int:
    sys.stderr.write(
        "BLOCKED: the sibling maintenance usability rail requires one complete literal invocation from the root owning this hook.\n"
        "The module and its primary-root checks provide the security boundary; this hook is a usability rail.\n"
        "Set PYTHONDONTWRITEBYTECODE=1 in the session first; use the shared project's absolute interpreter.\n"
        "No interpreter options, PYTHONPATH, prefixes, nested shells, redirects or trailing commands.\n"
        "Copyable examples from the primary root (use the shared absolute interpreter from a dispatch root):\n"
        f"  .venv/bin/python -m {_SIBLING_GIT_MODULE} status --repo infra-private\n"
        f"  .venv/bin/python -m {_SIBLING_GIT_MODULE} sync-main --repo infra-private\n"
        f"  .venv/bin/python -m {_SIBLING_GIT_MODULE} worktree-remove --repo infra-private '/absolute/sibling/.worktrees/dispatch/codex/finished task'\n"
    )
    return 2


# AGY tool name -> (guarded tool name, AGY argument, guarded argument). Any non-shell name
# takes the structured write rules. AGY 1.5.5 has no other file-writing tool; its remaining
# tools (read_file, search, MCP, subagents) take no write target this guard can classify.
_AGY_WRITE_TOOLS = {
    "write_file": ("write_file", "Path", "file_path"),
    "edit_file": ("edit_file", "Path", "file_path"),
    "run_command": ("Bash", "CommandLine", "command"),
}


def _agy_payload(payload: dict) -> dict | None:
    """The guarded shape of an AGY ``toolCall``; None when it cannot be classified."""
    call = payload["toolCall"]
    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
        return None
    mapped = _AGY_WRITE_TOOLS.get(call["name"])
    if mapped is None:
        return {}
    tool_name, source, key = mapped
    args, cwd = call.get("args"), payload.get("cwd")
    value = args.get(source) if isinstance(args, dict) else None
    if (
        not isinstance(value, str)
        or (key == "file_path" and not value)
        or not isinstance(cwd, str)
        or not os.path.isabs(cwd)
    ):
        return None
    tool_input = {key: value}
    if "Cwd" in args:
        if not isinstance(args["Cwd"], str) or not os.path.isabs(args["Cwd"]):
            return None
        tool_input["cwd"] = args["Cwd"]
    return {"tool_name": tool_name, "cwd": cwd, "tool_input": tool_input}


def _agy_main(payload: dict) -> int:
    """Decide an AGY call and answer in AGY's stdout contract."""
    import io
    from contextlib import redirect_stderr

    reason = io.StringIO()
    with redirect_stderr(reason):
        try:
            guarded = _agy_payload(payload)
            code = _block_uncertain("malformed_agy_tool_call") if guarded is None else _main(guarded)
        except Exception:
            code = _block_uncertain("agy_inspection_failed")
    if code == 0:
        sys.stderr.write(reason.getvalue())
        return 0
    print(json.dumps({"decision": "deny", "reason": reason.getvalue() or "BLOCKED by guard-primary-checkout-write."}))
    return 0


def _main(payload: dict | None) -> int:
    if payload is None:
        return _block_uncertain("malformed_hook_payload")
    tool_name = _tool_name(payload)
    if not tool_name:
        return 0

    if "tool_input" in payload and not isinstance(payload["tool_input"], dict):
        return _block_uncertain("malformed_tool_input")

    tool_input = _tool_input(payload)
    cwd = _payload_cwd(payload)
    command = ""

    if is_shell_tool(tool_name):
        raw_command = tool_input.get("command", "")
        if not isinstance(raw_command, str):
            return _block_uncertain("malformed_hook_command")
        command = raw_command
        # #10633: refuse ANSI-C quoting before any parse or early return.
        if _has_ansi_c_quoting(command):
            return _block_ansi_c_quoting()
        if not command.strip(" \t\n"):
            return 0
        try:
            words = shlex.split(command)
        except ValueError:
            words = []  # The existing shell parser handles malformed commands.
        raw_targets = []
    else:
        raw_targets = write_tool_targets(tool_input)

    # Git commands mutate outside shell redirections/write-tool payloads, so
    # retain their parsed intents for the primary-checkout containment pass.
    git_intents: list[dict[str, object]] = []
    if is_shell_tool(tool_name) and command:
        try:
            git_intents = bash_git_write_intents(command, cwd=cwd)
        except _AnsiCQuotingRefused:
            return _block_ansi_c_quoting()
        except Exception:
            return _block_uncertain("undecidable_git_command")

    wc = _load_containment()

    if wc is None:
        return _block_uncertain("containment_unavailable")

    try:
        protected_roots = _protected_repo_roots(wc)
    except Exception:
        return _block_uncertain("product_root_unavailable")

    if is_shell_tool(tool_name) and any(
        words[i : i + 2] == ["-m", _SIBLING_GIT_MODULE] for i in range(len(words) - 1)
    ):
        return 0 if _sibling_git_invocation(command, cwd) else _sibling_git_refusal()

    if is_shell_tool(tool_name):
        try:
            parse_roots = list(protected_roots)
            try:
                cwd_root = wc.resolve_main_root(cwd)
            except wc.NotAGitRepositoryError:
                pass
            else:
                # Preserve cwd's parser refusals without changing configured Git-write policy.
                if wc.is_protected_branch(cwd_root) and cwd_root not in parse_roots:
                    parse_roots.append(cwd_root)
            for root in parse_roots:
                raw_targets.extend(bash_write_targets(command, cwd=cwd, main_root=root))
        except ShellPreprocessLimit:
            return _block_uncertain("nested_shell_command")
        except _AnsiCQuotingRefused:
            return _block_ansi_c_quoting()
        except _UndecidableWrapper as exc:
            return _block_wrapper_option(str(exc))

    # --- #5396: git-mediated mutations against the primary worktree ----------
    allow_primary_git = os.environ.get("LEARN_UK_ALLOW_PRIMARY_GIT_WRITE", "") == "1"
    if is_shell_tool(tool_name) and command and git_intents and not allow_primary_git:
        try:
            redirects = set(wc.GIT_REDIRECT_ENV_KEYS)
            protected_targets: list[tuple[Path, object]] | None = None
            protected_common_dirs: set[Path] = set()
            for intent in git_intents:
                summary = str(intent.get("summary") or "git write")
                options = intent.get("git_options") or []
                environment = intent.get("git_environment") or frozenset()
                if (
                    redirects.intersection(environment) or redirects.intersection(os.environ)
                    or any(name.startswith("GIT_CONFIG") for name in environment)
                    or intent.get("git_config_redirected")
                ):
                    return _block_uncertain("undecidable_git_environment")
                if intent.get("kind") == "unparsed_option":
                    return _block_uncertain("undecidable_git_global_option")
                if intent.get("unsafe_paths"):
                    return _block_uncertain("undecidable_git_apply_unsafe_paths")
                unresolved = [option for option in options if getattr(option, "unresolved_at", None) is not None]
                if unresolved:
                    hint = _unresolved_hint(unresolved[0])
                    return _block_git_mediated(summary, protected_roots[0], "unresolved_shell_variable", hint)
                segment_cwd = intent.get("segment_cwd", cwd)
                if not isinstance(segment_cwd, str):
                    hint = _unknown_cwd_hint(
                        intent.get("cwd_source"),
                        f"'{summary}'",
                        "run it with git -C <absolute task worktree> from a known directory",
                    )
                    return _block_uncertain("undecidable_git_cwd_after_cd", hint)
                if protected_targets is None:
                    # Protected roots are resolved once per command so a linked worktree
                    # of one configured protected root is not misclassified as a foreign
                    # repository when checked against another configured protected root (#1717).
                    protected_targets = [(root, wc.resolve_git_worktree(root, [])) for root in protected_roots]
                    protected_common_dirs = {protected.common_dir for _, protected in protected_targets}
                target = wc.resolve_git_worktree(segment_cwd, options)
                git_cwd = target.cwd
                output_paths = list(intent.get("output_paths") or [])
                output_bases = [str(git_cwd)]
                if output_paths:
                    process_cwd = _git_process_cwd(segment_cwd, options)
                    if process_cwd != str(git_cwd):
                        output_bases.append(process_cwd)
                for intent_root, protected in protected_targets:
                    for raw in output_paths:
                        for base in output_bases:
                            decision = _bash_path_decision(raw, base, wc, intent_root)
                            if not decision.allowed:
                                return _block_git_mediated(summary, intent_root, decision.reason, decision.message)
                    if not wc.is_protected_branch(intent_root):
                        continue
                    if intent.get("kind") == "worktree_remove":
                        for raw in intent.get("paths") or []:
                            decision = _bash_path_decision(raw, str(git_cwd), wc, intent_root)
                            if not decision.allowed:
                                return _block_git_mediated(summary, intent_root, decision.reason, decision.message)
                        continue
                    # Git mutates the work tree, not its cwd: a cwd inside a dispatch
                    # worktree can still select the primary (`--work-tree`), and a
                    # work tree that contains the primary reaches it too (#29).
                    reaches_primary = (
                        wc.classify_repo_path(target.worktree, cwd=intent_root) == "primary_checkout"
                        or protected.worktree.is_relative_to(target.worktree)
                    )
                    # A foreign index can still explicitly target our primary.
                    # A worktree belonging to another configured protected root is not a
                    # foreign repository once we have verified it does not reach this primary.
                    if target.common_dir != protected.common_dir and not reaches_primary:
                        if target.common_dir in protected_common_dirs:
                            continue
                        if not _is_plain_foreign_git_write(command):
                            return _block_uncertain("foreign_git_target_requires_plain_git_write")
                        continue
                    # Primary Git metadata stays protected even with a foreign worktree.
                    if wc.classify_repo_path(git_cwd, cwd=intent_root) != "primary_checkout":
                        if target.git_dir == protected.common_dir:
                            return _block_git_mediated(summary, intent_root, reason="git_mediated_primary_worktree")
                        if not reaches_primary:
                            continue
                    # Rescue forms restore the primary from its own index, never another one.
                    if intent.get("allowlisted") and target.git_dir == protected.common_dir:
                        continue
                    paths = list(intent.get("paths") or [])
                    if not paths:
                        # Whole-tree mutator (apply / am / stash pop|apply / bare add).
                        return _block_git_mediated(summary, intent_root, reason="git_mediated_primary_worktree")
                    # Path-scoped mutators: block if any path is a protected primary write.
                    for raw in paths:
                        # Magic pathspecs (`:/`, `:(top)`, `:!`) select from the work-tree root, not Git's cwd.
                        if raw.startswith(":"):
                            return _block_git_mediated(summary, intent_root, reason="git_pathspec_magic")
                        decision = _bash_path_decision(raw, str(git_cwd), wc, intent_root)
                        if not decision.allowed:
                            return _block_git_mediated(summary, intent_root, decision.reason, decision.message)
        except Exception:
            return _block_uncertain("undecidable_git_target")

    if not raw_targets:
        return 0

    try:
        decisions: list[tuple[str, object]] = []
        for raw, decision_root in ((raw, root) for raw in raw_targets for root in protected_roots):
            if is_shell_tool(tool_name):
                # Words were expanded from same-command assignments (#5404 /
                # #8500); any unknown value blocks (_bash_path_decision).
                decision = _bash_path_decision(raw, cwd, wc, decision_root)
            else:
                target = _resolve(raw, cwd)
                decision = _evaluate_write(target, wc, decision_root)
            decisions.append((raw, decision))
    except Exception:
        return _block_uncertain("undecidable_write_target")

    for raw, decision in decisions:
        if not decision.allowed:
            if isinstance(decision, (_UnresolvedWrite, _UndecidableWrite)):
                sys.stderr.write(
                    f"BLOCKED by guard-primary-checkout-write: cannot resolve the write target "
                    f"'{_label(raw)}' for {tool_name} [{decision.reason}].\n\n"
                    f"{decision.message}\n"
                )
                return 2
            sys.stderr.write(
                f"BLOCKED by guard-primary-checkout-write: {tool_name} would write "
                f"'{_label(raw)}' inside a protected primary checkout "
                f"[{decision.reason}].\n\n"
                "The primary checkout must stay clean on `main`. Do all write "
                "work in a dispatch worktree instead:\n\n"
                "  git worktree add .worktrees/dispatch/<agent>/<task> "
                "-b <agent>/<task>\n"
                "  cd .worktrees/dispatch/<agent>/<task>\n"
                "  # ...edits, commits, push, PR...\n\n"
                f"{decision.message}\n"
                "Hook source: agents_extensions/shared/hooks/"
                "guard-primary-checkout-write.py\n"
            )
            return 2

    return 0


def _bypass_agent_shims() -> None:
    """Send this guard's own read-only git probes to the real git.

    Agent sessions put command shims first on PATH. They police agent
    commands, not the containment probes, and each shimmed call costs several
    extra processes, which stretches hook latency under load. PATH stays
    unchanged when no real git remains without the shims.
    """
    import shutil

    direct = os.pathsep.join(
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if Path(entry).parts[-3:] != (_MACHINERY, "agent_runtime", "shims")
    )
    if shutil.which("git", path=direct):
        os.environ["PATH"] = direct


def main() -> int:
    try:
        payload = _read_payload()
        if payload is not None and "toolCall" in payload:
            return _agy_main(payload)
        return _main(payload)
    except Exception:
        print("BLOCKED by guard-primary-checkout-write: cannot inspect command.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    _bypass_agent_shims()
    sys.exit(main())
