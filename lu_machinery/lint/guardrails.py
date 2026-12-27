"""Reject unreliable evidence in machinery source before it reaches main."""

import ast
from collections.abc import Iterator
from pathlib import Path

RULES = {
    "scratch-retention": "a name prefix cannot prove a socket or FIFO exists. Check the entry mode with stat.",
    "root-binding": "an inherited marker can discard an explicit root. Validate the configured root directly.",
}


def _prefix_or_type(node: ast.BoolOp) -> bool:
    """A prefix may narrow an endpoint test, but must never replace it."""
    branches = [
        {call.func.attr for call in ast.walk(value)
         if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)}
        for value in node.values
    ]
    modes = {"S_ISSOCK", "S_ISFIFO"}
    return any(modes & b for b in branches) and any("startswith" in b and not modes & b for b in branches)


def _marker_read(node: ast.expr, markers: set[str]) -> bool:
    if isinstance(node, ast.Subscript):
        key = node.slice
    elif isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        key = node.args[0]
    else:
        return False
    return (isinstance(key, ast.Name) and key.id in markers) or _marker(key)


def _marker(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith("_ROOT_DERIVED")


def scan(source: str) -> Iterator[tuple[int, str]]:
    """Yield the line and rule of each finding without executing the input."""
    roots = "_ROOT_DERIVED" in source
    endpoints = "startswith" in source and ("S_ISSOCK" in source or "S_ISFIFO" in source)
    if not (roots or endpoints):
        return
    tree = ast.parse(source)
    markers = {target.id for node in tree.body if isinstance(node, ast.Assign) and _marker(node.value)
               for target in node.targets if isinstance(target, ast.Name)}
    for node in ast.walk(tree):
        if endpoints and isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and _prefix_or_type(node):
            yield node.lineno, "scratch-retention"
        if (roots and isinstance(node, ast.Compare) and any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops)
                and any(_marker_read(value, markers) for value in [node.left, *node.comparators])):
            yield node.lineno, "root-binding"


def main() -> int:
    paths = sorted(Path("lu_machinery").rglob("*.py"))
    if not paths:
        raise SystemExit("No machinery sources found. Run from a complete repository checkout.")
    failed = False
    for path in paths:
        for line, kind in scan(path.read_text(encoding="utf-8")):
            print(f"{path}:{line}: {kind}: {RULES[kind]}")
            failed = True
    print(f"Guardrails checked {len(paths)} Python files.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
