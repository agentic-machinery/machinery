#!/usr/bin/env python3
"""PreToolUse guard - block clear secret-value dumps (#M-5 / #1908).

Reads the Claude Code hook payload on stdin (JSON with `tool_input.command`) and
exits 2 (block) when a Bash command would print known secret values into the
transcript. Exit 0 (allow) otherwise.

This guard is deliberately narrow. It catches high-confidence dump shapes only:

  - environment and declaration dumps, named `printenv`, and unsafe filters
  - inline interpreter environment access and environment pseudo-file reads
  - expanding here-documents and here-strings
  - redirected environment dumps displayed later in the same command
  - commands reading sensitive file operands, except value-free checks
  - `grep` / `rg` / `ugrep` reading dotenv-style secret files without a
    key-only/count transform
  - `echo` / `printf` expanding known secret environment variables
  - `scripts.session_supervisor worker-env` environment views, including the
    explicit `--all` form

It also refuses full-command-line process kills that can match the invoking
shell: `pkill -f`, and a `pgrep -f` anywhere in the same invocation as a `kill`
whose operands are not literal numeric PIDs. The secret override does not
apply to them, nor to a command too deep or malformed to read whole.

Every rule reads the command as the shell will: POSIX words with quotes and
escapes resolved, so a quoted commit message stays one word and a split-quoted
word (`'e'nv`) is the word it spells. Text the shell could not parse, such as an
unterminated quote, is refused. This is defense-in-depth, not a sandbox.

`--known-only [--log FILE]` is the rule for the hook of a whole server. It
refuses only what it recognises as printing a key. What it cannot read, the
process kills and a harmless filter behind `env` pass. FILE counts the unread
ones by time, program, repository and reason, never with the command.
"""

# Known limits
# A string-matching guard cannot be complete. It does not resolve aliases,
# functions that shadow safe commands, external scripts or file lists, computed
# paths, or arbitrary programs. Interpreter aliases and dynamically assembled
# environment accesses are not modeled. Values loaded by `source .env` or
# `. .env` and printed through other variable names remain a data-flow limit.
# Captured dumps are tracked within one invocation, not across separate events.
# Variable-name tracking covers configured names and suffixes, and their copies.
# Expansions are not evaluated: a word holding one keeps its `$` spelling and
# is opaque, so a shell script it could supply is refused.
# Interpreter string literals are read as written, decoded and joined with
# adjacent literals; strings built at run time remain a limit.
# Explicit override and value-free transform policies remain trusted boundaries.
# Interpreter identifier mentions are default-denied, including os.environ[k].
# Import aliases (import os as o), getattr(os, "environ") and
# __import__("os").environ do not bypass literal identifier checks; dynamically
# constructing those attribute names with string concatenation still can.
# Command aliases, functions shadowing commands, external script files, computed
# paths and interpreter aliases such as renamed binaries remain limits.
# ENVIRONMENT_API_INVENTORY covers the documented whole-environment APIs the
# authors enumerated for each listed language as of 2026-10-11, with the limits
# above and below. Aliasing global environment objects before reading them is a
# known limit, for example `const p = process; p.env` and `const {env} = process`.
# This class includes object aliasing and destructuring of the global environment
# object, including assignment destructuring and Deno/Bun destructuring.
# Literal `import {env} from "process"` has a row.
# Generic process launchers that inherit the environment are another known
# limit, including asyncio.create_subprocess_exec/shell, pty.spawn,
# os.posix_spawn* and subprocess calls of arbitrary programs. Rows for dumpers
# named literally in command text remain enforced.
# Python/Lua getenv require a name; invalid no-name calls deny conservatively.
# Node binding is undocumented; getBuiltinModule('os') alone does not dump the
# environment. Both are conservative namespace denials required by this policy.
# nt.environ, Go and Rust are out of scope, including FFI. Existing compatibility
# denials do not imply support for those runtimes.
# Stopping rule: a missing identifier blocks only when it is a documented
# standard-library API of a listed language returning the whole environment or
# a report containing it in one call, writable in command text without aliasing
# or launching another program, and absent from the table. All else is Consider.
# grep -c TOKEN .env and cp .env backup remain conservative denials even though
# those operations do not print values.
# Process-kill facts are collected per invocation without data flow, so a
# full-match pgrep beside any nonliteral kill is refused. eval, `env -S`,
# scripts fed to a shell on stdin and abbreviated long options are not
# modeled. Only the launchers in _WRAPPER_OPTIONS plus `env` and `xargs` are
# resolved; others such as setsid, doas or find -exec are not.

from __future__ import annotations

import itertools
import json
import os
import re
import stat
import sys
import time
import unicodedata

# Don't write __pycache__ next to deployed hooks (#9108).
sys.dont_write_bytecode = True
try:
    from agents_extensions.shared.hooks.shell_redirects import _redirect_target_dynamic
    from agents_extensions.shared.hooks.shell_shlex import (
        ShellPreprocessLimit,
        match_double_dollar,
        preprocess_shell_command,
        skippable_heredoc_delimiters,
        strip_skippable_heredoc_bodies,
    )
    from agents_extensions.shared.hooks.shell_shlex import (
        _quote_after as shell_quote_after,
    )
except Exception as exc:
    print(f"guard dependency unavailable: shell_shlex ({exc})", file=sys.stderr)
    raise SystemExit(2) from exc
try:
    from lu_machinery.common import json_depth
except Exception as exc:
    print(f"guard dependency unavailable: json_depth ({exc})", file=sys.stderr)
    raise SystemExit(2) from exc
# Hook payloads carry free-form tool input; deeper JSON is refused, not parsed (json_depth).
_PAYLOAD_MAX_DEPTH = 512

SEPARATORS = {"&&", "||", ";", "&", "\n"}
DISPLAY_FILE_COMMANDS = {"cat", "bat", "less", "head", "tail"}
# Language, documented API family, detector kind, spelling after normalization.
# identifier rows deny mentions except approved literal lookups; literal rows
# reuse the shell command rules on program strings, never lowercase bare env.
ENVIRONMENT_API_INVENTORY = (
    # Python: os.environ, including mapping views/copies (docs.python.org/3/library/os.html).
    ("python", "os.environ", "identifier", r"(?i:os(?:\.environ|\[environ\])|environ)"),
    # Python: os.environb is the complete bytes mapping, not an environ prefix.
    ("python", "os.environb", "identifier", r"(?i:os(?:\.environb|\[environb\])|environb)"),
    # Python: os.getenv requires a name; aliases retain the getenv identifier.
    ("python", "os.getenv", "identifier", r"(?i:os\.getenv|getenv)"),
    # Python: os.getenvb requires a bytes name.
    ("python", "os.getenvb", "identifier", r"(?i:os\.getenvb|getenvb)"),
    # Python: posix.environ (docs.python.org/3/library/posix.html), inherited bytes mapping.
    ("python", "posix.environ", "identifier", r"(?i:posix\.environ)"),
    # Python: os.popen/system/exec*/spawn*, subprocess run/Popen/call/check_*/get*output.
    (
        "python",
        "os/subprocess child dumpers",
        "literal",
        r"(?:popen|Popen|system|exec\w*|spawn\w*|run|call|check_call|check_output|getoutput|getstatusoutput)\(",
    ),
    # Node: process.env, dot/bracket access (nodejs.org/api/process.html).
    ("node", "process.env", "identifier", r"(?i:process(?:\.env|\[env\]))"),
    # Node: require('node:process').env/report and static import/destructuring of env.
    (
        "node",
        "process module env/report",
        "identifier",
        r"(?:require|import)\((?:node:)?process\)(?:\.(?:env|report)|\[(?:env|report)\])",
    ),
    # Node: importing the complete env object transfers the mapping, so deny aliases.
    (
        "node",
        "process module env imports",
        "identifier",
        r"(?:import|const|let|var)\x00?\{[^}]*\benv\b[^}]*\}(?:=\x00?require\((?:node:)?process\)|\x00?from\x00?(?:node:)?process)",
    ),
    # Node: process.report contains environmentVariables, even through a report alias.
    ("node", "process.report", "identifier", r"(?i:process(?:\.report|\[report\]))"),
    # Node: report.getReport includes environment values unless explicitly excluded.
    ("node", "report.getReport", "identifier", r"(?i:getreport)"),
    # Node: report.writeReport writes that report, possibly to a visible descriptor.
    ("node", "report.writeReport", "identifier", r"(?i:writereport)"),
    # Node: process.binding is an undocumented internal namespace, conservatively denied.
    ("node", "process.binding", "identifier", r"(?i:process(?:\.binding|\[binding\]))"),
    # Node: process.getBuiltinModule loads built-ins, conservatively denied as a namespace.
    ("node", "process.getBuiltinModule", "identifier", r"(?i:process(?:\.getbuiltinmodule|\[getbuiltinmodule\]))"),
    # Node: child_process exec/execFile/spawn/fork and synchronous variants inherit env.
    ("node", "child_process dumpers", "literal", r"(?:exec|execFile|spawn|fork)(?:Sync)?\("),
    # Deno: env.toObject/get (docs.deno.com/api/deno/~/Deno.Env).
    ("deno", "Deno.env", "identifier", r"(?i:deno(?:\.env|\[env\]))"),
    # Deno: Command and legacy run can execute literal environment dumpers.
    ("deno", "Deno.Command/run dumpers", "literal", r"(?:Command|run)\("),
    # Bun: Bun.env, process.env and import.meta.env (bun.sh/docs/runtime/environment-variables).
    ("bun", "Bun.env/import.meta.env", "identifier", r"(?i:(?:bun|import\.meta)(?:\.env|\.?\[env\]))"),
    # Bun: spawn/spawnSync and the shell $ tagged template inherit env.
    ("bun", "Bun.spawn/shell dumpers", "literal", r"spawn(?:Sync)?\(|\$`"),
    # Ruby: ENV and every ENV method such as to_h/to_a/each (docs.ruby-lang.org/en/master/ENV.html).
    ("ruby", "ENV", "identifier", r"ENV"),
    # Ruby: Kernel system/exec/spawn/backticks, IO.popen and Open3 capture*/popen*/pipeline*.
    ("ruby", "Kernel/IO/Open3 dumpers", "literal", r"(?:system|exec|spawn|popen|capture\w*|popen\w*|pipeline\w*)\("),
    # Ruby: %x command literals (docs.ruby-lang.org/en/master/syntax/literals_rdoc.html).
    (
        "ruby",
        "%x command literals",
        "command_literal",
        r"%x\s*(?:\((?P<paren>[^)]*)\)|\{(?P<brace>[^}]*)\}|\[(?P<bracket>[^]]*)\]|<(?P<angle>[^>]*)>|(?P<delimiter>[^\w\s])(?P<value>.*?)(?P=delimiter))",
    ),
    # Perl: %ENV, qualified hashes and $ENV{NAME} (perldoc.perl.org/variables/%25ENV).
    ("perl", "%ENV/$ENV", "identifier", r"(?i:%(?:main::|::)?env|\$(?:main::|::)?env)"),
    # Perl: Env imports or ties the environment (perldoc.perl.org/Env).
    ("perl", "Env module", "identifier", r"(?:use|require)(?:\x00|\()Env|tie\x00?\(?%[^;]*,\x00?Env"),
    # Perl: system/exec/readpipe/backticks/open pipes (perldoc.perl.org/perlfunc).
    ("perl", "Perl child dumpers", "literal", r"(?:system|exec|readpipe|open)\("),
    # Perl: qx command literals (perldoc.perl.org/perlop, Quote-Like Operators).
    (
        "perl",
        "qx command literals",
        "command_literal",
        r"qx\s*(?:\((?P<paren>[^)]*)\)|\{(?P<brace>[^}]*)\}|\[(?P<bracket>[^]]*)\]|<(?P<angle>[^>]*)>|(?P<delimiter>[^\w\s])(?P<value>.*?)(?P=delimiter))",
    ),
    # PHP: $_ENV (php.net/manual/en/reserved.variables.environment.php).
    ("php", "$_ENV", "identifier", r"(?i:\$_env)"),
    # PHP: $_SERVER (php.net/manual/en/reserved.variables.server.php), includes CLI env.
    ("php", "$_SERVER", "identifier", r"(?i:\$_server)"),
    # PHP: getenv() returns the whole env (php.net/manual/en/function.getenv.php).
    ("php", "getenv", "identifier", r"(?i:getenv)"),
    # PHP: filter_input_array reads complete input mappings; related calls without
    # literal keys deny conservatively (php.net/manual/en/function.filter-input-array.php).
    (
        "php",
        "filter input environment/server",
        "identifier",
        r"(?i:filter_(?:input_array|var_array|input)\(INPUT_(?:SERVER|ENV))",
    ),
    # PHP: apache_getenv is a named Apache subprocess-env lookup, never a bulk API.
    ("php", "apache_getenv", "identifier", r"(?i:apache_getenv)"),
    # PHP: phpinfo/INFO_ENVIRONMENT (php.net/manual/en/function.phpinfo.php).
    ("php", "phpinfo", "identifier", r"(?i:phpinfo)"),
    # PHP: get_defined_vars may include loaded superglobals in the current scope.
    ("php", "get_defined_vars", "identifier", r"(?i:get_defined_vars)"),
    # PHP: $GLOBALS includes superglobals (php.net/manual/en/reserved.variables.globals.php).
    ("php", "$GLOBALS", "identifier", r"(?i:\$globals)"),
    # PHP: exec/system/passthru/shell_exec/popen/proc_open/backticks inherit env.
    ("php", "PHP child dumpers", "literal", r"(?:exec|system|passthru|shell_exec|popen|proc_open)\("),
    # Lua: os.getenv(name) only; no standard bulk accessor (lua.org/manual/5.4/manual.html).
    ("lua", "os.getenv", "identifier", r"(?i:os\.getenv|getenv)"),
    # Lua: os.execute/io.popen may run environment dumpers.
    ("lua", "os.execute/io.popen dumpers", "literal", r"(?:execute|popen)\("),
    # Lua: long bracket strings in child commands (lua.org/manual/5.4/manual.html#3.1).
    ("lua", "long bracket child literals", "command_literal", r"\[(?P<equals>=*)\[(?P<value>.*?)\](?P=equals)\]"),
    # Awk: ENVIRON mapping (GNU gawk manual, Auto-set Variables).
    ("awk", "ENVIRON", "identifier", r"ENVIRON"),
    # Shell: printenv [NAME] (GNU coreutils manual, printenv invocation).
    ("shell", "printenv", "command", "printenv"),
    # Shell: env without a utility (GNU coreutils manual, env invocation).
    ("shell", "env", "command", "env"),
    # Shell: set without arguments (GNU Bash manual, Bourne Shell Builtins).
    ("shell", "set", "command", "set"),
    # Shell: export -p (GNU Bash manual, Bourne Shell Builtins).
    ("shell", "export -p", "command", "export"),
    # Shell: declare -p (GNU Bash manual, Bash Builtins).
    ("shell", "declare -p", "command", "declare"),
    # Shell: typeset -p, synonym of declare (GNU Bash manual, Bash Builtins).
    ("shell", "typeset -p", "command", "typeset"),
    # Shell: compgen -e/-A export enumerates names only; conservative inventory denial.
    ("shell", "compgen -e/-A export", "command", "compgen"),
    # Shell/Linux: strings or any reader of /proc/*/environ uses the sensitive-file rule.
    ("shell", "/proc/*/environ", "file", "/proc/*/environ"),
    # Rust: std::env is reserved as a language-object identifier; execution is not modeled.
    ("rust", "std::env", "identifier", r"std::env"),
    # Go: os.Environ/syscall.Environ and os/exec (pkg.go.dev/os); go run is out of scope.
    ("go", "os.Environ/syscall.Environ/os/exec", "out_of_scope", "go run"),
    # Compatibility: previously denied identifier aliases, including foreign runtimes.
    ("compatibility", "getenvironment/printenv/os.env", "identifier", r"(?i:getenvironment|printenv|os\.env)"),
)
ENV_DUMP_COMMANDS = {spelling for _, _, kind, spelling in ENVIRONMENT_API_INVENTORY if kind == "command"}
GREP_COMMANDS = {"grep", "rg", "ugrep"}
SHELL_COMMANDS = {"bash", "sh", "zsh", "dash", "ksh", "eval", "source", "."}
NON_PRINTING_COMMANDS = {"test", "[", "stat", "ls", "true", "false", ":"}
SAFE_DOTENV_SUFFIXES = (".example", ".sample", ".template", ".dist")
KNOWN_SECRET_VARS = {
    "ANTHROPIC_API_KEY",
    "DAGGER_CLOUD_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "OPENAI_API_KEY",
}
WORKER_ENV_MODULE = "lu_machinery.session_supervisor"
WORKER_ENV_MODULES = frozenset({WORKER_ENV_MODULE, "scripts.session_supervisor"})
WORKER_ENV_COMMAND = "worker-env"

_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*\Z", re.DOTALL)
_VAR_REF_RE = re.compile(
    r"\$(?:\{!(?P<indirect>[A-Za-z_][A-Za-z0-9_]*)\}|"
    r"\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)(?::[-=?+][^}]*)?\}|"
    r"(?P<plain>[A-Za-z_][A-Za-z0-9_]*))"
)


def _read_payload() -> dict | None:
    try:
        payload = json_depth.loads(sys.stdin.read() or "{}", max_depth=_PAYLOAD_MAX_DEPTH)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _command(payload: dict) -> str:
    return (payload.get("tool_input") or {}).get("command") or ""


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


def _collapse_shell_line_continuations(command: str) -> str:
    """Remove Bash's escaped newlines before splitting command statements."""
    out: list[str] = []
    single = False
    double = False
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and not single and index + 1 < len(command):
            following = command[index + 1]
            if following != "\n":
                out.extend((char, following))
            index += 2
            continue
        if char == "'" and not double:
            single = not single
        elif char == '"' and not single:
            double = not double
        out.append(char)
        index += 1
    return "".join(out)


# Bash operators, longest first; a word never equals one, since quoting keeps it a word.
_OPERATORS = (
    "&>>", "<<<", "<<-", "&>", ">>", ">|", "&&", "||", ";;", "|&", "<<", "<>", ">&", "<&",
    ">", "<", "|", "&", ";", "(", ")", "\n",
)  # fmt: skip
_OPERATOR_START = frozenset("&<>|;()\n")
# A word value that needs no quoting to keep its meaning in any reader.
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_./:=,+@%-]+")
_DESCRIPTOR = re.compile(r"[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\}")
_NAME_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PARAMETER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")
# A Python program glued to `-c` after Python's options that take no value (3.12 to 3.14).
_PYTHON_GLUED_PROGRAM = re.compile(r"-[bBdEhiIOPqRsSuvVx]*c(.+)\Z", re.DOTALL)
# Operators after which the next word is a redirection target, not a command word.
_REDIRECT_OPERATORS = frozenset({"<", ">", ">>", "<>", ">|", "&>", "&>>", "<<", "<<-", "<<<", ">&", "<&"})
# Of those, the ones whose word Bash never brace-expands (here-strings and here-document delimiters).
_LITERAL_OPERAND_OPERATORS = frozenset({"<<", "<<-", "<<<"})
# Reserved words after which the next word is still in command position.
_COMMAND_OPENERS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"})


_UNDECIDABLE = "__UNDECIDABLE_SECRET_COMMAND__"


class _Word(str):
    """A shell word in canonical spelling, with the exact `value` the command receives.

    The spelling keeps an unquoted `NAME=` prefix visible and expansions inside
    double quotes; `value` resolves every quote and escape and leaves each
    expansion spelled; `dynamic` says whether the word holds an expansion.
    """

    value = ""
    dynamic = False


def _expansion_end(text: str, start: int) -> int:
    """End of the `${...}`, `$(...)`, `$((...))` or backtick expansion at `start`."""
    if text[start] == "`":
        end = start + 1
        while end < len(text):
            if text[end] == "\\":
                end += 2
            elif text[end] == "`":
                return end + 1
            else:
                end += 1
        raise ValueError("unterminated backtick")
    closer = "}" if text[start + 1] == "{" else ")"
    depth = 1
    quote = ""
    end = start + 2
    while end < len(text):
        char = text[end]
        if char == "\\" and quote != "'":
            end += 2
            continue
        # Bash reads `$$` as one token before `$'`, `$(` or `${`.
        if quote != "'" and (pid_end := match_double_dollar(text, end)) is not None:
            end = pid_end
            continue
        if quote:
            if char == quote:
                quote = ""
            elif quote == '"' and (char == "`" or text.startswith(("${", "$("), end)):
                end = _expansion_end(text, end)
                continue
        elif text.startswith("$'", end):
            end = _ansi_c_end(text, end)
            continue
        elif char in "'\"":
            quote = char
        elif char == "`" or text.startswith(("${", "$("), end):
            end = _expansion_end(text, end)
            continue
        elif closer == ")" and char == "(":
            depth += 1
        elif char == closer:
            depth -= 1
            if not depth:
                return end + 1
        end += 1
    raise ValueError("unterminated expansion")


