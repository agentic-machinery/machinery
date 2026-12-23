"""Read a Bash command through a real parser (shfmt) and report what its variables hold.

The write guard asks two questions its own tokenizer cannot answer: which word of the text is a
program, and which value a variable has there. ``commands`` answers both from the syntax tree of
the pinned ``machinery-shfmt`` wheel. A value is only reported when every path to that point sets
it; anything else is a hole. See ``docs/design/guard-parser-spike/report.md``.
"""

from __future__ import annotations

import itertools
import os
import re
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace

from lu_machinery.common import json_depth

_TIMEOUT_SECONDS = 2.0  # not-a-parameter: a hung parser must not hang the hook
_MAX_BYTES = 1_000_000  # not-a-parameter: more than any command line can hold
_MAX_DEPTH = json_depth.MAX_DEPTH_CEILING  # tree levels; each ``&&`` or ``|`` adds two
_MAX_VALUES = 64  # not-a-parameter: a word with more possible values is a hole

# The text of a word with its unknown pieces as ``None``.
Value = tuple[str | None, ...]
HOLE: frozenset[Value] = frozenset({(None,)})
Env = dict[str, frozenset[Value]]

_CWD = "/cwd"  # not a variable name, so it shares the environment's scoping
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# An active glob or brace expansion; a lone ``[`` is the test program.
PATTERN = re.compile(r"[*?]|\[[^\]]+\]|\{[^}]*(?:,|\.\.)[^}]*\}")
# ``n=5``, ``n[1]+=5``, ``n++`` or ``++n`` inside a word; ``--name`` at the start of a word is an option.
_SETS = re.compile(
    r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(?:\+\+|--|<<=|>>=|[-+*/%&|^]?=(?!=))|(?:\+\+|(?<=.)--)\s*([A-Za-z_]\w*)"
)
# Programs that take ``name[subscript]`` operands.
_SUBSCRIPTS = frozenset({"read", "unset", "printf", "test", "[", "wait", "mapfile", "readarray", "getopts"})
# Programs that run text the walk does not see in this shell, and programs that set the names they get.
_MOVERS = frozenset({"cd", "pushd", "popd"})
_OPAQUE = frozenset({"source", ".", "eval", "trap"})
_BINDERS = frozenset({
    "read", "unset", "mapfile", "readarray", "getopts", "printf", "wait",
    "export", "readonly", "declare", "typeset", "local",
})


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


def parse(command: str) -> dict:
    """The syntax tree of ``command`` as shfmt's typed JSON."""
    try:
        raw = command.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BashParseError("the command is not valid Unicode text") from exc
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
        tree = json_depth.loads(result.stdout, max_depth=_MAX_DEPTH)
    except RecursionError as exc:
        raise BashParseError("the command is nested too deeply to read") from exc
    except ValueError:
        tree = None
    if not isinstance(tree, dict) or tree.get("Type") != "File":
        raise ParserUnavailable(f"shfmt returned no syntax tree (status {result.returncode})")
    return tree


def commands(command: str, *, cwd: str | None, inherited: Mapping[str, str]) -> list[Command]:
    """Every simple command in ``command``, substitutions and function bodies included.

    ``inherited`` holds the variables whose value the shell is known to start with.
    """
    walk = _Walk(parse(command))
    walk.env = {name: frozenset({(value,)}) for name, value in inherited.items()}
    walk.env[_CWD] = HOLE if cwd is None else frozenset({(cwd,)})
    walk.later = {name for name in walk.bindings if walk.bindings.count(name) > 1 or name in inherited}
    if not _MOVERS.isdisjoint(_programs(walk.tree)):
        walk.later.add(_CWD)
    walk.statements(walk.tree.get("Stmts"))
    return walk.found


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


def _bound_names(node: object) -> list[str]:
    """The name of every binding below ``node``, once for each place that binds it."""
    return [name for item in _nodes(node) for name in _bound_here(item)]


def _bound_here(item: dict) -> list[str]:
    """The names this one node binds, by assignment, by a builtin or by expanding."""
    kind = item.get("Type")
    if kind in ("CallExpr", "DeclClause"):
        assigns = item.get("Assigns" if kind == "CallExpr" else "Args") or []
        names = [assign["Name"]["Value"] for assign in assigns if assign.get("Name")]
        words = _argv(item)
        return names + (_operand_names(words) if words and (words[0] is None or _binds(words)) else [])
    if kind == "WordIter":
        return [item["Name"]["Value"]]
    if kind == "ParamExp" and "=" in (item.get("Exp") or {}).get("Op", ""):
        return [item["Param"]["Value"]]
    if kind in ("BinaryArithm", "UnaryArithm") and re.fullmatch(r"[^=!<>]*=|<<=|>>=|\+\+|--", item["Op"]):
        return [m.group() for part in _nodes(item["X"]) if (m := _NAME.match(str(part.get("Value", ""))))]
    return []


