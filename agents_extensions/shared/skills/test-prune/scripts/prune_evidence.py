#!/usr/bin/env python3
"""Evidence for the test-prune skill: per-test coverage redundancy, sampled mutation, failure history.

Use on CI runners (the test-prune evidence workflow), never on a shared host: the measurements run
the test suite. Every subcommand writes one JSON document; a measurement it cannot make is reported
as unknown, never as zero.

  redundancy  Read a combined coverage database recorded with per-test contexts and branch arcs
              (prune_pytest_plugin.py, child processes included), the plugin's process records and
              JUnit reports. For each test: arcs covered, arcs no other test covers, one test whose
              arcs are a superset (dominator), child processes started and measured, outcome and
              seconds. A test is a coverage candidate only when it passed, covered at least one arc,
              every child process it started was measured and it has no unique arc.
  mutate      Apply seeded single-node mutants to installed modules one at a time, run the tests
              that cover the mutated line, and record which tests fail (kill) each mutant. The exact
              original bytes are restored after every mutant and checked by SHA-256.
  history     Read staged CI JUnit (<root>/<run_id>/<run_attempt>/*.xml) and report per test the
              attempts seen, failures and fail-then-pass flakiness within one run.
  compare     Compare two mutate reports over the same mutants: score before and after, and every
              mutant killed before but not after.

Exit codes: 0 report written; 1 measurement failed (the report says why); 2 invalid arguments.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import random
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET  # nosemgrep: python.lang.security.use-defused-xml
from array import array
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

SCHEMA = "test-prune-evidence.v1"


class EvidenceError(Exception):
    """A measurement could not be made; the message is the typed reason."""


def load_report(path: Path, kind: str) -> dict[str, Any]:
    """A report this tool wrote, checked for its kind and shape before any field is read."""
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EvidenceError(f"report_unreadable: {path}: {exc}") from exc
    if not isinstance(report, dict) or report.get("schema") != SCHEMA:
        raise EvidenceError(f"report_invalid: {path} is not a {SCHEMA} document")
    if "error" in report:
        raise EvidenceError(f"report_failed: {path} records error {report['error']!r}")
    if report.get("kind") != kind:
        raise EvidenceError(f"report_kind: {path} is {report.get('kind')!r}, expected {kind!r}")
    if kind == "mutate" and not (
        isinstance(report.get("mutants"), list)
        and all(isinstance(m, dict) and isinstance(m.get("id"), str) for m in report["mutants"])
    ):
        raise EvidenceError(f"report_invalid: {path} has no list of mutants with ids")
    return report


def read_node_ids(path: Path) -> list[str]:
    """Node ids, one per line; blank lines ignored."""
    return [line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------- JUnit


def junit_cases(paths: Iterable[Path], repo_root: Path = Path(".")) -> Iterator[tuple[str, str, float]]:
    """Yield (node id, outcome, seconds) for every testcase in the JUnit files.

    pytest writes classname as dotted path plus class; the node id is rebuilt from it the way
    pytest's own junitxml plugin derives it (path segments joined by '/', '.py' restored before
    the first class name). The input is a report this run's own pytest wrote, or CI's staged copy;
    CPython's expat refuses entity amplification and resolves no external entity.
    """
    for path in paths:
        root = ET.parse(path).getroot()  # nosemgrep: python.lang.security.use-defused-xml-parse
        for case in root.iter("testcase"):
            classname = case.get("classname", "")
            name = case.get("name", "")
            node = _node_id(classname, name, case.get("file"), repo_root)
            outcome = "passed"
            for child in case:
                if child.tag in ("failure", "error"):
                    outcome = "failed"
                    break
                if child.tag == "skipped":
                    outcome = "skipped"
            yield node, outcome, float(case.get("time") or 0.0)


def _node_id(classname: str, name: str, file: str | None, repo_root: Path) -> str:
    parts = classname.split(".")
    if file:
        module_parts = Path(file).with_suffix("").parts
        classes = parts[len(module_parts) :]
        return "::".join([file, *classes, name])
    # Without a file attribute, take the longest prefix that is a .py file under the repository root.
    for split in range(len(parts), 0, -1):
        candidate = "/".join(parts[:split]) + ".py"
        if (repo_root / candidate).is_file():
            return "::".join([candidate, *parts[split:], name])
    # A file deleted since (or another checkout): the last test-module-shaped segment is the module,
    # as pytest names modules test_*.py or *_test.py and classes Test*.
    for split in range(len(parts), 0, -1):
        segment = parts[split - 1]
        if segment.startswith("test_") or segment.endswith("_test"):
            return "::".join(["/".join(parts[:split]) + ".py", *parts[split:], name])
    return "::".join([classname, name])


# --------------------------------------------------------------------------- redundancy


def _json_lines(paths: list[Path]) -> Iterator[tuple[str, Any]]:
    """("<path>:<line>", parsed value) for every non-blank line of JSON-lines files."""
    for path in paths:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise EvidenceError(f"process_record_unreadable: {path}: {exc}") from exc
        for number, line in enumerate(lines, 1):
            if line.strip():
                try:
                    yield f"{path}:{number}", json.loads(line)
                except ValueError as exc:
                    raise EvidenceError(f"process_record_unreadable: {path}:{number}: {exc}") from exc


_START_FIELDS = {"state", "instance", "pid", "test", "executable", "argv"}


def _valid_record(record: Any) -> bool:
    """A plugin process record: ``started`` (a child image, before its code ran) or ``finished``."""
    if not isinstance(record, dict) or not isinstance(record.get("instance"), str):
        return False
    pid, test, executable, argv = (record.get(k) for k in ("pid", "test", "executable", "argv"))
    if not (isinstance(pid, int) and isinstance(executable, str) and isinstance(argv, str)):
        return False
    if record.get("state") == "started":
        # A child image names its test; a pytest worker's (null) only proves it started.
        return set(record) == _START_FIELDS and (test is None or (isinstance(test, str) and bool(test)))
    spawns = record.get("spawns")
    return (
        record.get("state") == "finished"
        and set(record) == _START_FIELDS | {"spawns", "complete"}
        and isinstance(record.get("complete"), bool)
        and (test is None or isinstance(test, str))
        and isinstance(spawns, list)
        and all(
            isinstance(s, list)
            and len(s) == 5
            and isinstance(s[0], str)
            and (s[1] is None or isinstance(s[1], int))
            and all(isinstance(field, str) for field in s[2:])
            for s in spawns
        )
    )


def children_complete(row: dict[str, Any]) -> bool:
    """Every child start of the test answered and every image placed under it finished."""
    return bool(row["measured_children"] == row["child_processes"] and row["unfinished_images"] == 0)


def child_processes(process_files: list[Path]) -> dict[str, dict[str, Any]]:
    """Per test: child processes started, starts answered by a measurement, measured images,
    images that started but never finished, and the programs of unanswered starts.

    Every measuring process (pytest worker or measured child) records the children it started as
    ``[node id, pid or null, program, image, argv]``: the real path of the first program image the
    start runs and a digest of the argv that image receives ("" when unknown). A child image
    placed under a test writes a ``started`` record before its code runs and a ``finished`` one
    (same ``instance``) after its coverage is saved, with its pid, node id, binary and argv
    digest, and whether it is ``complete`` (nothing could run after its snapshot: no other thread,
    signal handler or audit hook, a start in progress, or a way out that runs program code). A
    start is answered only by a complete image of the same test, pid, image and argv, so
    a Python image that replaced another program (a shell that ran git, or a Python started with
    -S, then an exec of Python) cannot answer that program's start; an instrumented ``exec`` adds
    one more start of the same pid, which the new image must answer. An image started and not
    finished completely ran code that was not measured (it was killed, displaced, outlived its test, failed to
    save or lost a start), so its test is incomplete even when a later image of the same pid
    answers the start. Anything else (a non-Python program, another interpreter, a sandbox,
    ``os.system``) is unanswered, so the test's coverage is incomplete. ``processes`` counts every
    image saved under the test, complete or not (its arcs are attributed), including measured
    descendants of an unmeasured program (a Python hook under git or bash): their arcs
    are attributed to the test, but the program between them was not measured.
    """
    starts: dict[tuple[str, int | None, str, str], int] = defaultdict(int)
    programs: dict[tuple[str, int | None, str, str], list[str]] = defaultdict(list)
    # Finished images by instance: an image counts once however many records it wrote.
    measured: dict[tuple[str, int, str, str], set[str]] = defaultdict(set)
    started: dict[str, set[str]] = defaultdict(set)
    saved: dict[str, set[str]] = defaultdict(set)
    workers: set[str] = set()
    finished: set[str] = set()
    for path, record in _json_lines(process_files):
        if not _valid_record(record):
            raise EvidenceError(f"process_record_invalid: {path}")
        test, instance = record["test"], record["instance"]
        if record["state"] == "started":
            if test is None:
                workers.add(instance)
            else:
                started[test].add(instance)
            continue
        if test:
            saved[test].add(instance)
        # Only a complete image (nothing could run after its snapshot) answers a start or finishes
        # its started record; an incomplete one's arcs are still attributed to its test.
        if record["complete"]:
            finished.add(instance)
            if test:
                measured[(test, record["pid"], record["executable"], record["argv"])].add(instance)
        for started_by, child, program, image, image_argv in record["spawns"]:
            starts[(started_by, child, image, image_argv)] += 1
            programs[(started_by, child, image, image_argv)].append(program)
    if workers - finished:
        # Its tests' starts and in-process arcs are lost while their children's arcs survive, so
        # those tests could read as complete; which tests ran on it is not recorded.
        raise EvidenceError(
            f"worker_record_missing: {len(workers - finished)} pytest worker(s) started and wrote no "
            "finished record (crashed, or failed to save or record); child attribution is incomplete"
        )
    tests: dict[str, dict[str, Any]] = {}

    def row_of(test: str) -> dict[str, Any]:
        return tests.setdefault(
            test, {"started": 0, "measured": 0, "processes": 0, "unfinished": 0, "unmeasured_programs": []}
        )

    for test, instances in saved.items():
        row_of(test)["processes"] += len(instances)
    for test, instances in started.items():
        row_of(test)["unfinished"] += len(instances - finished)
    for key, count in starts.items():
        test, child, image, image_argv = key
        row = row_of(test)
        answered = 0
        if child is not None and image and image_argv:
            answered = min(count, len(measured.get((test, child, image, image_argv), ())))
        row["started"] += count
        row["measured"] += answered
        # Which start of a pid went unanswered is unknowable; report the programs of the later ones.
        row["unmeasured_programs"].extend(programs[key][answered:])
    for row in tests.values():
        row["unmeasured_programs"].sort()
    return tests


def redundancy(
    data: Path,
    process_files: list[Path],
    junit_files: list[Path],
    max_dominator_checks: int,
    repo_root: Path = Path("."),
) -> dict[str, Any]:
    if not data.is_file():
        raise EvidenceError(f"coverage_data_missing: {data}")
    children = child_processes(process_files)
    # Outcomes first: only a passing test's arcs count as coverage for anyone (a failed,
    # errored or skipped run proves nothing about the code it touched).
    outcomes: dict[str, tuple[str, float]] = {}
    for node, outcome, seconds in junit_cases(junit_files, repo_root):
        previous = outcomes.get(node)
        # A node reported twice (setup error plus call) keeps its worst outcome.
        if previous is None or previous[0] == "passed":
            outcomes[node] = (outcome, seconds + (previous[1] if previous else 0.0))

    connection = sqlite3.connect(f"file:{data}?mode=ro", uri=True)
    try:
        contexts = dict(connection.execute("SELECT id, context FROM context"))
        files = dict(connection.execute("SELECT id, path FROM file"))
        # One pass over the arcs: each distinct (file, from, to) gets an integer id; every test keeps a
        # sorted array of its arc ids and every arc an array of the tests that ran it. On machinery
        # (54k test items, 25M arc rows) this runs in about a minute, where per-candidate SQL joins
        # did not finish.
        arc_ids: dict[tuple[int, int, int], int] = {}
        by_test: dict[int, array[int]] = defaultdict(lambda: array("I"))
        coverers: list[array[int]] = []
        totals: dict[int, int] = defaultdict(int)
        passed = {i for i, name in contexts.items() if name and outcomes.get(name, ("unknown",))[0] == "passed"}
        for context_id, file_id, fromno, tono in connection.execute(
            "SELECT context_id, file_id, fromno, tono FROM arc"
        ):
            if not contexts.get(context_id):
                continue
            totals[context_id] += 1
            if context_id not in passed:
                continue
            key = (file_id, fromno, tono)
            arc = arc_ids.get(key)
            if arc is None:
                arc = arc_ids[key] = len(coverers)
                coverers.append(array("I"))
            coverers[arc].append(context_id)
            by_test[context_id].append(arc)
    except sqlite3.DatabaseError as exc:
        raise EvidenceError(f"coverage_data_unreadable: {exc}") from exc
    finally:
        connection.close()
    if not coverers:
        raise EvidenceError("coverage_data_has_no_arcs: record with branch=True and per-test contexts")
    counts = [len(tests_of_arc) for tests_of_arc in coverers]
    for context_id, arcs in by_test.items():
        by_test[context_id] = array("I", sorted(arcs))

    tests: dict[str, dict[str, Any]] = {}
    by_name = {name: context_id for context_id, name in contexts.items() if name}

    def row_of(name: str, arcs: int, unique: int) -> dict[str, Any]:
        outcome, seconds = outcomes.get(name, ("unknown", 0.0))
        started = children.get(
            name, {"started": 0, "measured": 0, "processes": 0, "unfinished": 0, "unmeasured_programs": []}
        )
        return {
            "arcs": arcs,
            "unique_arcs": unique,
            # A child placed under the test without a recorded start still makes it a child test.
            "spawned_child": started["started"] + started["processes"] + started["unfinished"] > 0,
            "child_processes": started["started"],
            "measured_children": started["measured"],
            "measured_processes": started["processes"],
            "unfinished_images": started["unfinished"],
            "unmeasured_programs": started["unmeasured_programs"],
            "outcome": outcome,
            "seconds": round(seconds, 3),
            "dominated_by": None,
        }

    for name, context_id in by_name.items():
        arcs = by_test.get(context_id, array("I"))
        tests[name] = row_of(name, totals.get(context_id, 0), sum(counts[arc] == 1 for arc in arcs))
    # Tests that ran but recorded no arc in measured code still need a row: their evidence is unknown.
    for name in outcomes:
        if name not in tests:
            tests[name] = row_of(name, 0, 0)

    for row in tests.values():
        complete = children_complete(row)
        row["coverage_candidate"] = (
            row["outcome"] == "passed" and row["arcs"] > 0 and complete and row["unique_arcs"] == 0
        )
        row["coverage_evidence"] = (
            "unknown_unmeasured_child"
            if not complete
            else "unknown_no_measured_arc"
            if row["arcs"] == 0
            else "unknown_not_passed"
            if row["outcome"] != "passed"
            else "measured"
        )

    def covers(other: int, arc: int) -> bool:
        arcs = by_test[other]
        index = bisect_left(arcs, arc)
        return index < len(arcs) and arcs[index] == arc

    checks = 0
    for name, row in sorted(tests.items()):
        if not row["coverage_candidate"]:
            continue
        context_id = by_name[name]
        # Rarest arcs first: the first misses come early and the dominator must run the rarest arc.
        rarest_first = sorted(by_test[context_id], key=counts.__getitem__)
        same_file = name.split("::", 1)[0] + "::"
        options = sorted(
            (
                other
                for other in coverers[rarest_first[0]]
                if other != context_id and tests.get(contexts[other], {}).get("outcome") == "passed"
            ),
            key=lambda other: (not contexts[other].startswith(same_file), contexts[other]),
        )
        for other in options[:max_dominator_checks]:
            checks += 1
            if all(covers(other, arc) for arc in rarest_first):
                row["dominated_by"] = contexts[other]
                break
    # Two tests with equal arcs dominate each other; removing both would lose those arcs. A test
    # joins the removable set only while its dominator stays (slowest first, then by node id).
    removable: set[str] = set()
    for name, row in sorted(tests.items(), key=lambda item: (-item[1]["seconds"], item[0])):
        if row["dominated_by"] is not None and row["dominated_by"] not in removable:
            removable.add(name)
    for name, row in tests.items():
        row["removable_by_coverage"] = name in removable
    measured = [row for row in tests.values() if row["coverage_evidence"] == "measured"]
    starters = [row for row in tests.values() if row["spawned_child"]]
    unmeasured_programs: dict[str, int] = defaultdict(int)
    for row in starters:
        for program in row["unmeasured_programs"]:
            unmeasured_programs[program] += 1
    return {
        "schema": SCHEMA,
        "kind": "redundancy",
        "data": str(data),
        "measured_files": len(files),
        "summary": {
            "tests": len(tests),
            "measured": len(measured),
            "coverage_candidates": sum(row["coverage_candidate"] for row in tests.values()),
            "dominated": sum(row["dominated_by"] is not None for row in tests.values()),
            "removable_by_coverage": len(removable),
            "removable_seconds": round(sum(tests[name]["seconds"] for name in removable), 1),
            # Child-starting tests (the denominator), those with any child measured under their node
            # id (attributed) and those whose every child was measured (complete: evidence can be measured).
            "child_starting": len(starters),
            "child_attributed": sum(row["measured_processes"] > 0 for row in starters),
            "child_complete": sum(children_complete(row) for row in starters),
            # Placed images that started but never finished (killed, displaced, outlived, lost a start).
            "child_unfinished_images": sum(row["unfinished_images"] for row in starters),
            "child_starting_seconds": round(sum(row["seconds"] for row in starters), 1),
            # [program, starts] pairs, most starts first (a list: the report is written with sorted keys).
            "unmeasured_child_programs": [
                [name, count] for name, count in sorted(unmeasured_programs.items(), key=lambda i: (-i[1], i[0]))[:20]
            ],
            "unknown_unmeasured_child": sum(
                row["coverage_evidence"] == "unknown_unmeasured_child" for row in tests.values()
            ),
            "unknown_no_measured_arc": sum(
                row["coverage_evidence"] == "unknown_no_measured_arc" for row in tests.values()
            ),
            "seconds": round(sum(row["seconds"] for row in tests.values()), 1),
            "dominator_checks": checks,
        },
        "tests": tests,
    }


# --------------------------------------------------------------------------- mutants

_COMPARE_SWAP = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.GtE: ast.Lt,
    ast.Gt: ast.LtE,
    ast.LtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}
_BINOP_SWAP = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.FloorDiv: ast.Mult}


def _mutations(node: ast.AST) -> list[tuple[str, ast.expr]]:
    """Single-node mutants of one expression: (operator name, replacement expression)."""
    out: list[tuple[str, ast.expr]] = []
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _COMPARE_SWAP:
        swapped = _COMPARE_SWAP[type(node.ops[0])]()
        out.append(
            (
                f"compare:{type(node.ops[0]).__name__}->{type(swapped).__name__}",
                ast.Compare(left=node.left, ops=[swapped], comparators=node.comparators),
            )
        )
    elif isinstance(node, ast.BoolOp):
        other = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        out.append(
            (f"boolop:{type(node.op).__name__}->{type(other).__name__}", ast.BoolOp(op=other, values=node.values))
        )
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        out.append(("not:remove", node.operand))
    elif isinstance(node, ast.BinOp) and type(node.op) in _BINOP_SWAP:
        other_op = _BINOP_SWAP[type(node.op)]()
        out.append(
            (
                f"binop:{type(node.op).__name__}->{type(other_op).__name__}",
                ast.BinOp(left=node.left, op=other_op, right=node.right),
            )
        )
    elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
        out.append((f"constant:{node.value}->{not node.value}", ast.Constant(value=not node.value)))
    elif isinstance(node, ast.Constant) and type(node.value) is int:
        out.append((f"constant:{node.value}->{node.value + 1}", ast.Constant(value=node.value + 1)))
    return out


def _condition_and_return_targets(tree: ast.AST) -> Iterator[tuple[ast.expr, str]]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.While)) and isinstance(node.test, ast.expr):
            yield node.test, "condition:negate"
        elif (
            isinstance(node, ast.Return)
            and node.value is not None
            and not (isinstance(node.value, ast.Constant) and node.value.value is None)
        ):
            yield node.value, "return:None"


def enumerate_mutants(relpath: str, source: str) -> list[dict[str, Any]]:
    """Every single-line mutant of a module, in source order, with its exact replacement span."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    # Docstrings and annotations are not behaviour.
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.update(id(n) for n in ast.walk(body[0]))
        for annotation in (getattr(node, "annotation", None), getattr(node, "returns", None)):
            if annotation is not None:
                skip.update(id(n) for n in ast.walk(annotation))
    lines = source.splitlines(keepends=True)
    mutants: list[dict[str, Any]] = []

    def add(target: ast.expr, operator: str, replacement: ast.expr) -> None:
        if id(target) in skip or target.lineno != target.end_lineno:
            return
        segment = ast.get_source_segment(source, target)
        if segment is None:
            return
        text = f"({ast.unparse(replacement)})"
        line = lines[target.lineno - 1]
        start = len(line.encode("utf-8")[: target.col_offset].decode("utf-8"))
        end = len(line.encode("utf-8")[: target.end_col_offset].decode("utf-8"))
        mutants.append(
            {
                "file": relpath,
                "line": target.lineno,
                "start": start,
                "end": end,
                "operator": operator,
                "original": line[start:end],
                "replacement": text,
            }
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.expr):
            for operator, replacement in _mutations(node):
                add(node, operator, replacement)
    for target, operator in _condition_and_return_targets(tree):
        replacement = (
            ast.UnaryOp(op=ast.Not(), operand=target) if operator == "condition:negate" else ast.Constant(value=None)
        )
        add(target, operator, replacement)
    mutants.sort(key=lambda m: (m["line"], m["start"], m["operator"]))
    for index, mutant in enumerate(mutants):
        mutant["id"] = f"{relpath}:{mutant['line']}:{mutant['start']}:{mutant['operator']}:{index}"
    return mutants