def _parameter_end(text: str, start: int) -> int | None:
    """End of the expansion starting at `start`, or None for a literal `$`."""
    if text[start] == "`" or text.startswith(("${", "$("), start):
        return _expansion_end(text, start)
    name = _PARAMETER_NAME.match(text, start + 1)
    return name.end() if name else None


def _ansi_c_value(text: str, start: int) -> tuple[str, int]:
    """Decode the `$'...'` word at `start`; refuse escapes whose Bash meaning is not modelled."""
    end = start + 2
    while end < len(text) and text[end] != "'":
        end += 2 if text[end] == "\\" else 1
    if end >= len(text):
        raise ValueError("unterminated ANSI-C quote")
    body = text[start + 2 : end]
    if not _ansi_c_modelled(body):
        raise ValueError("ANSI-C escape whose Bash meaning is not modelled")
    return _ANSI_C_MODELLED_ESCAPE.sub(_ansi_c_escape, body), end + 1


def _ansi_c_escape(match: re.Match[str]) -> str:
    """The character one modelled ANSI-C escape stands for; literal text stays as written."""
    if match[1] or match[2]:
        return chr(int(match[1], 16) if match[1] else int(match[2], 8))
    return {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}.get(match[0][1], match[0][1])


def _double_quoted_parts(text: str, start: int) -> tuple[list[tuple[str, str]], int]:
    """Parts of the double-quoted string opening at `start`, and the index after it."""
    parts: list[tuple[str, str]] = []
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '"':
            return parts, index + 1
        if char == "\\" and index + 1 < len(text) and text[index + 1] in '$`"\\\n':
            if text[index + 1] != "\n":
                parts.append(("lit", text[index + 1]))
            index += 2
            continue
        if char in "$`":
            end = _parameter_end(text, index)
            if end is not None:
                parts.append(("exp", text[index:end]))
                index = end
                continue
        parts.append(("lit", char))
        index += 1
    raise ValueError("unterminated double quote")


def _spell(parts: list[tuple[str, str]]) -> str:
    """Canonical spelling: source for unquoted literals, else a quoting `_strip_quotes` undoes exactly."""
    if all(kind == "src" for kind, _ in parts):
        return "".join(text for _, text in parts)
    if all(kind != "exp" for kind, _ in parts):
        value = "".join(text for _, text in parts)
        return value if _PLAIN_VALUE.fullmatch(value) else "'" + value.replace("'", "'\\''") + "'"
    # A plain `$NAME` is braced, so literal text after it can never extend the name.
    return (
        '"'
        + "".join(
            re.sub(r"\A\$([A-Za-z_][A-Za-z0-9_]*)\Z", r"${\1}", text)
            if kind == "exp"
            else re.sub(r'([\\"$`])', r"\\\1", text)
            for kind, text in parts
        )
        + '"'
    )


def _canonical_word(parts: list[tuple[str, str]]) -> _Word:
    """Spell one word; an unquoted `NAME=` prefix stays visible as an assignment."""
    prefix = ""
    if parts and parts[0][0] == "src" and (assignment := _NAME_ASSIGNMENT.match(parts[0][1])):
        prefix = assignment.group()
        parts = [("src", parts[0][1][len(prefix) :]), *parts[1:]]
    spelled = _spell(parts)
    word = _Word(prefix + spelled)
    word.value = prefix + _strip_quotes(spelled)
    word.dynamic = any(kind == "exp" for kind, _ in parts)
    return word


# Brace expansion stops here rather than build more words; past it the command is refused.
_BRACE_LIMIT = 1024
_BRACE_OPENERS = 256
_BRACE_WORK = 1_000_000
_BRACED_PARAMETER = re.compile(r"(\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]))")
_BRACE_SEQUENCE = re.compile(r"(-?[0-9]+|[A-Za-z])\.\.(-?[0-9]+|[A-Za-z])(?:\.\.(-?[0-9]+))?")
# Same-kind endpoints and a second `..`: past an invalid step Bash leaves the brace as written.
_SEQUENCE_ENDPOINTS = re.compile(r"(-?[0-9]+|[A-Za-z])\.\.(-?[0-9]+|[A-Za-z])\.\.")
# A `+` sign or a number past 64 bits, which Bash reads its own way; the command is refused.
_SEQUENCE_UNMODELLED = re.compile(r"(?:\A|\.\.)\+|[0-9]{19}")
# A unit is one unquoted character, one quoted or escaped character, or one expansion.
_Unit = tuple[str, str]


def _brace_sequence(text: str) -> list[str] | None:
    """The words of a `{x..y[..step]}` body, as Bash generates them, or None."""
    match = _BRACE_SEQUENCE.fullmatch(text)
    if not match:
        return None
    start, end, step_text = match.groups()
    step = abs(int(step_text or "1")) or 1
    numeric = start.lstrip("-").isdigit()
    if numeric != end.lstrip("-").isdigit():
        return None
    low, high = (int(start), int(end)) if numeric else (ord(start), ord(end))
    if abs(high - low) // step >= _BRACE_LIMIT:
        raise ValueError("brace expansion too large")
    values = range(low, high + (1 if high >= low else -1), step if high >= low else -step)
    if not numeric:
        if ord("\\") in values:
            # Bash quote-removes the backslash it generates, leaving an empty word.
            raise ValueError("letter sequence across the backslash")
        return [chr(value) for value in values]
    # Bash pads every number to the widest endpoint when either endpoint has a leading zero.
    padded = any(re.match(r"-?0[0-9]", endpoint) for endpoint in (start, end))
    width = max(len(start), len(end)) if padded else 0
    return [f"{value:0{width}d}" for value in values]


def _brace_expand(
    units: list[_Unit], first: int = 0, budget: list[int] | None = None, starts: frozenset[int] = frozenset({0})
) -> list[list[_Unit]]:
    """Expand the unquoted braces of one word, left to right, as Bash does.

    Braces before `first` are already literal. `starts` holds the indices that
    begin the word, a brace alternative or the text after a brace, which Bash
    expands as texts of their own: a brace closes inside its text, and a `{}`
    that begins one is literal. `budget` caps the units built across the
    whole expansion; past it, or past the word and opener limits, the word is
    refused.
    """
    budget = [_BRACE_WORK] if budget is None else budget
    if sum(unit == ("src", "{") for unit in units) > _BRACE_OPENERS:
        raise ValueError("too many braces to expand")
    for start in range(first, len(units)):
        if units[start] != ("src", "{"):
            continue
        if units[start + 1 : start + 2] == [("src", "}")]:
            # Bash never opens a brace at a `{}` that begins a text (find's placeholder),
            if start in starts:
                continue
            # nor at one after a backslash-escaped blank, which units cannot tell from a quoted one.
            if start and units[start - 1] in {("lit", " "), ("lit", "\t")}:
                raise ValueError("brace after a blank whose quoting is not modelled")
        depth = 0
        commas: list[int] = []
        dots = False
        # Bash expands each text alone, so a brace closes inside the text it opens in.
        limit = min((index for index in starts if index > start), default=len(units))
        for end in range(start, limit):
            kind, char = units[end]
            if kind != "src":
                continue
            if char == "{":
                depth += 1
            elif char == "}":
                # Bash reads a top-level `}` before any comma or `..` as a
                # literal and keeps looking (`{a},b}` is `a}` `b`).
                if depth == 1 and not commas and not dots:
                    continue
                depth -= 1
                if not depth:
                    break
            elif char == "," and depth == 1:
                commas.append(end)
            elif (
                char == "."
                and depth == 1
                and units[end + 1 : end + 2] == [("src", ".")]
                and units[end + 2 : end + 3] != [("src", "}")]
            ):
                dots = True
        else:
            continue
        if commas:
            bounds = [start, *commas, end]
            alternatives = [units[left + 1 : right] for left, right in itertools.pairwise(bounds)]
        else:
            # Bash 5.2 drops the braces of `{x..","y}` and 5.3 keeps them.
            if ("lit", ",") in units[start + 1 : end]:
                raise ValueError("quoted comma in a brace with `..`, which Bash versions read differently")
            # Quoted characters and expansions never form a sequence field.
            spelled = "".join(char if kind == "src" else "\0" for kind, char in units[start + 1 : end])
            if _SEQUENCE_UNMODELLED.search(spelled):
                raise ValueError("brace sequence field that Bash reads its own way")
            sequence = _brace_sequence(spelled)
            if sequence is None:
                ends = _SEQUENCE_ENDPOINTS.match(spelled)
                if ends and ends[1].lstrip("-").isdigit() == ends[2].lstrip("-").isdigit():
                    # Bash 5.2 expands a brace nested in such a sequence and 5.3 keeps it literal.
                    if ("src", "{") in units[start + 1 : end]:
                        raise ValueError("brace inside an invalid-step sequence, which Bash versions read differently")
                    # Valid endpoints, invalid step: Bash keeps the whole brace and expands the text after it alone.
                    return _brace_expand(units, end + 1, budget, starts | {end + 1})
                # Otherwise Bash leaves only this opening brace as written and reads on.
                continue
            alternatives = [[("src", char) for char in value] for value in sequence]
        words: list[list[_Unit]] = []
        for alternative in alternatives:
            word = [*units[:start], *alternative, *units[end + 1 :]]
            budget[0] -= len(word)
            if budget[0] < 0:
                raise ValueError("brace expansion too large")
            shift = len(alternative) - (end + 1 - start)
            inner = frozenset(
                {
                    *(index for index in starts if index < start),
                    start,
                    start + len(alternative),
                    *(index + shift for index in starts if index > end),
                }
            )
            # The braces before `start` stayed literal, so the rest of the word is read from there.
            words.extend(_brace_expand(word, start, budget, inner))
            if len(words) > _BRACE_LIMIT:
                raise ValueError("brace expansion too large")
        return words
    return [units]


def _brace_words(parts: list[tuple[str, str]]) -> list[_Word]:
    """The canonical words Bash makes from one word by brace expansion."""
    units = [
        unit
        for kind, text in parts
        for unit in ([(kind, text)] if kind == "exp" or not text else [(kind, char) for char in text])
    ]
    words: list[_Word] = []
    for word in _brace_expand(units):
        # Bash drops an unquoted word that expands to nothing.
        if not word or all(kind == "src" and not text for kind, text in word):
            continue
        # Join each run of literal units once; expansions stay separate parts.
        merged: list[tuple[str, str]] = []
        run_kind, run = "", []
        for kind, text in word:
            if kind != run_kind or kind == "exp":
                if run:
                    merged.append((run_kind, "".join(run)))
                run_kind, run = kind, []
            run.append(text)
        if run:
            merged.append((run_kind, "".join(run)))
        # Parameters expand after braces, so an unquoted `$` that braces put
        # before a name (`{$,}NAME`) is an expansion; quoted text stays literal.
        if any(kind == "src" and ("${" in text or "$[" in text) for kind, text in merged):
            raise ValueError("expansion assembled by brace expansion")
        expanded = [
            ("exp" if kind == "src" and _BRACED_PARAMETER.fullmatch(piece) else kind, piece)
            for kind, text in merged
            for piece in (_BRACED_PARAMETER.split(text) if kind == "src" else [text])
            if piece or kind != "src"
        ]
        words.append(_canonical_word(expanded or [("src", "")]))
    return words


def _lex(command: str) -> list[str]:
    """Split shell text into operators and POSIX words, quotes and escapes resolved.

    Each word comes back in a canonical spelling whose `value` is exact, and a
    quoted operator character can never read as syntax. Expansions stay spelled
    inside double quotes. Brace expansion follows Bash: never on a redirection
    or here-string operand, nor on an assignment before the command name.
    Raises ValueError for text the shell would not parse (an unterminated quote
    or expansion).
    """
    if "\0" in command:
        # An argument string ends at NUL, so the shell would run a different command.
        raise ValueError("NUL in shell text")
    tokens: list[str] = []
    parts: list[tuple[str, str]] = []
    unquoted: list[str] = []
    started = False
    command_start = True
    # The operator whose operand the next word is, or "" for an ordinary word.
    redirect_target = ""

    def settle() -> None:
        if unquoted:
            parts.append(("src", "".join(unquoted)))
            unquoted.clear()

    def add(kind: str, text: str) -> None:
        nonlocal started
        if kind == "src":
            unquoted.append(text)
        else:
            settle()
            parts.append((kind, text))
        started = True

    def flush() -> None:
        nonlocal started, command_start, redirect_target
        settle()
        if started:
            target = redirect_target
            assignment = (
                command_start and not target and parts[0][0] == "src" and bool(_NAME_ASSIGNMENT.match(parts[0][1]))
            )
            braces = (
                target not in _LITERAL_OPERAND_OPERATORS
                and not assignment
                and any(kind == "src" and "{" in text for kind, text in parts)
            )
            words = _brace_words(parts) if braces else [_canonical_word(parts)]
            if target and len(words) != 1:
                # Bash refuses a redirection whose operand expands to other than one word.
                raise ValueError("ambiguous redirect")
            tokens.extend(words)
            redirect_target = ""
            if not target and not assignment and not (words and words[0] in _COMMAND_OPENERS):
                command_start = False
        parts.clear()
        started = False

    index = 0
    while index < len(command):
        char = command[index]
        if char in " \t":
            flush()
            index += 1
        elif char in _OPERATOR_START:
            operator = next(op for op in _OPERATORS if command.startswith(op, index))
            index += len(operator)
            settle()
            descriptor = "".join(text for _, text in parts)
            if (
                char in "<>"
                and parts
                and all(kind == "src" for kind, _ in parts)
                and _DESCRIPTOR.fullmatch(descriptor)
                and not (descriptor.isdigit() and int(descriptor) > 2147483647)
            ):
                parts.clear()
                started = False
                # Descriptor 0 is the default input; spell it as Bash reads it.
                default = descriptor.isdigit() and not int(descriptor) and char == "<"
                tokens.append(operator if default else descriptor + operator)
            else:
                flush()
                tokens.append(operator)
            redirect_target = operator if operator in _REDIRECT_OPERATORS else ""
            if not redirect_target:
                command_start = True
        elif char == "\\":
            if command.startswith("\\\n", index):
                index += 2
                continue
            if index + 1 == len(command):
                # Bash keeps or drops a backslash that ends its input by how the last line began.
                raise ValueError("backslash at the end of shell text")
            add("lit", command[index + 1])
            index += 2
        elif char == "'":
            end = command.find("'", index + 1)
            if end < 0:
                raise ValueError("unterminated single quote")
            add("lit", command[index + 1 : end])
            index = end + 1
        elif command.startswith("$'", index):
            value, index = _ansi_c_value(command, index)
            add("lit", value)
        elif char == '"' or command.startswith('$"', index):
            quoted_parts, index = _double_quoted_parts(command, index + (char == "$"))
            settle()
            parts.extend(quoted_parts or [("lit", "")])
            started = True
        elif char in "$`" and (end := _parameter_end(command, index)) is not None:
            add("exp", command[index:end])
            index = end
        else:
            add("src", char)
            index += 1
    flush()
    return tokens


def _tokenize(command: str) -> list[str]:
    """Split a command into the operators and canonical words the shell reads."""
    try:
        return _lex(preprocess_shell_command(command))
    except ValueError:
        return [_UNDECIDABLE]


def _strip_quotes(token: str) -> str:
    """The value of a word: exact for a lexer word, else single quotes hold `'\\''` and double quotes escapes."""
    if isinstance(token, _Word):
        return token.value
    if len(token) >= 2 and token[0] == token[-1] == "'":
        return token[1:-1].replace("'\\''", "'")
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return re.sub(r"\\(.)", r"\1", token[1:-1], flags=re.DOTALL)
    return token


# ANSI-C escapes that unicode_escape decodes as Bash does: named controls, quotes,
# and two-digit hex or octal for a nonzero ASCII byte. Bash truncates at NUL, wraps
# octal past \377, emits raw bytes past \x7f and reads \e, \c, \u and \? differently.
_ANSI_C_MODELLED_ESCAPE = re.compile(r"\\(?:[abfnrtv\\'\"]|x([0-9A-Fa-f]{2})|([0-7]{1,3}))")


def _ansi_c_modelled(body: str) -> bool:
    index = body.find("\\")
    while index >= 0:
        match = _ANSI_C_MODELLED_ESCAPE.match(body, index)
        if match is None:
            return False
        if match[1] or match[2]:
            value = int(match[1], 16) if match[1] else int(match[2], 8)
            if not 0 < value < 0x80:
                return False
        index = body.find("\\", match.end())
    return True


def _is_single_quoted(token: str) -> bool:
    return len(token) >= 2 and token[0] == token[-1] == "'"


def _is_assignment(token: str) -> bool:
    return bool(_ASSIGNMENT_RE.match(_strip_quotes(token)))


def _heredoc_delimiters(line: str) -> list[tuple[str, bool, bool]] | None:
    """Keep only the shared parser's unambiguous here-doc delimiters."""
    return skippable_heredoc_delimiters(line)


def _strip_heredoc_bodies(command: str) -> str:
    return strip_skippable_heredoc_bodies(
        command, opener_transform=_strip_shell_comments, body_substitutions=_substitution_fragments
    )


def _substitution_fragments(line: str) -> list[str]:
    """Keep only executable substitutions from an unquoted heredoc line."""
    return [line[start:end] for start, end, _ in _substitution_spans(line, heredoc=True)]


def _is_command_brace(token: str, segment: list[str]) -> bool:
    """Bash treats a separate brace as syntax only at command position."""
    if token not in {"{", "}"}:
        return False
    if not segment:
        return True
    if token == "}":
        return False
    if len(segment) == 1 and segment[0] in {"then", "else", "do", "!"}:
        return True
    if len(segment) == 2:
        name, suffix = segment
        return bool(
            (suffix == "()" and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name))
            or (name == "function" and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", suffix))
        )
    return bool(
        len(segment) == 3
        and segment[0] == "function"
        and segment[2] == "()"
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", segment[1])
    )


def _pipeline_events(command: str) -> list[tuple[str, list[list[str]]]]:
    """Return tokenized shell events: `('pipe', pipeline)`, `('(', [])`, `(')', [])`, or `(sep, [])`."""
    tokens = _tokenize(command)
    events: list[tuple[str, list[list[str]]]] = []
    pipeline: list[list[str]] = []
    segment: list[str] = []

    def flush_segment() -> None:
        nonlocal segment
        if segment:
            pipeline.append(segment)
            segment = []

    def flush_pipeline() -> None:
        nonlocal pipeline
        flush_segment()
        if pipeline:
            events.append(("pipe", pipeline))
            pipeline = []

    for token in tokens:
        if token in {"|", "|&"}:
            flush_segment()
        elif token in SEPARATORS or token in {"(", ")", ";;"} or _is_command_brace(token, segment):
            flush_pipeline()
            events.append((token, []))
        else:
            segment.append(token)
    flush_pipeline()
    return events


def _pipelines(command: str) -> list[list[list[str]]]:
    """Return command pipelines of shell words, split on pipes and separators."""
    return [pipeline for kind, pipeline in _pipeline_events(command) if kind == "pipe"]


# Wrapper: (short options taking a value, long options taking a value,
# short and long options that only look a command up and never run it,
# positional operands before the command).
_WRAPPER_OPTIONS = {
    "sudo": (
        "CDghpRrtTUu",
        {
            "--chdir",
            "--chroot",
            "--close-from",
            "--command-timeout",
            "--group",
            "--host",
            "--other-user",
            "--prompt",
            "--role",
            "--type",
            "--user",
        },
        {"-e", "-K", "-l", "-V", "-v", "--edit", "--list", "--remove-timestamp", "--validate", "--version"},
        0,
    ),
    "exec": ("a", set(), set(), 0),
    "time": ("fo", {"--format", "--output"}, set(), 0),
    "nice": ("n", {"--adjustment"}, set(), 0),
    "stdbuf": ("ioe", {"--input", "--output", "--error"}, set(), 0),
    "timeout": ("ks", {"--kill-after", "--signal"}, set(), 1),
    "command": ("", set(), {"-v", "-V"}, 0),
    "nohup": ("", set(), set(), 0),
    "builtin": ("", set(), set(), 0),
    "busybox": ("", set(), {"--help", "--install", "--list", "--list-full"}, 0),
}