def _evaluates(item: dict) -> bool:
    """Whether this node evaluates words as arithmetic, which runs any assignment in their text."""
    kind = item.get("Type")
    if kind == "CallExpr":
        words = _argv(item)
        return bool(words) and (words[0] == "let" or words[0] in _SUBSCRIPTS)
    if kind in ("BinaryTest", "UnaryTest"):
        return item["Op"] in ("-eq", "-ne", "-lt", "-le", "-gt", "-ge", "-v")
    if kind == "DeclClause":
        return not _plain_flags(item)
    return kind in ("ArithmExp", "ArithmCmd", "LetClause", "CStyleLoop") or bool(item.get("Index") or item.get("Slice"))


def _set_in_text(tree: dict) -> set[str]:
    """Names that arithmetic may set from inside a word: ``[[ 1 -eq n++ ]]``, ``A='n=5'; ((A))``.

    A name that is itself computed (``A="$B=5"``) is not found.
    """
    if not any(map(_evaluates, _nodes(tree))):
        return set()
    texts = [str(item["Value"]) for item in _nodes(tree, skip="Hdoc") if item.get("Type") in ("Lit", "SglQuoted") and item.get("Value")]
    return {name for text in texts for pair in _SETS.findall(text) for name in pair if name}


def _computed(clause: dict) -> bool:
    """Whether a ``declare`` or ``export`` gets a word that only the run knows."""
    return any(_static(word) is None for word in _operands(clause))


def _argv(call: dict) -> list[str | None]:
    """The plain words of a simple command from its real program on; None for any other word."""
    return _bare([_static(word) for word in call.get("Args") or [] if "Parts" in word])


def _bare(words: list[str | None]) -> list[str | None]:
    """The words after any ``command`` or ``builtin``; none for ``command -v``, which runs nothing."""
    while words and words[0] in ("command", "builtin"):
        options = list(itertools.takewhile(lambda word: word and word.startswith("-"), words[1:]))
        words = [] if {"-v", "-V"}.intersection(options) else words[1 + len(options) :]
    return words


def _binds(words: list[str | None]) -> bool:
    """Whether a builtin sets variables named by its operands; ``printf`` and ``wait`` need an option."""
    option = {"printf": "-v", "wait": "-p"}.get(words[0] or "") if words else None
    return bool(words) and words[0] in _BINDERS and (not option or any((w or "").startswith(option) for w in words))


def _operand_names(words: list[str | None]) -> list[str]:
    return [match.group() for word in words[1:] if word and (match := _NAME.match(word))]


def _programs(node: object) -> set[str | None]:
    """The program of every simple command below ``node``; None when it is not plain text."""
    return {argv[0] for item in _nodes(node) if item.get("Type") == "CallExpr" and (argv := _argv(item))}


def _plain_flags(clause: dict) -> bool:
    """Whether a ``declare`` or ``export`` stores its values as written."""
    return all(re.fullmatch("-[gprx]+", _static(option) or "") for option in _operands(clause))


def _operands(clause: dict) -> list[dict]:
    """The options and computed words of a ``declare`` or ``export``; a plain name is not among them."""
    return [arg["Value"] for arg in clause.get("Args") or [] if arg.get("Naked") and arg.get("Value")]


def _static(word: dict) -> str | None:
    """The text of a word written without quotes or expansions."""
    parts = word.get("Parts") or []
    return parts[0]["Value"] if len(parts) == 1 and parts[0]["Type"] == "Lit" else None


