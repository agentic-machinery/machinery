"""Read a Bash command through a real parser (shfmt) and report what its variables hold.

The write guard asks two questions its own tokenizer cannot answer: which word of the text is a
program, and which value a variable has there. ``commands`` answers both from the syntax tree of
the pinned ``machinery-shfmt`` wheel. See ``docs/design/guard-parser-spike/report.md``.

Only what is listed here is followed; everything else costs knowledge and does not give a wrong value.
A variable is set by ``NAME=value``, also after ``export`` or ``readonly`` without options, or by
``for NAME in``. A name that the command sets in any other way, in any place, is never known. A builtin
that changes the shell counts only in the exact forms of ``_FORMS``. In another form, after a sourced
file or unknown ``eval`` text, and when the name of a variable is computed, no variable and no directory
is known in the whole command. A redirection that may fail leaves both outcomes possible.

Directories and links are read as they are before the command runs. Five forms are not seen, because
only a command written to deceive needs them: an unknown program that is ``eval``, ``source`` or ``cd``,
a name built inside arithmetic (``A="$B=5"; ((A))``), text in the environment that Bash evaluates,
``set -k``, and a line that Bash gives up half way after an error in arithmetic or for a ``readonly``
variable.
"""

from __future__ import annotations

import itertools
import os
import re
import subprocess
from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace

from lu_machinery.common import json_depth

_TIMEOUT_SECONDS = 2.0  # not-a-parameter: a hung parser must not hang the hook
_MAX_BYTES = 1_000_000  # not-a-parameter: more than any command line can hold
_MAX_DEPTH = json_depth.MAX_DEPTH_CEILING  # tree levels; each ``&&`` or ``|`` adds two
_MAX_VALUES = 64  # not-a-parameter: a word with more possible values is a hole
_MAX_PROGRAMS = 8  # not-a-parameter: a command with more possible programs has an unknown one
_MAX_HIDDEN = 3  # not-a-parameter: ``eval`` inside ``eval`` beyond this depth is unknown text
_MAX_WALKS = 5  # not-a-parameter: after so many walks that still found new facts, no variable is known

# The text of a word with its unknown pieces as ``None``.
Value = tuple[str | None, ...]
HOLE: frozenset[Value] = frozenset({(None,)})
Env = dict[str, frozenset[Value]]

_CWD = "/cwd"  # not a variable name, so it shares the environment's scoping
_FUNCTION, _ANYWHERE = -1, -2  # places that may change the directory, beside the loops, named by their offsets
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# ``n=5``, ``n[1]+=5``, ``n++`` or ``++n`` inside a word.
_SETS = re.compile(
    r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(?:\+\+|--|<<=|>>=|[-+*/%&|^]?=(?!=))|(?:\+\+|--)\s*([A-Za-z_]\w*)"
)
# Programs that evaluate ``name[subscript]`` operands or arithmetic.
_ARITHMETIC = frozenset({"let", "read", "unset", "printf", "test", "[", "wait", "mapfile", "readarray", "getopts"})
_MOVERS = frozenset({"cd", "pushd", "popd"})
# The builtins that change the shell, each with the operands whose whole effect is known: one per line, a word with
# an expansion as its known start and a NUL. In any other form no variable and no directory is known.
_ANY = r"(?:.*\n)*"
# A ``printf`` format whose conversions are all known; ``%n`` sets the variable that its operand names.
_FORMAT = r"(?!-)(?:[^%\0\n]|%%|%[-+ #'0-9.*]*[hjlLtz]*[aAbcdeEfFgGioqQsuxX]|%[-0-9.*]*\([^()\0\n]*\)T)*\n"
_FORMS = {
    **dict.fromkeys(("cd", "pushd", "popd"), _ANY),  # ``_move`` decides
    "eval": r"[^\0]*",
    "trap": r"(?:--\n)?.*\n(?:\w+\n)+|-[lpP]\n(?:\w+\n)*|(?:\w+\n)?",
    "read": rf"(?:-[aers]+\n|-[aers]*[dinNptu]\n.*\n)*(?:{_NAME.pattern}\n)*",
    **dict.fromkeys(("mapfile", "readarray"), rf"(?:-t\n|-t?[dnOsu]\n.*\n)*(?:{_NAME.pattern}\n)?"),
    "unset": rf"(?:-[fv]\n)?(?:{_NAME.pattern}\n)*",
    "printf": rf"(?:-v\n{_NAME.pattern}\n)?(?:--\n)?{_FORMAT}{_ANY}",
    "wait": r"(?:-[fn]+\n)?(?:[^-\n].*\n)*",
    "compgen": r"(?:-[^CFV\0\n]*\n|[^-\0\n].*\n)*",
    "set": rf"(?:[-+][CEaefhuvx]*o\n(?:errexit|noclobber|noglob|nounset|pipefail|verbose|xtrace)\n|[-+][CEaefhuvx]+\n)*(?:--\n{_ANY})?",
}
_CHANGERS = frozenset({
    *_FORMS, "source", ".", "shopt", "enable", "let", "getopts", "export", "readonly", "declare", "typeset", "local",
    "command", "builtin", "alias", "unalias", "bind", "complete", "compopt", "dirs", "fc", "history", "jobs",
})
_EVERY = "*"  # stands for a variable whose name is computed
# Variables that Bash sets itself, at the start or while the command runs.
_SHELL_SETS = frozenset({
    "_", "BASH", "BASHOPTS", "BASHPID", "BASH_ALIASES", "BASH_ARGC", "BASH_ARGV", "BASH_ARGV0", "BASH_CMDS",
    "BASH_COMMAND", "BASH_EXECUTION_STRING", "BASH_LINENO", "BASH_MONOSECONDS", "BASH_REMATCH", "BASH_SOURCE",
    "BASH_SUBSHELL", "BASH_TRAPSIG", "BASH_VERSINFO", "BASH_VERSION", "COLUMNS", "COMP_WORDBREAKS", "COPROC",
    "COPROC_PID", "DIRSTACK", "EPOCHREALTIME", "EPOCHSECONDS", "EUID", "FUNCNAME", "GROUPS", "HISTCMD",
    "HOSTNAME", "HOSTTYPE", "IFS", "LINENO", "LINES", "MACHTYPE", "MAPFILE", "OLDPWD", "OPTARG", "OPTERR",
    "OPTIND", "OSTYPE", "PATH", "PIPESTATUS", "PPID", "PS4", "PWD", "RANDOM", "READLINE_LINE", "REPLY",
    "SECONDS", "SHELL", "SHELLOPTS", "SHLVL", "SRANDOM", "TERM", "UID",
})
_LITERAL_PARTS = frozenset({"Lit", "SglQuoted", "DblQuoted"})
_PLAIN_EXPANSION = frozenset({"Type", "Pos", "End", "Dollar", "Rbrace", "Short", "Param"})  # ``$NAME`` or ``${NAME}``