def _seeded_order(seed: str, key: str) -> str:
    return hashlib.sha256(f"{seed}\0{key}".encode()).hexdigest()


def select_sample(
    package_root: Path,
    package: str,
    seed: str,
    modules: int,
    per_module: int,
    coverer_counts: Callable[[set[tuple[str, int]]], dict[tuple[str, int], int]],
    max_coverers: int,
) -> list[dict[str, Any]]:
    """A fixed mutant sample, chosen once on the base and reused (``--reuse``) for the head.

    Modules are ranked by the seed alone. Within a module, only mutants on lines that at most
    ``max_coverers`` tests run are eligible (uncovered lines included): a line run by thousands of
    tests cannot be measured within a mutant's timeout. The choice among eligible mutants is seeded.
    """
    sources = sorted(p for p in (package_root / package).rglob("*.py") if "__pycache__" not in p.parts)
    ranked = sorted(sources, key=lambda p: _seeded_order(seed, p.relative_to(package_root).as_posix()))
    chosen: list[dict[str, Any]] = []
    taken = 0
    for path in ranked:
        if taken >= modules:
            break
        relpath = path.relative_to(package_root).as_posix()
        mutants = enumerate_mutants(relpath, path.read_text(encoding="utf-8"))
        counts = coverer_counts({(relpath, m["line"]) for m in mutants})
        eligible = [m for m in mutants if counts.get((relpath, m["line"]), 0) <= max_coverers]
        if len(eligible) < per_module:
            continue
        rng = random.Random(_seeded_order(seed, relpath))
        chosen.extend(sorted(rng.sample(eligible, per_module), key=lambda m: m["id"]))
        taken += 1
    return chosen