class _Walk:
    """Follows the statements in order with the set of values each variable may hold.

    A branch, loop, subshell or substitution works on a copy; where two paths meet, a variable
    keeps the values of both or becomes a hole. A loop body and a function body may run again or
    later, so a variable they could see changed is a hole there from the start.
    """

    def __init__(self, tree: dict) -> None:
        self.tree = tree
        self.env: Env = {}
        self.found: list[Command] = []
        # ``IFS= read`` changes only that command; any other binding may change how values split.
        self.new_ifs = any(
            "IFS" in _bound_here(item) and _argv(item)[:1] != ["read"] for item in _nodes(tree)
        )
        self.later: set[str] = set()  # may hold another value by the time a function runs
        self.bindings = _bound_names(tree)
        # Never known: a call may change it at any time, or its attribute changes what is stored.
        functions = [item for item in _nodes(tree) if item.get("Type") == "FuncDecl"]
        flagged = [item for item in _nodes(tree) if item.get("Type") == "DeclClause" and not _plain_flags(item)]
        self.volatile = {name for item in functions + flagged for name in _bound_names(item)}
        self.volatile |= _set_in_text(tree)
        computed = [item for item in flagged if item["Variant"]["Value"] != "export" and _computed(item)]
        # A call may change every variable, or an unknown variable has an unknown attribute.
        self.opaque = bool(computed) or not _OPAQUE.isdisjoint(_programs(functions))
        self.call_moves = not _MOVERS.isdisjoint(_programs(functions))  # ... or the directory

    # -- values --------------------------------------------------------------

    def _lookup(self, name: str) -> frozenset[Value]:
        return HOLE if self.opaque or name in self.volatile else self.env.get(name, HOLE)

    def _here(self) -> str | None:
        return None if self.call_moves else next(iter(self.env[_CWD]))[0]

    def _part(self, part: dict, *, quoted: bool, whole: bool) -> frozenset[Value]:
        kind = part["Type"]
        if kind == "Lit":
            text = part.get("Value", "")
            # Inside double quotes a backslash escapes only these; elsewhere it escapes any character.
            return frozenset({(re.sub(r'\\(\n|[$`"\\])' if quoted else r"(?s)\\(.)", _unescape, text),)})
        if kind == "SglQuoted" and not part.get("Dollar"):
            return frozenset({(part.get("Value", ""),)})
        if kind == "DblQuoted" and not part.get("Dollar"):
            return self._join(part.get("Parts") or [], quoted=True, whole=True)
        if kind == "ParamExp":
            self.visit(part)
            default = (part.get("Exp") or {}).get("Op") in ("-", ":-")  # unused when the value is set
            if set(part) <= {"Type", "Pos", "End", "Dollar", "Rbrace", "Short", "Param"} | ({"Exp"} if default else set()):
                values = self._lookup(part["Param"]["Value"])
                if default and ("",) in values:
                    return HOLE
                # Unquoted, a value may split into several words or match files.
                splits = self.new_ifs or any(re.search(r"[\s*?\[]", piece) for v in values for piece in v if piece)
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
        values = self._join(parts, whole=whole)
        bare = [part.get("Value", "") for part in parts if part["Type"] == "Lit"]
        if bare and parts[0]["Type"] == "Lit" and bare[0].startswith("~"):
            home, tail = self._lookup("HOME"), next(iter(values))
            plain = len(values) == 1 and (tail[0] or "")[1:2] in ("", "/")
            values = frozenset(_merge((*h, (tail[0] or "")[1:], *tail[1:])) for h in home) if plain else HOLE
        return Word(
            values,
            word["Pos"]["Offset"],
            word["End"]["Offset"],
            literal={str(item["Type"]) for item in _nodes(parts) if "Type" in item} <= _LITERAL_PARTS,
            pattern=bool(PATTERN.search("x".join(re.sub(r"(?s)\\.", "", text) for text in bare))),
        )

    def _fields(self, node: dict) -> list[Word]:
        """The arguments a word becomes: a bare ``$NAME`` splits its known value at whitespace."""
        word, parts = self._word(node), node.get("Parts") or []
        if len(parts) == 1 and parts[0]["Type"] == "ParamExp" and parts[0].get("Short"):
            values = self._lookup(parts[0]["Param"]["Value"])
            text = Word(values, 0, 0, literal=False, pattern=False).text
            if text is not None and not PATTERN.search(text) and not self.new_ifs:
                return [replace(word, values=frozenset({(field,)})) for field in text.split()]
        return [word]

    # -- effects -------------------------------------------------------------

    def _forget(self, names: object) -> None:
        for name in list(names):  # type: ignore[call-overload]
            self.env[name] = HOLE

    def _assign(self, assign: dict) -> None:
        self.visit(assign.get("Index"), assign.get("Array"))
        value = self._word(assign["Value"], whole=True).values if assign.get("Value") else frozenset({("",)})
        if assign.get("Append") or assign.get("Index") or assign.get("Array") or assign.get("Naked"):
            value = HOLE
        if assign.get("Name"):
            self.env[assign["Name"]["Value"]] = value

    def _effects(self, words: list[Word]) -> None:
        """What running this command changes in the current shell."""
        texts = _bare([word.text for word in words])
        if not texts:
            return
        name = texts[0]
        if name in _MOVERS:
            targets = [text for text in texts[1:] if text is None or not text.startswith("-")]
            here = self._here()
            to = targets[0] if name != "popd" and len(targets) == 1 else None
            if to and not to.startswith(("/", "./", "../")) and (here is None or "CDPATH" in self.env):
                to = None
            if to is None or (here is None and not to.startswith("/")) or words[-1].pattern:
                self.env[_CWD] = HOLE
            else:
                there = os.path.realpath(os.path.join(here or "/", to))
                # ``cd`` into a missing directory stays here; the command may also create it first.
                self.env[_CWD] = frozenset({(there,)}) if os.path.isdir(there) else HOLE
        elif name in _OPAQUE or (_binds(texts) and None in texts):
            self._forget(self.env)
        elif name is None or _binds(texts):
            # An unknown program changes what its operands name; that it is ``source`` is not assumed.
            self._forget(_operand_names(texts))

    # -- statements ----------------------------------------------------------

    def visit(self, *nodes: object) -> None:
        """Walk the commands inside substitutions below ``nodes``, each in its own subshell."""
        for node in nodes:
            if isinstance(node, list):
                self.visit(*node)
            elif isinstance(node, dict):
                self._forget(_bound_here(node))
                if "Stmts" in node or "Cmd" in node:
                    self.branch(node.get("Stmts", [node]))
                else:
                    self.visit(*node.values())

    def branch(self, statements: object) -> Env:
        """Walk ``statements`` on a copy of the environment and return that copy."""
        outer, self.env = self.env, dict(self.env)
        try:
            self.statements(statements)
            return self.env
        finally:
            self.env = outer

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
                self.branch([{**statement, "Background": False, "Coprocess": False}])
                continue
            command = statement.get("Cmd") or {}
            # Redirections and heredoc bodies expand before the command changes anything.
            self.visit(statement.get("Redirs"))
            self._command(command)

    def _command(self, node: dict) -> None:
        kind = node.get("Type")
        if kind == "CallExpr":
            if not node.get("Args"):
                for assign in node.get("Assigns") or []:
                    self._assign(assign)
                return
            self.visit(node.get("Assigns"))
            fields = [(word, self._fields(word)) for word in node["Args"]]
            words = [word for _, split in fields for word in split]
            empty = tuple((word["Pos"]["Offset"], word["End"]["Offset"]) for word, split in fields if not split)
            self.found.append(Command(tuple(words), self._here(), empty))
            self._effects(words)
        elif kind == "DeclClause":
            for assign in node.get("Args") or []:
                self._assign(assign)
            if _computed(node) or (not _plain_flags(node) and node["Variant"]["Value"] != "export"):
                self._forget(set(self.env) - {_CWD})  # a nameref or computed operand may bind any name
        elif kind == "BinaryCmd" and node["Op"] in ("&&", "||"):
            self.statements([node["X"]])
            self._meet(self.env, self.branch([node["Y"]]))
        elif kind == "BinaryCmd":
            self.branch([node["X"]])
            self.branch([node["Y"]])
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
                self._forget(_bound_names(node))  # an item may run after another one
            for item in node.get("Items") or []:
                self.visit(item.get("Patterns"))
                paths.append(self.branch(item.get("Stmts")))
            self._meet(self.env, *paths)
        elif kind in ("ForClause", "WhileClause"):
            self._loop(node)
        elif kind == "FuncDecl":
            outer, self.env = self.env, dict(self.env)
            self._forget(self.later)
            self.statements([node["Body"]])
            self.env = outer
        else:  # Subshell, ArithmCmd, TestClause, LetClause, CoprocClause
            self.visit(node)
            if kind != "Subshell":
                self._forget(_bound_names(node))

    def _loop(self, node: dict) -> None:
        loop = node.get("Loop") or {}
        items = None
        if loop.get("Type") == "WordIter":
            words = [self._word(word) for word in loop.get("Items") or []]
            values = frozenset().union(*(HOLE if word.pattern else word.values for word in words))
            items = values if words and (None,) not in values and len(values) <= _MAX_VALUES else HOLE
        else:
            self.visit(loop)
        # What a round changes is unknown in the next one and, as ``break`` may end any round, after it.
        programs = _programs(node)
        self._forget(self.env if not _OPAQUE.isdisjoint(programs) else _bound_names(node))
        if not _MOVERS.isdisjoint(programs):
            self.env[_CWD] = HOLE
        body = [*(node.get("Cond") or []), *(node.get("Do") or [])]
        if items is None:
            self.branch(body)
            return
        name = loop["Name"]["Value"]
        self.env[name] = items
        self.branch(body)
        self.env[name] = HOLE


_LITERAL_PARTS = frozenset({"Lit", "SglQuoted", "DblQuoted"})


def _unescape(match: re.Match[str]) -> str:
    return "" if match.group(1) == "\n" else match.group(1)


def _merge(pieces: object) -> Value:
    """Join neighboring known pieces."""
    value: list[str | None] = []
    for piece in pieces:  # type: ignore[attr-defined]
        if piece is not None and value and value[-1] is not None:
            value[-1] += piece
        elif piece is not None or not value or value[-1] is not None:
            value.append(piece)
    return tuple(value)
