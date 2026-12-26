#!/usr/bin/env python3
"""Fail CI when a Python test passes a hardcoded absolute date to a window parameter.

Hardcoding an absolute date or timestamp literal into a relative/sliding-window
parameter (``since``, ``until``, ``age``, ``window``, ``deployed_at``, ``cutoff``)
without pinning the wall clock turns green tests into future CI breaks once the
wall clock moves past the validation window (machinery#3134).

Identity matches ``lu_machinery/lint/lint_test_waits.py``: path, kind,
enclosing scope, the SHA-256 of the normalized AST dump, and the occurrence of
that tuple in the file. Line and column are omitted, so moving lines never
invalidates a baseline row or grandfathers a second identical site. Once
``origin/main`` contains the baseline, committed rows may only shrink.

Examples:
  .venv/bin/python -m lu_machinery.lint.lint_test_dates
  .venv/bin/python -m lu_machinery.lint.lint_test_dates --write-baseline
  .venv/bin/python -m lu_machinery.lint.lint_test_dates --write-baseline --allow-initial-write

Outputs: one violation per new site, stale row, baseline growth, or unreadable
file on stderr, or a one-line pass message on stdout. Exit 0 is a pass or a
baseline written. Exit 1 is a violation or an unreadable tree.
Related: machinery#3135 (AC-02); machinery#3134; lu_machinery/lint/lint_test_waits.py.
"""

from __future__ import annotations

import argparse
import ast
import datetime as _dt
import hashlib
import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import tokenize
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

# File-path and isolated callers use this release's helper, never an installed copy.
_json_loads = runpy.run_path(str(Path(__file__).resolve().parents[1] / "common" / "json_depth.py"))["loads"]

SCHEMA = "test-dates-baseline.v1"
BASELINE_PATH = Path("lu_machinery/lint/test_dates_baseline.json")
_KINDS = frozenset({"query-param", "kwarg", "dict-param"})
_WINDOW_PARAMS = frozenset({"since", "until", "age", "window", "deployed_at", "cutoff"})
_GIT_TIMEOUT_SECONDS = 30
_SHRINK_REFS = ("HEAD", "HEAD^", "origin/main")
_FIX_HINT = (
    "derive timestamps relative to datetime.now(UTC) - timedelta(...) or pin the clock explicitly "
    "(or add '# allow-fixed-date: <reason>' for static payloads)"
)

_YEAR_MIN = 2000
_YEAR_MAX = 2099
_EXPR_SENTINEL = "\x00EXPR\x00"

_ISO_DATE_BODY = (
    r"(?P<year>20\d{2})-(?P<month>0[1-9]|1[0-2])-(?P<day>0[1-9]|[12]\d|3[01])"
    r"(?:[T ](?P<hour>\d{2}):(?P<minute>\d{2})"
    r"(?::(?P<second>\d{2})(?:\.\d+)?)?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2}|%2B\d{2}:\d{2})?)?"
)
_FULL_ISO_DATE_RE = re.compile(rf"^{_ISO_DATE_BODY}$", re.IGNORECASE)
_QUERY_PARAM_RE = re.compile(r"(?:[?&]|^)(?P<param>[A-Za-z_][A-Za-z0-9_]*)=(?P<val>[^\s&#\"';,)]*)")
_ALLOW_DIRECTIVE_RE = re.compile(r"#\s*allow-fixed-date\s*:\s*\S+", re.IGNORECASE)

_CLOCK_NAMES = frozenset({"freeze_time", "freezegun"})
_CLOCK_TARGET_SEGMENTS = frozenset({"now", "today", "utcnow", "_now", "_utcnow", "datetime", "time"})
_DT_CTOR_NAMES = frozenset({"datetime.datetime", "datetime.date"})
_DT_FROMISO_NAMES = frozenset({"datetime.datetime.fromisoformat", "datetime.date.fromisoformat"})


@dataclass(frozen=True, order=True)
class DateFinding:
    """One frozen site. Line number is absent, so a moved line keeps its identity."""

    path: str
    kind: str
    scope: str
    fingerprint: str
    occurrence: int


@dataclass(frozen=True)
class _BoundValue:
    """Simple statically-known value bound to a local or module variable."""

    str_value: str | None = None
    date_literal: bool = False