def _after_wrapper_options(seg: list[str], i: int, wrapper: str, redirects: list[str]) -> int:
    """Return the index after a wrapper's options and operands, or -1 for a lookup.

    Redirections may sit anywhere among them; they are moved to `redirects`.
    """
    value_letters, value_longs, lookups, positionals = _WRAPPER_OPTIONS[wrapper]
    value_pending = False
    options = True
    while i < len(seg):
        skip = _redirection_skip_count(seg[i])
        if skip:
            redirects.extend(seg[i : i + skip])
            i += skip
            continue
        word = _strip_quotes(seg[i])
        if value_pending:
            value_pending = False
            i += 1
            continue
        if options and word == "--":
            options = False
            i += 1
            continue
        if not options or not word.startswith("-") or word == "-":
            if not positionals:
                return i
            positionals -= 1
            options = False
            i += 1
            continue
        i += 1
        if word.startswith("--"):
            name = word.split("=", 1)[0]
            if name in lookups:
                return -1
            value_pending = name in value_longs and "=" not in word
            continue
        for index, letter in enumerate(word[1:], 1):
            if f"-{letter}" in lookups:
                return -1
            if letter in value_letters:
                value_pending = index == len(word) - 1
                break
    return i


def _command_at(seg: list[str]) -> tuple[str, list[str], int] | None:
    """Return `(command, raw_args, index)` after simple wrappers/assignments."""
    i = 0
    redirects: list[str] = []
    # A function body's first command shares its segment with the definition
    # opener; later body commands are split at semicolons as usual.
    if len(seg) >= 3 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\(\)", seg[0]) and seg[1] == "{":
        i = 2
    elif len(seg) >= 4 and seg[0] == "function" and seg[2] == "{":
        i = 3
    reserved = {
        "{",
        "}",
        "(",
        ")",
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "while",
        "until",
        "for",
        "select",
        "do",
        "done",
        "case",
        "in",
        "esac",
        "!",
    }
    while i < len(seg) and _strip_quotes(seg[i]) in reserved:
        i += 1
    while i < len(seg):
        while i < len(seg) and _is_assignment(seg[i]):
            i += 1
        if i >= len(seg):
            return None
        skip = _redirection_skip_count(seg[i])
        if skip:
            redirects.extend(seg[i : i + skip])
            i += skip
            continue
        wrapper = _strip_quotes(seg[i]).rsplit("/", 1)[-1]
        if wrapper in _WRAPPER_OPTIONS:
            i = _after_wrapper_options(seg, i + 1, wrapper, redirects)
            if i < 0:
                return None
            continue
        if wrapper == "env":
            j = i + 1
            value_pending = False
            while j < len(seg):
                token = _strip_quotes(seg[j])
                skip = _redirection_skip_count(seg[j])
                if skip:
                    redirects.extend(seg[j : j + skip])
                    j += skip
                    continue
                if value_pending:
                    # The value of -u, -C or -S is the next non-redirect word.
                    value_pending = False
                    j += 1
                    continue
                if token.isdigit():
                    return "env", redirects + seg[i + 1 :], i
                if _is_assignment(seg[j]):
                    j += 1
                elif token.startswith("--"):
                    value_pending = token in {"--unset", "--chdir", "--split-string", "--argv0"}
                    j += 1
                elif token.startswith("-"):
                    for index, letter in enumerate(token[1:], 1):
                        if letter in "uCSa":
                            value_pending = index == len(token) - 1
                            break
                    j += 1
                else:
                    break
            if j >= len(seg):
                return "env", redirects + seg[i + 1 :], i
            i = j
            continue
        break
    if i >= len(seg):
        return None

    cmd = _strip_quotes(seg[i]).rsplit("/", 1)[-1]
    return cmd, redirects + seg[i + 1 :], i


def _has_override(seg: list[str]) -> bool:
    """True when this command segment opts out with LEARN_UK_SECRETS_OK=1."""
    for token in seg:
        clean = _strip_quotes(token)
        if clean in {"sudo", "time", "nohup", "command"}:
            continue
        if clean == "env":
            continue
        if clean == "LEARN_UK_SECRETS_OK=1":
            return True
        if _is_assignment(clean):
            continue
        return False
    return False


def _is_secret_var_name(name: str) -> bool:
    upper = name.upper()
    return (
        upper in KNOWN_SECRET_VARS
        or upper.endswith("_TOKEN")
        or upper.endswith("_API_KEY")
        or upper.endswith("_PAT")
        or upper.endswith("_SECRET")
    )


def _expanded_secret_var(arg: str, copied: set[str] | None = None, named: dict[str, str] | None = None) -> str | None:
    if _is_single_quoted(arg):
        return None
    # Check each unescaped dollar position: an outer default such as
    # ${x:-${GH_TOKEN}} otherwise consumes the inner reference before finditer
    # can see it. A backslash escapes the next character, itself included.
    index = -1
    while index + 1 < len(arg):
        index += 1
        if arg[index] == "\\":
            index += 1
            continue
        match = _VAR_REF_RE.match(arg, index) if arg[index] == "$" else None
        if match is None:
            continue
        indirect = match.group("indirect")
        if indirect:
            target = (named or {}).get(indirect, "")
            if _is_secret_var_name(target) or target in (copied or ()):
                return target
            continue
        name = match.group("braced") or match.group("plain") or ""
        if _is_secret_var_name(name) or name in (copied or ()):
            return name
    return None


def _path_name(path: str) -> str:
    clean = _strip_quotes(path).rstrip("/")
    if not clean:
        return ""
    return clean.rsplit("/", 1)[-1].lower()


def _is_secrets_directory(path: str) -> bool:
    """True for the singular or plural secret directory and its contents."""
    clean = _strip_quotes(path).replace("\\", "/").lower()
    if not clean or clean == "-":
        return False
    folded = clean.replace("${home}", "~").replace("$home", "~")
    for directory in (".secret", ".secrets"):
        if folded in {f"~/{directory}", f"~/{directory}/", f"~/{directory}/*"}:
            return True
        if folded.startswith(f"~/{directory}/") or folded.startswith(f"~/{directory}*"):
            return True
        if f"/{directory}/" in folded or folded.endswith(f"/{directory}") or folded.endswith(f"/{directory}/*"):
            return True
    return False


def _is_known_secret_file(path: str) -> bool:
    clean = _strip_quotes(path).lower()
    if not clean or clean == "-":
        return False
    if _is_secrets_directory(clean):
        return True
    name = _path_name(clean)
    if clean in {"~/.aws/credentials", "$home/.aws/credentials", "${home}/.aws/credentials", "~/.bash_secrets"}:
        return True
    if clean.endswith("/.aws/credentials"):
        return True
    if name in {".env", ".envrc", ".bash_secrets", "id_rsa"}:
        return True
    if name.endswith(".env") or name.endswith(".pem"):
        return True
    return name.startswith(".env.") and not name.endswith(SAFE_DOTENV_SUFFIXES)


def _cut_is_key_only(args: list[str]) -> bool:
    fields_one = False
    delimiter_equals = False
    i = 0
    while i < len(args):
        token = _strip_quotes(args[i])
        if token in {"-f", "--fields"} and i + 1 < len(args):
            fields_one = _strip_quotes(args[i + 1]) == "1"
            i += 2
            continue
        if token.startswith("-f"):
            fields_one = token[2:] == "1"
        if token.startswith("--fields="):
            fields_one = token.split("=", 1)[1] == "1"
        if token in {"-d", "--delimiter"} and i + 1 < len(args):
            delimiter_equals = _strip_quotes(args[i + 1]) == "="
            i += 2
            continue
        if token == "-d=" or token == "--delimiter==":
            delimiter_equals = True
        if token.startswith("--delimiter="):
            delimiter_equals = token.split("=", 1)[1] == "="
        i += 1
    return fields_one and delimiter_equals


def _has_short_flag(args: list[str], flag: str) -> bool:
    for arg in args:
        token = _strip_quotes(arg)
        if token == f"-{flag}":
            return True
        if token.startswith("-") and not token.startswith("--") and flag in token[1:]:
            return True
    return False


def _grep_is_key_only(args: list[str]) -> bool:
    """Accept only anchored patterns that cannot consume an equals or value."""
    if not (_has_short_flag(args, "o") or "--only-matching" in args):
        return False
    if _has_short_flag(args, "v") or "--invert-match" in args:
        return False
    clean = [_strip_quotes(arg) for arg in args]
    patterns = []
    index = 0
    while index < len(clean):
        token = clean[index]
        if token in {"-e", "--regexp"} and index + 1 < len(clean):
            patterns.append(clean[index + 1])
            index += 2
            continue
        if token.startswith("--regexp="):
            patterns.append(token.split("=", 1)[1])
        elif token.startswith("-e") and len(token) > 2:
            patterns.append(token[2:])
        elif token.startswith("-"):
            if token in {"-f", "--file"} or token.startswith(("--file=", "-f")):
                return False
        elif not patterns:
            patterns.append(token)
        index += 1
    return bool(patterns) and all(pattern in {"^[^=]*", "^[^=]+", "^[A-Za-z_][A-Za-z0-9_]*"} for pattern in patterns)


def _is_safe_transform(seg: list[str]) -> bool:
    command = _command_at(seg)
    if command is None:
        return False
    cmd, args, _idx = command
    clean = [_strip_quotes(arg) for arg in args]
    if cmd == "cut":
        return _cut_is_key_only(args)
    if cmd == "jq":
        programs = [arg for arg in clean if not arg.startswith("-")]
        return len(programs) == 1 and re.sub(r"\s+", "", programs[0]) in {
            "keys",
            "keys_unsorted",
            "to_entries|map(.key)",
            "[to_entries[]|.key]",
        }
    if cmd == "wc":
        return clean in [["-l"], ["--lines"]]
    if cmd in GREP_COMMANDS:
        return _grep_is_key_only(args)
    if cmd == "sed":
        return clean in [["s/=.*//"], ["s/=.*$//"], ["-e", "s/=.*//"], ["-e", "s/=.*$//"]]
    if cmd == "awk":
        return len(clean) == 2 and clean[0] == "-F=" and re.sub(r"\s+", "", clean[1]) == "{print$1}"
    return False


def _has_safe_downstream(pipeline: list[list[str]], seg_index: int) -> bool:
    # A later transform cannot undo a value already copied by tee or xargs.
    return len(pipeline) > seg_index + 1 and _is_safe_transform(pipeline[seg_index + 1])


def _without_redirects(args: list[str]) -> list[str]:
    return [_strip_quotes(arg) for arg in _raw_without_redirects(args)]


def _raw_without_redirects(args: list[str]) -> list[str]:
    """Drop redirections, keeping each remaining word's quoting."""
    result = []
    index = 0
    while index < len(args):
        skip = _redirection_skip_count(args[index])
        if skip:
            index += skip
        else:
            result.append(args[index])
            index += 1
    return result


def _stdout_target(args: list[str], substitutions: dict[str, tuple[str, str]] | None = None) -> str | None:
    destinations: dict[str, str | None] = {"1": None, "2": "/dev/stderr"}
    # A command substitution can print any path, `/dev/stdout` included.
    computed = [marker for marker, (prefix, _) in (substitutions or {}).items() if prefix in {"$(", "`"}]
    for index, token in enumerate(args[:-1]):
        raw = args[index + 1]
        dynamic = _redirect_target_dynamic(raw) or any(marker in raw for marker in computed)
        target = "/dev/stderr" if dynamic else _strip_quotes(raw)
        if token in {"&>", "&>>"}:
            destinations["1"] = destinations["2"] = target
            continue
        match = re.fullmatch(r"([0-9]*)(>&|<&|>>?|>\|)", token)
        if not match:
            continue
        spelling, operator = match.groups()
        descriptor = (spelling or ("0" if operator == "<&" else "1")).lstrip("0") or "0"
        if operator in {">&", "<&"}:
            # Bash's descriptor-less >&file redirects both output streams.
            if operator == ">&" and not spelling and not re.fullmatch(r"[0-9]+-?|\-", target):
                destinations["1"] = destinations["2"] = target
                continue
            if re.fullmatch(r"[0-9]+-?", target):
                source = target.rstrip("-").lstrip("0") or "0"
                target = destinations.get(source, "/dev/stderr")
                if _strip_quotes(raw).endswith("-"):
                    destinations[source] = "/dev/null"
            else:
                target = "/dev/null" if target == "-" else "/dev/stderr"
        destinations[descriptor] = target
    return destinations["1"]


_SECRET_FILTER_RE = re.compile(r"(?i)(?:key|token|secret|password)")


def _printenv_arg_is_secret(arg: str) -> bool:
    """True when a printenv operand names or globs a credential."""
    if not arg or arg.startswith("-"):
        return False
    return _is_secret_var_name(arg) or _SECRET_FILTER_RE.search(arg) is not None


def _env_source_reason(segment: list[str]) -> str | None:
    command = _command_at(segment)
    if command is None:
        return None
    cmd, raw_args, _idx = command
    if cmd not in ENV_DUMP_COMMANDS:
        return None
    args = _without_redirects(raw_args)
    if cmd == "compgen":
        if not _has_short_flag(args, "e") and not any(
            args[index : index + 2] == ["-A", "export"] for index in range(len(args))
        ):
            return None
    elif cmd == "printenv":
        names = [arg for arg in args if not arg.startswith("-")]
        if names and not any(_printenv_arg_is_secret(name) for name in names):
            return None
    elif cmd == "set" and args:
        return None
    elif cmd in {"declare", "export", "typeset"}:
        if _has_short_flag(args, "f") and not _has_short_flag(args, "p"):
            return None
        names = [arg for arg in args if not arg.startswith("-")]
        if names and not _has_short_flag(args, "p"):
            return None
        if names and not any(_is_secret_var_name(name) for name in names):
            return None
    return f"`{cmd}` would print shell environment values"


# --known-only, for the hook of a whole server: refuse only what is recognised as printing a key.
# Everything unreadable passes and is noted in `_unread`.
_known_only = False
_unread: list[str] = []
# The folder of the command, for the names in a settings file; None on another server.
_cwd: str | None = None
_AWK_COMMANDS = frozenset({"awk", "gawk", "mawk", "nawk"})
_KNOWN_ONLY_GREP = GREP_COMMANDS | {"egrep", "fgrep"}
# Commands that hand on the lines they read, so a key in the input is still in the output.
_LINE_COMMANDS = DISPLAY_FILE_COMMANDS | _AWK_COMMANDS | {
    "more", "sort", "uniq", "tr", "cut", "sed", "strings", "column", "nl", "tee",
    "base64", "xxd", "od", "hexdump", "paste", "tac", "dd",
}
_ENV_PRINTED = re.compile(
    r"(?:print|pprint|write|dumps|echo|puts|pp?|console\.\w+|var_dump|print_r)\s*\(?\s*"
    r"(?:(?:\w+\.)?(?:dict|str|repr|sorted|list|dumps|stringify|entries|values)\s*\(\s*)*"
    r"(?:(?:os\.)?environb?|(?:process|Bun)\.env|ENV|%ENV|\$_ENV|getenv\(\))"
    r"(?:\.(?:items|values|copy|to_a|to_h|inspect)(?:\(\))?)*\s*(?:[,);\n}]|\Z)"
    r"|\{(?:os\.)?environb?\}"
    r"|for\s+\w+\s*,\s*\w+\s+in\s+(?:sorted\()?(?:os\.)?environb?\.items\(\)\)?\s*:\s*print\("
    r"|(?:run|call|check_call|check_output|Popen|popen|system|exec\w*|spawn\w*)\s*\(?\s*\[?\s*[\"'](?:/usr/bin/)?(?:env|printenv|export -p)[\"']"
)

# Standalone hook safety caps for --known-only regex evaluation, settings reads and unread log size.
_NAME_LIMIT = 1 << 20  # not-a-parameter: standalone hook safety cap on bytes read from a settings file
_LOG_LIMIT = 5 << 20  # not-a-parameter: standalone hook safety cap on unread log size
_GREP_PATTERN_LIMIT = 256  # not-a-parameter: standalone hook ReDoS cap on one pattern length
_GREP_TOTAL_LIMIT = 512  # not-a-parameter: standalone hook ReDoS cap on combined pattern length
_GREP_MAX_PATTERNS = 16  # not-a-parameter: standalone hook ReDoS cap on pattern count
_REGEX_MAX_REPEAT = 32  # not-a-parameter: standalone hook ReDoS cap on {m,n} quantifier bound
_REGEX_MAX_DEPTH = 8  # not-a-parameter: standalone hook ReDoS cap on regex group nesting
_REGEX_MAX_BRANCH_VAR_QUANTS = 3  # not-a-parameter: standalone hook ReDoS cap on variable quantifiers per branch
_REGEX_MAX_TOTAL_QUANTS = 16  # not-a-parameter: standalone hook ReDoS cap on total quantifiers per pattern
_NAME_MATCH_LIMIT = 128  # not-a-parameter: standalone hook ReDoS cap on matched variable-name length

_BRACE_QUANT_RE = re.compile(r"\{(?:(\d+)(?:,(\d*))?|,(\d*))\}")
_SIMPLE_INLINE_FLAG_RE = re.compile(r"\(\?[aiLmsux-]+(?::|\))")


def _bre_to_ere(pattern: str) -> str:
    """Convert basic regular expression operators (\\|, \\(, \\), \\{, \\}, \\+, \\?) to Python regex syntax."""
    out, in_class, i = [], False, 0
    while i < len(pattern):
        ch = pattern[i]
        if in_class:
            step = 2 if ch == "\\" and i + 1 < len(pattern) else 1
            in_class = in_class and not (step == 1 and ch == "]")
            out.append(pattern[i : i + step])
            i += step
        elif ch == "[":
            j = i + 1 + (i + 1 < len(pattern) and pattern[i + 1] == "^")
            j += j < len(pattern) and pattern[j] == "]"
            out.append(pattern[i:j])
            in_class, i = True, j
        elif ch == "\\" and i + 1 < len(pattern):
            out.append(pattern[i + 1] if pattern[i + 1] in "|(){}+?" else pattern[i : i + 2])
            i += 2
        else:
            out.append("\\" + ch if ch in "|(){}+?" else ch)
            i += 1
    return "".join(out)


def _is_safe_regex(pattern: str) -> bool:
    """Return True only when `pattern` is bounded against exponential or heavy polynomial backtracking."""
    if len(pattern) > _GREP_PATTERN_LIMIT:
        return False
    # Stack frame: [has_quant, has_alt, branch_var_quants, max_branch_var_quants].
    stack, total_quants, last_atom, last_group, i = [[0, 0, 0, 0]], 0, None, None, 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= len(pattern) or (pattern[i + 1].isdigit() and pattern[i + 1] != "0"):
                return False
            last_atom, last_group, i = "atom", None, i + 2
        elif ch == "[":
            i += 1 + (i + 1 < len(pattern) and pattern[i + 1] == "^")
            i += i < len(pattern) and pattern[i] == "]"
            while i < len(pattern) and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
            if i >= len(pattern):
                return False
            last_atom, last_group, i = "atom", None, i + 1
        elif ch == "(":
            if len(stack) > _REGEX_MAX_DEPTH:
                return False
            if pattern.startswith("(?:", i):
                i += 3
            elif m := _SIMPLE_INLINE_FLAG_RE.match(pattern, i):
                i = m.end()
                if pattern[i - 1] == ")":
                    last_atom = last_group = None
                    continue
            elif pattern.startswith("(?", i):
                return False
            else:
                i += 1
            stack.append([0, 0, 0, 0])
            last_atom = last_group = None
        elif ch == ")":
            if len(stack) == 1:
                return False
            closed, parent = stack.pop(), stack[-1]
            parent[0] |= closed[0]
            parent[1] |= closed[1]
            parent[2] += max(closed[3], closed[2])
            if parent[2] > _REGEX_MAX_BRANCH_VAR_QUANTS:
                return False
            last_atom, last_group, i = "group", closed, i + 1
        elif ch == "|":
            stack[-1][1], stack[-1][3], stack[-1][2] = 1, max(stack[-1][3], stack[-1][2]), 0
            last_atom, last_group, i = None, None, i + 1
        elif ch in "*+?" or (ch == "{" and (qm := _BRACE_QUANT_RE.match(pattern, i))):
            if last_atom is None or (total_quants := total_quants + 1) > _REGEX_MAX_TOTAL_QUANTS:
                return False
            if ch == "{":
                low = int(qm[1]) if qm[1] else 0
                high = int(qm[2]) if qm[2] else (int(qm[3]) if qm[3] else (None if "," in qm[0] else low))
                if low > _REGEX_MAX_REPEAT or (high is not None and (high > _REGEX_MAX_REPEAT or low > high)):
                    return False
                can_repeat, var_len, i = (high is None or high > 1), (high is None or low != high), qm.end()
            else:
                can_repeat, var_len, i = ch in "*+", True, i + 1
            i += i < len(pattern) and pattern[i] in "?+"
            if last_atom == "group" and last_group and can_repeat and (last_group[0] or last_group[1]):
                return False
            stack[-1][0] = 1
            stack[-1][2] += int(var_len)
            if stack[-1][2] > _REGEX_MAX_BRANCH_VAR_QUANTS:
                return False
            last_atom = last_group = None
        else:
            last_atom, last_group, i = "atom", None, i + 1
    return len(stack) == 1


def _compile_safe_regex(pattern: str, flags: int = 0) -> re.Pattern[str] | None:
    """Compile `pattern` only if it passes `_is_safe_regex`; return None otherwise."""
    if not _is_safe_regex(pattern):
        return None
    try:
        return re.compile(pattern, flags)
    except re.error:
        return None


def _match_line(name: str) -> str:
    """Format one variable name as a bounded `NAME=x` probe line for regex filters."""
    if len(name) > _NAME_MATCH_LIMIT:
        half = _NAME_MATCH_LIMIT // 2
        name = f"{name[:half]}_{name[-half:]}"
    return f"{name}=x"


def _split_top_alt(pattern: str) -> list[str]:
    """Split a regex on top-level `|` outside escapes, character classes, and groups."""
    branches, start, depth, in_class, i = [], 0, 0, False, 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
            i += 1 + (i + 1 < len(pattern) and pattern[i + 1] == "^")
            i += i < len(pattern) and pattern[i] == "]"
            continue
        elif ch in "()":
            depth += 1 if ch == "(" else (-1 if depth else 0)
        elif ch == "|" and depth == 0:
            branches.append(pattern[start:i])
            start = i + 1
        i += 1
    return [*branches, pattern[start:]]


def _find_literal_eq(branch: str) -> tuple[int, int]:
    """Return `(index_of_first_unescaped_eq_outside_class, group_depth_at_eq)` or `(-1, 0)`."""
    depth, in_class, i, n = 0, False, 0, len(branch)
    while i < n:
        ch = branch[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
            i += 1 + (i + 1 < n and branch[i + 1] == "^")
            i += i < n and branch[i] == "]"
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif ch == "=":
            return i, depth
        i += 1
    return -1, 0


def _key_prefix_hits(branch: str, re_flags: int, key_eq: str) -> tuple[bool, str]:
    """For a branch containing a literal `=`, return `(key_prefix_matches_key_eq, val_part)`."""
    eq_idx, depth = _find_literal_eq(branch)
    if eq_idx < 0:
        return True, ""
    key_part, val_part = branch[:eq_idx], branch[eq_idx + 1 :]
    if not key_part or (depth > 0 and "|" in branch):
        return True, val_part
    kpat = _compile_safe_regex(key_part + "=" + (")" * depth), re_flags)
    return (True if kpat is None else (kpat.search(key_eq) is not None)), val_part


def _regex_can_match_eq(pattern: str, re_flags: int = 0) -> bool:
    """True if any atom in `pattern` could match `=` (fail-closed on escapes, flags, or invalid classes)."""
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n or pattern[i + 1] in "=SWDxuUN01234567":
                return True
            i += 2
        elif ch == "[":
            j = i + 1 + (i + 1 < n and pattern[i + 1] == "^")
            j += j < n and pattern[j] == "]"
            while j < n and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            if j >= n:
                return True
            try:
                if re.compile(pattern[i : j + 1], re_flags).fullmatch("="):
                    return True
            except re.error:
                return True
            i = j + 1
        elif ch in ".=":
            return True
        elif pattern.startswith("(?", i):
            if pattern.startswith("(?:", i):
                i += 3
            elif m := _SIMPLE_INLINE_FLAG_RE.match(pattern, i):
                if "s" in m[0] or "m" in m[0]:
                    return True
                i = m.end()
            else:
                return True
        else:
            i += 1
    return False


def _pattern_may_match_row(ere_pat: str, re_flags: int, name: str, *, invert: bool = False) -> bool:
    """True if `ere_pat` may select `NAME=<unknown>` (preserving rows when an unknown value decides)."""
    key_eq, matched = f"{name[:_NAME_MATCH_LIMIT]}=", False
    for branch in _split_top_alt(ere_pat):
        if _find_literal_eq(branch)[0] >= 0:
            key_hits, val_part = _key_prefix_hits(branch, re_flags, key_eq)
            if key_hits and val_part:
                return True
            matched |= key_hits
        else:
            if (bpat := _compile_safe_regex(branch, re_flags)) is None:
                return True
            if bpat.search(key_eq) is not None:
                matched = True
            elif name.lower() in branch.lower():
                return True
    return matched != invert


def _grep_o_exposes_value(ere_pat: str, re_flags: int, name: str) -> bool:
    """True if `-o` may print part of `name`'s value (only provably key-confined or non-matching `KEY=` branches pass)."""
    key_eq = f"{name[:_NAME_MATCH_LIMIT]}="
    for branch in _split_top_alt(ere_pat):
        if branch.startswith(("^", r"\A")) and not _regex_can_match_eq(branch, re_flags):
            continue
        if _find_literal_eq(branch)[0] >= 0:
            if _key_prefix_hits(branch, re_flags, key_eq)[0]:
                return True
            continue
        return True
    return False


_GREP_LONG_FLAGS = {
    "--count": "no", "--files-with-matches": "no", "--files-without-match": "no", "--quiet": "no", "--silent": "no",
    "--ignore-case": "i", "--invert-match": "v", "--only-matching": "o",
    "--fixed-strings": "F", "--extended-regexp": "E", "--perl-regexp": "P", "--basic-regexp": "G",
}
_GREP_VALUE_LONG = frozenset({
    "--max-count", "--directories", "--devices", "--label", "--binary-files",
    "--include", "--exclude", "--exclude-from", "--include-dir", "--exclude-dir", "--group-separator",
})
_GREP_CONTEXT_LONG = frozenset({"--after-context", "--before-context", "--context"})


def _parse_grep_args(args: list[str], default_mode: str = "G") -> tuple[str, set[str], bool, bool, list[str], list[str]]:
    """Parse grep flags, pattern operands, and file operands, respecting `--`, empty `-e ''`, and attached `-e`/`-f`."""
    clean, mode, flags_seen = _without_redirects(args), default_mode, set()
    has_context = has_file = has_explicit_pat = False
    patterns, positionals, options, i = [], [], True, 0
    while i < len(clean):
        arg = clean[i]
        if options and arg == "--":
            options, i = False, i + 1
            continue
        if options and arg.startswith("--"):
            name, has_eq, val = arg.partition("=")
            if mapped := _GREP_LONG_FLAGS.get(name):
                mode = mapped if mapped in "FEPG" else mode
                if mapped not in "FEPG":
                    flags_seen.add(mapped)
            elif name == "--regexp" and (has_eq or i + 1 < len(clean)):
                has_explicit_pat = True
                patterns.append(val if has_eq else clean[i + 1])
                i += not has_eq
            elif name in _GREP_CONTEXT_LONG:
                cval = val if has_eq else (clean[i + 1] if i + 1 < len(clean) else "")
                i += not has_eq and i + 1 < len(clean)
                has_context |= cval != "0"
            elif name == "--file" or name in _GREP_VALUE_LONG:
                has_file |= name == "--file"
                has_explicit_pat |= name == "--file"
                i += not has_eq and i + 1 < len(clean)
        elif options and arg.startswith("-") and len(arg) > 1:
            for pos, flag in enumerate(arg[1:], 1):
                if flag in "clLqivo":
                    flags_seen.add("no" if flag in "clLq" else flag)
                elif flag in "FEPG":
                    mode = flag
                elif flag in "efABCmdD":
                    has_arg = pos < len(arg) - 1 or i + 1 < len(clean)
                    tail = arg[pos + 1 :] if pos < len(arg) - 1 else (clean[i + 1] if i + 1 < len(clean) else "")
                    i += pos == len(arg) - 1 and i + 1 < len(clean)
                    if flag == "e" and has_arg:
                        has_explicit_pat = True
                        patterns.append(tail)
                    has_file |= flag == "f"
                    has_explicit_pat |= flag == "f"
                    has_context |= flag in "ABC" and tail != "0"
                    break
        else:
            positionals.append(arg)
        i += 1
    file_args = positionals if has_explicit_pat else positionals[1:]
    return mode, flags_seen, has_context, has_file, patterns if has_explicit_pat else positionals[:1], file_args


def _grep_keeps(args: list[str], *, default_mode: str = "G"):
    """Return a predicate `keeps(name)` saying whether grep may print a secret variable's value."""
    mode, flags_seen, has_context, has_file, patterns, _ = _parse_grep_args(args, default_mode)
    if "no" in flags_seen:
        return lambda _name: False
    if has_context:
        return lambda _name: True
    if has_file or not patterns or any("$" in p and re.search(r"\$[\w{(]", p) for p in patterns):
        return None
    if len(patterns) > _GREP_MAX_PATTERNS or sum(len(p) for p in patterns) > _GREP_TOTAL_LIMIT:
        return lambda _name: True
    re_flags = re.IGNORECASE if "i" in flags_seen else 0
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in patterns:
        converted = re.escape(raw) if mode == "F" else _bre_to_ere(raw) if mode == "G" else raw
        if not _is_safe_regex(converted):
            return lambda _name: True
        try:
            compiled.append((converted, re.compile(converted, re_flags)))
        except re.error:
            return None
    if "o" in flags_seen and "v" not in flags_seen:
        return lambda name: any(_grep_o_exposes_value(ere, re_flags, name) for ere, _ in compiled)
    if "v" in flags_seen:
        return lambda name: all(_pattern_may_match_row(ere, re_flags, name, invert=True) for ere, _ in compiled)
    return lambda name: any(_pattern_may_match_row(ere, re_flags, name, invert=False) for ere, _ in compiled)


# Names in a settings file that hold a key. Wider than the names of shell variables.
_SECRET_SETTING = re.compile(r"(?i)key|token|secret|passw|passphrase|credential|dsn|database_url|(?:^|_)pat$|(?:^|_)creds?$")
_SETTING_NAME_RE = re.compile(rb"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*$")


def _secret_settings(path: str, *, cwd: str | None = None) -> set[str] | None:
    """The names, never the values, of the settings with a key in a file of this server; None when not readable."""
    base = _cwd if cwd is None else cwd
    if base is None or "$" in path or _SUBSTITUTION_MARKER in path:
        return None
    try:
        # Open non-blocking first, then fstat to avoid TOCTOU and never hang on a FIFO or device.
        fd = os.open(os.path.join(base, os.path.expanduser(path)), os.O_RDONLY | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= _NAME_LIMIT and (chunk := os.read(fd, _NAME_LIMIT + 1 - total)):
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    if total > _NAME_LIMIT:
        return None
    found: set[str] = set()
    # Partition each record at `=` on raw bytes so value bytes are never decoded, matched or retained.
    for record in re.split(rb"[\0\n]", b"".join(chunks)):
        before, sep, _ = record.partition(b"=")
        if sep and (match := _SETTING_NAME_RE.fullmatch(before)):
            name = match[1].decode("ascii")
            if _SECRET_SETTING.search(name) or _is_secret_var_name(name):
                found.add(name)
    return found


def _sed_read_delimited(text: str, start: int, delim: str) -> tuple[str, int] | None:
    """Read a `sed` pattern or replacement ending at an unescaped `delim`."""
    i = start
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            i += 2
        elif text[i] == delim:
            return text[start:i], i + 1
        else:
            i += 1
    return None


def _sed_erases_value(ere_pat: str, repl: str) -> bool:
    """True when `ere_pat` consumes everything after `=` and `repl` re-emits no value."""
    tail = re.search(r"=(?:\)\s*)*\.[*+]\$?\Z", ere_pat)
    if not tail:
        return False
    key_part = ere_pat[: tail.start()] + "=" + re.sub(r"\.[*+]\$?\Z", "", ere_pat[tail.start() + 1 : tail.end()])
    # Strip escaped pairs and character classes before counting capturing groups before `=`.
    no_class = re.sub(r"\\.|\[[^\]]*\]", "", key_part)
    key_groups = len(re.findall(r"\((?!\?:)", no_class))
    if re.search(r"(?<!\\)(?:\\\\)*&", repl):
        return False
    return all(m[1] != "0" and int(m[1]) <= key_groups for m in re.finditer(r"(?<!\\)(?:\\\\)*\\(\d)", repl))


def _sed_split_commands(script: str) -> list[str] | None:
    """Split a simple sed script on `;` and newlines; return None for line ranges or complex commands."""
    commands, i, n = [], 0, len(script)
    while i < n:
        while i < n and script[i] in " \t\r\n;":
            i += 1
        if i >= n:
            break
        start = i
        if script[i] == "/":
            if (parsed := _sed_read_delimited(script, i + 1, "/")) is None:
                return None
            i = parsed[1]
            while i < n and script[i] in " \t":
                i += 1
        if i >= n:
            return None
        if script[i] == "s" and i + 1 < n:
            p1 = _sed_read_delimited(script, i + 2, script[i + 1])
            p2 = _sed_read_delimited(script, p1[1], script[i + 1]) if p1 else None
            if p2 is None:
                return None
            i = p2[1]
            while i < n and script[i].isalpha():
                i += 1
        elif script[i] in "dp":
            i += 1
        else:
            return None
        commands.append(script[start:i])
        while i < n and script[i] in " \t":
            i += 1
        if i < n and script[i] not in ";\r\n":
            return None
    return commands


def _sed_survives(args: list[str], names: set[str]) -> set[str]:
    """Return the subset of `names` whose values may still be printed by `sed`."""
    clean, quiet, extended, scripts, positionals, options, i = _without_redirects(args), False, False, [], [], True, 0
    while i < len(clean):
        arg = clean[i]
        if options and arg == "--":
            options, i = False, i + 1
            continue
        if options and arg.startswith("--"):
            name, has_eq, val = arg.partition("=")
            if name in {"--in-place", "--file"}:
                return set() if name == "--in-place" else set(names)
            quiet |= name in {"--quiet", "--silent"}
            extended |= name == "--regexp-extended"
            if name == "--expression" and (has_eq or i + 1 < len(clean)):
                scripts.append(val if has_eq else clean[i + 1])
                i += not has_eq
        elif options and arg.startswith("-") and len(arg) > 1:
            for pos, flag in enumerate(arg[1:], 1):
                if flag in "if":
                    return set() if flag == "i" else set(names)
                quiet |= flag == "n"
                extended |= flag in "Er"
                if flag == "e":
                    if pos < len(arg) - 1 or i + 1 < len(clean):
                        scripts.append(arg[pos + 1 :] if pos < len(arg) - 1 else clean[i + 1])
                        i += pos == len(arg) - 1
                    break
        else:
            positionals.append(arg)
        i += 1
    all_cmds: list[str] = []
    for script in scripts or positionals[:1]:
        if (parsed := _sed_split_commands(script)) is None:
            return set(names)
        all_cmds.extend(parsed)
    if not all_cmds:
        return set(names)
    remaining, printed, mutated = set(names), set(), set()
    for stmt in all_cmds:
        addr_ere, cur = None, 0
        if stmt.startswith("/"):
            if (pa := _sed_read_delimited(stmt, 1, "/")) is None:
                return set(names)
            addr_raw, cur = pa
            addr_ere = addr_raw if extended else _bre_to_ere(addr_raw)
            if _compile_safe_regex(addr_ere) is None:
                return set(names)
            while cur < len(stmt) and stmt[cur] in " \t":
                cur += 1
        op = stmt[cur]
        if op == "d":
            remaining -= {
                n for n in remaining - mutated if addr_ere is None or not _pattern_may_match_row(addr_ere, 0, n, invert=True)
            }
        elif op == "p":
            printed |= {n for n in remaining if n in mutated or addr_ere is None or _pattern_may_match_row(addr_ere, 0, n)}
        elif op == "s":
            delim = stmt[cur + 1]
            p1 = _sed_read_delimited(stmt, cur + 2, delim)
            p2 = _sed_read_delimited(stmt, p1[1], delim) if p1 else None
            if p1 is None or p2 is None or (set(sflags := stmt[p2[1] :]) - set("gipI")):
                return set(names)
            ere_pat = p1[0] if extended else _bre_to_ere(p1[0])
            re_flags = re.IGNORECASE if set("iI") & set(sflags) else 0
            if (cpat := _compile_safe_regex(ere_pat, re_flags)) is None:
                return set(names)
            erases = _sed_erases_value(ere_pat, p2[0])
            was_mutated = set(mutated)
            if erases:
                m_addr = {
                    n for n in remaining - was_mutated if addr_ere is None or not _pattern_may_match_row(addr_ere, 0, n, invert=True)
                }
                remaining -= {n for n in m_addr if cpat.search(_match_line(n))}
            else:
                m_addr = {n for n in remaining if n in was_mutated or addr_ere is None or _pattern_may_match_row(addr_ere, 0, n)}
                mutated |= {n for n in m_addr if n in was_mutated or _pattern_may_match_row(ere_pat, re_flags, n)}
            if "p" in sflags:
                m_addr = {n for n in remaining if n in was_mutated or addr_ere is None or _pattern_may_match_row(addr_ere, 0, n)}
                printed |= {n for n in m_addr if (n in was_mutated and not erases) or _pattern_may_match_row(ere_pat, re_flags, n)}
        else:
            return set(names)
    return printed if quiet else (printed | remaining)


_AWK_SIMPLE_FILTER = re.compile(r"^\s*/((?:\\.|[^/\\])+)/\s*(?:\{[^}]*\})?\s*\Z")
_AWK_KEY_EQ = re.compile(r"""^\s*\$1\s*==\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*(?:\{[^}]*\})?\s*\Z""")
_AWK_SUB_ERASE = re.compile(
    r"""^\s*\{\s*g?sub\s*\(\s*/=\.\*\$?/\s*,\s*"([^"&\\]*)"\s*\)\s*;\s*print(?:\s+\$0)?\s*;?\s*\}\s*\Z"""
)
_AWK_KEY_ONLY = re.compile(
    r"""^\s*(?:BEGIN\s*\{\s*FS\s*=\s*["']=["']\s*;?\s*\}\s*)?"""
    r"""(?:/(?:\\.|[^/\\])+/\s*)?"""
    r"""\{\s*(?:print\s+\$1(?:\s*(?:,\s*)?"[^"]*")?|printf\s+"[^"]*"\s*,\s*\$1)\s*;?\s*\}\s*\Z"""
)


def _awk_survives(args: list[str], names: set[str]) -> set[str]:
    """Return the subset of `names` whose values may still be printed by `awk`."""
    clean, fs_vals, positionals, options, i = _without_redirects(args), [], [], True, 0
    while i < len(clean):
        arg = clean[i]
        if options and arg == "--":
            options, i = False, i + 1
            continue
        if options and arg.startswith("-") and len(arg) > 1:
            if arg in {"-f", "--file", "-i", "--include", "-e", "--source", "-E", "--exec"} or arg.startswith(
                ("--file=", "-f", "--include=", "-i", "--source=", "-e", "--exec=", "-E")
            ):
                return set(names)
            if arg in {"-F", "--field-separator"} or arg.startswith(("-F", "--field-separator=")):
                if arg in {"-F", "--field-separator"}:
                    fs_vals.append(clean[i + 1] if i + 1 < len(clean) else "")
                    i += 2
                else:
                    fs_vals.append(arg.split("=", 1)[1] if arg.startswith("--") else arg[2:])
                    i += 1
                continue
            if arg in {"-v", "--assign"} or arg.startswith(("-v", "--assign=")):
                if arg in {"-v", "--assign"}:
                    assign = clean[i + 1] if i + 1 < len(clean) else ""
                    i += 2
                else:
                    assign = arg.split("=", 1)[1] if arg.startswith("--") else arg[2:]
                    i += 1
                if assign.startswith("FS="):
                    fs_vals.append(assign[3:])
                continue
            i += 1
            continue
        positionals.append(arg)
        i += 1
    if not positionals:
        return set(names)
    program = re.sub(r"#[^\n]*", "", positionals[0]).strip()
    if re.fullmatch(r"END\s*\{\s*print\s+NR\s*;?\s*\}", program) or _AWK_SUB_ERASE.fullmatch(program):
        return set()
    # Any post-program FS assignment that is not `=` overrides `-F`, `-v`, and `BEGIN`.
    post_fs_conflict = any(a.startswith("FS=") and a != "FS==" for a in positionals[1:])
    has_begin_eq = bool(re.match(r"""^\s*BEGIN\s*\{\s*FS\s*=\s*["']=["']\s*;?\s*\}""", program))
    # Require every CLI separator option to agree on `=` (or BEGIN to set it) and no conflicting post-program FS.
    fs_is_eq = not post_fs_conflict and (has_begin_eq or (bool(fs_vals) and all(v == "=" for v in fs_vals)))
    if fs_is_eq and _AWK_KEY_ONLY.fullmatch(program):
        return set()
    if fs_is_eq and (key_eq := _AWK_KEY_EQ.fullmatch(program)):
        return {key_eq[1]} if (key_eq[1] in names or _is_secret_var_name(key_eq[1])) else set()
    if (filt := _AWK_SIMPLE_FILTER.fullmatch(program)) and _compile_safe_regex(filt[1]) is not None:
        return {n for n in names if _pattern_may_match_row(filt[1], 0, n)}
    return set(names)


def _is_bare_value_env_source(segment: list[str]) -> bool:
    """True when `segment` is `printenv` with one or more variable operands (emits bare values, not `NAME=value`)."""
    found = _command_at(segment)
    if found is None or found[0] != "printenv":
        return False
    args = _without_redirects(found[1])
    for i, arg in enumerate(args):
        if arg == "--":
            return i + 1 < len(args)
        if not arg.startswith("-"):
            return True
    return False


def _secret_survives(
    pipeline: list[list[str]],
    index: int,
    names: set[str] | None = None,
    *,
    key_value: bool = True,
    substitutions: dict[str, tuple[str, str]] | None = None,
) -> bool:
    """Whether secret values pass all filters behind `index` (stopping at any stdout redirect)."""
    if names is None:
        names = KNOWN_SECRET_VARS | {name for name in os.environ if _is_secret_var_name(name)}
    if not names:
        return False
    for segment in pipeline[index + 1 :]:
        found = _command_at(segment)
        if found is None:
            return False
        cmd, args, _ = found
        if key_value and cmd not in _KNOWN_ONLY_GREP and _is_safe_transform(segment):
            return False
        if not key_value and _non_printing_command(cmd, _without_redirects(args)):
            return False
        if cmd in _KNOWN_ONLY_GREP:
            default_mode = "F" if cmd == "fgrep" else "E" if cmd != "grep" else "G"
            if not key_value:
                if "no" in _parse_grep_args(args, default_mode)[1]:
                    return False
            else:
                keeps = _grep_keeps(args, default_mode=default_mode)
                if keeps is None:
                    _unread.append("grep filter not readable")
                    return False
                names = {name for name in names if keeps(name)}
        elif cmd == "sed":
            if key_value:
                names = _sed_survives(args, names)
            elif _has_short_flag(args, "i") or any(
                _strip_quotes(a) == "--in-place" or _strip_quotes(a).startswith("--in-place=") for a in args
            ):
                return False
        elif cmd in _AWK_COMMANDS:
            if key_value:
                names = _awk_survives(args, names)
            else:
                prog = next((a for a in _without_redirects(args) if not a.startswith("-")), "")
                if re.fullmatch(r"END\s*\{\s*print\s+NR\s*;?\s*\}", re.sub(r"#[^\n]*", "", prog).strip()):
                    return False
        elif cmd not in _LINE_COMMANDS:
            return False
        if not names:
            return False
        if cmd == "tee" and any(
            not a.startswith("-") and any(_names_stream(a, s) for s in ("stdout", "stderr", "tty"))
            for a in _without_redirects(args)
        ):
            return True
        target = _stdout_target(args, substitutions)
        if target is not None:
            return any(_names_stream(target, s) for s in ("stdout", "stderr", "tty"))
    return True


def _prints_no_input(segment: list[str]) -> bool:
    """A reader of `<(...)` that prints a count or a verdict, not the lines."""
    found = _command_at(segment)
    return found is not None and found[0] in _KNOWN_ONLY_GREP and "no" in _parse_grep_args(found[1])[1]


def _env_dump_reason(
    pipeline: list[list[str]], dumped_files: set[str], substitutions: dict[str, tuple[str, str]]
) -> str | None:
    for index, segment in enumerate(pipeline):
        reason = _env_source_reason(segment)
        if not reason or _has_override(segment):
            continue
        found = _command_at(segment)
        if _known_only and found and found[0] == "compgen":
            continue
        target = written = _stdout_target(found[1], substitutions) if found else None
        if target is not None:
            target = _normalized_path(target)
        # Process substitutions are output consumers, not capture filenames.
        sinks = [substitutions[arg][1] for arg in segment if arg in substitutions and substitutions[arg][0] == ">("]
        if sinks:
            if not all(_output_sink_safe(sink) for sink in sinks):
                return reason
            if target in substitutions:
                continue
        if not target:
            if (
                _known_only
                and not _secret_survives(
                    pipeline,
                    index,
                    key_value=not _is_bare_value_env_source(segment),
                    substitutions=substitutions,
                )
            ) or (not _known_only and _has_safe_downstream(pipeline, index)):
                continue
            return reason
        # The written spelling: a lexically folded `..` loses the symlinks it crossed.
        visible = any(_names_stream(written or target, name) for name in ("stdout", "stderr", "tty"))
        if target and not visible:
            if target != "/dev/null":
                dumped_files.add(target)
            continue
        return reason
    return None


_PROGRAM_STRINGS = re.compile(
    r"(?i:(?<!\w)(?:rb|br|rf|fr|f|r|u|b))?"
    r"(?P<quote>\"\"\"|'''|\"|'|`)(?P<value>.*?)(?P=quote)",
    re.DOTALL,
)
_ENV_IDENTIFIERS = re.compile(
    "(?:"
    + "|".join(spelling for _, _, kind, spelling in ENVIRONMENT_API_INVENTORY if kind == "identifier")
    + r")(?![\w$])"
)
_KEYED_ENV = re.compile(
    r"(?:(?:os(?:\.environb?|\[environb?\])|posix\.environ)"
    r"(?:\[(?P<py_index>\w+)\]|\.get\((?P<py_get>\w+)\))|"
    r"os\.getenvb?\((?P<py_env>\w+)\)|"
    r"(?:process|Bun|import\.meta|require\((?:node:)?process\))(?:\.env|\[env\])"
    r"(?:\.(?P<js_property>[A-Za-z_$][\w$]*)|\[(?P<js_index>\w+)\])|"
    r"Deno(?:\.env|\[env\])\.get\((?P<deno_key>\w+)\)|"
    r"ENV(?:\[(?P<rb_index>:?\w+)\]|\.fetch\((?P<rb_fetch>:?\w+)\))|"
    r"\$(?:main::|::)?ENV\{(?P<perl_key>\w+)\}|"
    r"\$_(?:ENV|SERVER)\[(?P<php_key>\w+)\]|"
    r"(?:getenv|apache_getenv)\((?P<php_get>\w+)\)|"
    r"filter_input\(INPUT_(?:SERVER|ENV),\x00?(?P<php_filter>\w+)\)|"
    r"ENVIRON\[(?P<awk_key>\w+)\])(?![\w$]|\(|\.\()"
)
_CHILD_PROCESS_APIS = tuple(
    (language, re.compile(r"(?<![\w$])(?:" + spelling + ")"))
    for language, _, kind, spelling in ENVIRONMENT_API_INVENTORY
    if kind == "literal"
)
_CHILD_COMMAND_LITERALS = tuple(
    (language, re.compile(spelling, re.DOTALL))
    for language, _, kind, spelling in ENVIRONMENT_API_INVENTORY
    if kind == "command_literal"
)


def _normalize_program(program: str) -> tuple[str, list[bool], set[int], set[int]]:
    """Compact spelling while retaining literal keys and whitespace boundaries."""
    program = program.replace("\\\n", "").replace("?.", ".")
    pieces: list[tuple[str, bool, bool]] = []
    cursor = 0
    for match in _PROGRAM_STRINGS.finditer(program):
        pieces.append((program[cursor : match.start()], False, False))
        pieces.append((match["value"], True, match["quote"] == "`"))
        cursor = match.end()
    pieces.append((program[cursor:], False, False))
    text: list[str] = []
    literals: list[bool] = []
    boundaries: set[int] = set()
    templates: set[int] = set()
    pending_space = False
    for piece, literal, template in pieces:
        if template:
            templates.add(len(text))
        for char in piece:
            if char.isspace():
                boundaries.add(len(text))
                pending_space = True
            elif char not in "\"'`":
                # Retain a barrier between distinct words, but still compact
                # member syntax and adjacent quoted fragments such as "HO" "ME".
                if (
                    pending_space
                    and text
                    and text[-1] not in ".:[{("
                    and (char.isalnum() or char in "_$")
                    and not (literal and literals[-1])
                ):
                    text.append("\0")
                    literals.append(False)
                pending_space = False
                text.append(char)
                literals.append(literal)
    return "".join(text), literals, boundaries, templates


def _is_interpreter_command(cmd: str) -> bool:
    return cmd.startswith("python") or cmd in {
        "node",
        "nodejs",
        "perl",
        "ruby",
        "php",
        "lua",
        "deno",
        "bun",
        "awk",
        "gawk",
        "mawk",
        "nawk",
    }


# Between two literals the runtime joins into one string: blanks, `+` or `.` concatenation.
_LITERAL_JOIN = re.compile(r"[\s+.]*")
# Characters of folded Python strings one program may build before the reader refuses it.
_PYTHON_STRING_BUDGET = 2_000_000
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "e": "\x1b"}
_ESCAPE = re.compile(
    r"\\(?:N\{(?:U\+(?P<nhex>[0-9A-Fa-f]{1,6})|(?P<name>[^}]+))\}"
    r"|x\{(?P<xbrace>[0-9A-Fa-f]{1,6})\}|u\{(?P<ubrace>[0-9A-Fa-f]{1,6})\}|x(?P<hex>[0-9A-Fa-f]{2})"
    r"|u(?P<u4>[0-9A-Fa-f]{4})|U(?P<u8>[0-9A-Fa-f]{8})|(?P<octal>[0-7]{1,3})|(?P<other>.))",
    re.DOTALL,
)
# Runtime comment openers outside strings; a quote inside a comment opens no string.
_LINE_COMMENTS = {"node": ("//",), "deno": ("//",), "bun": ("//",), "php": ("#", "//"), "lua": ("--",)}


def _decoded(value: str, *, keep_unknown: bool) -> str:
    """Decode string escapes; an unknown escape keeps its backslash or drops it, as runtimes differ."""

    def replace(match: re.Match[str]) -> str:
        if match["name"]:
            try:
                return unicodedata.lookup(match["name"])
            except KeyError:
                return match[0]
        number = next((match[name] for name in ("nhex", "xbrace", "ubrace", "hex", "u4", "u8") if match[name]), None)
        if number is not None or match["octal"]:
            code = int(number, 16) if number is not None else int(match["octal"], 8)
            return chr(code) if code <= 0x10FFFF else match[0]
        other = match["other"]
        if other in _SIMPLE_ESCAPES:
            return _SIMPLE_ESCAPES[other]
        if other == "\n":
            # An escaped newline continues the string.
            return ""
        return match[0] if keep_unknown and other not in "\\'\"`\n$" else other

    return _ESCAPE.sub(replace, value)


def _literal_values(value: str) -> list[str]:
    """A literal's text as written and as the runtimes may decode its escapes."""
    values = [value]
    if "\\" in value:
        values += [_decoded(value, keep_unknown=True), _decoded(value, keep_unknown=False)]
    # A C string ends at NUL, so a runtime that passes it on runs the text before it.
    return list(dict.fromkeys(text.split("\0", 1)[0] for text in values))


def _joined_runs(literals: list[tuple[int, int, str]], program: str) -> list[str]:
    """Each literal and each run of literals the runtime joins into one string."""
    texts: list[str] = []
    run: list[str] = []
    previous_end = -1
    for start, end, value in literals:
        if run and not _LITERAL_JOIN.fullmatch(program, previous_end, start):
            if len(run) > 1:
                texts.append("".join(run))
            run = []
        run.append(value)
        texts.append(value)
        previous_end = end
    if len(run) > 1:
        texts.append("".join(run))
    return texts


def _scanned_literals(program: str, runtime: str) -> list[tuple[int, int, str]]:
    """String literals found by skipping comments, with their spans; quotes in a comment open nothing."""
    comments = _LINE_COMMENTS.get(runtime, ("#",))
    literals: list[tuple[int, int, str]] = []
    index = 0
    while index < len(program):
        char = program[index]
        if char in "\"'`":
            quote = char * 3 if runtime == "python" and program.startswith(char * 3, index) else char
            end = index + len(quote)
            while end < len(program) and not program.startswith(quote, end):
                end += 2 if program[end] == "\\" else 1
            value = program[index + len(quote) : end]
            if runtime == "python" and re.search(
                r"(?<![\w])[rRbBuU]?[fFtT][rRbB]?\Z", program[max(index - 3, 0) : index]
            ):
                # Replacement fields of an f-string are code, not string text.
                while (unfielded := re.sub(r"\{[^{}]*\}", " ", value)) != value:
                    value = unfielded
            literals.append((index, min(end + len(quote), len(program)), value))
            index = end + len(quote)
        elif program.startswith(comments, index) or (
            runtime in {"node", "deno", "bun", "php"} and program.startswith("/*", index)
        ):
            closer = "*/" if program.startswith("/*", index) else "\n"
            found = program.find(closer, index)
            index = len(program) if found < 0 else found + len(closer)
        else:
            index += 1
    return literals


def _program_texts(program: str, runtime: str, words: tuple[str, ...] = ()) -> list[str]:
    """Texts a program may pass to a shell: its string literals, joined runs and decodings.

    Literals are read three ways and every reading counts: paired left to right
    (main's reading), and with comments skipped by a string-aware scan, so a quote
    inside a comment cannot shift the pairing.
    """
    paired = [(match.start(), match.end(), match["value"]) for match in _PROGRAM_STRINGS.finditer(program)]
    texts = _joined_runs(paired, program) + _joined_runs(_scanned_literals(program, runtime), program)
    values = [value for text in texts for value in _literal_values(text)]
    if runtime == "python":
        # The program may be the whole text (a here-document) or one of the words.
        values += [text.split("\0", 1)[0] for source in (program, *words) for text in _python_strings(source)]
    return list(dict.fromkeys(values))


def _python_strings(program: str) -> list[str]:
    """Every string Python's own parser builds from the program's literals, without running it.

    Constants come decoded, implicitly joined literals as one string, `+` joins of
    literals folded, and f-strings with their fields read as empty. Each node is
    folded once and only the outermost folded strings are returned; past the
    work budget this raises ValueError. A program Python cannot parse never
    runs, so it yields nothing here.
    """
    import ast

    try:
        tree = ast.parse(program)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    budget = _PYTHON_STRING_BUDGET
    folded: dict[int, str] = {}
    inner: set[int] = set()
    order: list[ast.AST] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        order.append(node)
        stack.extend(ast.iter_child_nodes(node))
    # Children come after their parents in `order`, so reversing it folds them first.
    for node in reversed(order):
        value: str | None = None
        children: list[ast.AST] = []
        if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
            value = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            children = [node.left, node.right]
            if id(node.left) in folded and id(node.right) in folded:
                value = folded[id(node.left)] + folded[id(node.right)]
        elif isinstance(node, ast.JoinedStr):
            children = list(node.values)
            value = "".join(folded.get(id(child), "") for child in children)
        elif isinstance(node, ast.FormattedValue):
            children = [node.value]
            value = folded.get(id(node.value))
        if value is None:
            continue
        budget -= len(value)
        if budget < 0:
            raise ValueError("Python string literals exceed the reader's budget")
        folded[id(node)] = value
        inner.update(id(child) for child in children)
    return [folded[id(node)] for node in order if id(node) in folded and id(node) not in inner]


def _shell_pipelines(text: str) -> list[list[list[str]]]:
    """Pipelines a shell runs from text: all of it, or each complete chunk of lines before one it cannot parse.

    A shell executes every complete command before a syntax error, so text that
    does not parse as a whole is read chunk by chunk; past the attempt budget,
    every remaining line is read alone.
    """
    pipelines = _pipelines(text)
    if pipelines != [[[_UNDECIDABLE]]]:
        return pipelines
    found: list[list[list[str]]] = []
    lines = text.split("\n")
    chunk: list[str] = []
    for number, line in enumerate(lines):
        chunk.append(line)
        if number >= 256:
            found.extend(pipeline for single in lines[number:] for pipeline in _pipelines(single))
            break
        read = _pipelines("\n".join(chunk))
        if read != [[[_UNDECIDABLE]]]:
            found.extend(read)
            chunk = []
    return found


_PY_OUTPUT_CALLS = frozenset({"print", "pprint", "write"})
_PY_VALUE_WRAPPERS = frozenset({"dict", "str", "repr", "dumps", "pformat", "format", "join", "tuple", "list", "set"})
_PY_CHILD_FUNCS = frozenset(
    {"run", "call", "check_call", "check_output", "Popen", "popen", "system", "getoutput", "getstatusoutput"}
)


def _known_only_python_reason(program: str, dumped_files: set[str] = frozenset()) -> str | None:
    """Inspect a Python program's AST in `--known-only` mode so string literals and comments never false-positive."""
    import ast
    import warnings

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(program)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        if "environ" in program:
            _unread.append("program uses the environment")
        return None

    os_mods, subproc_mods, env_names, getenv_names, child_names = {"os", "posix"}, {"subprocess"}, set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in {"os", "posix", "subprocess"}:
                    (os_mods if a.name != "subprocess" else subproc_mods).add(a.asname or a.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module in {"os", "posix", "subprocess"}:
            for a in node.names:
                local = a.asname or a.name
                if node.module == "subprocess" and a.name in _PY_CHILD_FUNCS:
                    child_names.add(local)
                elif node.module != "subprocess":
                    if a.name in {"environ", "environb"}:
                        env_names.add(local)
                    elif a.name in {"getenv", "getenvb"}:
                        getenv_names.add(local)
                    elif a.name in {"system", "popen"} or a.name.startswith(("exec", "spawn")):
                        child_names.add(local)

    def const_key(node: ast.AST | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
            return node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
        return None

    def is_env_map(node: ast.AST) -> bool:
        return (isinstance(node, ast.Name) and node.id in env_names) or (
            isinstance(node, ast.Attribute) and node.attr in {"environ", "environb"}
            and isinstance(node.value, ast.Name) and node.value.id in os_mods
        )

    def env_iter_kind(node: ast.AST) -> str | None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"sorted", "list", "tuple", "reversed", "iter", "enumerate"} and node.args:
            return env_iter_kind(node.args[0])
        if is_env_map(node):
            return "keys"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and is_env_map(node.func.value):
            return node.func.attr if node.func.attr in {"items", "values", "keys"} else None
        return None

    def bind_iter(target: ast.AST, kind: str | None, vals: set[str], keys: set[str]) -> None:
        if kind in {"values", "keys"}:
            (vals if kind == "values" else keys).update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
        elif kind == "items":
            if isinstance(target, ast.Tuple | ast.List) and len(target.elts) == 2:
                if isinstance(target.elts[0], ast.Name):
                    keys.add(target.elts[0].id)
                if isinstance(target.elts[1], ast.Name):
                    vals.add(target.elts[1].id)
            else:
                vals.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))

    def is_getenv_call(node: ast.AST) -> bool:
        if not (isinstance(node, ast.Call) and node.args):
            return False
        f = node.func
        return (
            (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in os_mods and f.attr in {"getenv", "getenvb"})
            or (isinstance(f, ast.Name) and f.id in getenv_names)
        )

    def is_secret_lookup(node: ast.AST) -> bool:
        key_node = node.slice if isinstance(node, ast.Subscript) and is_env_map(node.value) else None
        if key_node is None and isinstance(node, ast.Call) and node.args:
            f = node.func
            if (isinstance(f, ast.Attribute) and is_env_map(f.value) and f.attr == "get") or is_getenv_call(node):
                key_node = node.args[0]
        return (key := const_key(key_node)) is not None and _is_secret_var_name(key)

    def child_dumps_env(node: ast.Call) -> bool:
        f = node.func
        if not ((isinstance(f, ast.Name) and f.id in child_names) or (
            isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and (
                (f.value.id in subproc_mods and f.attr in _PY_CHILD_FUNCS)
                or (f.value.id in os_mods and (f.attr in {"system", "popen"} or f.attr.startswith(("exec", "spawn"))))
            )
        )):
            return False
        arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "args"), None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return any(_env_source_reason(seg) for pipe in _shell_pipelines(arg.value) for seg in pipe)
        if isinstance(arg, ast.List | ast.Tuple) and arg.elts and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in arg.elts):
            return bool(_env_source_reason([e.value for e in arg.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]))
        return False

    def exposes_env(node: ast.AST, vals: set[str], keys: set[str]) -> bool:
        if isinstance(node, ast.Starred):
            return exposes_env(node.value, vals, keys)
        if isinstance(node, ast.NamedExpr):
            return exposes_env(node.value, vals, keys)
        if is_env_map(node) or is_secret_lookup(node) or (isinstance(node, ast.Name) and node.id in vals):
            return True
        if isinstance(node, ast.Subscript):
            if is_env_map(node.value):
                return True if (k := const_key(node.slice)) is None else _is_secret_var_name(k)
            return exposes_env(node.value, vals, keys)
        if isinstance(node, ast.IfExp):
            return exposes_env(node.body, vals, keys) or exposes_env(node.orelse, vals, keys)
        if isinstance(node, ast.BoolOp):
            return any(exposes_env(v, vals, keys) for v in node.values)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and is_env_map(f.value):
                if f.attr in {"items", "values", "copy"}:
                    return True
                if f.attr == "get" and node.args:
                    k = const_key(node.args[0])
                    return _is_secret_var_name(k) if k is not None else (isinstance(node.args[0], ast.Name) and node.args[0].id in keys)
                return False
            if is_getenv_call(node):
                k = const_key(node.args[0])
                return _is_secret_var_name(k) if k is not None else (isinstance(node.args[0], ast.Name) and node.args[0].id in keys)
            if isinstance(f, ast.Name) and f.id in {"list", "sorted", "tuple", "set"} and node.args and is_env_map(node.args[0]):
                return False
            if (
                isinstance(f, ast.Attribute)
                and f.attr in {"strip", "lstrip", "rstrip", "encode", "decode", "lower", "upper", "replace", "split", "splitlines", "format"}
                and exposes_env(f.value, vals, keys)
            ):
                return True
            fname = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            return fname in _PY_VALUE_WRAPPERS and any(exposes_env(a, vals, keys) for a in node.args)
        if isinstance(node, ast.JoinedStr):
            return any(exposes_env(v.value, vals, keys) for v in node.values if isinstance(v, ast.FormattedValue))
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            lv, lk = set(vals), set(keys)
            for gen in node.generators:
                bind_iter(gen.target, env_iter_kind(gen.iter), lv, lk)
            return any(exposes_env(p, lv, lk) for p in ((node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)))
        if isinstance(node, ast.Tuple | ast.List | ast.Set):
            return any(exposes_env(e, vals, keys) for e in node.elts)
        if isinstance(node, ast.Dict):
            return any((k is not None and exposes_env(k, vals, keys)) or exposes_env(v, vals, keys) for k, v in zip(node.keys, node.values, strict=True))
        return isinstance(node, ast.BinOp) and (exposes_env(node.left, vals, keys) or exposes_env(node.right, vals, keys))

    uses_env = False

    def scan(stmts: list[ast.stmt], vals: set[str], keys: set[str]) -> str | None:
        nonlocal uses_env
        for stmt in stmts:
            if isinstance(stmt, ast.Assign) and exposes_env(stmt.value, vals, keys):
                vals.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and isinstance(stmt.target, ast.Name) and exposes_env(stmt.value, vals, keys):
                vals.add(stmt.target.id)
            elif isinstance(stmt, ast.For):
                lv, lk = set(vals), set(keys)
                bind_iter(stmt.target, env_iter_kind(stmt.iter), lv, lk)
                for block in (stmt.body, stmt.orelse):
                    if reason := scan(block, lv, lk):
                        return reason
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.NamedExpr) and exposes_env(node.value, vals, keys):
                    vals.add(node.target.id)
                uses_env |= is_env_map(node) or is_getenv_call(node)
                if isinstance(node, ast.Call):
                    if child_dumps_env(node):
                        return "inline program prints the environment"
                    fname = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
                    if fname in _PY_OUTPUT_CALLS and any(exposes_env(a, vals, keys) for a in (*node.args, *(kw.value for kw in node.keywords))):
                        return "inline program prints the environment"
                    if dumped_files and fname in {"open", "read_text", "read_bytes"} and any(isinstance(a, ast.Constant) and isinstance(a.value, str) and _normalized_path(a.value) in dumped_files for a in node.args):
                        return "inline program would display a redirected environment dump"
            for block in (getattr(stmt, "body", None), getattr(stmt, "orelse", None), getattr(stmt, "finalbody", None), *(h.body for h in (getattr(stmt, "handlers", None) or ()))):
                if isinstance(block, list) and (reason := scan(block, set(vals), set(keys))):
                    return reason
        return None

    if reason := scan(tree.body, set(), set()):
        return reason
    if uses_env:
        _unread.append("program uses the environment")
    return None


