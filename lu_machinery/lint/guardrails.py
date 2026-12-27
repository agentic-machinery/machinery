"""Reject unreliable evidence in machinery source before it reaches main."""

import ast
from collections.abc import Iterator
from pathlib import Path

RULES = {
    "caller-lifetime": "caller exit can kill admitted setup. Hand the first CLI attempt to the detached queue worker.",
    "read-timeout": "one slow read can end the session. Probe service health and isolate a single call timeout.",
    "settlement-scan": "a per-task lookup loads all task records. Apply a store filter or a proven run cutoff.",
    "catalog-rescan": "per-row catalog checks repeat file stats. Read the batch pin before checking the stat key.",
    "branch-reading": "a branch or language hint alone triggers review. Keep routing hints out of review flags.",
    "release-liveness": "a dead owner can block new starts. Record owner_identity and release on proven death.",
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


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
    return None


def _routing_is_review(node: ast.If) -> bool:
    """A target or routing hint alone must not satisfy the review flag disjunction."""
    for term in ast.walk(node.test):
        if _call_name(term) != "any" or not isinstance(term, ast.Call) or not term.args:
            continue
        flags = term.args[0]
        if not isinstance(flags, (ast.List, ast.Tuple, ast.Set)):
            continue
        attrs = {item.attr for item in flags.elts if isinstance(item, ast.Attribute)}
        if attrs & {"branch", "language_lane"} and attrs & {"review_mode", "risk", "review_profile"}:
            return any(_call_name(n) == "check_branch_author_families" for stmt in node.body for n in ast.walk(stmt))
    return False


def _missing_identity(node: ast.Dict) -> bool:
    fields = {k.value: v for k, v in zip(node.keys, node.values, strict=True) if isinstance(k, ast.Constant)}
    schema = fields.get("schema")
    return (isinstance(schema, ast.Name) and schema.id == "RELEASE_HOLD_SCHEMA"
            and "pid" in fields and "owner_identity" not in fields)


def _unfenced_refusals(node: ast.FunctionDef) -> Iterator[int]:
    """A positive dead-owner check must let admission proceed before an active-hold refusal."""
    for stmt in node.body:
        if isinstance(stmt, ast.If):
            tests = stmt.test.values if isinstance(stmt.test, ast.BoolOp) and isinstance(stmt.test.op, ast.Or) else [stmt.test]
            if (any(_call_name(test) == "_release_hold_owner_dead" for test in tests)
                    and stmt.body and isinstance(stmt.body[0], ast.Return)
                    and isinstance(stmt.body[0].value, ast.Constant) and stmt.body[0].value.value is None):
                return
        if isinstance(stmt, ast.Return) and any(isinstance(n, ast.Name) and n.id == "RELEASE_HOLD_ACTIVE"
                                                for n in ast.walk(stmt)):
            yield stmt.lineno


def _unbounded_task_queries(node: ast.FunctionDef) -> Iterator[int]:
    """A per-task reader must narrow the store query before building a list."""
    params = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
    queries = []
    per_task = False
    for part in ast.walk(node):
        if (isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute)
                and isinstance(part.func.value, ast.Name) and part.func.value.id == "store"
                and part.func.attr == "list_tasks" and not part.args
                and all(kw.arg in {"strict", "include_archive"} for kw in part.keywords)):
            queries.append(part.lineno)
        if isinstance(part, ast.Subscript):
            owner, key = part.value, part.slice
        elif (isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute)
              and part.func.attr == "get" and part.args):
            owner, key = part.func.value, part.args[0]
        else:
            continue
        if (isinstance(owner, ast.Name) and owner.id in params
                and isinstance(key, ast.Constant) and key.value == "task_id"):
            per_task = True
    if per_task:
        yield from queries


def _catalog_rescans(node: ast.FunctionDef) -> Iterator[int]:
    """Hot cache accessors should check the batch pin before touching disk."""
    if node.name not in {"__call__", "current_epoch"}:
        return
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and _call_name(stmt.value) == "_pinned":
            return
        if isinstance(stmt, ast.Assign) and _call_name(stmt.value) == "_model_catalog_stat_key":
            yield stmt.lineno