def _dump_for_fingerprint(node: ast.AST) -> str:
    """AST text with empty lists retained for stable cross-minor fingerprints."""
    return ast.dump(node, include_attributes=False, show_empty=True)


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _is_valid_calendar_date(
    year: int,
    month: int,
    day: int,
    hour: int | None = None,
    minute: int | None = None,
    second: int | None = None,
) -> bool:
    if not (_YEAR_MIN <= year <= _YEAR_MAX):
        return False
    try:
        _dt.date(year, month, day)
    except ValueError:
        return False
    if hour is not None and not (0 <= hour <= 23):
        return False
    if minute is not None and not (0 <= minute <= 59):
        return False
    return not (second is not None and not 0 <= second <= 59)


def _is_valid_tz(tz: str | None) -> bool:
    if not tz or tz.upper() == "Z":
        return True
    cleaned = tz
    if cleaned.upper().startswith("%2B"):
        cleaned = "+" + cleaned[3:]
    if cleaned[0] not in "+-":
        return False
    digits = cleaned[1:].replace(":", "")
    if len(digits) != 4 or not digits.isdigit():
        return False
    tz_h = int(digits[:2])
    tz_m = int(digits[2:])
    return 0 <= tz_h <= 23 and 0 <= tz_m <= 59


def _is_valid_iso_date_str(text: str) -> bool:
    match = _FULL_ISO_DATE_RE.fullmatch(text.strip())
    if match is None:
        return False
    year = int(match.group("year"))
    month = int(match.group("month"))
    day = int(match.group("day"))
    hour = int(match.group("hour")) if match.group("hour") is not None else None
    minute = int(match.group("minute")) if match.group("minute") is not None else None
    second = int(match.group("second")) if match.group("second") is not None else None
    if not _is_valid_calendar_date(year, month, day, hour, minute, second):
        return False
    return _is_valid_tz(match.group("tz"))


def _is_embedded_non_python_harness(text: str) -> bool:
    if "\n" not in text:
        return False
    return "require(" in text or "const " in text