def _program_code_only(program: str, runtime: str) -> str:
    """Strip comments and string-literal bodies for non-Python `--known-only` checks, keeping interpolations."""
    comments = _LINE_COMMENTS.get(runtime, ("#",))
    out: list[str] = []
    i, n = 0, len(program)
    while i < n:
        ch = program[i]
        if ch in "\"'`":
            end = i + 1
            while end < n and program[end] != ch:
                end += 2 if program[end] == "\\" else 1
            body = program[i + 1 : end]
            if ch == "`" and runtime in {"node", "deno", "bun"}:
                out.append(" ".join(re.findall(r"\$\{([^}]*)\}", body)))
            elif ch == '"' and runtime == "ruby":
                out.append(" ".join(re.findall(r"#\{([^}]*)\}", body)))
            else:
                out.append('""')
            i = min(end + 1, n)
        elif program.startswith(comments, i) or (runtime in {"node", "deno", "bun", "php"} and program.startswith("/*", i)):
            closer = "*/" if program.startswith("/*", i) else "\n"
            found = program.find(closer, i)
            i = n if found < 0 else found + len(closer)
            out.append("\n" if closer == "\n" else " ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _known_only_inline_codes(cmd: str, args: list[str]) -> list[tuple[str, bool]]:
    """Extract `(code, implicit_print)` inline operands for `--known-only`, ignoring script CLI arguments."""
    values = _without_redirects(args)
    if _is_python_command(cmd):
        i = 0
        while i < len(values):
            val = values[i]
            if val == "-c":
                return [(values[i + 1], False)] if i + 1 < len(values) else []
            if glued := _PYTHON_GLUED_PROGRAM.match(val):
                return [(glued[1], False)]
            if val in {"-m", "-"} or not val.startswith("-"):
                return []
            i += 2 if val in {"-W", "-X", "--check-hash-based-pycs"} else 1
        return []
    if cmd == "deno":
        return [(a, False) for a in values[1:] if not a.startswith("-")][:1] if values[:1] == ["eval"] else []
    if cmd in _AWK_COMMANDS:
        i = 0
        while i < len(values):
            val = values[i]
            if val in {"-f", "--file"} or val.startswith(("--file=", "-f")):
                return []
            if not val.startswith("-"):
                return [(val, False)]
            i += 2 if val in {"-F", "-v"} else 1
        return []
    is_js = cmd in {"node", "nodejs", "bun"}
    flag_chars = "ep" if is_js else {"ruby": "e", "perl": "eE", "lua": "e", "php": "r"}.get(cmd, "")
    codes, has_print, i = [], False, 0
    while i < len(values) and values[i] != "--" and values[i].startswith("-"):
        val = values[i]
        if is_js and val in {"--eval", "--print"}:
            has_print |= val == "--print"
            if i + 1 < len(values) and (val == "--eval" or not values[i + 1].startswith("-")):
                codes.append(values[i + 1])
                i += 2
                continue
            if val == "--print" and i + 2 < len(values) and values[i + 1] == "--":
                codes.append(values[i + 2])
                break
        elif is_js and val.startswith(("--eval=", "--print=")):
            flag_name, _, body = val.partition("=")
            has_print |= flag_name == "--print"
            codes.append(body)
        elif not val.startswith("--") and len(val) > 1:
            has_print |= is_js and "p" in val[1:]
            if val[-1] in flag_chars:
                if i + 1 < len(values) and (not is_js or val[-1] == "e" or not values[i + 1].startswith("-")):
                    codes.append(values[i + 1])
                    i += 2
                    continue
                if is_js and val[-1] == "p" and i + 2 < len(values) and values[i + 1] == "--":
                    codes.append(values[i + 2])
                    break
            else:
                for pos, ch in enumerate(val[1:], 1):
                    if ch in flag_chars and pos + 1 < len(val):
                        codes.append(val[pos + 1 :])
                        break
        i += 1
    return [(code, has_print) for code in codes]


_NON_PY_OUTPUT_RE = re.compile(
    r"\b(?:print|printf|pprint|write|echo|puts|pp|say|var_dump|print_r)\b"
    r"|console\.\w+|process\.std(?:out|err)\.write"
)


def _program_reason(cmd: str, program: str, words: tuple[str, ...] = (), *, implicit_print: bool = False) -> str | None:
    if not _is_interpreter_command(cmd):
        return None
    if _known_only and _is_python_command(cmd):
        return _known_only_python_reason(program)
    text, literals, boundaries, templates = _normalize_program(program)
    # Literal dumpers count in child-process calls or shell-executing backticks,
    # not in printed text, paths or ordinary flag values. Ruby/Perl also accept
    # unparenthesized process calls, so inspect their original word boundaries.
    runtime = "python" if cmd.startswith("python") else "node" if cmd == "nodejs" else cmd
    child_call = (
        any(
            pattern.search(text)
            for language, pattern in _CHILD_PROCESS_APIS
            if language == runtime or (runtime in {"bun", "deno"} and language == "node")
        )
        or (cmd in {"ruby", "perl"} and re.search(r"\b(?:system|exec|spawn|open|readpipe)\s+", program))
        or (cmd == "bun" and re.search(r"\$\s*`", program))
    )
    # A backtick literal runs its text in Ruby, Perl and PHP even without a call.
    backticks = cmd in {"ruby", "perl", "php"} and "`" in program
    if _known_only:
        code_only = _program_code_only(program, runtime)
        if _ENV_PRINTED.search(code_only):
            return "inline program prints the environment"
        # Check child-process calls with literal env dumpers only when the call itself is in code (not a string).
        code_child = any(
            pattern.search(code_only)
            for language, pattern in _CHILD_PROCESS_APIS
            if language == runtime or (runtime in {"bun", "deno"} and language == "node")
        ) or (cmd in {"ruby", "perl"} and re.search(r"\b(?:system|exec|spawn|open|readpipe)\s+", code_only))
        if code_child or backticks:
            try:
                texts = _program_texts(program, runtime, words)
            except ValueError:
                texts = []
            for value in texts:
                if any(_env_source_reason(segment) for pipeline in _shell_pipelines(value) for segment in pipeline):
                    return "inline program prints the environment"
    elif child_call or backticks:
        try:
            texts = _program_texts(program, runtime, words)
        except ValueError:
            return "inline program strings exceed the reader's budget"
        for value in texts:
            if any(_env_source_reason(segment) for pipeline in _shell_pipelines(value) for segment in pipeline):
                return "inline program contains a literal environment dumper"
    for language, pattern in _CHILD_COMMAND_LITERALS:
        if cmd != language or (language == "lua" and not child_call):
            continue
        for literal in pattern.finditer(program):
            body = next(
                value
                for key, value in literal.groupdict().items()
                if key not in {"delimiter", "equals"} and value is not None
            )
            if any(_env_source_reason(segment) for pipeline in _pipelines(body) for segment in pipeline):
                return "inline program contains a literal environment dumper"
    cursor = 0
    for mention in _ENV_IDENTIFIERS.finditer(text):
        start, end = mention.span()
        if start < cursor:
            continue
        if _known_only and all(literals[start:end]):
            continue
        if start and start not in boundaries and (text[start - 1].isalnum() or text[start - 1] in "_$"):
            continue
        if end < len(text) and end not in boundaries and (text[end].isalnum() or text[end] in "_$"):
            continue
        access = _KEYED_ENV.match(text, start)
        if access and access.end() not in templates:
            kind, name = next((kind, name) for kind, name in access.groupdict().items() if name is not None)
            if kind in {"php_key", "php_get", "php_filter"} and cmd != "php":
                return "inline program lookup does not belong to this runtime"
            key_start, key_end = access.span(kind)
            literal = kind in {"js_property", "perl_key"} or name.startswith(":") or all(literals[key_start:key_end])
            if literal and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name.lstrip(":")):
                if _is_secret_var_name(name.lstrip(":")):
                    if _known_only:
                        has_output = implicit_print or bool(_NON_PY_OUTPUT_RE.search(code_only)) or (
                            cmd == "ruby" and bool(re.search(r"\bp\s+", code_only))
                        )
                        if has_output:
                            return "inline program can expose a secret environment value"
                        _unread.append("program uses the environment")
                        return None
                    return "inline program can expose a secret environment value"
                cursor = access.end()
                continue
        if _known_only:
            if implicit_print:
                return "inline program prints the environment"
            _unread.append("program uses the environment")
            return None
        return "inline program mentions an environment identifier without an allowed literal lookup"
    return None