class BashParseError(ValueError):
    """The command is not valid Bash, or too large to read."""


class ParserUnavailable(RuntimeError):
    """The pinned parser is missing, does not run or does not answer."""


@dataclass(frozen=True)
class Word:
    """One argument. ``start`` and ``end`` are byte offsets into the UTF-8 command.

    The words that one bare ``$NAME`` splits into share their offsets.
    """

    values: frozenset[Value]
    start: int
    end: int
    literal: bool  # written without any expansion
    pattern: bool  # holds an unquoted glob or brace character

    @property
    def text(self) -> str | None:
        """The one value this word has, or None."""
        value = next(iter(self.values))
        return "".join(value) if len(self.values) == 1 and None not in value else None  # type: ignore[arg-type]


@dataclass(frozen=True)
class Command:
    """One simple command with the directory it runs in (None when unknown)."""

    words: tuple[Word, ...]
    cwd: str | None
    empty: tuple[tuple[int, int], ...]  # where a bare ``$NAME`` is empty, so the shell drops it
    others: tuple[tuple[Word, ...], ...] = ()  # the words for each other value its first word may have


def parse(command: str) -> dict:
    """The syntax tree of ``command`` as shfmt's typed JSON."""
    try:
        raw = command.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BashParseError("the command is not valid Unicode text") from exc
    if b"\r" in raw:
        raise BashParseError("the command holds a carriage return, which Bash and the parser read differently")
    if len(raw) > _MAX_BYTES or b"\0" in raw:
        raise BashParseError("the command is too large or holds a NUL byte")
    try:
        from machinery_shfmt import shfmt_path

        # The pinned executable of the installed wheel, never one from PATH; the command goes to stdin only.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [os.fspath(shfmt_path()), "-ln=bash", "--to-json"],
            input=raw, capture_output=True, check=False, timeout=_TIMEOUT_SECONDS, env={},
        )
    except (ImportError, OSError, subprocess.TimeoutExpired) as exc:
        raise ParserUnavailable(f"{type(exc).__name__}: machinery-shfmt cannot run") from exc
    if result.returncode == 1 and re.match(rb"\d+:\d+: ", result.stderr):  # line:column: problem
        raise BashParseError(result.stderr.decode("utf-8", "replace").strip()[:200])
    try:
        tree = None if result.returncode else json_depth.loads(result.stdout, max_depth=_MAX_DEPTH)
    except RecursionError as exc:
        raise BashParseError("the command is nested too deeply to read") from exc
    except ValueError:
        tree = None
    if not isinstance(tree, dict) or tree.get("Type") != "File":
        raise ParserUnavailable(f"shfmt returned no syntax tree (status {result.returncode})")
    return tree


def pattern_start(text: str) -> int | None:
    """Where a glob or brace expansion may start in unquoted text; a lone ``[`` is the test program."""
    glob = re.search(r"(?s)[*?(]|\[.", text)
    starts = [glob.start()] if glob else []
    first, last = text.find("{"), text.rfind("}")
    if 0 <= first < last and ("," in text[first:last] or ".." in text[first:last]):
        starts.append(first)
    return min(starts, default=None)


