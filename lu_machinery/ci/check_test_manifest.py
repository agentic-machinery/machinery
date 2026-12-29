"""Validate and list the registered tests for CI and local checks."""

import os
import re
import stat
import sys
from pathlib import Path

if __name__ == "__main__":
    manifest, tracked_list, out = sys.argv[1:]
    tracked: dict[str, str] = {}  # path -> index mode
    for raw in Path(tracked_list).read_bytes().split(b"\0"):
        if raw:
            meta, path = raw.decode("utf-8").split("\t", 1)
            tracked[path] = meta.split()[0]
    sections: dict[str, list[str]] = {"run": [], "support": [], "held": []}
    order = ["run", "support", "held"]
    current = None
    seen = set()
    problems = []
    test_file = re.compile(r"tests/(?:[^/]+/)*test_[^/]*\.py")
    with open(manifest, encoding="utf-8") as handle:
        for number, line in enumerate(handle.read().splitlines(), 1):
            header = re.fullmatch(r"# \[(\w+)\]", line)
            if header:
                name = header.group(1)
                if not order or name != order[0]:
                    problems.append(f"line {number}: section [{name}] is unknown or out of order")
                    break
                order.pop(0)
                current = name
                continue
            if current == "held" and line.startswith("# tests/"):
                path, _, reason = line[2:].partition(": ")
                if not test_file.fullmatch(path) or not reason.strip():
                    problems.append(f"line {number}: [held] entry must give a test path and a reason")
                elif path in seen:
                    problems.append(f"line {number}: {path!r} is listed twice")
                else:
                    seen.add(path)
                continue
            if not line.strip() or line.startswith("#"):
                continue
            if current not in ("run", "support"):
                problems.append(f"line {number}: a path outside [run] or [support]: {line!r}")
                continue
            if line != line.strip() or line in seen:
                problems.append(f"line {number}: {line!r} has surrounding space or is listed twice")
                continue
            seen.add(line)
            try:
                on_disk = os.lstat(line).st_mode
            except OSError:
                on_disk = 0
            if tracked.get(line) not in ("100644", "100755") or not stat.S_ISREG(on_disk):
                problems.append(f"line {number}: {line} is not a tracked regular file under tests/")
            if current == "run" and not re.fullmatch(r"tests/(?:[\w-]+/)*test_\w+\.py", line):
                problems.append(f"line {number}: [run] entry {line} is not a tests/**/test_*.py file")
            sections[current].append(line)
    if order:
        problems.append(f"sections missing: {order}")
    if not sections["run"]:
        problems.append("the [run] section lists no file")
    for path in sorted(tracked.keys() - seen):
        if test_file.fullmatch(path):
            problems.append(f"{path!r} needs a [run], [support], or reasoned [held] entry")
    for problem in problems:
        print(f"::error file={manifest}::{problem}")
    if problems:
        sys.exit(1)
    # Keep directories contiguous so pytest binds their conftest fixtures once.
    Path(out).write_text("".join(f"{path}\n" for path in sorted(sections["run"])), encoding="utf-8")
    print(f"{len(sections['run'])} [run] file(s), {len(sections['support'])} [support] file(s).")