class CoverageIndex:
    """Targeted reads of a per-test coverage database: only the files and tests a mutant set needs."""

    def __init__(self, data: Path, package_root: Path) -> None:
        if not data.is_file():
            raise EvidenceError(f"coverage_data_missing: {data}")
        self.connection = sqlite3.connect(f"file:{data}?mode=ro", uri=True)
        root = str(package_root.resolve()) + os.sep
        try:
            self.names = {i: name for i, name in self.connection.execute("SELECT id, context FROM context") if name}
            self.files = {
                i: path[len(root) :].replace(os.sep, "/")
                for i, path in self.connection.execute("SELECT id, path FROM file")
                if path.startswith(root)
            }
        except sqlite3.DatabaseError as exc:
            raise EvidenceError(f"coverage_data_unreadable: {exc}") from exc
        self.file_ids = {relpath: i for i, relpath in self.files.items()}

    def lines_of(self, tests: Iterable[str]) -> dict[str, set[tuple[str, int]]]:
        """Test -> the (package-relative file, line) pairs its arcs touch."""
        wanted = set(tests)
        ids = {i: name for i, name in self.names.items() if name in wanted}
        result: dict[str, set[tuple[str, int]]] = defaultdict(set)
        if not ids:
            return result
        for context_id, file_id, fromno, tono in self.connection.execute(
            "SELECT context_id, file_id, fromno, tono FROM arc"
        ):
            if context_id in ids and file_id in self.files:
                for line in (fromno, tono):
                    if line > 0:
                        result[ids[context_id]].add((self.files[file_id], line))
        return result

    def coverer_counts(self, keys: Iterable[tuple[str, int]]) -> dict[tuple[str, int], int]:
        """(package-relative file, line) -> how many tests' arcs touch that line."""
        wanted: dict[str, set[int]] = defaultdict(set)
        for relpath, line in keys:
            wanted[relpath].add(line)
        seen: dict[tuple[str, int], set[int]] = defaultdict(set)
        for relpath, lines in wanted.items():
            file_id = self.file_ids.get(relpath)
            if file_id is None:
                continue
            for context_id, fromno, tono in self.connection.execute(
                "SELECT context_id, fromno, tono FROM arc WHERE file_id = ?", (file_id,)
            ):
                if context_id in self.names:
                    for line in {fromno, tono} & lines:
                        seen[(relpath, line)].add(context_id)
        return {key: len(ids) for key, ids in seen.items()}

    def coverers(self, keys: Iterable[tuple[str, int]]) -> dict[tuple[str, int], set[str]]:
        """(package-relative file, line) -> node ids of the tests whose arcs touch that line."""
        wanted: dict[str, set[int]] = defaultdict(set)
        for relpath, line in keys:
            wanted[relpath].add(line)
        result: dict[tuple[str, int], set[str]] = defaultdict(set)
        for relpath, lines in wanted.items():
            file_id = self.file_ids.get(relpath)
            if file_id is None:
                continue
            for context_id, fromno, tono in self.connection.execute(
                "SELECT context_id, fromno, tono FROM arc WHERE file_id = ?", (file_id,)
            ):
                name = self.names.get(context_id)
                if name:
                    for line in {fromno, tono} & lines:
                        result[(relpath, line)].add(name)
        return result


