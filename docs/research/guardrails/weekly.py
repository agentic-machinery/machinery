"""Recount fixture and machinery rules against confirmed incidents, without executing old code."""

import argparse
import hashlib
import json
import re
import subprocess
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from lu_machinery.common import json_depth
from lu_machinery.lint import lint_test_dates, lint_test_waits
from lu_machinery.lint.guardrails import scan

HERE = Path(__file__).resolve().parent


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, timeout=30)


def touched(commit: str) -> set[str]:
    return set(git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", commit, "--", "tests", "lu_machinery").split("\0"))


@cache
def date_exceptions() -> set[lint_test_dates.DateFinding]:
    return set(lint_test_dates.load_entries(HERE.parents[2] / lint_test_dates.BASELINE_PATH))


def markers(commit: str, path: str) -> set[tuple[str, str]]:
    text = git("show", f"{commit}:{path}")
    if path.startswith("lu_machinery/"):
        return {(kind, path) for _, kind in scan(text)}
    hits = set()
    if any(all(token in text for token in tokens) for tokens in (
        ("write_text", "argv", "exists"), ("installed_hook_env", "--agy-hook"), ("trap ", "send_signal"),
        ("timeout_s", "approx"),
    )):
        waits, error = lint_test_waits._scan_source(text, path)
        if error:
            raise ValueError(error)
        for wait in waits:
            if wait.kind in {"partial-json", "hook-environment", "signal-window", "timeout-budget"}:
                hits.add((wait.kind, wait.scope))
    if "20" in text and "=" in text:
        dates, error = lint_test_dates._scan_source(text, path)
        if error:
            raise ValueError(error)
        fixed = date_exceptions()
        hits.update((date.kind, date.scope) for date in dates if date.kind == "query-param" and date not in fixed)
    return hits


def caught(case: dict) -> bool:
    bad, fix = case["broken"], case["repair"]
    if case["repo"] != "machinery" or bad is None:
        return False
    # The initial import has no parent. Its pre-import tree is empty here.
    has_parent = len(git("rev-list", "--parents", "-1", bad).split()) > 1
    for path in sorted(touched(bad) & touched(fix)):
        if not path.endswith(".py") or not git("ls-tree", bad, "--", path) or not git("ls-tree", fix, "--", path):
            continue
        failures = markers(bad, path)
        if not failures:
            continue
        before = markers(bad + "^", path) if has_parent and git("ls-tree", bad + "^", "--", path) else set()
        # Moving a violation to another helper in this file is not a repair.
        remaining = {kind for kind, _ in markers(fix, path)}
        candidates = (failures - before) & markers(fix + "^", path)
        if any(kind not in remaining for kind, _ in candidates):
            return True
    return False


def inventory(extra: Path | None) -> tuple[dict, list[str]]:
    groups: dict[str, tuple[str, list]] = {}
    seen: set[tuple] = set()
    additions = []
    sources = [(part, HERE / f"{part}.jsonl") for part in ("open", "held")]
    sources.extend(("later", path) for path in sorted(HERE.glob("week-*.jsonl")))
    if extra:
        sources.append(("incoming", extra))
    for part, source in sources:
        lines = source.read_text(encoding="utf-8").splitlines()
        if not lines:
            raise ValueError(f"empty {part} inventory")
        for line in lines:
            row = json_depth.loads(line, max_depth=8)
            if not isinstance(row, dict) or set(row) != {"group", "cases"} or not isinstance(row["group"], str):
                raise ValueError("expected an object with a group name and cases")
            name, cases = row["group"], row["cases"]
            if not re.fullmatch("[a-z0-9-]+", name) or not isinstance(cases, list) or not cases:
                raise ValueError("expected a cause name and at least one incident")
            if part in {"incoming", "later"}:
                bucket = "held" if int(hashlib.sha256(name.encode()).hexdigest(), 16) % 3 == 0 else "open"
                bucket = groups.get(name, (bucket, []))[0]
            else:
                bucket = part
                if name in groups:
                    raise ValueError("duplicate or split cause")
            _, members = groups.setdefault(name, (bucket, []))
            for case in cases:
                fields = {"repo", "broken", "repair", "evidence", "cause", "cost"}
                if not isinstance(case, dict) or set(case) != fields:
                    raise ValueError("expected an incident with repo, broken, repair, evidence, cause and cost")
                if not all(isinstance(case[key], str) for key in ("repo", "cause", "cost")):
                    raise ValueError("repository, cause and impact must be text")
                evidence = case["evidence"]
                if (case["repo"] not in {"machinery", "lessons"} or not isinstance(evidence, list)
                        or not evidence or not all(isinstance(item, str) and item.strip() for item in evidence)):
                    raise ValueError("expected repository and evidence")
                for field in ("broken", "repair"):
                    if field == "broken" and case[field] is None:
                        continue
                    if not isinstance(case[field], str) or not re.fullmatch("[a-f0-9]{40}", case[field]):
                        raise ValueError("expected full commit ID")
                if case["broken"] == case["repair"] or not case["cause"].strip() or not case["cost"].strip():
                    raise ValueError("missing cause or impact")
                key = name, case["repo"], case["broken"], case["repair"]
                if key in seen:
                    raise ValueError("duplicate incident")
                seen.add(key)
                members.append(case)
            if part == "incoming":
                additions.append(json.dumps(dict(group=name, cases=cases), ensure_ascii=False))
    return groups, additions


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Recompute cause coverage from machinery Git history.\n"
        "Run weekly on a complete checkout after triage. Never import unverified fix titles.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example: .venv/bin/python -m docs.research.guardrails.weekly
Outputs: JSON counts on stdout. With --add, save a new week-<digest>.jsonl alongside the lists.
Exit codes: 0 counted, nonzero on incomplete evidence, Git failure or invalid input.
Related: #3789 and report-2026-12-27.md""",
    )
    parser.add_argument("--add", type=Path, help="Confirmed incident JSONL, e.g. week.jsonl (default: none)")
    args = parser.parse_args()
    try:
        groups, additions = inventory(args.add)
    except (ValueError, RecursionError, OSError) as exc:
        parser.error(f"Cannot read incident data. Check the JSONL records and paths ({exc}).")
    totals = []
    for part in ("open", "held"):
        scores = [[caught(c) for c in cases] for bucket, cases in groups.values() if bucket == part]
        total = sum(map(all, scores))
        totals.append(dict(split=part, groups=len(scores), caught=total, percent=round(100 * total / len(scores), 2),
                           cases=sum(map(len, scores)), hits=sum(map(sum, scores))))
    if additions:
        payload = "\n".join(additions) + "\n"
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with TemporaryDirectory(dir=HERE) as stage:
            ready = Path(stage) / "intake"
            ready.write_text(payload, encoding="utf-8")
            (HERE / f"week-{digest}.jsonl").hardlink_to(ready)
    for row in totals:
        print(json.dumps(row))


if __name__ == "__main__":
    main()