def commands(
    command: str, *, cwd: str | None, inherited: Mapping[str, str], environment: Container[str] | None = None
) -> list[Command]:
    """Every simple command in ``command``, substitutions and function bodies included.

    ``inherited`` holds the variables whose value the shell is known to start with. With ``environment``, the
    names the shell inherits, a variable that the command sets and that is not among them starts empty.
    Without it any variable may be set, ``CDPATH`` included, so a relative ``cd`` is followed only when
    ``inherited`` holds that one.
    """
    tree = parse(command)
    try:
        assigned = _assigned(tree)
        otherwise = _set_otherwise(tree)
        start: Env = {name: frozenset({(value,)}) for name, value in inherited.items()}
        start[_CWD] = HOLE if cwd is None else frozenset({(cwd,)})
        unset: set[str] = set()
        if environment is not None:
            # ``CDPATH`` counts for every ``cd``. Without ``HOME``, ``~`` is the home directory of the account.
            unset = {n for n in ("CDPATH", *assigned) if n not in environment and n not in inherited and n != "HOME"}
            start.update(dict.fromkeys(unset, frozenset({("",)})))
        later = {name for name in assigned if assigned.count(name) > 1 or name in inherited}
        new_ifs = "IFS" in inherited or "IFS" in otherwise or _assigns_ifs(tree)
        facts = _Facts(set(otherwise | _SHELL_SETS), opaque=_opens(otherwise.union(assigned)), new_ifs=new_ifs)
        for attempt in itertools.count(1):
            walk = _Walk(facts, start, later=later, unset=unset)
            walk.statements(tree.get("Stmts"))
            if walk.facts == facts:
                return walk.found
            facts = walk.facts
            facts.opaque |= attempt >= _MAX_WALKS
    except RecursionError as exc:
        raise BashParseError("the command is nested too deeply to read") from exc
    except (AttributeError, LookupError, TypeError) as exc:
        raise ParserUnavailable("shfmt returned a syntax tree of another shape") from exc
    raise AssertionError("unreachable")


@dataclass
class _Facts:
    """What holds for the whole command. A walk may find more of it; then the walk starts again."""

    never: set[str]  # variables that are never known
    opaque: bool = False  # no variable is known
    new_ifs: bool = False  # values may split at other characters
    closed: bool = False  # ``2>&1`` may fail
    moves: set[int] = field(default_factory=set)  # the places that may change the directory


def _nodes(node: object, *, skip: str = "") -> Iterator[dict]:
    """Every tree node at or below ``node``, in no particular order; ``skip`` leaves out one field."""
    pending = [node]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            yield item
            pending.extend(value for key, value in item.items() if key != skip)
        elif isinstance(item, list):
            pending.extend(item)


def _assigned(node: object) -> list[str]:
    """The variable of every followed assignment below ``node``, once for each place."""
    names = []
    for item in _nodes(node):
        if item.get("Type") == "WordIter":
            names.append(item["Name"]["Value"])
        names += [
            assign["Name"]["Value"]
            for assign in [*(item.get("Assigns") or []), *(item.get("Args") or [])]
            if assign.get("Name") and not (assign.get("Naked") and _keeps_value(item))
        ]
    return names


def _keeps_value(clause: dict) -> bool:
    """Whether a bare name in this clause keeps its value, as in ``export NAME``."""
    return clause["Variant"]["Value"] in ("export", "readonly")


def _in_part(assign: dict) -> bool:
    """Whether this assignment appends or sets elements: ``A+=x``, ``A[1]=x`` or ``A=(x)``."""
    return any(assign.get(form) for form in ("Append", "Index", "Array"))