def _focus_mutants(
    focus: list[str], index: CoverageIndex, package_root: Path, seed: str, per_test: int
) -> list[dict[str, Any]]:
    """Up to ``per_test`` mutants per focus test, on the lines the fewest other tests cover.

    A deleted test can only have a unique kill where few other tests run, and those mutants are
    also the cheapest to run (a line run by thousands of tests would time out unattributed).
    Ties break by the seed, so the choice is deterministic.
    """
    lines_by_test = index.lines_of(focus)
    counts = index.coverer_counts({key for keys in lines_by_test.values() for key in keys})
    cache: dict[str, list[dict[str, Any]]] = {}
    chosen: dict[str, dict[str, Any]] = {}
    for test in sorted(set(focus)):
        lines = sorted(
            lines_by_test.get(test, ()),
            key=lambda key: (counts.get(key, 0), _seeded_order(seed, f"{test}\0{key[0]}:{key[1]}")),
        )
        picked: list[dict[str, Any]] = []
        for relpath, line in lines:
            if len(picked) >= per_test:
                break
            if relpath not in cache:
                cache[relpath] = enumerate_mutants(relpath, (package_root / relpath).read_text(encoding="utf-8"))
            on_line = [m for m in cache[relpath] if m["line"] == line]
            if on_line:
                rng = random.Random(_seeded_order(seed, f"{test}\0{relpath}:{line}"))
                picked.append(rng.choice(on_line))
        for mutant in picked:
            chosen.setdefault(mutant["id"], dict(mutant, focus=[]))["focus"].append(test)
    return sorted(chosen.values(), key=lambda m: m["id"])


