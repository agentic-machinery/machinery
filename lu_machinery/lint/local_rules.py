"""Bug checks that Ruff has no rule for, reported through the Ruff ratchet (#3135).

LU001: a value read with ``data.get("key")`` is tested for membership in a set or a
dict before its type is checked. Membership hashes the value, so a JSON array or object
in that field raises ``TypeError`` instead of reaching the caller's typed refusal.
Check the type first (``isinstance(value, str) and value in KNOWN``) or test against a
tuple, which compares without hashing. The check must come first in the source text.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator

# Rule code to the fix the ratchet prints with a new site.
LOCAL_RULES = {
    "LU001": "a .get() value reaches a set or dict membership test unchecked and a JSON list there raises TypeError; "
    "check isinstance(value, str) first or test against a tuple",
}

_CONSTANT_NAME = re.compile(r"_*[A-Z][A-Z0-9_]*")
# Text that every site contains. Only a scope with both is analysed: walking every tree took 20 s.
_FIELD_READ_TEXT = re.compile(r"\.get\(")
_HASHED_TEXT = re.compile(r"\bin\b(?:.*(?:\{|\b_*[A-Z])|[\s(]*(?:\\|#.*)?$)")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_CATCHES_TYPE_ERROR = frozenset({"TypeError", "Exception", "BaseException"})


def _is_field_read(node: ast.AST) -> bool:
    """``<mapping>.get("literal")``, except on the environment, whose values are strings."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and not ast.unparse(node.func.value).endswith("environ")
    )


def _handles_type_error(node: ast.Try | ast.TryStar) -> bool:
    return any(
        handler.type is None
        or any(isinstance(name, ast.Name) and name.id in _CATCHES_TYPE_ERROR for name in ast.walk(handler.type))
        for handler in node.handlers
    )


def _checked_value(node: ast.AST) -> ast.expr | None:
    """The value whose type ``isinstance(value, ...)`` or a comparison of ``type(value)`` checks; logging it does not."""
    call, name = (node.left, "type") if isinstance(node, ast.Compare) else (node, "isinstance")
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == name and call.args:
        return call.args[0]
    return None


def _functions(owner: ast.AST) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Yield every function below ``owner``; definitions are statements, so expressions are not entered."""
    for child in ast.iter_child_nodes(owner):
        if isinstance(child, _FUNCTIONS):
            yield child
        if not isinstance(child, ast.expr):
            yield from _functions(child)


def _rows(pattern: re.Pattern[str], source: str) -> list[int]:
    return [row for row, line in enumerate(_LINE_BREAK.split(source), 1) if pattern.search(line)]


def _own_nodes(owner: ast.AST, shielded: bool = False) -> Iterator[tuple[ast.stmt | ast.expr, bool]]:
    """Yield the nodes of one scope, without nested functions, and whether a TypeError is caught there."""
    for field, value in ast.iter_fields(owner):
        inner = shielded or (field == "body" and isinstance(owner, (ast.Try, ast.TryStar)) and _handles_type_error(owner))
        for child in value if isinstance(value, list) else [value]:
            if not isinstance(child, ast.AST) or isinstance(child, _FUNCTIONS):
                continue
            if isinstance(child, (ast.stmt, ast.expr)):
                yield child, inner
            yield from _own_nodes(child, inner)


def _hashes_its_operand(container: ast.expr, sequences: set[str]) -> bool:
    if isinstance(container, (ast.Set, ast.Dict)):
        return True
    if isinstance(container, ast.Name):
        return bool(_CONSTANT_NAME.fullmatch(container.id)) and container.id not in sequences
    return isinstance(container, ast.Attribute) and bool(_CONSTANT_NAME.fullmatch(container.attr))


def unchecked_membership(source: str, filename: str) -> list[tuple[int, int]]:
    """Return the ``(row, column)`` of every LU001 site, with 1-based columns as Ruff reports them."""
    texts = (_rows(_FIELD_READ_TEXT, source), _rows(_HASHED_TEXT, source))
    if not all(texts):
        return []
    tree = ast.parse(source, filename=filename)
    sequences = {
        target.id
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, (ast.Tuple, ast.List, ast.Constant))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    }
    sites: list[tuple[int, int]] = []
    functions = [
        node
        for node in _functions(tree)
        if all(any(node.lineno <= row <= (node.end_lineno or row) for row in rows) for rows in texts)
    ]
    for scope in (tree, *functions):
        reads: set[int] = set()  # assignment targets that receive a field read
        from_field: set[str] = set()
        checked: set[str] = set()
        checked_here: set[int] = set()  # isinstance(name := data.get("key"), str) checks the name it binds
        # Source order; the stable sort keeps an assignment ahead of its own target.
        for node, shielded in sorted(_own_nodes(scope), key=lambda item: (item[0].lineno, item[0].col_offset)):
            if value_checked := _checked_value(node):
                checked.add(ast.unparse(value_checked))
                checked_here.add(id(value_checked))
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                if node.value is not None and _is_field_read(node.value) and id(node) not in checked_here:
                    reads.update(id(item) for item in (node.targets if isinstance(node, ast.Assign) else [node.target]))
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                checked.discard(node.id)
                (from_field.add if id(node) in reads else from_field.discard)(node.id)
            elif isinstance(node, ast.Compare) and not shielded and isinstance(node.ops[0], (ast.In, ast.NotIn)):
                value = node.left.value if isinstance(node.left, ast.NamedExpr) else node.left
                if (
                    (_is_field_read(value) or (isinstance(value, ast.Name) and value.id in from_field))
                    and ast.unparse(value) not in checked
                    and _hashes_its_operand(node.comparators[0], sequences)
                ):
                    sites.append((node.lineno, node.col_offset + 1))
    return sorted(sites)