def _inline_setup(node: ast.FunctionDef) -> Iterator[int]:
    """The CLI must hand setup to a detached first attempt before it can enter the queue."""
    submissions = set()
    callers = {"_dispatch"}
    for part in ast.walk(node):
        if not isinstance(part, ast.Assign) or not isinstance(part.targets[0], ast.Name):
            continue
        choices = (part.value.body, part.value.orelse) if isinstance(part.value, ast.IfExp) else (part.value,)
        for value in choices:
            if isinstance(value, ast.Name) and value.id == "_dispatch":
                callers.add(part.targets[0].id)
            if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                    and isinstance(value.func.value, ast.Name) and value.func.value.id == "queue"
                    and value.func.attr == "submission"):
                submissions.add(part.targets[0].id)
    if not submissions:
        return
    returns = [part for part in ast.walk(node) if isinstance(part, ast.Return)]
    handoffs = [part.lineno for part in returns if part.value and _call_name(part.value) == "first_attempt"]
    for part in returns:
        if handoffs and min(handoffs) < part.lineno:
            continue
        for call in ast.walk(part):
            if (isinstance(call, ast.Call) and _call_name(call) in callers
                    and any(isinstance(arg, ast.Name) and arg.id in submissions for arg in call.args)):
                yield call.lineno


def _session_timeouts(node: ast.FunctionDef) -> Iterator[int]:
    """Look for per-call transport errors copied directly into session failure state."""
    posts = {}
    probes = []
    writes = []
    for part in ast.walk(node):
        if isinstance(part, ast.Assign):
            target = part.targets[0]
            if isinstance(target, ast.Tuple) and len(target.elts) >= 2 and _call_name(part.value) == "_placed_post":
                error = target.elts[1]
                if isinstance(error, ast.Name):
                    posts[error.id] = part.lineno
            if isinstance(target, ast.Attribute) and target.attr == "placed_failure":
                writes.append(part)
        if isinstance(part, ast.If):
            tests = list(ast.walk(part.test))
            if (any(isinstance(t, ast.Constant) and t.value == "timeout" for t in tests)
                    and any(isinstance(t, ast.Compare) and _call_name(t.left) == "placed_sources_probe"
                            and len(t.ops) == 1 and isinstance(t.ops[0], ast.Is)
                            and isinstance(t.comparators[0], ast.Constant) and t.comparators[0].value is None
                            for t in tests)):
                probes.append(part.lineno)
    for write in writes:
        for name, line in posts.items():
            if (line < write.lineno and not any(line < probe < write.lineno for probe in probes)
                    and any(isinstance(v, ast.Name) and v.id == name for v in ast.walk(write.value))):
                yield write.lineno


def scan(source: str) -> Iterator[tuple[int, str]]:
    """Yield the line and rule of each finding without executing the input."""
    roots = "_ROOT_DERIVED" in source
    endpoints = "startswith" in source and ("S_ISSOCK" in source or "S_ISFIFO" in source)
    reviews = "check_branch_author_families" in source
    holds = "RELEASE_HOLD_SCHEMA" in source or "RELEASE_HOLD_ACTIVE" in source
    tasks = "list_tasks" in source and "task_id" in source
    catalog = "_model_catalog_stat_key" in source
    setup = "submission" in source and "_dispatch" in source
    relay = "_placed_post" in source and "placed_failure" in source
    if not (roots or endpoints or reviews or holds or tasks or catalog or setup or relay):
        return
    tree = ast.parse(source)
    markers = {target.id for node in tree.body if isinstance(node, ast.Assign) and _marker(node.value)
               for target in node.targets if isinstance(target, ast.Name)}
    for node in ast.walk(tree):
        if setup and isinstance(node, ast.FunctionDef):
            for line in _inline_setup(node):
                yield line, "caller-lifetime"
        if relay and isinstance(node, ast.FunctionDef):
            for line in _session_timeouts(node):
                yield line, "read-timeout"
        if tasks and isinstance(node, ast.FunctionDef):
            for line in _unbounded_task_queries(node):
                yield line, "settlement-scan"
        if catalog and isinstance(node, ast.FunctionDef):
            for line in _catalog_rescans(node):
                yield line, "catalog-rescan"
        if reviews and isinstance(node, ast.If) and _routing_is_review(node):
            yield node.lineno, "branch-reading"
        if holds and isinstance(node, ast.Dict) and _missing_identity(node):
            yield node.lineno, "release-liveness"
        if holds and isinstance(node, ast.FunctionDef):
            for line in _unfenced_refusals(node):
                yield line, "release-liveness"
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