def _apply(path: Path, mutant: dict[str, Any]) -> bytes:
    original = path.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    line = lines[mutant["line"] - 1]
    if line[mutant["start"] : mutant["end"]] != mutant["original"]:
        raise EvidenceError(f"mutant_source_mismatch: {mutant['id']} no longer matches the installed source")
    lines[mutant["line"] - 1] = line[: mutant["start"]] + mutant["replacement"] + line[mutant["end"] :]
    path.write_text("".join(lines), encoding="utf-8")
    _drop_bytecode(path)
    return original


def _drop_bytecode(path: Path) -> None:
    cache = path.parent / "__pycache__"
    if cache.is_dir():
        for compiled in cache.glob(f"{path.stem}.*.pyc"):
            compiled.unlink()


def _restore(path: Path, original: bytes) -> None:
    path.write_bytes(original)
    _drop_bytecode(path)
    if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(original).digest():
        raise EvidenceError(f"restore_failed: {path} does not match its original bytes")


def _run_tests(command: list[str], tests: list[str], timeout: float, work: Path) -> tuple[str, dict[str, str], float]:
    """Run the node ids; return (status, node -> outcome, seconds). status: ran, timeout or no_report."""
    args = work / "args.txt"
    report = work / "report.xml"
    args.write_text("".join(f"{test}\n" for test in tests), encoding="utf-8")
    report.unlink(missing_ok=True)
    started = time.monotonic()
    try:
        # An argv list (no shell): the pytest command the workflow built, plus our own report and args files.
        subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [*command, f"--junitxml={report}", f"@{args}"],
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", {}, time.monotonic() - started
    seconds = time.monotonic() - started
    if not report.is_file():
        return "no_report", {}, seconds
    outcomes: dict[str, str] = {}
    for node, outcome, _ in junit_cases([report]):
        if outcomes.get(node, "passed") == "passed":
            outcomes[node] = outcome
    return "ran", outcomes, seconds