def _const_int(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _names(target: ast.AST) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _names(elt)


def _docstring_expr_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            ids.add(id(node.body[0].value))
    return ids


def _extract_suppressed_comment_lines(source: str) -> set[int]:
    if "allow-fixed-date" not in source.lower():
        return set()
    suppressed: set[int] = set()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type == tokenize.COMMENT and _ALLOW_DIRECTIVE_RE.search(tok.string):
                suppressed.add(tok.start[0])
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return suppressed


def _has_allow_directive(suppressed_lines: set[int], lines: list[str], start_line: int, end_line: int) -> bool:
    for lineno in range(start_line, end_line + 1):
        if lineno in suppressed_lines:
            return True
    return (
        start_line >= 2
        and (start_line - 1) in suppressed_lines
        and lines[start_line - 2].strip().startswith("#")
    )


def _is_patch_call_name(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "patch"
    if isinstance(node, ast.Attribute):
        if node.attr == "setattr" and isinstance(node.value, ast.Name) and node.value.id == "monkeypatch":
            return True
        if node.attr == "object" and _is_patch_call_name(node.value):
            return True
        if node.attr == "patch":
            return True
    return False


def _string_targets_clock(value: str) -> bool:
    parts = [part for part in value.split(".") if part]
    return bool(parts) and parts[-1] in _CLOCK_TARGET_SEGMENTS


def _call_patches_clock(call: ast.Call) -> bool:
    """Return True when a ``patch`` / ``monkeypatch.setattr`` call replaces a clock attribute."""
    attr_arg: ast.expr | None = None
    target_arg: ast.expr | None = None
    for kw in call.keywords:
        if kw.arg in {"name", "attribute"}:
            attr_arg = kw.value
        elif kw.arg == "target":
            target_arg = kw.value
    if attr_arg is None and len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        attr_arg = call.args[1]
    if attr_arg is not None:
        return isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str) and _string_targets_clock(attr_arg.value)
    if target_arg is None and call.args:
        target_arg = call.args[0]
    return isinstance(target_arg, ast.Constant) and isinstance(target_arg.value, str) and _string_targets_clock(target_arg.value)


def _node_patches_clock(node: ast.AST) -> bool:
    """Return True when ``node`` explicitly freezes or patches the wall clock."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in _CLOCK_NAMES:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in _CLOCK_NAMES:
            return True
        if isinstance(sub, ast.Import):
            for alias in sub.names:
                if alias.name == "freezegun" or alias.name.startswith("freezegun."):
                    return True
        if isinstance(sub, ast.ImportFrom):
            module = sub.module or ""
            if module == "freezegun" or module.startswith("freezegun."):
                return True
            if any(alias.name in _CLOCK_NAMES for alias in sub.names):
                return True
        if isinstance(sub, ast.Call) and _is_patch_call_name(sub.func) and _call_patches_clock(sub):
            return True
    return False


def _is_fixture_decorator(deco: ast.expr) -> tuple[bool, bool]:
    """Return (is_fixture, is_autouse) for one decorator expression."""
    target = deco.func if isinstance(deco, ast.Call) else deco
    is_fixture = (
        (isinstance(target, ast.Name) and target.id == "fixture")
        or (isinstance(target, ast.Attribute) and target.attr == "fixture")
    )
    if not is_fixture:
        return False, False
    is_autouse = False
    if isinstance(deco, ast.Call):
        for kw in deco.keywords:
            if kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                is_autouse = True
    return True, is_autouse


def _func_arg_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names = [arg.arg for arg in node.args.posonlyargs]
    names.extend(arg.arg for arg in node.args.args)
    names.extend(arg.arg for arg in node.args.kwonlyargs)
    return names


def _collect_fixture_clock_map(
    stmts: Sequence[ast.stmt],
) -> tuple[dict[str, tuple[bool, list[str]]], set[str]]:
    """Return (fixture_name -> (direct_patch, dep_arg_names), autouse_fixture_names)."""
    fixtures: dict[str, tuple[bool, list[str]]] = {}
    autouse: set[str] = set()
    for stmt in stmts:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_fix = False
        is_auto = False
        for deco in stmt.decorator_list:
            fix, auto = _is_fixture_decorator(deco)
            is_fix = is_fix or fix
            is_auto = is_auto or auto
        if not is_fix:
            continue
        direct = any(_node_patches_clock(d) for d in stmt.decorator_list) or any(
            _node_patches_clock(s) for s in stmt.body
        )
        fixtures[stmt.name] = (direct, _func_arg_names(stmt))
        if is_auto:
            autouse.add(stmt.name)
    return fixtures, autouse


def _resolve_fixture_patched(
    name: str,
    fixtures: dict[str, tuple[bool, list[str]]],
    seen: set[str] | None = None,
) -> bool:
    if name not in fixtures:
        return False
    visited = seen if seen is not None else set()
    if name in visited:
        return False
    visited.add(name)
    direct, deps = fixtures[name]
    if direct:
        return True
    return any(_resolve_fixture_patched(dep, fixtures, visited) for dep in deps)


def _module_setup_patches_clock(tree: ast.Module) -> bool:
    """Return True when top-level module setup (outside function/class defs) patches the clock."""
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(stmt, ast.ClassDef):
            if any(_node_patches_clock(deco) for deco in stmt.decorator_list):
                return True
            continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            # Bare `import freezegun` or `from freezegun import freeze_time` does not
            # itself freeze tests that do not apply it; check calls/assignments instead.
            continue
        if _node_patches_clock(stmt):
            return True
    return False


class _Scanner(ast.NodeVisitor):
    """Collect hardcoded absolute date-time literals passed to window parameters."""

    def __init__(self, source: str, tree: ast.Module) -> None:
        self._lines = source.splitlines()
        self._suppressed_lines = _extract_suppressed_comment_lines(source)
        self._docstring_ids = _docstring_expr_ids(tree)
        self._module_fixtures, self._module_autouse = _collect_fixture_clock_map(tree.body)
        self._module_clock_patched = _module_setup_patches_clock(tree) or any(
            _resolve_fixture_patched(name, self._module_fixtures) for name in self._module_autouse
        )
        self._class_fixtures_stack: list[tuple[dict[str, tuple[bool, list[str]]], bool]] = []
        self._stack = ["<module>"]
        self._imports: list[dict[str, str]] = [{}]
        self._values: list[dict[str, _BoundValue | None]] = [{}]
        self._clock_patched_depth = 1 if self._module_clock_patched else 0
        self._raw: list[tuple[str, str, ast.AST, int, int]] = []
        self._seen_query_nodes: set[int] = set()

    def findings(self, rel: str) -> list[DateFinding]:
        counts: Counter[tuple[str, str, str]] = Counter()
        ordered = sorted(self._raw, key=lambda item: (item[3], item[0], item[1], item[4]))
        found: list[DateFinding] = []
        for kind, scope, fp_node, _start, _end in ordered:
            digest = _fingerprint(_dump_for_fingerprint(fp_node))
            key = (kind, scope, digest)
            occurrence = counts[key]
            counts[key] += 1
            found.append(DateFinding(rel, kind, scope, digest, occurrence))
        return found

    def _scope(self) -> str:
        return self._stack[-1]

    def _child_scope(self, name: str) -> str:
        parent = self._scope()
        return name if parent == "<module>" else f"{parent}.{name}"

    def _push(self, scope: str, *, clock_patched: bool = False) -> None:
        self._stack.append(scope)
        self._imports.append({})
        self._values.append({})
        if clock_patched:
            self._clock_patched_depth += 1

    def _pop(self, *, clock_patched: bool = False) -> None:
        if clock_patched:
            self._clock_patched_depth -= 1
        self._stack.pop()
        self._imports.pop()
        self._values.pop()

    def _resolve_import(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            for frame in reversed(self._imports):
                if node.id in frame:
                    return frame[node.id] or None
            return None
        if isinstance(node, ast.Attribute):
            base = self._resolve_import(node.value)
            return f"{base}.{node.attr}" if base is not None else None
        return None

    def _lookup_value(self, name: str) -> _BoundValue | None:
        for frame in reversed(self._values):
            if name in frame:
                return frame[name]
        return None

    def _is_date_ctor_call(self, node: ast.Call) -> bool:
        resolved = self._resolve_import(node.func)
        if resolved in _DT_FROMISO_NAMES:
            if len(node.args) == 1:
                text = self._resolve_str(node.args[0])
                return text is not None and _is_valid_iso_date_str(text)
            return False
        if resolved not in _DT_CTOR_NAMES:
            # Also handle bare `datetime(...)` / `date(...)` imported via star or unaliased.
            if isinstance(node.func, ast.Name) and node.func.id in {"datetime", "date"}:
                resolved = f"datetime.{node.func.id}"
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"datetime", "date"}
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "datetime"
            ):
                resolved = f"datetime.{node.func.attr}"
            else:
                return False
        pos_names = ("year", "month", "day", "hour", "minute", "second")
        parts: dict[str, int] = {}
        for idx, arg in enumerate(node.args[:6]):
            val = _const_int(arg)
            if val is None:
                return False
            parts[pos_names[idx]] = val
        for kw in node.keywords:
            if kw.arg in pos_names:
                val = _const_int(kw.value)
                if val is None:
                    return False
                parts[kw.arg] = val
        if not {"year", "month", "day"}.issubset(parts):
            return False
        return _is_valid_calendar_date(
            parts["year"],
            parts["month"],
            parts["day"],
            parts.get("hour"),
            parts.get("minute"),
            parts.get("second"),
        )

    def _resolve_str(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            bound = self._lookup_value(node.id)
            return bound.str_value if bound is not None else None
        if isinstance(node, ast.JoinedStr):
            chunks: list[str] = []
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    chunks.append(part.value)
                elif isinstance(part, ast.FormattedValue):
                    resolved = self._resolve_str(part.value)
                    chunks.append(resolved if resolved is not None else _EXPR_SENTINEL)
                else:
                    chunks.append(_EXPR_SENTINEL)
            return "".join(chunks)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._resolve_str(node.left)
            right = self._resolve_str(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    def _eval_bound(self, node: ast.AST) -> _BoundValue | None:
        if isinstance(node, ast.Call) and self._is_date_ctor_call(node):
            return _BoundValue(date_literal=True)
        text = self._resolve_str(node)
        if text is not None:
            return _BoundValue(str_value=text, date_literal=_is_valid_iso_date_str(text))
        return None

    def _is_absolute_date_value(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return _is_valid_iso_date_str(node.value)
        if isinstance(node, ast.Call):
            return self._is_date_ctor_call(node)
        if isinstance(node, ast.Name):
            bound = self._lookup_value(node.id)
            return bound is not None and bound.date_literal
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            text = self._resolve_str(node)
            return text is not None and _is_valid_iso_date_str(text)
        return False

    def _add(self, kind: str, fp_node: ast.AST, line_node: ast.AST) -> None:
        if self._clock_patched_depth > 0:
            return
        start = getattr(line_node, "lineno", 1)
        end = getattr(line_node, "end_lineno", start) or start
        if _has_allow_directive(self._suppressed_lines, self._lines, start, end):
            return
        self._raw.append((kind, self._scope(), fp_node, start, end))

    def _check_query_string(self, node: ast.expr) -> None:
        if id(node) in self._seen_query_nodes or id(node) in self._docstring_ids:
            return
        text = self._resolve_str(node)
        if text is None or "=" not in text:
            return
        if _is_embedded_non_python_harness(text):
            return
        self._seen_query_nodes.add(id(node))
        for match in _QUERY_PARAM_RE.finditer(text):
            param = match.group("param").lower()
            if param not in _WINDOW_PARAMS:
                continue
            val = match.group("val")
            if _EXPR_SENTINEL in val:
                continue
            if _is_valid_iso_date_str(val):
                self._add("query-param", node, node)

    def _bind_target(self, target: ast.AST, value: ast.AST) -> None:
        names = list(_names(target))
        if not names:
            return
        if isinstance(target, ast.Name) and len(names) == 1:
            self._values[-1][target.id] = self._eval_bound(value)
        else:
            for name in names:
                self._values[-1][name] = None

    def _func_uses_patched_fixture(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        arg_names = _func_arg_names(node)
        for name in arg_names:
            for class_fixtures, _ in reversed(self._class_fixtures_stack):
                if _resolve_fixture_patched(name, class_fixtures):
                    return True
            if _resolve_fixture_patched(name, self._module_fixtures):
                return True
        return False

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qual = self._child_scope(node.name)
        for deco in node.decorator_list:
            self.visit(deco)
        for param in node.type_params:
            self.visit(param)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        patched = (
            any(_node_patches_clock(deco) for deco in node.decorator_list)
            or any(_node_patches_clock(stmt) for stmt in node.body)
            or self._func_uses_patched_fixture(node)
        )
        self._push(qual, clock_patched=patched)
        for stmt in node.body:
            self.visit(stmt)
        self._pop(clock_patched=patched)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qual = self._child_scope(node.name)
        for deco in node.decorator_list:
            self.visit(deco)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword)
        for param in node.type_params:
            self.visit(param)
        class_fixtures, class_autouse = _collect_fixture_clock_map(node.body)
        class_patched = (
            any(_node_patches_clock(deco) for deco in node.decorator_list)
            or any(_resolve_fixture_patched(name, class_fixtures) for name in class_autouse)
            or any(
                isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and stmt.name in {"setup_method", "setup_class"}
                and any(_node_patches_clock(s) for s in stmt.body)
                for stmt in node.body
            )
        )
        self._class_fixtures_stack.append((class_fixtures, class_patched))
        self._push(qual, clock_patched=class_patched)
        for stmt in node.body:
            self.visit(stmt)
        self._pop(clock_patched=class_patched)
        self._class_fixtures_stack.pop()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._imports[-1][alias.asname or alias.name] = alias.name

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            return
        module = node.module or ""
        for alias in node.names:
            local = alias.asname or alias.name
            if alias.name == "*":
                if module == "datetime":
                    self._imports[-1]["datetime"] = "datetime.datetime"
                    self._imports[-1]["date"] = "datetime.date"
                continue
            self._imports[-1][local] = f"{module}.{alias.name}" if module else alias.name

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._bind_target(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._bind_target(node.target, node.value)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self._check_query_string(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        self._check_query_string(node)
        # Skip visiting raw constant fragments of this JoinedStr separately to avoid double-counting.
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                self.visit(part.value)

    def _visit_str_expr_children(self, node: ast.expr) -> None:
        """Mark string-folding nodes as seen while still scanning embedded expressions."""
        self._seen_query_nodes.add(id(node))
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.FormattedValue):
                    self.visit(part.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            self._visit_str_expr_children(node.left)
            self._visit_str_expr_children(node.right)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Add) and self._resolve_str(node) is not None:
            self._check_query_string(node)
            self._visit_str_expr_children(node)
            return
        self.generic_visit(node)

    def _check_dict_arg(self, node: ast.Dict) -> None:
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                continue
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                continue
            if key.value.lower() not in _WINDOW_PARAMS:
                continue
            if self._is_absolute_date_value(value):
                fp_node = ast.Dict(keys=[key], values=[value])
                self._add("dict-param", fp_node, value)

    def visit_Call(self, node: ast.Call) -> None:
        for arg in node.args:
            if isinstance(arg, ast.Dict):
                self._check_dict_arg(arg)
        for kw in node.keywords:
            if kw.arg is not None and kw.arg.lower() in _WINDOW_PARAMS and self._is_absolute_date_value(kw.value):
                self._add("kwarg", kw, kw)
            if isinstance(kw.value, ast.Dict):
                self._check_dict_arg(kw.value)
        self.generic_visit(node)


def _scan_source(source: str, rel: str) -> tuple[list[DateFinding], str | None]:
    lower = source.lower()
    if not any(param in lower for param in _WINDOW_PARAMS):
        return [], None
    try:
        tree = ast.parse(source, filename=rel)
    except (SyntaxError, RecursionError, MemoryError) as exc:
        return [], f"{rel}: cannot parse: {exc}"
    scanner = _Scanner(source, tree)
    try:
        scanner.visit(tree)
    except RecursionError:
        return [], f"{rel}: cannot parse: expression is too nested"
    return scanner.findings(rel), None


def _python_tests(root: Path) -> tuple[list[str], list[str]]:
    fatal: list[str] = []
    if (root / ".git").exists():
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", "tests"],
            cwd=root,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            return [], [detail or f"git ls-files exited {result.returncode}"]
        paths = [
            item
            for item in result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
            if item.endswith(".py") and "__pycache__" not in item.split("/")
        ]
    else:
        base = root / "tests"
        if not base.is_dir():
            return [], []
        paths = [
            path.relative_to(root).as_posix()
            for path in base.rglob("*.py")
            if path.is_file() and "__pycache__" not in path.parts
        ]
    present: list[str] = []
    for rel in sorted(set(paths)):
        path = root / rel
        if not path.is_file():
            fatal.append(f"{rel}: tracked test is not in the tree")
            continue
        present.append(rel)
    return present, fatal


def collect(root: Path) -> tuple[list[DateFinding], list[str]]:
    """Census Python tests under ``root`` for unpatched absolute window date literals."""

    findings, fatal, _ = _collect(root, None)
    return findings, fatal


def _collect(root: Path, files: Sequence[str] | None) -> tuple[list[DateFinding], list[str], set[str]]:
    paths, fatal = _python_tests(root)
    # Exempt only *present* unselected tests. Deleted and renamed paths
    # must still compare stale, even if an untracked copy remains on disk.
    unchanged = set(paths).difference(files) if files is not None else set()
    findings: list[DateFinding] = []
    for rel in paths:
        if rel in unchanged:
            continue
        try:
            source = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            fatal.append(f"{rel}: cannot read: {exc}")
            continue
        found, error = _scan_source(source, rel)
        if error is not None:
            fatal.append(error)
            continue
        findings.extend(found)
    return findings, fatal, unchanged


def _entries_from_rows(rows: object, where: str) -> list[DateFinding]:
    if not isinstance(rows, list):
        raise ValueError(f"{where}: entries must be a list")
    entries: list[DateFinding] = []
    seen: set[DateFinding] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{where}: an entry is not an object")
        path = row.get("path")
        kind = row.get("kind")
        scope = row.get("scope")
        fingerprint = row.get("fingerprint")
        occurrence = row.get("occurrence")
        path_ok = (
            isinstance(path, str)
            and bool(path)
            and not path.startswith(("/", "\\"))
            and ".." not in Path(path).parts
            and path.startswith("tests/")
        )
        kind_ok = isinstance(kind, str) and kind in _KINDS
        scope_ok = isinstance(scope, str) and bool(scope) and "\n" not in scope
        fingerprint_ok = (
            isinstance(fingerprint, str)
            and len(fingerprint) == 64
            and all(char in "0123456789abcdef" for char in fingerprint)
        )
        occurrence_ok = type(occurrence) is int and occurrence >= 0
        if not path_ok or not kind_ok or not scope_ok or not fingerprint_ok or not occurrence_ok:
            raise ValueError(f"{where}: an entry needs a test path, kind, scope, fingerprint, and occurrence")
        if (
            not isinstance(path, str)
            or not isinstance(kind, str)
            or not isinstance(scope, str)
            or not isinstance(fingerprint, str)
            or type(occurrence) is not int
        ):
            raise ValueError(f"{where}: an entry needs string path, kind, scope, fingerprint, and int occurrence")
        finding = DateFinding(path, kind, scope, fingerprint, occurrence)
        if finding in seen:
            raise ValueError(f"{where}: duplicate entry {path} {kind} {scope} occurrence {occurrence}")
        seen.add(finding)
        entries.append(finding)
    return entries


def load_entries(path: Path) -> list[DateFinding]:
    payload = _json_loads(path.read_text(encoding="utf-8"), max_depth=512)
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ValueError(f"{path}: schema must be {SCHEMA}")
    return _entries_from_rows(payload.get("entries"), str(path))


def write_baseline(path: Path, entries: Sequence[DateFinding]) -> None:
    payload = {
        "schema": SCHEMA,
        "entries": [
            {
                "path": item.path,
                "kind": item.kind,
                "scope": item.scope,
                "fingerprint": item.fingerprint,
                "occurrence": item.occurrence,
            }
            for item in sorted(entries)
        ],
    }
    text = json.dumps(payload, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def compare(current: Iterable[DateFinding], baseline: Iterable[DateFinding]) -> list[str]:
    """A census site missing from the baseline is new. A baseline site the census lost is stale."""

    current_set = set(current)
    baseline_set = set(baseline)
    violations = [_format_new(item) for item in sorted(current_set - baseline_set)]
    violations.extend(_format_stale(item) for item in sorted(baseline_set - current_set))
    return violations


def _format_new(item: DateFinding) -> str:
    return (
        f"{item.path}: new {item.kind} in {item.scope} occurrence {item.occurrence} "
        f"({item.fingerprint}): {_FIX_HINT}"
    )


def _format_stale(item: DateFinding) -> str:
    return (
        f"{item.path}: stale baseline {item.kind} in {item.scope} "
        f"occurrence {item.occurrence} ({item.fingerprint})"
    )


def _git_show(root: Path, ref: str, rel: str) -> bytes | None:
    result = subprocess.run(
        ["git", "show", f"{ref}:{rel}"],
        cwd=root,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _baseline_at(root: Path, ref: str, rel: str) -> list[DateFinding] | None:
    raw = _git_show(root, ref, rel)
    if raw is None:
        return None
    payload = _json_loads(raw, max_depth=512)
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ValueError(f"{ref}:{rel}: schema must be {SCHEMA}")
    return _entries_from_rows(payload.get("entries"), f"{ref}:{rel}")


def _counts(entries: Iterable[DateFinding]) -> Counter[tuple[str, str, str, str, int]]:
    return Counter((item.path, item.kind, item.scope, item.fingerprint, item.occurrence) for item in entries)


def _is_subset(current: Sequence[DateFinding], previous: Sequence[DateFinding]) -> bool:
    current_counts = _counts(current)
    previous_counts = _counts(previous)
    return all(count <= previous_counts[key] for key, count in current_counts.items())


def shrink_violations(root: Path, baseline: Path, entries: Sequence[DateFinding]) -> list[str]:
    """Reject growth against a baseline that has already landed on origin/main."""

    if not (root / ".git").exists():
        return []
    try:
        rel = baseline.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return []
    if _baseline_at(root, "origin/main", rel) is None:
        return []
    violations: list[str] = []
    for ref in _SHRINK_REFS:
        try:
            previous = _baseline_at(root, ref, rel)
        except (json.JSONDecodeError, ValueError, subprocess.SubprocessError) as exc:
            return [f"{rel}: baseline at {ref} is unreadable: {exc}"]
        if previous is None:
            continue
        if not _is_subset(entries, previous):
            violations.append(f"{rel}: baseline may only shrink; freeze/growth differs from {ref}")
    return violations


def evaluate(root: Path, baseline: Path) -> list[str]:
    """Return violation strings. An empty list is a pass."""

    current, fatal = collect(root)
    if fatal:
        return fatal
    entries = load_entries(baseline)
    violations = compare(current, entries)
    violations.extend(shrink_violations(root, baseline, entries))
    return violations


def _default_root() -> Path:
    cwd = Path.cwd().resolve()
    if (cwd / "tests").is_dir() and (cwd / "lu_machinery" / "lint").is_dir():
        return cwd
    return Path(__file__).resolve().parents[2]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fail when a Python test passes a hardcoded absolute date-time literal into a\n"
            "relative/sliding-window parameter (since, until, age, window, deployed_at, cutoff)\n"
            "without pinning the wall clock."
            "\nRun in CI or before committing tests. Baseline writes always read the full tree."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.lint.lint_test_dates\n"
            "  .venv/bin/python -m lu_machinery.lint.lint_test_dates --write-baseline\n"
            "  .venv/bin/python -m lu_machinery.lint.lint_test_dates --write-baseline --allow-initial-write\n"
            "\n"
            "Outputs: pass on stdout or violations on stderr. Only --write-baseline writes JSON.\n"
            "Related: lu_machinery.lint.lint_test_waits and test_dates_baseline.json.\n"
            "Exit codes:\n"
            "  0  the census matches the baseline, or the baseline was written\n"
            "  1  a new site, a stale row, baseline growth, or an unreadable tree\n"
        ),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Checkout to census (default: cwd when it contains tests/ and lu_machinery/lint/).",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Baseline JSON (default: <root>/lu_machinery/lint/test_dates_baseline.json).",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Rewrite the baseline from the current census (prune-only when it exists).",
    )
    parser.add_argument(
        "--allow-initial-write",
        action="store_true",
        help="Allow creating a new baseline or writing an unpruned initial freeze.",
    )
    parser.add_argument(
        "--files", nargs="*", metavar="PATH",
        help="Limit checks to listed tests (e.g. tests/test_example.py) and missing rows. "
             "Omit for a full scan. Rule changes and baseline writes always scan all tests.",
    )
    args = parser.parse_args(argv)
    try:
        root = (args.root if args.root is not None else _default_root()).resolve()
        baseline = args.baseline if args.baseline is not None else root / BASELINE_PATH
        if not baseline.is_absolute():
            baseline = root / baseline
        if args.write_baseline:
            findings, fatal = collect(root)
            if fatal:
                print("\n".join(fatal), file=sys.stderr)
                return 1
            if baseline.exists() and not args.allow_initial_write:
                existing = load_entries(baseline)
                new_items = sorted(set(findings) - set(existing))
                if new_items:
                    print("\n".join(_format_new(item) for item in new_items), file=sys.stderr)
                    print(
                        "Refusing to grow existing baseline; fix new violations or pass --allow-initial-write.",
                        file=sys.stderr,
                    )
                    return 1
            elif not baseline.exists() and not args.allow_initial_write:
                print(
                    f"Baseline {baseline} does not exist; pass --allow-initial-write for initial freeze.",
                    file=sys.stderr,
                )
                return 1
            write_baseline(baseline, findings)
            print(f"Wrote {len(findings)} test-date sites")
            return 0
        files = args.files
        if files is not None and any(not name.startswith("tests/") for name in files):
            files = None  # The hook also passes changed rules, config and baseline.
        current, fatal, unchanged = _collect(root, files)
        if fatal:
            print("\n".join(fatal), file=sys.stderr)
            return 1
        entries = load_entries(baseline)
        violations = compare(current, (item for item in entries if item.path not in unchanged))
        violations.extend(shrink_violations(root, baseline, entries))
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        print(f"test date lint could not run: {exc}", file=sys.stderr)
        return 1
    if violations:
        print("\n".join(violations), file=sys.stderr)
        return 1
    print(f"OK: test date lint matches the baseline ({len(entries)} frozen)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
