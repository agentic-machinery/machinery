"""Measure a pull request against the size budget in ``config/review_size_budget.yaml`` (#11470, #3196)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from typing import Any

from lu_machinery.ci._location import module_name
from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import product_root
from lu_machinery.config_layer import load_config
from lu_machinery.review.target_resolution import is_test_path

SHA = re.compile(r"[0-9a-fA-F]{40}")


def git(repo: Path, *args: str, data: bytes | None = None, env: Mapping[str, str] | None = None) -> bytes:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=sanitized_git_env() if env is None else env,
        input=data,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        # Git stderr can contain attacker-controlled paths and credentials.
        raise ValueError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def measure(
    repo: Path, base: str, head: str, *, git_env: Mapping[str, str] | None = None, exclude: Sequence[str] = (),
) -> dict:
    """Measure an exact diff, optionally with a caller's isolated Git environment and excluded path patterns."""
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError("base and head must be full 40-hex commit SHAs")
    read_git = partial(git, repo, env=git_env)
    for sha in (base, head):
        read_git("cat-file", "-e", f"{sha}^{{commit}}")
    bases = read_git("merge-base", "--all", base, head).decode("ascii").splitlines()
    if len(bases) != 1 or not SHA.fullmatch(bases[0]):
        raise ValueError("exactly one merge-base is required")
    merge_base = bases[0]
    options = ("--no-ext-diff", "--no-textconv", "--find-renames", merge_base, head, "--")
    deleted = set(read_git("diff", "--name-only", "-z", "--diff-filter=D", *options).split(b"\0"))
    fields = read_git("diff", "--numstat", "-z", *options).split(b"\0")
    if fields.pop() != b"":
        raise ValueError("incomplete numstat output")
    entries = []
    fields = iter(fields)
    for field in fields:
        added, removed, path = field.split(b"\t", 2)
        old = None
        if not path:  # -z rename record: counts TAB TAB NUL old NUL new NUL
            old, path = next(fields), next(fields)
        entries.append((added, removed, path, old))
    paths = [entry[2] for entry in entries]
    attributes = {}
    if paths:
        raw = read_git(
            "check-attr",
            f"--source={head}",
            "-z",
            "--stdin",
            "linguist-generated",
            data=b"\0".join(paths) + b"\0",
        ).split(b"\0")
        if raw.pop() != b"" or len(raw) != len(paths) * 3:
            raise ValueError("incomplete generated-attribute output")
        attributes = {raw[i]: raw[i + 2] for i in range(0, len(raw), 3)}
    excluded = {"configured": 0, "fixtures": 0, "generated": 0, "whole_file_deletions": 0}
    files, lines, test_lines, binary = 0, 0, 0, 0
    details = []
    for added, removed, path, old in entries:
        name = os.fsdecode(path)
        parts = name.split("/")
        reason = None
        if path in deleted:
            reason = "whole_file_deletions"
        elif "fixtures" in parts or "__fixtures__" in parts:
            reason = "fixtures"
        elif attributes[path] in {b"set", b"true"}:
            reason = "generated"
        elif any(fnmatchcase(name, pattern) for pattern in exclude):
            reason = "configured"
        if reason:
            excluded[reason] += 1
        else:
            files += 1
            is_test = is_test_path(name)
            if added == removed == b"-":
                binary += not is_test
            elif not added.isdigit() or not removed.isdigit():
                raise ValueError("unrecognized numstat counts")
            elif is_test:
                test_lines += int(added) + int(removed)
            else:
                lines += int(added) + int(removed)
        details.append({"path": name, "renamed_from": os.fsdecode(old) if old else None, "excluded": reason})
    return {
        "base_sha": base,
        "head_sha": head,
        "merge_base_sha": merge_base,
        "eligible_files": files,
        "changed_non_test_lines": None if binary else lines,
        "changed_code_lines": lines,
        "changed_test_lines": test_lines,
        "eligible_binary_files": binary,
        "excluded_files": excluded,
        "files": details,
    }


def report(args: argparse.Namespace) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unknown",
        "mode": None,
        "warn_code_lines": None,
        "block_code_lines": None,
        "eligible_files": None,
        "changed_code_lines": None,
        "changed_non_test_lines": None,
        "changed_test_lines": None,
        "over_warn": None,
        "over_block": None,
        "justification_present": None,
        "diagnostics": [],
    }
    try:
        config = load_config("review_size_budget.yaml").data
        result.update({key: config[key] for key in ("mode", "warn_code_lines", "block_code_lines")})
        base, head = args.base, args.head
        if args.event_path:
            event = json_depth.loads(args.event_path.read_text(encoding="utf-8"), max_depth=512)
            pr = event["pull_request"]
            base, head = pr["base"]["sha"], pr["head"]["sha"]
            body = pr["body"]
            if body is not None and not isinstance(body, str):
                raise ValueError("PR body must be a string or null")
            result["justification_present"] = bool(
                re.search(
                    r"(?im)^[ \t]*(?:size|small[- ]batch) justification:[ \t]*\S[^\r\n]*$",
                    (body or "").replace("\r\n", "\n").replace("\r", "\n"),
                )
            )
        result.update(measure(product_root(args.repo and args.repo.absolute()), base or "", head or "",
                              exclude=config["exclude"]))
        result["status"] = "measured"
        for level in ("warn", "block"):
            result[f"over_{level}"] = result["changed_code_lines"] > result[f"{level}_code_lines"]
        if result["eligible_binary_files"]:
            result["diagnostics"].append("binary files are not counted as lines")
    except (OSError, ValueError, KeyError, TypeError, IndexError, StopIteration, subprocess.TimeoutExpired) as exc:
        result["diagnostics"].append(f"measurement unavailable ({type(exc).__name__})")
    return result