def mutate(args: argparse.Namespace) -> dict[str, Any]:
    package_root = Path(args.package_root).resolve()
    command = shlex.split(args.pytest_command)
    if not command:
        raise EvidenceError("pytest_command_empty")
    if args.reuse:
        previous = load_report(Path(args.reuse), "mutate")
        mutants = [
            {k: v for k, v in m.items() if k not in ("status", "killed_by", "tests", "seconds", "unreported")}
            for m in previous["mutants"]
        ]
        selection = {m["id"]: m["tests"] for m in previous["mutants"]}
    else:
        if not args.coverage:
            raise EvidenceError("coverage_required: a fresh mutant set selects tests from coverage contexts")
        index = CoverageIndex(Path(args.coverage), package_root)
        mutants = select_sample(
            package_root,
            args.package,
            args.seed,
            args.modules,
            args.per_module,
            index.coverer_counts,
            args.max_coverers,
        )
        for mutant in mutants:
            mutant["sample"] = True
        if args.focus:
            focus = read_node_ids(Path(args.focus))
            known = {m["id"]: m for m in mutants}
            for mutant in _focus_mutants(focus, index, package_root, args.seed, args.per_test):
                if mutant["id"] in known:
                    known[mutant["id"]]["focus"] = mutant["focus"]
                else:
                    mutants.append(mutant)
        coverers = index.coverers((m["file"], m["line"]) for m in mutants)
        selection = {m["id"]: sorted(coverers.get((m["file"], m["line"]), ())) for m in mutants}
    if not 1 <= args.slice <= args.of:
        raise EvidenceError(f"slice_invalid: --slice {args.slice} is not within 1..{args.of}")
    # Every leg builds the same ordered list and keeps every --of-th mutant from its own offset.
    mutants = [m for index, m in enumerate(sorted(mutants, key=lambda m: m["id"])) if index % args.of == args.slice - 1]
    available = None
    if args.available:
        available = set(read_node_ids(Path(args.available)))
    excluded = set()
    if args.exclude:
        excluded = set(read_node_ids(Path(args.exclude)))
    if args.added:
        if not args.reuse:
            raise EvidenceError("added_needs_reuse: new tests are matched to an earlier report's selection")
        by_file: dict[str, set[str]] = defaultdict(set)
        for test in read_node_ids(Path(args.added)):
            by_file[test.split("::", 1)[0]].add(test)
        for mutant_id, tests in selection.items():
            files = {test.split("::", 1)[0] for test in tests}
            selection[mutant_id] = sorted(set(tests).union(*(by_file.get(f, set()) for f in files)))
    deadline = time.monotonic() + args.budget
    results = []
    with tempfile.TemporaryDirectory(prefix="prune-mutate-") as raw:
        work = Path(raw)
        # Tests found failing on the unmutated module (kill confirmation below) are never killers.
        baseline_failing: set[str] = set()
        for mutant in mutants:
            tests = [
                t
                for t in selection[mutant["id"]]
                if t not in excluded and t not in baseline_failing and (available is None or t in available)
            ]
            row = dict(mutant, tests=tests)
            if time.monotonic() > deadline:
                row.update(status="not_run_budget", killed_by=[], seconds=0.0)
            elif not tests:
                row.update(status="survived_no_test", killed_by=[], seconds=0.0)
            else:
                path = package_root / mutant["file"]
                original = _apply(path, mutant)
                try:
                    status, outcomes, seconds = _run_tests(command, tests, args.timeout, work)
                finally:
                    _restore(path, original)
                missing = [t for t in tests if t not in outcomes] if status == "ran" else []
                if status == "ran" and missing:
                    # A crashed session leaves tests unreported: the kill cannot be attributed, and
                    # counting the unreported tests as killers would hide a deleted test's unique kill.
                    status = "partial_report"
                killed_by = sorted(t for t in tests if outcomes.get(t) == "failed") if status == "ran" else []
                if killed_by:
                    # Confirm on the restored module: a test that also fails unmutated did not kill
                    # this mutant. Only the failing tests rerun, so no run covers a whole leg.
                    check, unmutated, _ = _run_tests(command, killed_by, args.timeout, work)
                    if check != "ran" or any(t not in unmutated for t in killed_by):
                        status, killed_by = "unconfirmed", []
                    else:
                        failing_unmutated = {t for t in killed_by if unmutated[t] == "failed"}
                        baseline_failing |= failing_unmutated
                        killed_by = [t for t in killed_by if t not in failing_unmutated]
                row.update(
                    seconds=round(seconds, 2),
                    killed_by=killed_by,
                    unreported=len(missing),
                    status=(
                        "killed_timeout"
                        if status == "timeout"
                        else "killed_no_report"
                        if status == "no_report"
                        else "killed_partial_report"
                        if status == "partial_report"
                        else "killed_unconfirmed"
                        if status == "unconfirmed"
                        else "killed"
                        if killed_by
                        else "survived"
                    ),
                )
            results.append(row)
    return _score_report(results, sorted(baseline_failing), args)


def _score(rows: list[dict[str, Any]]) -> dict[str, Any]:
    run = [r for r in rows if r["status"] != "not_run_budget"]
    killed = sum(r["status"].startswith("killed") for r in run)
    return {
        "mutants": len(rows),
        "run": len(run),
        "killed": killed,
        "score": round(killed / len(run), 4) if run else None,
    }


def _score_report(
    results: list[dict[str, Any]], baseline_failing: list[str], args: argparse.Namespace
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "kind": "mutate",
        "seed": args.seed,
        "package": args.package,
        "sample": _score([r for r in results if r.get("sample")]),
        "focus": _score([r for r in results if r.get("focus")]),
        "baseline_failing": baseline_failing,
        "mutants": results,
    }


