#!/usr/bin/env python3
"""Inventory deployment and policy literals that live in code instead of configuration.

Python is read through its AST, YAML and JSON through the YAML parser, and shell, systemd
units, HTML, JavaScript and templates line by line with their comments removed. Each finding has
a file, a line, a kind, the name it is bound to, its value, the configuration key that already
holds the value, and the risk if the two drift apart. docs/refactor/hardcoded-parameters.md
defines the kinds, the exclusions and the risk codes.

A literal that must stay in code carries ``# not-a-parameter: <reason>`` on its first line.

Files come from ``git ls-files``. A tracked file that is missing on disk is read from the Git
index, because CI removes ``lu_machinery/`` and imports the installed wheel instead.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from functools import partial
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import yaml

BASELINE = Path("docs/refactor/hardcoded_parameters_baseline.json")
SLICES = Path("docs/refactor/slices.tsv")
BASELINE_SCHEMA = "hardcoded-parameters-baseline.v1"
KINDS = (
    "model_id", "effort", "provider_account", "recipient_channel", "repository",
    "host_port", "path", "interval_timeout", "threshold", "limit",
)
STRING_KINDS = frozenset(KINDS[:7])
MARKER = "not-a-parameter:"

# What is scanned, what counts as a configuration home, and what is neither. Another repository
# supplies the same three keys through --scope-file; a private layout does not belong here.
Scope = Mapping[str, Sequence[str]]
MACHINERY: Scope = {
    "roots": ("lu_machinery/", "agents_extensions/", "packaging/systemd/"),
    "homes": (r"lu_machinery/config/",),
    "skip": (
        r"lu_machinery/schemas/", r"lu_machinery/work/schema/",  # wire formats
        r".*(_baseline|_allowlist|-durations|_denominator|components)\.json$",  # generated data
        r"lu_machinery/ci/.*\.json$", r"lu_machinery/opsec/blocking\.json$",
        r"agents_extensions/shared/rules/",  # prose rules and their index (#3173)
    ),
}

EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
_FAMILY = (
    r"claude-(?:opus|sonnet|haiku|fable)|gpt|gemini|grok|deepseek|muse|glm|kimi|gemma|composer|"
    r"qwen[\d.]*|laguna|subq"
)
MODEL_RE = re.compile(
    rf"(?<![\w.$@])(?<!\w-)(?:[a-z][a-z0-9-]*/)*(?:{_FAMILY})-(?:[a-z][a-z0-9]*-)*v?\d[a-z0-9.]*(?:-[a-z0-9.]+)*\*?"
)
MODEL_GLOB_RE = re.compile(rf"(?:{_FAMILY})-(?:[a-z0-9.]+-?)*\*")
POOL_RE = re.compile(r"(?:claude|codex|agy|gemini|grok|cursor|muse|deepseek|opencode):[a-z][a-z0-9_-]*")
URL_RE = re.compile(r"\b(?:https?|wss?|postgres(?:ql)?)://(?P<host>\[[0-9a-f:]+\]|[A-Za-z0-9.-]+)(?::(?P<port>\d+))?")
LOOPBACK_RE = re.compile(r"(?<![\w.])(?:127(?:\.\d{1,3}){3}|0\.0\.0\.0|localhost)(?::\d{2,5})?(?![\w.])")
IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5})?(?![\w.])")
# Documentation, namespace and example hosts name no deployment. The repository kind covers GitHub links.
NEUTRAL_HOST_RE = re.compile(r"(^|\.)(github\.com|githubusercontent\.com|example\.(com|org|net|invalid)|invalid|json-schema\.org|w3\.org)$")
# /proc, /sys, /dev, /bin, /lib and /usr outside /usr/local are the operating system's interface.
PATH_RE = re.compile(
    r"(?<![\w.$}~/*@])(?<!\w-)(?:~/|/(?:etc|var|home|opt|srv|mnt|media|run|tmp|root|data|Users|Volumes|usr/local)(?=/|$|[\s'\";:,)]))"
    r"[\w./@%+*-]*"
)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
ADDRESS_RE = re.compile(r"[a-z0-9][\w.:/@-]*")
NUMBER_RE = re.compile(r"-?\d[\d_]*(?:\.\d+)?(?:e-?\d+)?\s*(?:ms|sec|min|s|m|h|d|w|%|[KMGT]i?B?)?")

_THRESHOLD = frozenset(
    ["threshold", "thresholds", "pct", "percent", "percentage", "ratio", "watermark", "headroom", "floor", "ceiling", "fraction", "factor", "reserve", "usd", "multiplier", "divisor", "weight", "share", "tolerance"]
)
_INTERVAL = frozenset(
    ["timeout", "timeouts", "interval", "intervals", "seconds", "secs", "sec", "s", "ms", "millis", "milliseconds", "minutes", "mins", "hours", "days", "weeks", "ttl", "hour", "deadline", "cadence", "delay", "backoff", "grace", "poll", "window", "age", "expiry", "expires", "wait", "cooldown", "stale", "staleness", "retention", "lease", "settle", "refresh", "period", "duration", "sleep", "horizon", "lookback", "freshness"]
)
_LIMIT = frozenset(
    ["max", "maximum", "min", "minimum", "limit", "limits", "cap", "caps", "budget", "budgets", "quota", "quotas", "bytes", "rounds", "attempts", "retries", "retry", "workers", "concurrency", "slots", "depth", "mib", "gib", "kib", "gb", "mb", "kb", "chars", "tokens", "batch", "size", "page", "pages", "chunk", "lines"]
)
_TRACKER = frozenset(["epic", "board", "milestone", "issue"])
# A name that ends in one of these identifies something: a wire version, an exit code, a file mode.
_NOT_PARAMETER = frozenset(["version", "schema", "errno", "signal", "signum", "fd", "mode", "exit", "code", "codes", "status", "lineno", "column", "digits"])
_SYSTEMD = {
    "interval_timeout": re.compile(r"^(OnCalendar|\w+Sec)$"),
    "limit": re.compile(r"^(Memory\w+|CPU(Quota|Weight)|IO\w*(Max|Weight)|Tasks(Max|Accounting)|Limit\w+|StartLimitBurst)$"),
}


@dataclass(frozen=True)
class Finding:
    """One literal. ``use`` is gate (compared), text (inside a longer string) or value."""

    file: str
    line: int
    kind: str
    name: str
    value: str
    use: str = "value"
    config: str = ""
    risk: str = ""


@dataclass
class Vocabulary:
    """Names read from the configuration, so a new lane or account needs no edit here."""

    accounts: frozenset[str] = frozenset()
    providers: frozenset[str] = frozenset()
    lanes: frozenset[str] = frozenset()
    recipients: frozenset[str] = frozenset()
    owners: frozenset[str] = frozenset()
    values: dict[str, list[str]] = field(default_factory=dict)

    def is_pool(self, text: str) -> bool:
        """Accept a configured pool, or a provider with a configured account label."""
        return bool(POOL_RE.fullmatch(text)) and (text in self.values or text.split(":")[1] in {*self.accounts, "api_credit"})


_JAVASCRIPT_TYPES = frozenset({"string", "object", "number", "undefined", "function", "boolean"})


def tokens(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return [part for part in re.split(r"[^A-Za-z0-9]+|_", spaced.lower()) if part]


def number_kind(name: str) -> str | None:
    """Classify a number by the last part of the name it is bound to, then by the whole name."""
    for part in (re.split(r"[.]", name)[-1], name):
        ordered = tokens(part)
        words = set(ordered)
        if ordered and ordered[-1] in _NOT_PARAMETER:
            return None
        if words & {"port", "ports"}:
            return "host_port"
        for kind, vocabulary in (("threshold", _THRESHOLD), ("interval_timeout", _INTERVAL), ("limit", _LIMIT)):
            if words & vocabulary:
                return kind
        if words & _TRACKER and part == part.upper():
            return "repository"
    return None


def trivial_number(value: str, name: str) -> bool:
    """Zero switches something off. One is a policy value only in a named constant."""
    constant = re.split(r"[.]", name)[0]
    return value in {"0", "0.0", "-1"} or (value in {"1", "1.0"} and (not constant or constant != constant.upper()))


def string_findings(text: str, name: str, vocabulary: Vocabulary, *, code: bool = True) -> Iterator[tuple[str, str, str]]:
    """Yield (kind, value, use) for one string. ``code`` is false for lines of shell or templates."""
    whole = text.strip()
    words = set(tokens(name))

    def use(value: str) -> str:
        return "value" if not code or value == whole else "text"

    if "-" in whole and MODEL_GLOB_RE.fullmatch(whole):
        yield "model_id", whole, "value"
    elif "-" in whole:
        for match in MODEL_RE.finditer(text):
            value = match.group().rstrip(".")
            if not re.search(r"\.(md|json|ya?ml|toml|py|sh|txt|jsonl)$", value):
                yield "model_id", value, use(value)
    if words & {"effort", "efforts"} and whole in EFFORTS:
        yield "effort", whole, "value"
    if vocabulary.is_pool(whole) or (words & {"account", "accounts"} and whole in vocabulary.accounts) or (words & {"provider", "providers", "pool", "pools"} and whole in vocabulary.providers | vocabulary.accounts) or (words & {"lane", "lanes"} and whole in vocabulary.lanes):
        yield "provider_account", whole, "value"
    if whole in vocabulary.recipients or (
        words & {"recipient", "recipients", "sender", "senders", "channel", "channels", "mailbox"}
        and ADDRESS_RE.fullmatch(whole) and not whole.isdigit() and whole not in _JAVASCRIPT_TYPES
    ) or EMAIL_RE.fullmatch(whole):
        yield "recipient_channel", whole, "value"
    if vocabulary.owners and "/" in text:
        owners = "|".join(sorted(map(re.escape, vocabulary.owners)))
        for match in re.finditer(rf"(?<![\w.-])(?:{owners})/[\w.-]+[\w]", text):
            before = text[max(0, match.start() - 1):match.start()]
            if before != "/" or re.search(r"github\.com|repos/$", text[:match.start()]):
                yield "repository", match.group().removesuffix(".git"), use(match.group())
    if "/" not in text and "." not in text and "localhost" not in text:
        return
    seen: set[str] = set()
    for match in URL_RE.finditer(text):
        host = match["host"].lower()
        local = host in {"localhost", "0.0.0.0"} or host.startswith("127.")
        if NEUTRAL_HOST_RE.search(host) or not (local or "." in host):
            continue
        if use(match.group()) == "text" and not (local or match["port"] or whole.startswith(match.group())):
            continue
        value = host + (f":{match['port']}" if match["port"] else "")
        seen.add(value)
        yield "host_port", value, "value" if whole.startswith(match.group()) else use(value)
    for pattern in (LOOPBACK_RE, IPV4_RE):
        for match in pattern.finditer(text):
            if match.group() not in seen and all(int(part) < 256 for part in re.findall(r"\d+", match.group())[:4]):
                seen.add(match.group())
                yield "host_port", match.group(), use(match.group())
    for match in PATH_RE.finditer(text):
        value = match.group().rstrip(".")
        if value not in {"~/", "/"} and (not code or match.start() == len(text) - len(text.lstrip())):
            yield "path", value, "value"


def constant(node: ast.AST) -> str | None:
    """Evaluate a numeric literal expression such as ``256 * 1024`` or ``timedelta(days=7)``."""
    if isinstance(node, ast.Constant):
        return repr(node.value) if type(node.value) in (int, float) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = constant(node.operand)
        return None if inner is None else ("-" if isinstance(node.op, ast.USub) else "") + inner
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Add, ast.Sub, ast.Div, ast.LShift, ast.Pow)):  # noqa: SIM102
        if constant(node.left) is not None and constant(node.right) is not None:
            return ast.unparse(node)
    if isinstance(node, ast.Call) and "timedelta" in (getattr(node.func, "id", ""), getattr(node.func, "attr", "")):  # noqa: SIM102
        if node.keywords and all(constant(item.value) is not None for item in node.keywords):
            return ast.unparse(node).rsplit("timedelta", 1)[-1].strip("()")
    return None


_WRAPPERS = frozenset({
    "int", "float", "str", "Path", "PurePosixPath", "frozenset", "set", "tuple", "list", "dict", "field",
    "MappingProxyType", "min", "max", "Decimal", "Field",
})


_IGNORED_FIELDS = frozenset({"ctx", "op", "ops", "annotation", "returns", "type_comment", "type_params", "kind"})
_SCOPES = frozenset({ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef})
_LITERALS = frozenset({ast.Constant, ast.UnaryOp, ast.BinOp, ast.Call})
_LEAVES = frozenset({ast.Name, ast.Pass, ast.alias, ast.Global, ast.Nonlocal, str, int, bool, type(None)})
# libyaml reads the same documents and positions several times faster.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class PythonScan:
    """Walk a module from the top down, so a parent names its literals before they are read."""

    def __init__(self, vocabulary: Vocabulary) -> None:
        self.vocabulary = vocabulary
        self.names: dict[int, tuple[str, str]] = {}  # id(node) -> (bound name, use)
        self.docstrings: set[int] = set()
        self.found: list[tuple[int, str, str, str, str]] = []
        self.handlers: dict[type[ast.AST], Callable[[Any], None]] = {
            ast.Assign: self.assignment, ast.AnnAssign: self.assignment, ast.NamedExpr: self.assignment,
            ast.FunctionDef: self.function, ast.AsyncFunctionDef: self.function, ast.Lambda: self.function,
            ast.Call: self.call, ast.Dict: self.mapping, ast.Compare: self.comparison,
            ast.match_case: self.case,
        }

    def assignment(self, node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> None:
        self.bind(self.label(node.targets[0] if isinstance(node, ast.Assign) else node.target), node.value)

    def mapping(self, node: ast.Dict) -> None:
        self.bind("", node)

    def walk(self, tree: ast.AST) -> None:
        stack: list[Any] = [tree]
        fields: dict[type[ast.AST], tuple[str, ...]] = {}
        while stack:
            node = stack.pop()
            kind = type(node)
            if kind in _SCOPES:
                # A bare string statement is documentation wherever it stands.
                self.docstrings.update(
                    id(item.value) for item in getattr(node, "body", ())
                    if isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)
                )
            if kind in _LITERALS and self.literal(node):
                continue
            handler = self.handlers.get(kind)
            if handler is not None:
                handler(node)
            if kind not in fields:
                fields[kind] = tuple(name for name in kind._fields if name not in _IGNORED_FIELDS)
            for name in fields[kind]:
                value = getattr(node, name, None)
                if type(value) is list:
                    stack += [item for item in value if type(item) not in _LEAVES]
                elif type(value) not in _LEAVES:
                    stack.append(value)

    def literal(self, node: Any) -> bool:
        """Record a literal. True means its children need no visit."""
        name, use = self.names.get(id(node), ("", "value"))
        number = constant(node)
        if number is not None:
            kind = number_kind(name) or ("interval_timeout" if "=" in number else None)
            if kind and not trivial_number(number, name):
                self.found.append((node.lineno, kind, name, number, use))
            return True
        if not isinstance(node, ast.Constant):
            return False
        if isinstance(node.value, (str, bytes)) and id(node) not in self.docstrings:
            text = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            if NUMBER_RE.fullmatch(text) and (kind := number_kind(name)):
                if not trivial_number(text, name):
                    self.found.append((node.lineno, kind, name, text, use))
            else:
                for kind, value, seen in string_findings(text, name, self.vocabulary):
                    self.found.append((node.lineno, kind, name, value, use if seen == "value" else seen))
        return True

    def bind(self, name: str, node: ast.AST | None, use: str = "value") -> None:
        """Give every literal reachable through plain containers and wrappers its bound name."""
        if node is None or isinstance(node, (ast.Name, ast.Attribute)):
            return
        self.names.setdefault(id(node), (name, use))
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                label = str(key.value) if isinstance(key, ast.Constant) else ""
                self.bind(name, key, use)
                self.bind(f"{name}.{label}" if label else name, value, use)
        elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for item in node.elts:
                self.bind(name, item, use)
        elif isinstance(node, ast.BoolOp):
            for item in node.values:
                self.bind(name, item, use)
        elif isinstance(node, ast.IfExp):
            self.bind(name, node.body, use)
            self.bind(name, node.orelse, use)
        elif isinstance(node, ast.Call) and self.function_name(node) in _WRAPPERS:
            for item in node.args:
                self.bind(name, item, use)
            for keyword in node.keywords:
                if keyword.arg in {"default", None}:
                    self.bind(name, keyword.value, use)

    @staticmethod
    def function_name(node: ast.Call) -> str:
        return getattr(node.func, "attr", "") or getattr(node.func, "id", "")

    @classmethod
    def label(cls, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            return str(node.slice.value)
        if isinstance(node, ast.Call):
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                return node.args[0].value
            return cls.label(node.func)
        if isinstance(node, ast.BinOp):
            return cls.label(node.left) or cls.label(node.right)
        return ""

    def function(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        positional = [*node.args.posonlyargs, *node.args.args]
        for argument, default in zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults, strict=True):
            self.bind(argument.arg, default)
        for argument, keyword_default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
            self.bind(argument.arg, keyword_default)

    def call(self, node: ast.Call) -> None:
        function = self.function_name(node)
        option = self.label(node) if node.args else ""
        for keyword in node.keywords:
            named = option if function == "add_argument" and keyword.arg in {"default", "const", "choices"} else keyword.arg
            self.bind(named or "", keyword.value)
        if function in {"get", "getenv", "setdefault", "pop"} and len(node.args) == 2:
            self.bind(option, node.args[1])
        elif function in {"sleep", "alarm"} and node.args:
            self.bind(f"{function}_seconds", node.args[0])
        elif function in {"min", "max"}:
            sibling = next((self.label(item) for item in node.args if self.label(item)), "")
            for item in node.args:
                self.bind(sibling, item)

    def comparison(self, node: ast.Compare) -> None:
        sides = [node.left, *node.comparators]
        name = next((self.label(side) for side in sides if self.label(side)), "")
        for side in sides:
            self.bind(name, side, "gate")

    def case(self, node: ast.match_case) -> None:
        for item in ast.walk(node.pattern):
            if isinstance(item, ast.MatchValue):
                self.bind("case", item.value, "gate")


def scan_python(text: str, vocabulary: Vocabulary) -> list[tuple[int, str, str, str, str]]:
    scan = PythonScan(vocabulary)
    scan.walk(ast.parse(text))
    return scan.found


def scan_mapping(text: str, vocabulary: Vocabulary) -> list[tuple[int, str, str, str, str]]:
    """Read YAML or JSON with its positions. Every scalar is bound to its dotted key."""
    found: list[tuple[int, str, str, str, str]] = []

    def walk(node: yaml.Node | None, name: str) -> None:
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                walk(key, name)
                walk(value, f"{name}.{key.value}".strip("."))
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                walk(item, name)
        elif isinstance(node, yaml.ScalarNode):
            line = node.start_mark.line + 1
            if NUMBER_RE.fullmatch(node.value):
                kind = number_kind(name)
                if kind and not trivial_number(node.value, name.upper()):
                    found.append((line, kind, name, node.value, "value"))
                return
            if "\n" in node.value:
                block = node.style in ("|", ">")  # the text starts on the line after the indicator
                found.extend((line + at if block else line, *rest) for at, *rest in scan_lines(node.value, vocabulary, "#"))
                return
            found.extend((line, kind, name, value, use) for kind, value, use in string_findings(node.value, name, vocabulary))

    for document in yaml.compose_all(text, Loader=_YAML_LOADER):
        walk(document, "")
    return found


_LINE_NUMBERS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), use) for pattern, use in (
        (r"(?<![\w$.-])(?P<name>[A-Za-z_][\w.]*)\s*[:=]\s*[\"']?(?P<value>\d[\d_.]*(?:ms|s|m|h|d|%|[KMGT]i?B?)?)[\"']?(?=$|[\s;,)}\"'])", "value"),
        (r"\$\{(?P<name>\w+):?[-=](?P<value>\d[\d.]*[a-zA-Z%]*)\}", "value"),
        (r"(?<!\S)--(?P<name>[a-z][\w-]*)[ =][\"']?(?P<value>\d[\d.]*[a-zA-Z%]*)(?![\w.])", "value"),
        (r"\b(?P<name>sleep)\s+(?P<value>\d[\d.]*[smhd]?)\b", "value"),
        (r"(?<![\w-])(?P<name>timeout)\s+(?:-\S+\s+)*(?P<value>\d[\d.]*[smhd]?)\s", "value"),
        (r"\$\{?(?P<name>\w+)\}?\"?\s*(?:-(?:gt|ge|lt|le|eq|ne)|[<>]=?)\s*(?P<value>\d+)", "gate"),
        (r"\b(?P<name>set(?:Interval|Timeout))\(.*?,\s*(?P<value>\d[\d_]*)\s*\)", "value"),
    )
)
_LINE_STRINGS = re.compile(
    r"(?:--(?P<option>[a-z][\w-]*)[ =]|(?P<name>[A-Za-z_][\w.]*)\}?(?::?[-=]|\s*:\s*|\s*[!=]=+\s*))"
    r"[\"']?(?P<value>[A-Za-z0-9][\w.:/@-]*)[\"']?(?=$|[\s;,)}\]])"
)


def without_comment(line: str, mark: str) -> str:
    """Cut a trailing comment that starts outside quotes."""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            quote = "" if char == quote and line[index - 1] != "\\" else quote
        elif char in "\"'`":
            quote = char
        elif line.startswith(mark, index) and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def scan_lines(text: str, vocabulary: Vocabulary, mark: str) -> list[tuple[int, str, str, str, str]]:
    """Read shell, units, pages and templates. Block comments are blanked and keep their lines."""
    def blank(match: re.Match[str]) -> str:
        return "\n" * match.group().count("\n")

    if mark == "//":
        text = re.sub(r"<!--.*?-->|/\*.*?\*/", blank, text, flags=re.S)
    text = re.sub(r"\{#.*?#\}", blank, text, flags=re.S)
    found: list[tuple[int, str, str, str, str]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = without_comment(raw, mark)
        seen: set[tuple[str, str]] = set()

        def add(
            kind: str | None, name: str, value: str, use: str, at: int = number, seen: set[tuple[str, str]] = seen,
        ) -> None:
            if kind and (kind, value) not in seen:
                seen.add((kind, value))
                found.append((at, kind, name, value, use))

        unit = re.match(r"\s*([A-Z]\w+)=(.+)$", line)
        if unit and "{{" not in unit[2]:
            for kind, pattern in _SYSTEMD.items():
                if pattern.match(unit[1]) and unit[2].strip() not in {"yes", "no", "true", "false", "0", "infinity"}:
                    add(kind, unit[1], unit[2].strip(), "value")
        for pattern, use in _LINE_NUMBERS:
            for match in pattern.finditer(line):
                if not trivial_number(match["value"], match["name"]):
                    timer = match["name"].startswith("set")
                    add("interval_timeout" if timer else number_kind(match["name"]), match["name"], match["value"], use)
        gate = "gate" if re.search(r"\[\[? .*(==?|!=)|===|!==|^\s*[\w./|*\"'-]+\)", line) else "value"
        assigned = re.match(r"\s*(?:export |local |readonly |const |let |var )*([A-Za-z_]\w*)\s*[:=]", line)
        for kind, value, _ in string_findings(line, "", vocabulary, code=False):
            add(kind, assigned[1] if assigned else "", value, gate)
        for match in _LINE_STRINGS.finditer(line):
            name = match["option"] or match["name"]
            for kind, value, _ in string_findings(match["value"], name, vocabulary):
                if kind in {"effort", "provider_account", "recipient_channel"}:
                    add(kind, name, value, gate)
        for word in re.findall(r"[a-z][\w:-]+", line):
            if word in vocabulary.recipients:
                add("recipient_channel", assigned[1] if assigned else "", word, gate)
            elif vocabulary.is_pool(word):
                add("provider_account", assigned[1] if assigned else "", word, gate)
    return found


def scan_text(path: str, text: str, vocabulary: Vocabulary) -> list[Finding]:
    """Scan one file with the reader its type needs. A file without a reader yields nothing."""
    suffix = Path(path).suffix
    first = text.split("\n", 1)[0]
    if suffix == ".py" or (not suffix and first.startswith("#!") and "python" in first):
        rows = scan_python(text, vocabulary)
    elif suffix in {".yaml", ".yml", ".json"}:
        try:
            rows = scan_mapping(text, vocabulary)
        except yaml.YAMLError:
            rows = scan_lines(text, vocabulary, "#")
    elif suffix in {".html", ".js", ".mjs"}:
        rows = scan_lines(text, vocabulary, "//")
    elif suffix in {
        ".sh", ".service", ".timer", ".slice", ".target", ".conf", ".path", ".socket", ".j2", ".ps1", ".sql", ".example",
    } or (not suffix and first.startswith("#!")):
        rows = scan_lines(text, vocabulary, "--" if suffix == ".sql" else "#")
    else:
        return []
    lines = text.splitlines()
    return [
        Finding(path, line, kind, name, " ".join(value.split()), use)
        for line, kind, name, value, use in sorted(rows)
        if MARKER not in (lines[line - 1] if 0 < line <= len(lines) else "")
    ]


def git(root: Path, *arguments: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *arguments], check=True, capture_output=True, timeout=60).stdout


def read_tree(root: Path, scope: Scope) -> Iterator[tuple[str, str]]:
    """Yield (path, text) for the scope, from the working tree or else from the Git index."""
    listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *scope["roots"])
    for path in sorted(set(listed.decode().split("\0")) - {""}):
        source = root / path
        if source.is_symlink():
            continue
        data = source.read_bytes() if source.is_file() else b""
        if not source.is_file():
            if source.parent.is_dir():
                continue  # deleted in the working tree, not yet in the index
            data = git(root, "show", f":{path}")
        try:
            yield path, data.decode("utf-8")
        except UnicodeDecodeError:
            continue


def matches(path: str, patterns: Iterable[str]) -> bool:
    return any(re.match(pattern, path) for pattern in patterns)


def flatten(data: Any, name: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(data, dict):
        for key, value in data.items():
            yield f"{name}.{key}".strip("."), str(key)
            yield from flatten(value, f"{name}.{key}".strip("."))
    elif isinstance(data, list):
        for item in data:
            yield from flatten(item, name)
    elif data is not None and not isinstance(data, bool):
        yield name, str(data)


def load_vocabulary(homes: dict[str, str]) -> Vocabulary:
    """Read the known names and index every configured value by its text."""
    parsed: dict[str, Any] = {}
    values: dict[str, list[str]] = defaultdict(list)
    for path, text in homes.items():
        if Path(path).suffix not in {".yaml", ".yml", ".json"}:
            continue
        try:
            parsed[Path(path).name] = yaml.load(text, Loader=_YAML_LOADER)
        except yaml.YAMLError:
            continue
        for key, value in flatten(parsed[Path(path).name]):
            place = f"{Path(path).name}:{key}"
            if place not in values[value]:
                values[value].append(place)
    defaults = parsed.get("agent_defaults.yaml") or {}
    accounts: set[str] = set()
    for entry in (defaults.get("accounts") or {}).values():
        accounts.update(value for _, value in flatten(list(entry.values())) if isinstance(value, str))
    lanes = (parsed.get("driver_lanes.json") or {}).get("lanes") or []
    recipients = {str(lane["sender"]) for lane in lanes if lane.get("sender")} | {
        str(value) for key, value in (parsed.get("driver_lanes.json") or {}).items() if key == "guard_sender"
    }
    for area in ((parsed.get("area_assignments.yaml") or {}).get("assignments") or {}).values():
        recipients.update(str(slot) for slot in area.get("slots") or [])
    repositories = [value for key, value in flatten(parsed.get("fleet_repos.yaml") or {}) if key.endswith(".github")]
    return Vocabulary(
        accounts=frozenset(accounts),
        providers=frozenset(map(str, defaults.get("agents") or {})) | {"openrouter", "openai", "anthropic", "google", "xai"},
        lanes=frozenset(str(lane["name"]) for lane in lanes if lane.get("name")),
        recipients=frozenset(recipients),
        owners=frozenset(value.split("/", 1)[0] for value in repositories if "/" in value),
        values=dict(values),
    )


def configured(finding: Finding, vocabulary: Vocabulary) -> str:
    """Name the configuration keys that hold the same value.

    A string matches on its text. A number also needs two words in common between its name and
    the key, because small numbers repeat everywhere.
    """
    places = vocabulary.values.get(finding.value, [])
    if finding.kind == "provider_account" and ":" not in finding.value:
        places = [place for place in places if re.search(r"account|agents|provider|lanes|pool", place)]
    elif finding.kind == "effort":
        places = [place for place in places if "effort" in place]
    elif finding.kind == "recipient_channel":
        places = [place for place in places if re.search(r"sender|recipient|owner|slots|channel|agents", place)]
    elif finding.kind not in STRING_KINDS and not (finding.kind == "host_port" and not finding.value.isdigit()):
        words = set(tokens(finding.name))
        places = [place for place in places if len(words & set(tokens(place.split(":", 1)[1]))) >= 2]
    return "; ".join(places[:3]) + (f"; +{len(places) - 3} more" if len(places) > 3 else "")


def assess(findings: list[Finding], vocabulary: Vocabulary) -> list[Finding]:
    """Add the configuration duplicate and one risk code to every finding."""
    files: dict[tuple[str, str], set[str]] = defaultdict(set)

    def identity(finding: Finding) -> tuple[str, str]:
        name = "" if finding.kind in STRING_KINDS else finding.name.lower()
        return f"{finding.kind}:{name}", finding.value

    for finding in findings:
        files[identity(finding)].add(finding.file)
    assessed = []
    for finding in findings:
        config = configured(finding, vocabulary)
        if finding.use == "text":
            risk = "low:text"
        elif finding.use == "gate" and finding.kind in {"model_id", "provider_account", "recipient_channel", "host_port"}:
            risk = "high:gate"
        elif config:
            risk = "high:shadow" if finding.kind in STRING_KINDS else "medium:shadow"
        elif len(files[identity(finding)]) > 1:
            risk = "medium:split"
        else:
            risk = "low:pinned"
        assessed.append(replace(finding, config=config, risk=risk))
    return assessed


def _scan_source(source: tuple[str, str], vocabulary: Vocabulary) -> list[Finding]:
    return scan_text(*source, vocabulary)


def inventory(
    root: Path, scope: Scope = MACHINERY, *, config_root: Path | None = None, jobs: int = 1,
) -> list[Finding]:
    """Return every literal in the scope. ``config_root`` adds machinery's names for another repository.

    More than one job forks, so only a single-threaded caller may ask for it.
    """
    homes: dict[str, str] = {}
    sources: list[tuple[str, str]] = []
    if config_root is not None:
        homes.update(
            (path, text) for path, text in read_tree(config_root, MACHINERY) if matches(path, MACHINERY["homes"])
        )
    for path, text in read_tree(root, scope):
        if matches(path, scope["homes"]):
            homes[path] = text
        elif not matches(path, scope["skip"]):
            sources.append((path, text))
    vocabulary = load_vocabulary(homes)
    scan = partial(_scan_source, vocabulary=vocabulary)
    if jobs > 1:
        with ProcessPoolExecutor(jobs, mp_context=get_context("fork")) as pool:
            scanned = list(pool.map(scan, sources, chunksize=16))
    else:
        scanned = [scan(source) for source in sources]
    findings = [finding for found in scanned for finding in found]
    unique = sorted(set(findings), key=lambda item: (item.file, item.line, item.kind, item.value, item.name))
    return assess(unique, vocabulary)


def count_by_file(findings: Iterable[Finding]) -> dict[str, dict[str, int]]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for finding in findings:
        counts[finding.file][finding.kind] += 1
    return {path: dict(sorted(counts[path].items())) for path in sorted(counts)}


def load_baseline(text: str) -> dict[str, dict[str, int]]:
    data = json.loads(text)
    if data.get("schema") != BASELINE_SCHEMA:
        raise ValueError(f"{BASELINE}: schema must be {BASELINE_SCHEMA}")
    files = data["files"]
    assert isinstance(files, dict)
    return files


def compare(findings: list[Finding], baseline: dict[str, dict[str, int]]) -> tuple[list[str], list[str]]:
    """Return (new literals, stale allowances) against the per-file, per-kind counts."""
    actual = count_by_file(findings)
    new, stale = [], []
    for path in sorted(actual.keys() | baseline.keys()):
        for kind in KINDS:
            now, allowed = actual.get(path, {}).get(kind, 0), baseline.get(path, {}).get(kind, 0)
            if now > allowed:
                rows = [f"{item.line} {item.name or '-'} = {item.value}" for item in findings if (item.file, item.kind) == (path, kind)]
                new.append(f"{path}: {now} {kind} literals, {allowed} allowed. Lines: {'; '.join(rows)}")
            elif now < allowed:
                stale.append(f"{path}: {kind} allows {allowed}, only {now} remain")
    return new, stale


def write_tsv(findings: list[Finding], write: Callable[[str], Any]) -> None:
    """Write one unquoted row per finding; a tab or line break inside a value becomes a space."""
    write("file\tline\tkind\tname\tvalue\tuse\tconfig\trisk\n")
    for item in findings:
        cells = (item.file, item.line, item.kind, item.name, item.value, item.use, item.config, item.risk)
        write("\t".join(re.sub(r"[\t\r\n]", " ", str(cell)) for cell in cells) + "\n")


def slice_of(text: str) -> Callable[[Finding], str]:
    """Return the owner of a finding by the first matching row of slices.tsv, or ``-`` for none."""
    rows = [line.split("\t") for line in text.splitlines() if line and not line.startswith("#")]
    rules = [(row[0], frozenset(row[1].split(",")), re.compile(row[2]), re.compile(row[3])) for row in rows]

    def owner(finding: Finding) -> str:
        for name, kinds, path, bound in rules:
            if (finding.kind in kinds or "*" in kinds) and path.match(finding.file) and bound.fullmatch(finding.name):
                return name
        return "-"

    return owner


def slice_summary(findings: list[Finding], owner: Callable[[Finding], str]) -> str:
    owned: dict[str, list[Finding]] = defaultdict(list)
    for finding in findings:
        owned[owner(finding)].append(finding)
    lines = ["| Slice | Literals | Files | High | Kinds |", "| --- | --: | --: | --: | --- |"]
    for name in sorted(owned):
        rows = owned[name]
        kinds = ", ".join(f"{kind} {count}" for kind, count in Counter(item.kind for item in rows).most_common())
        high = sum(item.risk.startswith("high") for item in rows)
        lines.append(f"| {name} | {len(rows)} | {len({item.file for item in rows})} | {high} | {kinds} |")
    return "\n".join([*lines, f"| total | {len(findings)} | {len({item.file for item in findings})} | | |"])


def summary(findings: list[Finding]) -> str:
    risks = ("high", "medium", "low")
    lines = ["| Kind | Literals | Files | In config too | High | Medium | Low |", "| --- | --: | --: | --: | --: | --: | --: |"]
    for kind in (*KINDS, "total"):
        rows = findings if kind == "total" else [item for item in findings if item.kind == kind]
        by_risk = Counter(item.risk.split(":")[0] for item in rows)
        cells = [len(rows), len({item.file for item in rows}), sum(bool(item.config) for item in rows)]
        lines.append(f"| {kind} | " + " | ".join(str(cell) for cell in [*cells, *(by_risk[risk] for risk in risks)]) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        epilog=(
            "Examples:\n"
            "  .venv/bin/python docs/refactor/hardcoded_parameters.py summary\n"
            "  .venv/bin/python docs/refactor/hardcoded_parameters.py tsv --kind model_id\n"
            "  .venv/bin/python docs/refactor/hardcoded_parameters.py slices\n"
            "  .venv/bin/python docs/refactor/hardcoded_parameters.py done --slice S01\n"
            "  .venv/bin/python docs/refactor/hardcoded_parameters.py check\n"
            "  .venv/bin/python docs/refactor/hardcoded_parameters.py baseline\n"
            "Outputs: a Markdown table, TSV rows or the check result on stdout. Only 'baseline' writes a file:\n"
            f"{BASELINE}.\n"
            "Exit codes: 0 done, 1 new literal, stale allowance or unfinished slice, 2 usage error.\n"
            "Related: docs/refactor/hardcoded-parameters.md, tests/guards/test_no_hardcoded_parameters.py."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=["summary", "tsv", "slices", "done", "check", "baseline"],
                        help="What to print or write. 'done' lists what is left of one slice.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help="Checkout to scan.")
    parser.add_argument(
        "--scope-file", type=Path, help="JSON object with 'roots' prefixes and 'homes' and 'skip' patterns of another repository."
    )
    parser.add_argument("--config-root", type=Path, help="Machinery checkout whose names and values a second repository shares.")
    parser.add_argument("--kind", action="append", choices=KINDS, help="Limit the output to a kind. Repeatable.")
    parser.add_argument("--slice", help="Limit the output to the literals one refactor slice owns, for example S01.")
    parser.add_argument("--slices-file", type=Path, help=f"Slice rules (default: {SLICES}).")
    args = parser.parse_args(argv)
    if args.command == "done" and not args.slice:
        parser.error("done needs --slice")
    if args.command in {"check", "baseline"} and (args.scope_file or args.kind or args.slice):
        parser.error("check and baseline cover the whole machinery scope")
    scope = MACHINERY
    if args.scope_file:
        scope = json.loads(args.scope_file.read_text(encoding="utf-8"))
        if not isinstance(scope, dict) or set(scope) != {"roots", "homes", "skip"}:
            parser.error("--scope-file needs exactly the keys roots, homes and skip")
    findings = inventory(args.root, scope, config_root=args.config_root, jobs=4)
    if args.kind:
        findings = [item for item in findings if item.kind in args.kind]
    if args.slice or args.command == "slices":
        owner = slice_of((args.slices_file or args.root / SLICES).read_text(encoding="utf-8"))
        if args.slice:
            findings = [item for item in findings if owner(item) == args.slice]
    if args.command == "summary":
        print(summary(findings))
    elif args.command == "slices":
        print(slice_summary(findings, owner))
    elif args.command == "done":
        for item in findings:
            print(f"{item.file}:{item.line}: {item.kind} {item.name or '-'} = {item.value}")
        print(f"{args.slice}: {len(findings)} literals left")
        return int(bool(findings))
    elif args.command == "tsv":
        write_tsv(findings, sys.stdout.write)
    elif args.command == "baseline":
        document = {"schema": BASELINE_SCHEMA, "files": count_by_file(findings)}
        (args.root / BASELINE).write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
        print(f"{BASELINE}: {len(findings)} literals in {len(document['files'])} files")
    else:
        new, stale = compare(findings, load_baseline((args.root / BASELINE).read_text(encoding="utf-8")))
        print("\n".join([*new, *stale]) or f"No new literal. {len(findings)} remain.")
        return int(bool(new or stale))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