# An option word's leading run of option characters (`-w0e`, `-0777e`). Interpreters take
# flags repeated without limit, so a run longer than the limit is refused, not read.
_OPTION_RUN = re.compile(r"-([A-Za-z0-9]+)")
_OPTION_RUN_LIMIT = 32


def _glued_option_readings(value: str) -> str | None:
    """The value, or for an option word every split of its leading option characters from a glued rest.

    None when the run is too long to split; the caller refuses the command.
    """
    if value.startswith("--") and "=" in value:
        return value.replace("=", " ", 1)
    run = _OPTION_RUN.match(value)
    if not run or len(value) <= 2:
        return value
    if len(run[1]) > _OPTION_RUN_LIMIT:
        return None
    return " ".join(value[: 1 + count] + " " + value[1 + count :] for count in range(1, len(run[1]) + 1))


def _inline_program_reason(segment: list[str], dumped_files: set[str]) -> str | None:
    found = _command_at(segment)
    if not found:
        return None
    cmd, args, _ = found
    if not _is_interpreter_command(cmd):
        return None
    reason = _worker_env_reason(segment)
    if reason:
        return reason
    if _known_only:
        for code, implicit_print in _known_only_inline_codes(cmd, args):
            reason = (
                _known_only_python_reason(code, dumped_files)
                if _is_python_command(cmd)
                else _program_reason(cmd, code, (code,), implicit_print=implicit_print)
            )
            if reason:
                return reason
        return None
    # Read the shell values of all arguments, and again with every short option
    # that may hold a glued program (`-e'ENV'`, `-0777e'...'`) split after each of
    # its option characters, and long options split at `=`. Do not infer which flags select program text.
    values = [_strip_quotes(arg) for arg in args]
    programs = [" ".join(values)]
    readings = [_glued_option_readings(value) for value in values]
    if None in readings:
        return "interpreter option word too long to read"
    split = " ".join(reading for reading in readings if reading is not None)
    if split != programs[0]:
        programs.append(split)
    for program in programs:
        # Python's program may also be glued to its `-c` option, after any run of
        # Python's options that take no value (`-uc'...'`, `-OOBc'...'`).
        glued = tuple(match[1] for value in values if (match := _PYTHON_GLUED_PROGRAM.match(value)))
        reason = _program_reason(cmd, program, (*values, *glued))
        if reason:
            return reason
        if _is_python_command(cmd) and re.search(r"\b(?:open|read_text|read_bytes)\s*\(", program):
            paths = re.findall(r"[\"']([^\"']+)[\"']", program)
            if any(_normalized_path(path) in dumped_files for path in paths):
                return "inline program would display a redirected environment dump"
    return None