def merge(reports: list[dict[str, Any]]) -> dict[str, Any]:
    if any(r.get("kind") != "mutate" for r in reports):
        raise EvidenceError("merge_input_invalid: every input must be a mutate report (an errored leg has no mutants)")
    seeds = {(r["seed"], r["package"]) for r in reports}
    if len(seeds) != 1:
        raise EvidenceError(f"merge_seed_mismatch: {sorted(seeds)}")
    mutants = sorted((m for r in reports for m in r["mutants"]), key=lambda m: m["id"])
    if len({m["id"] for m in mutants}) != len(mutants):
        raise EvidenceError("merge_overlap: two legs ran the same mutant")
    seed, package = seeds.pop()
    return {
        "schema": SCHEMA,
        "kind": "mutate",
        "seed": seed,
        "package": package,
        "legs": len(reports),
        "sample": _score([m for m in mutants if m.get("sample")]),
        "focus": _score([m for m in mutants if m.get("focus")]),
        "baseline_failing": sorted({t for r in reports for t in r["baseline_failing"]}),
        "mutants": mutants,
    }


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    old = {m["id"]: m for m in before["mutants"]}
    new = {m["id"]: m for m in after["mutants"]}
    if set(old) != set(new):
        raise EvidenceError("mutant_sets_differ: compare needs reports over the same mutants (mutate --reuse)")
    lost = sorted(i for i in old if old[i]["status"].startswith("killed") and not new[i]["status"].startswith("killed"))
    return {
        "schema": SCHEMA,
        "kind": "compare",
        "sample_before": before["sample"],
        "sample_after": after["sample"],
        "focus_before": before["focus"],
        "focus_after": after["focus"],
        "lost_kills": [{"id": i, "killed_by_before": old[i]["killed_by"]} for i in lost],
        "sample_dropped": _dropped(before["sample"], after["sample"]),
    }


def _dropped(before: dict[str, Any], after: dict[str, Any]) -> bool | str:
    """True or False only when both scores were measured over every mutant; otherwise "unknown"."""
    if (
        before["score"] is None
        or after["score"] is None
        or before["run"] != before["mutants"]
        or (after["run"] != after["mutants"])
    ):
        return "unknown"
    return bool(after["score"] < before["score"])


def focus_attribution(report: dict[str, Any], focus: list[str]) -> dict[str, Any]:
    """Per focus (deleted) test: its focus mutants, kills, unique kills and whether that is measured.

    ``evidence`` is ``measured`` only when the test ran against every one of its focus mutants and
    every kill is attributed to named tests. Otherwise it names why the mutation evidence is
    unknown; an unknown row never reads as zero unique kills.
    """
    wanted = set(focus)
    baseline_failing = set(report.get("baseline_failing", []))
    rows: dict[str, dict[str, Any]] = {
        t: {"mutants": 0, "run": 0, "kills": 0, "unique_kills": [], "unattributed": 0} for t in focus
    }
    for mutant in report["mutants"]:
        status = mutant["status"]
        for test in set(mutant.get("focus", [])) & wanted:
            rows[test]["mutants"] += 1
            if status != "not_run_budget" and test in mutant.get("tests", []):
                rows[test]["run"] += 1
            if status in ("killed_timeout", "killed_no_report", "killed_partial_report", "killed_unconfirmed"):
                rows[test]["unattributed"] += 1
        killers = set(mutant.get("killed_by", []))
        keepers = killers - wanted
        for test in killers & wanted:
            rows[test]["kills"] += 1
            if not keepers:
                rows[test]["unique_kills"].append(mutant["id"])
    for test, row in rows.items():
        row["evidence"] = (
            "unknown_baseline_failing"
            if test in baseline_failing
            else "unknown_no_focus_mutant"
            if row["mutants"] == 0
            else "unknown_not_run"
            if row["run"] < row["mutants"]
            else "unknown_unattributed_kill"
            if row["unattributed"]
            else "measured"
        )
    return rows


# --------------------------------------------------------------------------- history