def _set_otherwise(tree: dict) -> set[str]:
    """The variables that the text sets in a way the walk does not follow; builtins are left to the walk."""
    names = _set_in_text(tree)
    frozen: list[str] = []
    for item in _nodes(tree):
        kind = item.get("Type")
        if kind == "FuncDecl" or item.get("TempFile") or item.get("ReplyVar") or item.get("Select"):
            names.update(_assigned(item))  # a call may come at any time; ``${ A=2; }`` runs in this shell
        elif kind == "ParamExp" and "=" in (item.get("Exp") or {}).get("Op", ""):
            names.add(_EVERY if item.get("Excl") else item["Param"]["Value"])
        elif kind in ("BinaryArithm", "UnaryArithm") and re.fullmatch(r"[^=!<>]*=|<<=|>>=|\+\+|--", item["Op"]):
            names.update(m.group() for part in _nodes(item["X"]) if (m := _NAME.match(str(part.get("Value", "")))))
        elif kind == "CoprocClause" and (name := _text(item.get("Name") or {})):
            names.update((name, f"{name}_PID"))
        elif kind == "CallExpr" and not item.get("Args"):
            names.update(assign["Name"]["Value"] for assign in item.get("Assigns") or [] if _in_part(assign))
        elif kind == "CallExpr":
            # It lasts when the program is empty and counts inside ``eval`` and ``cd``. For ``IFS`` see ``_assigns_ifs``.
            names.update({assign["Name"]["Value"] for assign in item.get("Assigns") or []} - {"IFS"})
        elif kind == "DeclClause":
            names.update(assign["Name"]["Value"] for assign in item.get("Assigns") or [] if assign.get("Name"))
            named = [assign for assign in item.get("Args") or [] if assign.get("Name")]
            if not _keeps_value(item) or _options(item):  # ``local`` fails outside a function; options change values
                names.update(assign["Name"]["Value"] for assign in named)
            elif item["Variant"]["Value"] == "readonly":
                frozen += [assign["Name"]["Value"] for assign in named]
                names.update(assign["Name"]["Value"] for assign in named if assign.get("Naked"))
            names.update(assign["Name"]["Value"] for assign in named if _in_part(assign))
        elif "Op" in item and (descriptor := str((item.get("N") or {}).get("Value", ""))).startswith("{"):
            names |= _names([descriptor[1:]])
    # A second assignment to a ``readonly`` variable fails, and the command may go on.
    counts = _assigned(tree)
    return names | {name for name in frozen if counts.count(name) > 1}


def _opens(names: set[str]) -> bool:
    """Whether setting these names makes every variable unknown; ``POSIXLY_CORRECT`` starts the posix mode."""
    return not names.isdisjoint((_EVERY, "POSIXLY_CORRECT"))


def _set_in_text(tree: dict) -> set[str]:
    """Names that arithmetic may set from inside a word: ``[[ 1 -eq n++ ]]``, ``A='n=5'; ((A))``."""
    if not any(map(_evaluates, _nodes(tree))):
        return set()
    texts = [str(item["Value"]) for item in _nodes(tree, skip="Hdoc") if item.get("Type") in ("Lit", "SglQuoted") and item.get("Value")]
    return {name for text in texts for name in _set_by_arithmetic(text)}


def _set_by_arithmetic(text: str) -> set[str]:
    return {name for pair in _SETS.findall(text) for name in pair if name}


def _evaluates(item: dict) -> bool:
    """Whether this node evaluates words as arithmetic, which runs any assignment in their text."""
    kind = item.get("Type")
    if kind == "CallExpr":
        return _program(item) in _ARITHMETIC
    if kind in ("BinaryTest", "UnaryTest"):
        return item["Op"] in ("-eq", "-ne", "-lt", "-le", "-gt", "-ge", "-v")
    if kind == "DeclClause":
        return bool(_options(item))
    return kind in ("ArithmExp", "ArithmCmd", "LetClause", "CStyleLoop") or bool(item.get("Index") or item.get("Slice"))


def _assigns_ifs(tree: dict) -> bool:
    """Whether the field separator changes; ``IFS= read`` changes it for that command only."""
    return any(
        "IFS" in _assigned({**item, "Args": item.get("Args") if item.get("Type") == "DeclClause" else None})
        for item in _nodes(tree)
        if item.get("Type") in ("CallExpr", "DeclClause", "WordIter") and _program(item) != "read"
    )


def _program(call: dict) -> str | None:
    """The program of a simple command when it is written without expansions."""
    words = _bare([_text(word) for word in call.get("Args") or [] if "Parts" in word])
    return words[0] if words else None


def _bare(words: list[str | None]) -> list[str | None]:
    """The words after any ``command`` or ``builtin``; none for ``command -v``, which runs nothing."""
    while len(words) > 1 and words[0] in ("command", "builtin") and not (words[1] or "-").startswith("-"):
        words = words[1:]
    if words[:1] == ["command"] and words[1:2] in (["-v"], ["-V"]):
        return []
    return words


def _options(clause: dict) -> list[dict]:
    """The options and computed words of a ``declare`` or ``export``; a plain name is not among them."""
    return [arg["Value"] for arg in clause.get("Args") or [] if arg.get("Naked") and arg.get("Value")]


def _text(word: dict) -> str | None:
    """The text of a word, quoted or not, that holds no expansion."""
    texts = []
    for part in word.get("Parts") or []:
        if part["Type"] == "DblQuoted" and not part.get("Dollar") and all(p["Type"] == "Lit" for p in part.get("Parts") or []):
            texts += [_unquote(p.get("Value", ""), quoted=True) for p in part.get("Parts") or []]
        elif part["Type"] == "SglQuoted" and not part.get("Dollar"):
            texts.append(part.get("Value", ""))
        elif part["Type"] == "Lit":
            texts.append(_unquote(part.get("Value", ""), quoted=False))
        else:
            return None
    return "".join(texts)


def _unquote(text: str, *, quoted: bool) -> str:
    """Inside double quotes a backslash escapes only a few characters; elsewhere it escapes any."""
    return re.sub(r'\\(\n|[$`"\\])' if quoted else r"(?s)\\(.)", lambda m: "" if m.group(1) == "\n" else m.group(1), text)