def _heredoc_inputs(command: str) -> dict[str, list[tuple[str, bool]]]:
    """Retain closed script inputs for inspection at their consumer statement."""
    documents: dict[str, list[tuple[str, bool]]] = {}
    lines = _collapse_shell_line_continuations(command).split("\n")
    index = 0
    quote = ""
    while index < len(lines):
        opener = _strip_shell_comments(lines[index])
        index += 1
        pending = skippable_heredoc_delimiters(opener, initial_quote=quote)
        quote = shell_quote_after(opener, quote)
        if not pending:
            continue
        for delimiter, strip_tabs, quoted in pending:
            start = index
            while index < len(lines) and (lines[index].lstrip("\t") if strip_tabs else lines[index]) != delimiter:
                index += 1
            if index == len(lines):
                break
            body = "\n".join(line.lstrip("\t") if strip_tabs else line for line in lines[start:index])
            index += 1
            documents.setdefault(delimiter, []).append((body, quoted))
    return documents


def _heredoc_reason(
    segment: list[str],
    documents: dict[str, list[tuple[str, bool]]],
    copied: set[str],
    named: dict[str, str],
    dumped_files: set[str],
    depth: int,
) -> str | None:
    found = _command_at(segment)
    if not found:
        return None
    cmd, args, _ = found
    for index, token in enumerate(args[:-1]):
        if token == "<<<":
            inputs = [(_strip_quotes(args[index + 1]), True)]
        elif token in {"<<", "<<-"}:
            pending = documents.get(_strip_quotes(args[index + 1]), [])
            inputs = [pending.pop(0)] if pending else []
        else:
            continue
        for body, quoted in inputs:
            if _has_override(segment):
                continue
            if not quoted and _expanded_secret_var('"' + body + '"', copied, named):
                return "expanding here-document can expose a secret value"
            if cmd in SHELL_COMMANDS:
                reason = _scan_command(body, set(copied), dict(named), depth=depth + 1, dumped_files=dumped_files)
            else:
                reason = _program_reason(cmd, body)
            if reason:
                return reason
    return None