def history(root: Path, repo_root: Path = Path(".")) -> dict[str, Any]:
    if not root.is_dir():
        raise EvidenceError(f"junit_root_missing: {root}")
    per_test: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"attempts": 0, "failures": 0, "flaky_runs": 0, "seconds": []}
    )
    runs = 0
    missing: list[str] = []
    for run_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        attempts = sorted((p for p in run_dir.iterdir() if p.is_dir() and p.name.isdigit()), key=lambda p: int(p.name))
        if not attempts:
            continue
        runs += 1
        failed_earlier: set[str] = set()
        for attempt in attempts:
            reports = sorted(attempt.glob("*.xml"))
            if not reports:
                # Not staged is unknown, never "nothing failed".
                missing.append(f"{run_dir.name}/{attempt.name}")
                continue
            for node, outcome, seconds in junit_cases(reports, repo_root):
                row = per_test[node]
                row["attempts"] += 1
                row["seconds"].append(seconds)
                if outcome == "failed":
                    row["failures"] += 1
                    failed_earlier.add(node)
                elif outcome == "passed" and node in failed_earlier:
                    row["flaky_runs"] += 1
                    failed_earlier.discard(node)
    tests = {}
    for node, row in per_test.items():
        durations = sorted(row.pop("seconds"))
        row["median_seconds"] = durations[len(durations) // 2] if durations else None
        tests[node] = row
    return {
        "schema": SCHEMA,
        "kind": "history",
        "root": str(root),
        "runs": runs,
        "attempts_without_junit": missing,
        "flaky": sorted(n for n, r in tests.items() if r["flaky_runs"]),
        "tests": tests,
    }


# --------------------------------------------------------------------------- summary


def summary(directory: Path) -> str:
    """Markdown for the step summary from a report directory (missing parts say so)."""

    def load(name: str) -> dict[str, Any] | None:
        path = directory / name
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    lines = ["## Test prune evidence", ""]
    meta = load("meta.json")
    if meta:
        lines.append(
            f"- tests at base: {meta['base_tests']}; deleted by this PR: {meta['deleted']}; "
            f"added: {meta['added']}; after-score comparable: {meta['comparable']}"
        )
    red = load("redundancy.json")
    if red and "summary" in red:
        s = red["summary"]
        lines.append(
            f"- coverage: {s['tests']} tests, {s['measured']} measured, "
            f"{s['unknown_unmeasured_child']} started a child process that was not measured (unknown), "
            f"{s['unknown_no_measured_arc']} cover no measured arc (unknown); {s['dominated']} dominated, "
            f"{s['removable_by_coverage']} removable by coverage ({s['removable_seconds']} s of {s['seconds']} s)"
        )
        starting = s["child_starting"]

        def share(count: int) -> str:
            return f"{count} ({count / starting:.1%})" if starting else f"{count}"

        lines.append(
            f"- child processes: {starting} tests start one ({s['child_starting_seconds']} s); "
            f"child coverage attributed to the test: {share(s['child_attributed'])}; "
            f"every child measured: {share(s['child_complete'])}; "
            f"images started but never finished: {s['child_unfinished_images']}"
        )
        programs = ", ".join(f"`{name}` {count}" for name, count in s["unmeasured_child_programs"])
        lines.append(f"- unmeasured child programs (starts): {programs or 'none'}")
    else:
        lines.append("- coverage: no redundancy report")
    before, after, comparison = load("before.json"), load("after.json"), load("compare.json")
    if before:
        lines.append(f"- mutation sample before: {before['sample']}")
        lines.append(f"- focus mutants (lines the deleted tests cover) before: {before['focus']}")
    if after and comparison:
        lines.append(f"- mutation sample after: {after['sample']}; dropped: {comparison['sample_dropped']}")
        lines.append(f"- focus mutants after: {after['focus']}; kills lost: {len(comparison['lost_kills'])}")
        rows = comparison.get("focus_tests", {})
        unique = {t: r for t, r in rows.items() if r["unique_kills"]}
        unknown = {t: r for t, r in rows.items() if r["evidence"] != "measured" and not r["unique_kills"]}
        clear = len(rows) - len(unique) - len(unknown)
        lines.append(
            f"- deleted tests: {len(rows)}; measured with zero unique kills: {clear}; "
            f"with a unique kill (keep or replace): {len(unique)}; mutation evidence unknown: {len(unknown)}"
        )
        for test, row in sorted(unique.items())[:50]:
            lines.append(f"  - unique kill: `{test}`: {len(row['unique_kills'])}")
        for test, row in sorted(unknown.items())[:50]:
            lines.append(f"  - unknown: `{test}`: {row['evidence']}")
    elif meta and meta["deleted"]:
        lines.append("- after: not measured (see meta.json comparable)")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", 1)[0],
        epilog=__doc__.split("\n\n", 1)[1],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    red = sub.add_parser("redundancy", help="per-test coverage redundancy")
    red.add_argument("--data", required=True, help="combined coverage database")
    red.add_argument("--processes", nargs="*", default=[], help="plugin process records, one JSON object per line")
    red.add_argument("--junit", nargs="*", default=[], help="JUnit reports of the same run")
    red.add_argument("--repo-root", default=".", help="checkout whose tests/ resolves JUnit class names (default .)")
    red.add_argument("--max-dominator-checks", type=int, default=50, help="tests checked per candidate (default 50)")
    mut = sub.add_parser("mutate", help="seeded mutant sample and per-test kills")
    mut.add_argument("--package-root", required=True, help="directory holding the installed package")
    mut.add_argument("--package", required=True, help="top-level package name, e.g. lu_machinery")
    mut.add_argument("--coverage", help="combined coverage database (selects tests per mutant)")
    mut.add_argument("--reuse", help="earlier mutate report: same mutants and tests")
    mut.add_argument("--focus", help="file of node ids: add mutants on the lines they cover")
    mut.add_argument("--exclude", help="file of node ids never run (deleted tests)")
    mut.add_argument("--available", help="file of node ids that exist in the tree under test")
    mut.add_argument(
        "--added",
        help="file of node ids new in the tree under test (merged tests): with --reuse, "
        "each runs for every mutant whose tests share its file",
    )
    mut.add_argument("--pytest-command", required=True, help="pytest command prefix, shell-quoted")
    mut.add_argument("--seed", default="test-prune-v1", help="sample seed (default test-prune-v1)")
    mut.add_argument("--modules", type=int, default=12, help="sampled modules (default 12)")
    mut.add_argument("--per-module", type=int, default=8, help="mutants per sampled module (default 8)")
    mut.add_argument(
        "--max-coverers", type=int, default=300, help="sample only lines that at most this many tests run (default 300)"
    )
    mut.add_argument("--per-test", type=int, default=3, help="mutants per focus test (default 3)")
    mut.add_argument("--timeout", type=float, default=300.0, help="seconds per mutant run (default 300)")
    mut.add_argument("--budget", type=float, default=3600.0, help="seconds for all mutants (default 3600)")
    mut.add_argument("--slice", type=int, default=1, help="this leg's slice, 1-based (default 1)")
    mut.add_argument("--of", type=int, default=1, help="number of legs sharing the mutants (default 1)")
    mrg = sub.add_parser("merge", help="join the mutate reports of every leg")
    mrg.add_argument("reports", nargs="+")
    hist = sub.add_parser("history", help="CI JUnit failure history")
    hist.add_argument("--root", required=True, help="<root>/<run_id>/<run_attempt>/*.xml")
    hist.add_argument("--repo-root", default=".", help="checkout whose tests/ resolves JUnit class names (default .)")
    cmp_ = sub.add_parser("compare", help="mutation score before and after")
    cmp_.add_argument("--before", required=True)
    cmp_.add_argument("--after", required=True)
    cmp_.add_argument("--focus", help="file of node ids: report their unique kills from --before")
    summ = sub.add_parser("summary", help="Markdown summary of a report directory")
    summ.add_argument("--dir", required=True)
    for command in (red, mut, mrg, hist, cmp_, summ):
        command.add_argument("--out", required=True, help="report path")
    args = parser.parse_args(argv)
    if args.command == "summary":
        Path(args.out).write_text(summary(Path(args.dir)), encoding="utf-8")
        return 0
    try:
        if args.command == "redundancy":
            report = redundancy(
                Path(args.data),
                [Path(p) for p in args.processes],
                [Path(p) for p in args.junit],
                args.max_dominator_checks,
                Path(args.repo_root),
            )
        elif args.command == "mutate":
            report = mutate(args)
        elif args.command == "merge":
            report = merge([load_report(Path(p), "mutate") for p in args.reports])
        elif args.command == "history":
            report = history(Path(args.root), Path(args.repo_root))
        else:
            before = load_report(Path(args.before), "mutate")
            after = load_report(Path(args.after), "mutate")
            report = compare(before, after)
            if args.focus:
                focus = read_node_ids(Path(args.focus))
                report["focus_tests"] = focus_attribution(before, focus)
    except EvidenceError as exc:
        Path(args.out).write_text(json.dumps({"schema": SCHEMA, "error": str(exc)}) + "\n", encoding="utf-8")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    Path(args.out).write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    brief = (
        report.get("summary")
        or {k: report[k] for k in ("sample", "focus") if k in report}
        or {k: report[k] for k in ("runs",) if k in report}
    )
    print(json.dumps(brief, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