def _names(texts: Iterable[str]) -> set[str]:
    """The variables these operands may name, as ``NAME``, ``NAME=value``, ``NAME[1]`` or ``-aNAME``."""
    starts = [text[i:] for text in texts for i in range(len(text) if text.startswith("-") else 1)]
    return {match.group() for start in starts if (match := _NAME.match(start))}


def _closes(redirection: dict) -> bool:
    """Whether this may close a descriptor: ``2>&-``, the move ``3>&2-`` or a computed one."""
    to = _text(redirection.get("Word") or {})
    return redirection["Op"] in (">&", "<&") and (to is None or to.endswith("-"))


def _may_fail(redirection: dict, *, closed: bool) -> bool:
    """Whether the shell may be unable to open this, so that it skips the command."""
    to, op = _text(redirection.get("Word") or {}), redirection["Op"]
    return not (op.startswith("<<") or to == "/dev/null" or (op == ">&" and to in ("1", "2") and not closed))


def _shown(word: Word) -> str:
    """An operand as ``_FORMS`` describes it."""
    if word.literal and not word.pattern and word.text is not None:
        return word.text.replace("\n", " ") + "\n"
    return (next(iter(word.values))[0] or "" if len(word.values) == 1 and not word.pattern else "").replace("\n", " ") + "\0\n"


def _waits_for_signal(operands: list[str | None]) -> bool:
    """Whether this ``trap`` may run its text before the shell ends."""
    operands = operands[1:] if operands[:1] == ["--"] else operands
    if len(operands) < 2 or operands[0] in ("", "-", "-l", "-p", "-P"):
        return False
    return any(signal not in ("EXIT", "0") for signal in operands[1:])