def blocks(result: dict) -> bool:
    """Whether an enforcing check fails: block mode, unless the PR is within the block limit or justifies its size."""
    if result["mode"] == "warn":
        return False
    return result["status"] != "measured" or (result["over_block"] and not result["justification_present"])


def message(result: dict) -> str:
    if result["status"] != "measured":
        return "The size of this PR could not be measured; see the JSON diagnostics."
    numbers = (
        f"{result['changed_code_lines']} changed code lines "
        f"(warn above {result['warn_code_lines']}, limit {result['block_code_lines']}), "
        f"{result['changed_test_lines']} test lines, {result['eligible_files']} files."
    )
    if not result["over_warn"]:
        return numbers
    if result["justification_present"]:
        return f"{numbers} The PR body has a Size justification; the reviewer judges it."
    return (
        f"Split this PR: {numbers} One self-contained change per PR; land the parts one after another. "
        "Anthropic's code reviews find issues in 84% of PRs over 1,000 lines and 31% under 50 "
        "(https://claude.com/blog/code-review). "
        "If it is one self-contained change, add `Size justification: <reason>` to the PR body, then push or reopen the PR."
    )


def emit(result: dict, summary: Path | None, *, failed: bool) -> None:
    text = message(result)
    lines = ["### Pull request size", "", text]
    if "excluded_files" in result:
        lines += ["", "Files not counted: " + ", ".join(f"{k}={v}" for k, v in result["excluded_files"].items())]
    lines += ["", f"Mode: {result['mode']}. Budget and exclusions: lu_machinery/config/review_size_budget.yaml."]
    if summary:
        try:
            with summary.open("a", encoding="utf-8") as stream:
                stream.write("\n".join(lines) + "\n")
        except OSError:
            result["diagnostics"].append("job summary unavailable")
    # Paths are contributor-controlled, and the runner scans the whole line for legacy "##[" commands.
    print(json.dumps(result, sort_keys=True, ensure_ascii=True).replace("#", "\\u0023"))
    level = "error" if failed else "warning" if result["over_warn"] or result["status"] != "measured" else "notice"
    print(f"::{level} title=PR size::{text}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Report the changed code lines of a PR against the configured size budget.\n"
        "Use in PR CI, or before opening a PR to see whether to split it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples:
  .venv/bin/python -m {module_name(__spec__, __file__)} --event-path event.json
  .venv/bin/python -m {module_name(__spec__, __file__)} --base <40-hex-sha> --head <40-hex-sha>
Outputs: JSON and one annotation on stdout; appends to --summary/GITHUB_STEP_SUMMARY.
Exit codes: 0 reported; 1 only with --enforce in block mode, for an unmeasured PR or one over
block_code_lines without a Size justification line; 2 invalid CLI usage. No Git writes or network calls.
Related: lu_machinery/config/review_size_budget.yaml; agents_extensions/shared/rules/workflow.md, Small batches.
""",
    )
    parser.add_argument(
        "--repo", type=Path, default=None, help="Git checkout to measure (default: selected product checkout)."
    )
    parser.add_argument(
        "--base", help="Base commit, full 40-hex SHA (default: absent; event payload takes precedence)."
    )
    parser.add_argument(
        "--head", help="Head commit, full 40-hex SHA (default: absent; event payload takes precedence)."
    )
    parser.add_argument(
        "--event-path",
        type=Path,
        default=os.environ.get("GITHUB_EVENT_PATH"),
        help="PR event JSON path (default: GITHUB_EVENT_PATH, otherwise absent; example: event.json).",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=os.environ.get("GITHUB_STEP_SUMMARY"),
        help="Append Markdown summary here (default: GITHUB_STEP_SUMMARY, otherwise absent; example: summary.md).",
    )
    parser.add_argument(
        "--enforce", action="store_true", help="Exit 1 when the configured mode is block and the PR fails it."
    )
    args = parser.parse_args()
    result = report(args)
    failed = args.enforce and blocks(result)
    emit(result, args.summary, failed=failed)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