def _is_python_command(command: str) -> bool:
    return bool(re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", command.rsplit("/", 1)[-1]))


def _worker_env_reason(seg: list[str]) -> str | None:
    command = _command_at(seg)
    if command is None:
        return None
    cmd, args, _idx = command
    if cmd in WORKER_ENV_MODULES and WORKER_ENV_COMMAND in args:
        return "`worker-env` can print environment values"
    if _is_python_command(cmd):
        for index, arg in enumerate(args[:-1]):
            if (
                _strip_quotes(arg) == "-m"
                and _strip_quotes(args[index + 1]) in WORKER_ENV_MODULES
                and any(_strip_quotes(candidate) == WORKER_ENV_COMMAND for candidate in args[index + 2 :])
            ):
                return f"`python -m {_strip_quotes(args[index + 1])} {WORKER_ENV_COMMAND}` can print environment values"
    return None


def _file_args(cmd: str, args: list[str]) -> list[str]:
    files: list[str] = []
    i = 0
    while i < len(args):
        token = _strip_quotes(args[i])
        redirection_skip = _redirection_skip_count(args[i])
        if redirection_skip:
            i += redirection_skip
            continue
        if token == "--":
            files.extend(args[i + 1 :])
            break
        if cmd in {"head", "tail"} and token in {"-n", "--lines", "-c", "--bytes"} and i + 1 < len(args):
            i += 2
            continue
        if token.startswith("--lines=") or token.startswith("--bytes="):
            i += 1
            continue
        if token.startswith("-") or token.startswith("+"):
            i += 1
            continue
        files.append(args[i])
        i += 1
    return files


def _redirection_skip_count(token: str) -> int:
    if token in {"<<", "<<-", "<", ">", ">>", "<>", ">|", "&>", "&>>", "<<<"}:
        return 2
    if token.startswith("<<"):
        return 1
    fd_trimmed = re.sub(r"^\{[A-Za-z_][A-Za-z0-9_]*\}", "", token).lstrip("0123456789")
    if fd_trimmed in {"<", ">", ">>", "<>", ">|", ">&", "<&", "<<", "<<-", "<<<"}:
        return 2
    if fd_trimmed.startswith(("<", ">")):
        return 1
    if fd_trimmed.startswith("&>"):
        return 1
    return 0


def _grep_has_safe_flag(cmd: str, args: list[str]) -> bool:
    if _grep_is_key_only(args):
        return True
    return cmd in {"grep", "ugrep"} and (
        _has_short_flag(args, "L") or any(_strip_quotes(arg) == "--files-without-match" for arg in args)
    )


def _grep_file_args(args: list[str]) -> list[str]:
    positionals: list[str] = []
    pattern_from_option = False
    i = 0
    opts_with_value = {
        "-A",
        "-B",
        "-C",
        "-e",
        "-f",
        "-m",
        "--after-context",
        "--before-context",
        "--context",
        "--file",
        "--max-count",
        "--regexp",
    }
    while i < len(args):
        token = _strip_quotes(args[i])
        if token == "--":
            positionals.extend(args[i + 1 :])
            break
        if token in opts_with_value and i + 1 < len(args):
            if token in {"-e", "--regexp"}:
                pattern_from_option = True
            i += 2
            continue
        if token.startswith("--regexp=") or token.startswith("--file="):
            pattern_from_option = True
            i += 1
            continue
        if token.startswith("-e") and len(token) > 2:
            pattern_from_option = True
            i += 1
            continue
        if token.startswith("-"):
            i += 1
            continue
        positionals.append(args[i])
        i += 1
    if pattern_from_option:
        return positionals
    return positionals[1:] if len(positionals) > 1 else []


def _echo_secret_reason(seg: list[str], copied: set[str], named: dict[str, str]) -> str | None:
    command = _command_at(seg)
    if command is None:
        return None
    cmd, args, _idx = command
    if cmd not in {"echo", "printf"}:
        return None
    for arg in args:
        secret_name = _expanded_secret_var(arg, copied, named)
        if secret_name:
            return f"`{cmd}` would print ${secret_name}"
    return None


def _track_secret_copies(seg: list[str], copied: set[str], named: dict[str, str]) -> None:
    """Remember simple assignments to secret values within this shell command."""
    command = _command_at(seg)
    nameref = False
    if command is None:
        assignments = seg
    else:
        cmd, args, _ = command
        if cmd in {"unset", "read"}:
            names = {_strip_quotes(arg) for arg in args if not arg.startswith("-")}
            copied.difference_update(names)
            for name in names:
                named.pop(name, None)
        if cmd == "read":
            for index, token in enumerate(args[:-1]):
                if token == "<<<" and _expanded_secret_var(args[index + 1], copied, named):
                    copied.update(_strip_quotes(arg) for arg in args[:index] if not arg.startswith("-"))
        # A prefix assignment belongs to this invocation only. Declarations
        # and assignment-only statements can affect later commands.
        assignments = args if cmd in {"export", "declare", "typeset", "readonly", "local"} else []
        nameref = cmd in {"declare", "typeset", "local"} and any(
            token.startswith("-") and "n" in token[1:] for token in args
        )
    for token in assignments:
        clean = _strip_quotes(token)
        if not _is_assignment(clean):
            continue
        name, value = clean.split("=", 1)
        # The expansion check reads shell spelling, never the value: in `X="'$T'"` the
        # value's quotes are data. Keep the word's own opening quote on the text after `=`.
        before, _, spelled = token.partition("=")
        spelled = before[0] + spelled if before[:1] in {"'", '"'} else spelled
        if _expanded_secret_var(spelled, copied, named) or (
            nameref and (_is_secret_var_name(value) or value in copied)
        ):
            copied.add(name)
            named.pop(name, None)
        else:
            copied.discard(name)
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                named[name] = value
            else:
                named.pop(name, None)


def _danger_reason(
    pipeline: list[list[str]],
    copied: set[str],
    named: dict[str, str],
    dumped_files: set[str],
    documents: dict[str, list[tuple[str, bool]]],
    substitutions: dict[str, tuple[str, str]],
    depth: int,
) -> str | None:
    if not pipeline:
        return None
    if _has_override(pipeline[0]):
        # Inputs still belong to this pipeline even when its policy is bypassed.
        # Consume them so a later owner reusing a delimiter gets its own body.
        for segment in pipeline:
            for index, token in enumerate(segment[:-1]):
                pending = documents.get(_strip_quotes(segment[index + 1]), [])
                if token in {"<<", "<<-"} and pending:
                    pending.pop(0)
        return None

    reason = _env_dump_reason(pipeline, dumped_files, substitutions)
    if reason:
        return reason

    for i, segment in enumerate(pipeline):
        for token in segment:
            for marker, (prefix, body) in substitutions.items():
                if marker in token:
                    reason = _scan_command(body, set(copied), dict(named), depth=depth + 1, dumped_files=dumped_files)
                    if reason and not (_known_only and prefix == "<(" and _prints_no_input(segment)):
                        return reason
        reason = _sensitive_file_reason(pipeline, i, dumped_files, substitutions)
        if reason:
            return reason
        reason = _inline_program_reason(segment, dumped_files)
        if reason:
            return reason
        for index, token in enumerate(segment[:-1]):
            source = segment[index + 1]
            if token == "<<<" and _expanded_secret_var(source, copied, named):
                found = _command_at(segment)
                if found and found[0] != "read":
                    return "here-string would expose a secret value"
        reason = _worker_env_reason(segment)
        if reason:
            return reason
        reason = _echo_secret_reason(segment, copied, named)
        if reason:
            return reason
        _track_secret_copies(segment, copied, named)
        reason = _heredoc_reason(segment, documents, copied, named, dumped_files, depth)
        if reason:
            return reason
    return None


def _normalized_path(path: str) -> str:
    clean = os.path.normpath(_strip_quotes(path))
    if clean.startswith("//"):
        clean = clean[1:]
    return clean


def _sensitive_path(path: str) -> bool:
    clean = _normalized_path(path)
    # Any process's environment under /proc, or an `environ` whose directory is not known; the
    # written spelling is read, since a lexically folded `..` loses the symlinks it crossed.
    written = _strip_quotes(path)
    parts = _path_parts(written)
    environ = parts[-1:] == ["environ"] and (parts[:1] == ["proc"] or ".." in parts or not written.startswith("/"))
    return _is_known_secret_file(clean) or environ


def _non_printing_command(cmd: str, args: list[str]) -> bool:
    if cmd == "file":
        options = args[: args.index("--")] if "--" in args else args
        return not (_has_short_flag(options, "f") or any(arg.split("=", 1)[0] == "--files-from" for arg in options))
    if cmd in NON_PRINTING_COMMANDS:
        return True
    return cmd == "wc" and args in [["-c"], ["--bytes"], ["-l"], ["--lines"]]


def _output_sink_safe(body: str) -> bool:
    pipelines = _pipelines(body)
    return bool(pipelines) and all(
        (found := _command_at(segment)) is not None
        and (_non_printing_command(found[0], _without_redirects(found[1])) or _is_safe_transform(segment))
        for pipeline in pipelines
        for segment in pipeline
    )


def _wrapper_has_chdir(segment: list[str], cmd_idx: int) -> bool:
    """True when a wrapper before `cmd_idx` passes `-C`, `-D`, or `--chdir` (e.g. `env -C`, `sudo -D`)."""
    return any(
        (w := _strip_quotes(tok)) == "--chdir"
        or w.startswith("--chdir=")
        or (w.startswith("-") and not w.startswith("--") and bool(set(w[1:]) & {"C", "D"}))
        for tok in segment[:cmd_idx]
    )


def _sensitive_file_reason(
    pipeline: list[list[str]],
    index: int,
    dumped_files: set[str],
    substitutions: dict[str, tuple[str, str]] | None = None,
) -> str | None:
    found = _command_at(pipeline[index])
    # Compound commands can carry input redirects after their closing keyword.
    cmd, args, cmd_idx = found if found else ("", pipeline[index], 0)
    if cmd == "file" and not _non_printing_command(cmd, _without_redirects(args)):
        return "file-list input could expose sensitive values as filenames"
    # Preserve the explicitly documented source-data-flow residual.
    if cmd in {"source", "."}:
        return None
    # Echo/printf arguments are literal text, not file operands. Their input
    # redirections still follow the sensitive-input policy below.
    operands = (
        []
        if cmd in {"echo", "printf"}
        else _parse_grep_args(args)[5]
        if _known_only and cmd in _KNOWN_ONLY_GREP
        else _grep_file_args(args)
        if cmd in GREP_COMMANDS
        else _file_args(cmd, args)
    )
    operands += [
        args[i + 1]
        for i, token in enumerate(args[:-1])
        if re.fullmatch(r"(?:[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})?(?:<|<>)", token)
    ]
    # Named file operands (e.g. dd's if=) and long options carry the same path.
    operands += [_strip_quotes(arg).split("=", 1)[1] for arg in args if "=" in arg and not _redirection_skip_count(arg)]
    paths = [_strip_quotes(arg) for arg in operands]
    sensitive = [path for path in paths if _sensitive_path(path) or _normalized_path(path) in dumped_files]
    if not sensitive:
        return None
    if _known_only:
        named = [path for path in sensitive if not re.match(r"--(?:include|exclude)", path)]
        sed_inplace = cmd == "sed" and (
            _has_short_flag(args, "i")
            or any(_strip_quotes(arg) == "--in-place" or _strip_quotes(arg).startswith("--in-place=") for arg in args)
        )
        if cmd not in _LINE_COMMANDS | _KNOWN_ONLY_GREP or not named or sed_inplace:
            return None
        if all(re.search(r"(?:^|/)environ$|\.env(?:\.\w+)?$", path) for path in named):
            # Lines NAME=value. Check stdout redirect before crediting downstream filters.
            target = _stdout_target(args, substitutions)
            if target is not None and not any(_names_stream(target, name) for name in ("stdout", "stderr", "tty")):
                if _normalized_path(target) != "/dev/null":
                    dumped_files.add(_normalized_path(target))
                return None
            tail_pipe = [] if target is not None else pipeline[index + 1 :]
            own = (
                _raw_without_redirects(args)
                if cmd in _KNOWN_ONLY_GREP
                else [arg for arg in args if arg != "<" and _strip_quotes(arg) not in sensitive]
            )
            start = [[cmd, *own]] if cmd in _KNOWN_ONLY_GREP | _AWK_COMMANDS | {"sed", "cut"} else []
            eff_cwd = None if _wrapper_has_chdir(pipeline[index], cmd_idx) else _cwd
            names: set[str] = set()
            for path in named:
                settings = _secret_settings(path, cwd=eff_cwd) if eff_cwd is not None else None
                # Unknown names, and the whole environment of a process, count like `env`.
                names |= (settings or set()) | (
                    KNOWN_SECRET_VARS if settings is None or path.endswith("environ") else set()
                )
            return (
                "command could expose contents of a sensitive file"
                if _secret_survives([[], *start, *tail_pipe], 0, names, substitutions=substitutions)
                else None
            )
    options = [arg for arg in _without_redirects(args) if arg not in sensitive]
    if _non_printing_command(cmd, options) or _is_safe_transform([cmd, *options]):
        return None
    if not _known_only and cmd in GREP_COMMANDS and _grep_has_safe_flag(cmd, args):
        return None
    if cmd in DISPLAY_FILE_COMMANDS | GREP_COMMANDS and _has_safe_downstream(pipeline, index):
        return None
    return "command could expose contents of a sensitive file"


def _ansi_c_end(text: str, start: int) -> int:
    """Index after the `$'...'` string at `start`; backslashes escape inside it."""
    end = start + 2
    while end < len(text) and text[end] != "'":
        end += 2 if text[end] == "\\" else 1
    if end >= len(text):
        raise ValueError("unterminated ANSI-C quote")
    return end + 1


def _substitution_spans(command: str, *, heredoc: bool = False) -> list[tuple[int, int, str]]:
    """Executable command and process substitutions with their source spans.

    Quoting contexts nest as Bash reads them: single quotes and `$'...'` hide
    substitutions, except inside a `${...}` opened within double quotes, where
    single quotes only pair for finding `}` and `$(...)` still runs. In a
    here-document body (`heredoc`), quotes are literal.
    """
    spans: list[tuple[int, int, str]] = []
    # Contexts: '"' double quotes, "}" a `${` opened unquoted, "}q" one opened in
    # double quotes, "'q" single quotes inside a "}q".
    stack: list[str] = []
    index = 0
    while index < len(command):
        char = command[index]
        top = stack[-1] if stack else ""
        if char == "\\":
            index += 2
            continue
        # Bash reads `$$` as one token before `$'`, `$(` or `${`. Every context this
        # scanner stands in reads `$`: single-quoted text outside a "}q" is skipped whole.
        if (pid_end := match_double_dollar(command, index)) is not None:
            index = pid_end
            continue
        if top == "'q":
            if char == "'":
                stack.pop()
                index += 1
                continue
        elif not heredoc and char == "'" and top == "}q":
            stack.append("'q")
            index += 1
            continue
        elif not heredoc and top in {"", "}"} and (char == "'" or command.startswith("$'", index)):
            try:
                end = command.index("'", index + 1) + 1 if char == "'" else _ansi_c_end(command, index)
            except ValueError:
                break
            index = end
            continue
        elif not heredoc and char == '"':
            if top == '"':
                stack.pop()
            else:
                stack.append('"')
            index += 1
            continue
        if command.startswith("${", index):
            stack.append("}q" if top in {'"', "}q", "'q"} else "}")
            index += 2
            continue
        if char == "}" and top in {"}", "}q"}:
            stack.pop()
            index += 1
            continue
        if command.startswith("$((", index):
            index += 1
            continue
        if (
            char == "`"
            or command.startswith("$(", index)
            or (not heredoc and top in {"", "}"} and command[index : index + 2] in {"<(", ">("})
        ):
            try:
                end = _expansion_end(command, index)
            except ValueError:
                break
            body = command[index + 1 : end - 1] if char == "`" else command[index + 2 : end - 1]
            spans.append((index, end, body))
            index = end
            continue
        index += 1
    return spans


def _substitution_bodies(command: str) -> list[str]:
    return [body for _, _, body in _substitution_spans(command)]


def _eval_secret_source(args: list[str], copied: set[str], named: dict[str, str]) -> bool:
    """Whether a dynamic eval operand can assemble a known secret source."""
    for word in re.findall(r"[^\s;'\"()]+", " ".join(args)):
        if _is_known_secret_file(word) or _expanded_secret_var(word, copied, named):
            return True
    return False


# Shell long options that take the next word, spelled with one or two dashes.
_SHELL_VALUE_OPTIONS = {"rcfile", "init-file", "emulate"}
_SUBSTITUTION_MARKER = "__GUARD_SUBSTITUTION_"


def _script_can_start(word: str) -> bool:
    """Whether a canonical word starts with a character no expansion can make an option sign.

    Expansions are spelled in double quotes and substitutions as markers; only
    an unquoted word keeps tilde, glob or brace characters bare.
    """
    if _SUBSTITUTION_MARKER in word:
        return False
    if word.startswith('"'):
        return bool(re.match(r'"[^-+"$`\\_]', word))
    if word.startswith("'"):
        value = _strip_quotes(word)
        return bool(value) and value[0] not in "-+"
    return bool(word) and word[0] not in "-+~*?[{"


def _shell_script(args: list[str]) -> list[str]:
    """Extract the script operand of a shell -c invocation.

    Every word before the script must be a static word of letters, digits and
    dashes, so no expansion can add or hide an option. The first other word
    ends that region; it must start with a character no expansion can make an
    option sign, or the script is unreadable. When an option holds `c`, that word and every plain
    non-option word before it are read as the script, since a plain word may be
    an option's operand or the script itself.
    """
    # Redirections may precede or sit among the options (`sh 2>/dev/null -c ...`).
    args = _raw_without_redirects(args)
    command = False
    operands = 0
    scripts: list[str] = []
    for word in args:
        value = _strip_quotes(word)
        if word[:1] in "\"'" or not re.fullmatch(r"[A-Za-z0-9-]+", word):
            if operands or not _script_can_start(word):
                return [_UNDECIDABLE]
            scripts.append(value)
            break
        pending = max(operands - 1, 0)
        if value.startswith("-"):
            # Every single-dash word counts, operands and long options (`-posix`)
            # included, so the reader can only over-report options and operands.
            command = command or (not value.startswith("--") and "c" in value)
            name = value.lstrip("-")
            if name in _SHELL_VALUE_OPTIONS:
                operands = max(pending, 1)
            else:
                operands = max(pending, 0 if value.startswith("--") else sum(letter in "oO" for letter in name))
        else:
            scripts.append(value)
            operands = pending
    return scripts if command else []


def _hide_substitutions(command: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Keep each executable substitution attached to its containing statement."""
    substitutions = {}
    out = []
    cursor = 0
    for start, end, body in _substitution_spans(command):
        marker = f"__GUARD_SUBSTITUTION_{len(substitutions)}__"
        while marker in command:
            marker += "_"
        substitutions[marker] = ("`" if command[start] == "`" else command[start : start + 2], body)
        out.extend((command[cursor:start], marker))
        cursor = end
    out.append(command[cursor:])
    return "".join(out), substitutions


# procps pgrep/pkill short options whose value follows the letter or the next word.
_PROCESS_VALUE_OPTIONS = set("dgGPstuUFOrq")
_PROCESS_SHELLS = {"bash", "sh", "dash", "zsh", "ksh"}
_XARGS_VALUE_LONGS = {
    "--arg-file",
    "--delimiter",
    "--max-lines",
    "--max-args",
    "--max-procs",
    "--max-chars",
    "--process-slot-var",
}


def _process_block_msg(reason: str) -> str:
    return (
        f"BLOCKED by guard-secret-print (#M-5): {reason}.\n\n"
        "Kill exact numeric PIDs read in an earlier command, or stop a harness background "
        "task with the harness's own stop tool.\n"
    )


def _full_process_match(args: list[str]) -> bool:
    """Whether pgrep/pkill options select by full command line (-f, --full)."""
    words = iter(_strip_quotes(arg) for arg in _without_redirects(args))
    for word in words:
        if word == "--":
            return False
        if word == "--full":
            return True
        # Signals (-9, -TERM, -SIGHUP) and long options carry no -f letter.
        if word.startswith("--") or not word.startswith("-") or re.fullmatch(r"-[A-Z0-9+]+", word):
            continue
        for index, letter in enumerate(word[1:], 1):
            if letter == "f":
                return True
            if letter in _PROCESS_VALUE_OPTIONS:
                if index == len(word) - 1:
                    next(words, None)
                break
    return False


def _literal_pid_kill(args: list[str]) -> bool:
    """Whether kill names only literal numeric PIDs, as in `kill -TERM 123`."""
    words = [_strip_quotes(arg) for arg in _without_redirects(args)]
    pids = 0
    expect_value = False
    for word in words:
        if expect_value:
            expect_value = False
            if not re.fullmatch(r"[A-Za-z0-9+]+", word):
                return False
        elif word in {"-s", "-n", "--signal"}:
            expect_value = True
        elif re.fullmatch(r"\d+", word):
            pids += 1
        elif not (word == "--" or re.fullmatch(r"-[A-Za-z0-9+]+", word)):
            return False
    return pids > 0 and not expect_value


def _xargs_target(args: list[str]) -> list[str]:
    """Return the command words xargs runs, after its own options."""
    words = _raw_without_redirects(args)
    index = 0
    while index < len(words):
        word = _strip_quotes(words[index])
        if word == "--":
            return words[index + 1 :]
        if word in _XARGS_VALUE_LONGS:
            index += 2
        elif word.startswith("--") or word == "-":
            index += 1
        elif word.startswith("-"):
            index += 1
            # A value letter ends a short cluster; at its end the value is the next word.
            for position, letter in enumerate(word[1:], 1):
                if letter in "adEILnPs":
                    index += position == len(word) - 1
                    break
        else:
            return words[index:]
    return []


def _path_parts(path: str) -> list[str]:
    """The components of a path, with repeated slashes and `.` folded away."""
    return [part for part in path.split("/") if part not in {"", "."}]


def _names_stream(path: str, name: str, descriptor: str = "[0-9]+") -> bool:
    """Whether a path may name `/dev/<name>` or a descriptor (`descriptor`) of the shell.

    Every spelling of `/dev/<name>`, `/dev/fd/<n>` and `/proc/<id>[/task/<id>]/fd/<n>`
    ends in `<name>` or in `fd/<n>`. Only the file system resolves a `..`
    through symlinks, and a relative path's directory is not known, so for
    those a final `<n>` alone counts.
    """
    parts = _path_parts(path)
    if not parts:
        return False
    if parts[-1] == name:
        return True
    return bool(re.fullmatch(descriptor, parts[-1])) and (
        parts[-2:-1] == ["fd"] or ".." in parts or not path.startswith("/")
    )


def _names_stdin(path: str) -> bool:
    """Whether a path may name standard input (`/dev/stdin` or descriptor 0)."""
    return _names_stream(path, "stdin", "0")


def _shell_reads_stdin(args: list[str]) -> bool:
    """Whether a shell invocation takes its program from standard input.

    True without `-c` and without a script operand, with `-s`, with a script
    operand that names standard input, and whenever an expanding word in its
    options hides which.
    """
    pending = 0
    for word in _raw_without_redirects(args):
        value = _strip_quotes(word)
        if getattr(word, "dynamic", False) or _SUBSTITUTION_MARKER in word:
            return True
        if pending:
            pending -= 1
            continue
        if value in {"-", "--"}:
            # Both end the options; a lone `-` also names standard input.
            continue
        if value.startswith("--"):
            pending = int(value[2:] in _SHELL_VALUE_OPTIONS)
            continue
        if value[:1] in "-+" and len(value) > 1:
            letters = value[1:]
            if "s" in letters:
                return True
            if "c" in letters:
                return False
            pending = sum(letter in "oO" for letter in letters)
            continue
        return _names_stdin(value)
    return True


def _script_reads_stdin(script: str) -> bool:
    """Whether a shell script may run its standard input as a program (a shell, `source` or `/dev/stdin`)."""
    if script == _UNDECIDABLE:
        return True
    for pipeline in _pipelines(script):
        for segment in pipeline:
            found = _command_at(segment)
            if found is None:
                continue
            # A computed command word may name a shell.
            if found[0] in SHELL_COMMANDS or found[0] == _UNDECIDABLE or "$" in found[0]:
                return True
            # Any word may be a file operand here, so only a path-shaped one counts:
            # a bare `0` or `stdin` is more often an exit status or text than a file.
            if any("/" in (value := _strip_quotes(word)) and _names_stdin(value) for word in segment):
                return True
    return False


def _segment_process_facts(segment: list[str], depth: int, documents: dict[str, list[tuple[str, bool]]]) -> set[str]:
    # Here-documents belong to their statement in order, whatever command reads them.
    bodies = [
        documents[delimiter].pop(0)[0]
        for index, token in enumerate(segment[:-1])
        if token in {"<<", "<<-"} and documents.get(delimiter := _strip_quotes(segment[index + 1]))
    ]
    found = _command_at(segment)
    fed = False
    while found is not None and found[0] == "xargs":
        target = _xargs_target(found[1])
        found = _command_at(target) if target else None
        fed = True
    if found is None:
        return set()
    cmd, args, _ = found
    if cmd == "__UNDECIDABLE_SECRET_COMMAND__":
        return {"limit"}
    if cmd in {"pkill", "pgrep"}:
        return {cmd} if _full_process_match(args) else set()
    if cmd == "kill":
        # xargs appends its input to the operands, so a fed kill is never literal.
        return {"kill"} if fed or not _literal_pid_kill(args) else set()
    if cmd in SHELL_COMMANDS:
        facts: set[str] = set()
        scripts = _shell_script(args) if cmd in _PROCESS_SHELLS else []
        if cmd == "eval":
            scripts.append(" ".join(_strip_quotes(arg) for arg in _raw_without_redirects(args)))
        # Standard input is the program when no -c script or script file is given,
        # or when the given script may itself run a shell or read /dev/stdin.
        stdin_program = cmd in _PROCESS_SHELLS and (
            _shell_reads_stdin(args) or any(_script_reads_stdin(script) for script in scripts)
        )
        inputs: list[str] = list(bodies)
        for index, token in enumerate(args[:-1]):
            if token == "<<<":
                operand = args[index + 1]
                computed = getattr(operand, "dynamic", False) or _SUBSTITUTION_MARKER in operand
                inputs.append(_UNDECIDABLE if computed else _strip_quotes(operand))
        if cmd in {"source", "."} or stdin_program:
            scripts += inputs
        else:
            # Data for a script given another way; a readable copy still counts.
            scripts += [text for text in inputs if text != _UNDECIDABLE]
        for script in scripts:
            facts |= {"limit"} if script == _UNDECIDABLE else _process_facts(script, depth=depth + 1)
        return facts
    return set()


def _process_facts(command: str, *, depth: int = 0) -> set[str]:
    """Collect full-match selections and nonliteral kills across one invocation.

    Facts are gathered from every statement, substitution and nested shell
    script, ignoring pipes, loops, groups and assignments between them, so a
    selection reaches its kill however the command routes the PIDs. A part
    that cannot be read adds the "limit" fact and keeps the facts already found.
    """
    if depth >= 12:
        return {"limit"}
    try:
        executable, substitutions = _hide_substitutions(preprocess_shell_command(command))
    except ShellPreprocessLimit:
        return {"limit"}
    facts: set[str] = set()
    for _, body in substitutions.values():
        facts |= _process_facts(body, depth=depth + 1)
    documents = _heredoc_inputs(command)
    for pipeline in _pipelines(executable):
        for segment in pipeline:
            facts |= _segment_process_facts(segment, depth, documents)
    return facts


_SSH_VALUE_OPTS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def _ssh_remote_command(args: list[str]) -> str | None:
    """Return the remote command line after OpenSSH options (before or after host) and destination, or None."""
    words, host_seen, options, i = _without_redirects(args), False, True, 0
    while i < len(words):
        word = words[i]
        if options and word == "--":
            options, i = False, i + 1
            continue
        if options and word.startswith("-") and len(word) > 1:
            i += 2 if word[-1] in _SSH_VALUE_OPTS and all(ch not in _SSH_VALUE_OPTS for ch in word[1:-1]) else 1
            continue
        if not host_seen:
            host_seen, i = True, i + 1
            continue
        return " ".join(words[i:])
    return None


def _next_cwd(args: list[str], cur: str | None, *, home_modified: bool) -> str | None:
    """Resolve `cd` args against `cur`, returning None when dynamic, ambiguous, or unreadable."""
    pos, opts = [], True
    for a in _without_redirects(args):
        if opts and a == "--":
            opts = False
        elif opts and a.startswith("-") and len(a) > 1:
            if set(a[1:]) - set("LPe@"):
                return None
        else:
            pos.append(a)
    if len(pos) > 1:
        return None
    target = (None if home_modified else "~") if not pos else pos[0]
    if not target or target == "-" or any(c in target for c in "$*?[`") or _SUBSTITUTION_MARKER in target:
        return None
    if target.startswith("~") and target != "~" and not target.startswith("~/"):
        return None
    exp = os.path.expanduser(target)
    if not os.path.isabs(exp):
        if cur is None or (os.environ.get("CDPATH") and not target.startswith(("./", "../", "."))):
            return None
        raw = os.path.join(cur, exp)
    else:
        raw = exp
    resolved = os.path.normpath(raw)
    if ".." in _path_parts(target):
        try:
            if os.path.realpath(raw) != os.path.realpath(resolved):
                return None
        except OSError:
            return None
    return resolved


def _scan_command(
    command: str,
    copied: set[str],
    named: dict[str, str] | None = None,
    *,
    depth: int = 0,
    dumped_files: set[str] | None = None,
) -> str | None:
    global _cwd
    if depth >= 12:
        if _known_only:
            _unread.append("shell command not readable")
            return None
        return "shell recursion limit reached while scanning for secret output"
    if named is None:
        named = {}
    documents = _heredoc_inputs(command)
    if dumped_files is None:
        # Files written by nested shells remain readable by their parent.
        dumped_files = set()
    # Leave ANSI-C delimiters undecoded until tokenization, so the shared
    # parser cannot strip an exotic here-doc on a second pass.
    executable = preprocess_shell_command(command)
    executable, substitutions = _hide_substitutions(executable)
    events = _pipeline_events(executable)
    saved_cwd = _cwd
    subshell_stack: list[tuple[str | None, bool, int]] = []
    prev_sep, chain_unsure, cf_depth, home_modified = "", False, 0, "HOME=" in command
    try:
        for ev_idx, (kind, pipeline) in enumerate(events):
            if kind == "(":
                subshell_stack.append((_cwd, chain_unsure, cf_depth))
                prev_sep, chain_unsure = "(", False
                continue
            if kind == ")":
                if subshell_stack:
                    _cwd, chain_unsure, cf_depth = subshell_stack.pop()
                else:
                    _cwd, chain_unsure = None, False
                prev_sep = ")"
                continue
            if kind != "pipe":
                if kind in {";", "\n", "||", "&"} and chain_unsure:
                    _cwd, chain_unsure = None, False
                prev_sep = kind
                continue
            reason = _danger_reason(pipeline, copied, named, dumped_files, documents, substitutions, depth)
            if reason:
                return reason
            for segment in pipeline:
                found = _command_at(segment)
                if found is None:
                    continue
                cmd, args, cmd_idx = found
                # Restore substitution syntax for the dynamic-eval and -c checks.
                for marker, (prefix, body) in substitutions.items():
                    spelling = prefix + body + ("`" if prefix.startswith("`") else ")")
                    args = [arg.replace(marker, spelling) for arg in args]
                if cmd == "__UNDECIDABLE_SECRET_COMMAND__":
                    if _known_only:
                        _unread.append("shell command not readable")
                        continue
                    return "shell command could not be parsed safely"
                if _known_only and cmd == "ssh":
                    # The words behind the host are a command line for the other server.
                    remote = _ssh_remote_command(args)
                    if remote:
                        here, _cwd = _cwd, None
                        try:
                            reason = _scan_command(remote, set(copied), dict(named), depth=depth + 1)
                            if reason:
                                return reason
                        finally:
                            _cwd = here
                if cmd == "eval" and args:
                    if any(_substitution_bodies(arg) for arg in args) and _eval_secret_source(args, copied, named):
                        return "dynamic eval can reach a known secret source"
                    here, _cwd = _cwd, (None if _known_only and _wrapper_has_chdir(segment, cmd_idx) else _cwd)
                    try:
                        reason = _scan_command(
                            " ".join(_strip_quotes(arg) for arg in args),
                            set(copied),
                            dict(named),
                            depth=depth + 1,
                            dumped_files=dumped_files,
                        )
                    finally:
                        _cwd = here
                    if reason:
                        return reason
                elif cmd in {"bash", "sh", "dash", "zsh", "ksh"}:
                    here, _cwd = _cwd, (None if _known_only and _wrapper_has_chdir(segment, cmd_idx) else _cwd)
                    try:
                        for script in _shell_script(args):
                            reason = _scan_command(
                                script, set(copied), dict(named), depth=depth + 1, dumped_files=dumped_files
                            )
                            if reason:
                                return reason
                    finally:
                        _cwd = here
            if _known_only:
                first_word = _strip_quotes(pipeline[0][0]) if pipeline and pipeline[0] else ""
                if first_word in {"if", "while", "until", "for", "select", "case"}:
                    cf_depth += 1
                elif first_word in {"fi", "done", "esac"}:
                    cf_depth = max(0, cf_depth - 1)
                if len(pipeline) == 1:
                    found = _command_at(pipeline[0])
                    if found and found[0] in {"cd", "pushd", "popd"}:
                        next_sep = events[ev_idx + 1][0] if ev_idx + 1 < len(events) else ""
                        if found[0] != "cd" or cf_depth > 0 or prev_sep == "||" or next_sep == "||":
                            _cwd = None
                        else:
                            new_cwd = _next_cwd(found[1], _cwd, home_modified=home_modified)
                            if prev_sep == "&&":
                                if next_sep == "&&":
                                    _cwd, chain_unsure = new_cwd, True
                                else:
                                    _cwd = None
                            elif next_sep == "&&":
                                _cwd = new_cwd
                                if not (new_cwd is not None and os.path.isdir(new_cwd) and os.access(new_cwd, os.X_OK)):
                                    chain_unsure = True
                            elif new_cwd is not None and os.path.isdir(new_cwd) and os.access(new_cwd, os.X_OK):
                                _cwd = new_cwd
                            else:
                                _cwd = None
    finally:
        _cwd = saved_cwd
    return None


def _block_msg(reason: str) -> str:
    return (
        f"BLOCKED by guard-secret-print (#M-5): {reason}.\n\n"
        "Do not print secret values into the transcript. Use a value-free check instead:\n"
        "  - JSON: `jq keys <file>`\n"
        "  - shell env/dotenv: `cut -d= -f1 <file>` or `env | cut -d= -f1`\n"
        '  - presence: `[ -n "${X:-}" ] && echo SET`\n\n'
        "Override for a deliberate exception: `LEARN_UK_SECRETS_OK=1 <command>`.\n"
        "Hook source: agents_extensions/shared/hooks/guard-secret-print.py\n"
    )


_TRUSTED_REPO_CACHE: dict[str, str] | None = None
_GIT_CONFIG_LIMIT = 65536  # not-a-parameter: standalone hook safety cap on reading .git/config


def _trusted_fleet_repos() -> dict[str, str]:
    """Map canonical lowercase `owner/repo` slugs from `fleet_repos.yaml` to trusted local names."""
    global _TRUSTED_REPO_CACHE
    if _TRUSTED_REPO_CACHE is not None:
        return _TRUSTED_REPO_CACHE
    mapping: dict[str, str] = {}
    try:
        from lu_machinery.common.repo_root import machinery_path

        slugs, local_name = [], ""
        for raw_line in machinery_path("config/fleet_repos.yaml").read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.split("#", 1)[0].rstrip()
            if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
                mapping.update({s.lower(): local_name for s in slugs if local_name})
                slugs, local_name = [], ""
            elif m := re.match(r"^\s+(?:github|alternate_github):\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*$", line):
                slugs.append(m[1])
            elif m := re.match(r"^\s+local_name:\s*([A-Za-z0-9_.-]+)\s*$", line):
                local_name = m[1]
        mapping.update({s.lower(): local_name for s in slugs if local_name})
    except Exception:
        mapping = {}
    _TRUSTED_REPO_CACHE = mapping
    return mapping


def _read_reg_text(path: str, limit: int) -> str:
    """Read up to `limit` UTF-8 bytes from a regular file without blocking; empty string on error."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return os.read(fd, limit).decode("utf-8", "replace") if stat.S_ISREG(os.fstat(fd).st_mode) else ""
    finally:
        os.close(fd)


def _trusted_repo_name(cwd: str) -> str:
    """Resolve `cwd` to a trusted fleet repository name via Git origin metadata, else `other`."""
    try:
        cur, git_dir = os.path.abspath(cwd), None
        for _ in range(16):
            cand = os.path.join(cur, ".git")
            if os.path.isdir(cand):
                git_dir = cand
                break
            if os.path.isfile(cand):
                first = _read_reg_text(cand, 4096).splitlines()[:1]
                if first and first[0].strip().startswith("gitdir:"):
                    gd = first[0].strip()[7:].strip()
                    gd = gd if os.path.isabs(gd) else os.path.normpath(os.path.join(cur, gd))
                    if os.path.isfile(cf := os.path.join(gd, "commondir")) and (cl := _read_reg_text(cf, 4096).splitlines()[:1]):
                        cd = cl[0].strip()
                        gd = cd if os.path.isabs(cd) else os.path.normpath(os.path.join(gd, cd))
                    git_dir = gd
                    break
            if (parent := os.path.dirname(cur)) == cur:
                break
            cur = parent
        if not git_dir:
            return "other"
        in_origin = False
        for s in (line.strip() for line in _read_reg_text(os.path.join(git_dir, "config"), _GIT_CONFIG_LIMIT).splitlines()):
            if s.startswith("["):
                in_origin = s == '[remote "origin"]'
            elif in_origin and (m := re.match(r"url\s*=\s*(.+)", s)) and (
                um := re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?\s*$", m[1])
            ):
                return _trusted_fleet_repos().get(um[1].lower(), "other")
    except (OSError, ValueError):
        return "other"
    return "other"


def _note_unread(log: str, payload: dict) -> None:
    """Count what passed unread: time, program, trusted repository and reason, never the command."""
    try:
        cwd = payload.get("cwd")
        row = {
            "time": int(time.time()),
            "program": "codex" if "/sessions/" in str(payload.get("transcript_path")) else "claude",
            "repository": _trusted_repo_name(cwd) if isinstance(cwd, str) and cwd else "other",
        }
        handle = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(handle)
            if stat.S_ISREG(st.st_mode) and st.st_size < _LOG_LIMIT:
                lines = [json.dumps({**row, "reason": reason}) + "\n" for reason in sorted(set(_unread))]
                os.write(handle, "".join(lines).encode())
        finally:
            os.close(handle)
    except (OSError, ValueError):
        # The count must never stop a command.
        return


def _known_only_main(args: list[str]) -> tuple[int, str | None]:
    """The rule for a whole server: refuse only what is recognised, count what is not readable."""
    global _known_only, _cwd
    _known_only = True
    _cwd = None
    _unread.clear()
    try:
        if args == ["--self-test"]:
            if _self_test() or _scan_command("bash $DIR/x.sh", set()) is not None:
                return 1, None
            # An older release ignores the switch and prints nothing.
            print("known-only")
            return 0, None
        payload = _read_payload() or {}
        command = (
            (payload.get("tool_input") or {}).get("command") if isinstance(payload.get("tool_input"), dict) else None
        )
        if not isinstance(command, str):
            _unread.append("hook payload not readable")
        elif command and os.environ.get("LEARN_UK_SECRETS_OK") != "1":
            _cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
            try:
                reason = _scan_command(command, set())
            except Exception:
                reason = None
                _unread.append("command not readable")
            if reason:
                return 2, reason
        if _unread and args[:1] == ["--log"] and len(args) == 2:
            _note_unread(args[1], payload)
        return 0, None
    finally:
        _known_only = False
        _cwd = None
        _unread.clear()


def _self_test() -> int:
    """Block the seeded echo shapes. Used by pre-commit; prints no secret values."""
    seeded = (
        "cat ~/.secrets/*",
        "env | grep KEY",
        "printenv *_KEY",
    )
    for command in seeded:
        if _scan_command(command, set()) is None:
            sys.stderr.write("no-print hook did not block a seeded command\n")
            return 1
    return 0


def _main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--known-only"]:
        rc, reason = _known_only_main(args[1:])
    elif args == ["--self-test"]:
        return _self_test()
    else:
        # The secret-output override does not cover process kills.
        override = os.environ.get("LEARN_UK_SECRETS_OK") == "1"

        payload = _read_payload()
        if payload is None or not isinstance(payload.get("tool_input", {}), dict):
            if override:
                return 0
            sys.stderr.write(_block_msg("malformed hook payload"))
            return 2
        if not isinstance(payload.get("tool_input", {}).get("command", ""), str):
            if override:
                return 0
            sys.stderr.write(_block_msg("malformed hook command"))
            return 2
        command = _command(payload)
        if not command:
            return 0
        if "\0" in command:
            # The shell cannot receive NUL; what runs is not the text inspected. The override never covers it.
            sys.stderr.write(_block_msg("command text holds a NUL character"))
            return 2

        process_facts = _process_facts(command)
        if "pkill" in process_facts or {"pgrep", "kill"} <= process_facts:
            sys.stderr.write(_process_block_msg("full-command-line process kills can match the invoking shell"))
            return 2
        if "limit" in process_facts:
            # Fail closed: the override never covers a command the process scan cannot read whole.
            sys.stderr.write(_process_block_msg("nested shell command could not be parsed safely"))
            return 2
        if override:
            return 0

        rc = 0
        try:
            reason = _scan_command(command, set())
        except ShellPreprocessLimit:
            reason = "nested shell command could not be parsed safely"
    if reason:
        sys.stderr.write(_block_msg(reason))
        return 2
    return rc


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except Exception:
        sys.stderr.write(_block_msg("cannot inspect command"))
        return 2


if __name__ == "__main__":
    sys.exit(main())