class _Walk:
    """Follows the statements in order with the set of values each variable may hold.

    A branch, loop, subshell or substitution works on a copy; where two paths meet, a variable
    keeps the values of both or becomes a hole. A loop body and a function body may run again or
    later, so a variable they could see changed is a hole there from the start.
    """

    def __init__(self, facts: _Facts, start: Env, *, later: set[str], unset: set[str]) -> None:
        self.facts = replace(facts, never=set(facts.never), moves=set(facts.moves))
        self.env: Env = dict(start)
        self.found: list[Command] = []
        self.later = later  # may hold another value by the time a function runs
        self.unset = unset  # empty until the command sets them
        self.around: list[int] = []  # the loops and the function around this place, in the same shell
        self.hidden = 0  # how many ``eval`` or ``trap`` texts are around this place

    # -- values --------------------------------------------------------------

    def _lookup(self, name: str) -> frozenset[Value]:
        return HOLE if self.facts.opaque or name in self.facts.never else self.env.get(name, HOLE)

    def _here(self) -> str | None:
        return None if self.facts.opaque or _FUNCTION in self.facts.moves else next(iter(self.env[_CWD]))[0]

    def _part(self, part: dict, *, quoted: bool, whole: bool) -> frozenset[Value]:
        kind = part["Type"]
        if kind == "Lit":
            return frozenset({(_unquote(part.get("Value", ""), quoted=quoted),)})
        if kind == "SglQuoted" and not part.get("Dollar"):
            return frozenset({(part.get("Value", ""),)})
        if kind == "DblQuoted" and not part.get("Dollar"):
            return self._join(part.get("Parts") or [], quoted=True, whole=True)
        if kind == "ParamExp":
            self.visit(part)
            default = (part.get("Exp") or {}).get("Op") in ("-", ":-")  # unused when the value is set
            if part.keys() - _PLAIN_EXPANSION <= ({"Exp"} if default else set()):
                values = self._lookup(part["Param"]["Value"])
                if default and ("",) in values:
                    return HOLE
                # Unquoted, a value may split into several words or match files.
                splits = self.facts.new_ifs or any(re.search(r"[\s*?\[(]", piece) for v in values for piece in v if piece)
                if whole or not splits:
                    return values
            return HOLE
        self.visit(part)
        return HOLE

    def _join(self, parts: list[dict], *, quoted: bool = False, whole: bool = False) -> frozenset[Value]:
        choices = [self._part(part, quoted=quoted, whole=whole) for part in parts]
        total = 1
        for choice in choices:
            total *= len(choice)
        if total > _MAX_VALUES:
            return HOLE
        return frozenset(_merge(itertools.chain(*combination)) for combination in itertools.product(*choices))

    def _word(self, word: dict, *, whole: bool = False) -> Word:
        """One word; ``whole`` where the shell never splits it, as in an assignment."""
        parts = word.get("Parts") or []
        bare = [part.get("Value", "") for part in parts if part["Type"] == "Lit"]
        outline = "".join(re.sub(r"(?s)\\.", "x", part.get("Value", "")) if part["Type"] == "Lit" else "x" for part in parts)
        if tilde := next((text for text in bare if re.search(r"(?:^|[=:])~", text)), None):
            # ``~`` and ``~/x`` are the home directory, also in ``of=~/x``; other places and users are not followed.
            tails = self._join(parts[1:] if parts[0].get("Value") == tilde else parts, whole=whole)
            known = re.fullmatch(r"((?:[A-Za-z_]\w*=)?)~((?:/[^:~]*)?)", tilde)
            values = HOLE
            if known and parts[0].get("Value") == tilde and (len(parts) == 1 or known.group(2)):
                before, after = known.group(1), _unquote(known.group(2), quoted=False)
                values = frozenset(_merge((before, *h, after, *tail)) for h in self._lookup("HOME") for tail in tails)
        else:
            values = self._join(parts, whole=whole)
        return Word(
            values,
            word["Pos"]["Offset"],
            word["End"]["Offset"],
            literal={str(item["Type"]) for item in _nodes(parts) if "Type" in item} <= _LITERAL_PARTS,
            pattern=pattern_start(outline) is not None,
        )

    def _readings(self, node: dict, word: Word) -> list[list[Word]]:
        """The arguments ``word`` becomes, once for each value it may have.

        An unquoted known value splits at whitespace, and the shell drops it when it is empty.
        """
        parts = node.get("Parts") or []
        expansions = [part for part in parts if part["Type"] == "ParamExp" and part.keys() <= _PLAIN_EXPANSION]
        texts = [part for part in parts if part["Type"] == "Lit" and not re.search(r"[\\~]", part.get("Value", ""))]
        if not expansions or len(expansions) + len(texts) < len(parts) or self.facts.new_ifs:
            return [[replace(word, values=frozenset({value}))] for value in sorted(word.values, key=str)]
        readings = []
        for value in sorted(self._join(parts, whole=True), key=lambda value: (value == ("",), str(value))):
            text = Word(frozenset({value}), 0, 0, literal=False, pattern=False).text
            if text is None or pattern_start(text) is not None:
                known = value if text is None and not any(re.search(r"\s", piece) for piece in value if piece) else (None,)
                readings.append([replace(word, values=frozenset({known}))])
            else:
                readings.append([replace(word, values=frozenset({(field,)})) for field in re.split(r"[ \t\n]+", text) if field])
        return readings

    def _fields(self, node: dict) -> list[Word]:
        """The arguments of an operand; one word when it may have several values, with a hole if their number differs."""
        word = self._word(node)
        readings = self._readings(node, word)
        if len(readings) == 1:
            return readings[0]
        if all(len(reading) == 1 for reading in readings):
            return [word]
        return [replace(word, values=HOLE.union(*(split.values for reading in readings for split in reading)))]

    # -- effects -------------------------------------------------------------

    def _value(self, assign: dict, *, braces: bool = False) -> frozenset[Value]:
        """The value of an assignment; ``braces`` where the shell expands them."""
        self.visit(assign.get("Index"), assign.get("Array"))
        if not assign.get("Value"):
            return frozenset({("",)})
        word = self._word(assign["Value"], whole=True)
        return HOLE if braces and word.pattern else word.values

    def _declare(self, clause: dict) -> None:
        """``export``, ``readonly``, ``declare``, ``typeset`` or ``local``."""
        values = {}  # the shell expands every word before it sets the first name
        for assign in clause.get("Args") or []:
            if assign.get("Name") and not (assign.get("Naked") and _keeps_value(clause)):
                values[assign["Name"]["Value"]] = self._value(assign, braces=True)
            elif assign.get("Value"):
                word = self._word(assign["Value"])
                nameref = clause["Variant"]["Value"] != "export" and re.match(r"-\w*n", word.text or "")
                self.facts.opaque |= bool(not word.literal or word.pattern or nameref)
                self._bind([word])
        self.env.update(values)

    def _bind(self, targets: list[Word]) -> None:
        """A builtin sets the variables that these words name."""
        names = _names(word.text for word in targets if word.text)
        self.facts.never |= names
        self.facts.new_ifs |= "IFS" in names

    def _effects(self, words: list[Word]) -> None:
        """What running this command changes in the current shell."""
        texts = _bare([None if word.pattern else word.text for word in words])
        if not texts:
            return
        name, operands, (program, *targets) = texts[0], texts[1:], words[len(words) - len(texts) :]
        if name in _ARITHMETIC:
            self.facts.never |= {found for text in operands if text for found in _set_by_arithmetic(text)}
        if name is None:
            # An unknown program changes what its operands name; that it is ``source`` is not assumed.
            self.facts.never |= _names(text for text in operands if text)
            # It may be one of several known programs, or empty, so that a later word is the program; there ``.`` is a path.
            possible = {value[0] for value in program.values if len(value) == 1}
            later = {value[0] for word in targets for value in word.values if len(value) == 1} - {"."}
            self.facts.opaque |= not _CHANGERS.isdisjoint(possible | later)
        elif name in _CHANGERS and not re.fullmatch(_FORMS.get(name, "(?!)"), "".join(map(_shown, targets))):
            self.facts.opaque = True
        elif name in _MOVERS:
            self._move(name, operands)
        elif name == "eval":
            self._run_text(" ".join(map(str, operands[operands[:1] == ["--"] :])))
        elif name == "trap" and _waits_for_signal(operands):
            self._run_text(operands[operands[0] == "--"], at_any_time=True)
        elif name in ("read", "mapfile", "readarray", "unset") or (name == "printf" and operands[:1] == ["-v"]):
            self._bind(targets)

    def _run_text(self, text: str | None, *, at_any_time: bool = False) -> None:
        """Text that this shell runs although it is no part of the tree; None when it is not known."""
        try:
            tree = parse(text) if text is not None and self.hidden < _MAX_HIDDEN else None
        except BashParseError:
            tree = None
        if tree is None:
            self.facts.opaque = True
            return
        otherwise = _set_otherwise(tree)
        names = otherwise.union(_assigned(tree))
        self.facts.never |= names
        self.facts.opaque |= _opens(names)
        self.facts.new_ifs |= "IFS" in otherwise or _assigns_ifs(tree)
        found, self.found, self.hidden = self.found, [], self.hidden + 1  # its offsets are not those of the command
        if at_any_time:
            self._repeat(_FUNCTION, tree.get("Stmts"))
        else:
            self.statements(tree.get("Stmts"))
        self.found, self.hidden = found, self.hidden - 1

    def _move(self, name: str, operands: list[str | None]) -> None:
        """``cd``, ``pushd`` or ``popd``: follow it into a directory that exists, else lose the directory."""
        self.facts.moves.update([*self.around, _ANYWHERE])
        here = self._here()
        targets = operands[operands[:1] == ["--"] :]
        to = targets[0] if name != "popd" and len(targets) == 1 else None
        there = None
        if to and not to.startswith(("-", "+")) and (to.startswith("/") or here is not None):
            searched = self._lookup("CDPATH") != frozenset({("",)}) and not re.match(r"\.{0,2}/|\.{1,2}$", to)
            joined = os.path.join(here or "/", to)
            # The shell drops ``x/..`` from the text, the system follows a link ``x`` first: both must agree.
            same = os.path.realpath(joined) == os.path.realpath(os.path.normpath(joined))
            # ``cd`` into a missing or closed directory stays here; the command may also create it first.
            if not searched and same and os.access(os.path.join(joined, "."), os.X_OK):
                there = os.path.normpath(joined)
        self.env[_CWD] = frozenset({(there,)}) if there else HOLE

    # -- statements ----------------------------------------------------------

    def visit(self, *nodes: object) -> None:
        """Walk the commands inside substitutions below ``nodes``, each in its own subshell."""
        for node in nodes:
            if isinstance(node, list):
                self.visit(*node)
            elif isinstance(node, dict):
                if "Stmts" in node or "Cmd" in node:
                    self.subshell(node.get("Stmts", [node]), own=not (node.get("TempFile") or node.get("ReplyVar")))
                else:
                    self.visit(*node.values())

    def subshell(self, statements: object, *, own: bool = True) -> None:
        """Walk ``statements`` as another process, which cannot change this one; ``own=False`` runs in this one."""
        around, self.around = self.around, [] if own else self.around
        after = self.branch(statements)
        self.around = around
        if not own:
            self.env = after

    def branch(self, statements: object) -> Env:
        """Walk ``statements`` on a copy of the environment and return that copy."""
        outer, self.env = self.env, dict(self.env)
        try:
            self.statements(statements)
            return self.env
        finally:
            self.env = outer

    def _repeat(self, place: int, statements: object) -> None:
        """Walk a body that may run again or later."""
        self.around.append(place)
        self.branch(statements)
        self.around.pop()

    def _meet(self, *paths: Env) -> None:
        names = set().union(*paths)
        self.env = {
            name: HOLE
            if any(path.get(name, HOLE) == HOLE for path in paths)
            else frozenset().union(*(path[name] for path in paths))
            for name in names
        }
        if len(self.env.get(_CWD, HOLE)) > 1:
            self.env[_CWD] = HOLE

    def statements(self, statements: object) -> None:
        for statement in statements or []:  # type: ignore[attr-defined]
            if statement.get("Background") or statement.get("Coprocess"):
                self.subshell([{**statement, "Background": False, "Coprocess": False}])
                continue
            # Redirections and heredoc bodies expand before the command changes anything.
            redirections = statement.get("Redirs") or []
            self.visit(redirections)
            self.facts.closed |= any(_closes(item) for item in redirections)
            before = dict(self.env)
            self._command(statement.get("Cmd") or {})
            if any(_may_fail(redirection, closed=self.facts.closed) for redirection in redirections):
                self._meet(before, self.env)

    def _command(self, node: dict) -> None:
        kind = node.get("Type")
        if kind == "CallExpr":
            self._call(node)
        elif kind == "DeclClause":
            self.visit(node.get("Assigns"))
            self._declare(node)
        elif kind == "BinaryCmd" and node["Op"] == "&&":
            paths = []
            for step in _and_chain(node):  # each step runs only after the one before it
                self.statements([step])
                paths.append(dict(self.env))
            self._meet(*paths)
        elif kind == "BinaryCmd" and node["Op"] == "||":
            self.statements([node["X"]])
            self._meet(self.env, self.branch([node["Y"]]))
        elif kind == "BinaryCmd":
            self.subshell([node["X"]])
            self.subshell([node["Y"]])
        elif kind == "Block":
            self.statements(node.get("Stmts"))
        elif kind == "TimeClause":
            self.statements([node["Stmt"]] if node.get("Stmt") else [])
        elif kind == "IfClause" and not node.get("Cond"):  # the last ``else``
            self.statements(node.get("Then"))
        elif kind == "IfClause":
            self.statements(node.get("Cond"))
            then = self.branch(node.get("Then"))
            if node.get("Else"):
                self._command({"Type": "IfClause", **node["Else"]})
            self._meet(self.env, then)
        elif kind == "CaseClause":
            self.visit(node.get("Word"))
            paths = []
            if any(item["Op"] != ";;" for item in node.get("Items") or []):
                self._forget(self.env)  # an item may run after another one
            for item in node.get("Items") or []:
                self.visit(item.get("Patterns"))
                paths.append(self.branch(item.get("Stmts")))
            self._meet(self.env, *paths)
        elif kind in ("ForClause", "WhileClause"):
            self._loop(node)
        elif kind == "FuncDecl":
            self.facts.opaque |= node["Name"]["Value"] in _CHANGERS  # it takes the place of the builtin
            outer, self.env = self.env, dict(self.env)
            # The body runs where and when it is called, not here.
            self._forget(self.later | {n for n in self.unset if ("",) in self._lookup(n)})
            if _ANYWHERE in self.facts.moves:
                self.env[_CWD] = HOLE
            self._repeat(_FUNCTION, [node["Body"]])
            self.env = outer
        else:  # Subshell, ArithmCmd, TestClause, LetClause, CoprocClause
            self.visit(node)

    def _call(self, node: dict) -> None:
        """A simple command, or assignments without one."""
        if not node.get("Args"):
            for assign in node.get("Assigns") or []:
                self.env[assign["Name"]["Value"]] = self._value(assign)
            return
        self.visit(node.get("Assigns"))
        first = self._word(node["Args"][0])
        programs = self._readings(node["Args"][0], first)
        if len(programs) > _MAX_PROGRAMS:
            self.facts.opaque |= any(program and program[0].text in _CHANGERS for program in programs)
            programs = [[replace(first, values=HOLE)]]
        operands = [(word, self._fields(word)) for word in node["Args"][1:]]
        rest = [word for _, split in operands for word in split]
        fields = [(node["Args"][0], programs[0]), *operands]
        words = [word for _, split in fields for word in split]
        empty = tuple((word["Pos"]["Offset"], word["End"]["Offset"]) for word, split in fields if not split)
        self.found.append(Command(tuple(words), self._here(), empty, tuple((*program, *rest) for program in programs[1:])))
        before, paths = self.env, []
        for program in programs:
            self.env = dict(before)
            self._effects([*program, *rest])
            paths.append(self.env)
        self._meet(*paths)

    def _forget(self, names: Iterable[str]) -> None:
        self.env.update(dict.fromkeys([*names], HOLE))

    def _loop(self, node: dict) -> None:
        loop, place = node.get("Loop") or {}, node["Pos"]["Offset"]
        items = None
        if loop.get("Type") == "WordIter":
            words = [self._word(word) for word in loop.get("Items") or []]
            values = frozenset().union(*(HOLE if word.pattern else word.values for word in words))
            items = values if words and (None,) not in values and len(values) <= _MAX_VALUES else HOLE
        else:
            self.visit(loop)
        # What a round changes is unknown in the next one and, as ``break`` may end any round, after it.
        self._forget(_assigned(node))
        if place in self.facts.moves:
            self.env[_CWD] = HOLE
        if items is not None:
            self.env[loop["Name"]["Value"]] = items
        self._repeat(place, [*(node.get("Cond") or []), *(node.get("Do") or [])])
        if items is not None:
            self.env[loop["Name"]["Value"]] = HOLE


def _and_chain(node: dict) -> list[dict]:
    """The steps of ``a && b && c``, which the parser nests to the left."""
    steps = [node["Y"]]
    while (inner := node["X"].get("Cmd") or {}).get("Type") == "BinaryCmd" and inner["Op"] == "&&":
        node = inner
        steps.append(node["Y"])
    return [node["X"], *reversed(steps)]


def _merge(pieces: object) -> Value:
    """Join neighboring known pieces."""
    value: list[str | None] = []
    for piece in pieces:  # type: ignore[attr-defined]
        if piece is not None and value and value[-1] is not None:
            value[-1] += piece
        elif piece is not None or not value or value[-1] is not None:
            value.append(piece)
    return tuple(value)
