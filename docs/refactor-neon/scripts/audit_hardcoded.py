#!/usr/bin/env python3
"""Audit hardcoded configuration parameters across lu_machinery, hooks, launchers, and packaging.

Scans Python (AST-aware, skipping docstrings/comments) and shell/systemd/JS files for six
parameter families:
  1. model_ids   - concrete LLM model identifiers and retired/live model literals
  2. hosts_urls  - hardcoded localhost/loopback/port/HTTP endpoints and hostnames
  3. paths       - hardcoded filesystem paths (/etc/machinery, /var/lib/machinery, ~/.config, etc.)
  4. limits      - hardcoded numeric limits, caps, timeouts, memory/disk/byte thresholds
  5. intervals   - hardcoded poll intervals, TTLs, sleep durations, retention windows
  6. recipients  - hardcoded agent/actor/channel/account names (claude-cto, claude-a, etc.)

Usage:
  .venv/bin/python docs/refactor-neon/scripts/audit_hardcoded.py --json-out /tmp/hardcoded.json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

SCAN_ROOTS = (
    "lu_machinery",
    "agents_extensions/shared/hooks",
    ".githooks",
    "packaging",
)

# Directories excluded from "hardcoded outside config" scans because they *are* the config/data layer.
EXCLUDED_PREFIXES = (
    "lu_machinery/config/",
    "lu_machinery/schemas/",
    "lu_machinery/review/planted_defects/",
    "lu_machinery/review/seeds/",
    "lu_machinery/docs/",
)

MODEL_ID_RE = re.compile(
    r"\b("
    r"claude-(?:opus|sonnet|haiku)-\d[\w.-]*"
    r"|gpt-\d[\w.-]*"
    r"|gemini-\d[\w.-]*"
    r"|grok-\d[\w.-]*"
    r"|deepseek-[\w.-]+"
    r"|kimi-[\w.-]+"
    r"|glm-[\w.-]+"
    r"|qwen[\w.-]*"
    r"|fable-\d[\w.-]*"
    r"|gemma-[\w.-]+"
    r")\b"
)

HOST_URL_RE = re.compile(
    r"(?:https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0)(?::\d+)?"
    r"|127\.0\.0\.1:\d+"
    r"|localhost:\d+"
    r"|https?://api\.(?:github|anthropic|openai|x|deepseek)\.com\S*"
    r")"
)

PATH_RE = re.compile(
    r"(?:/var/lib/machinery\S*"
    r"|/etc/machinery\S*"
    r"|/etc/learn-ukrainian\S*"
    r"|/var/tmp/\S*"
    r"|~/\.config/[\w./-]+"
    r"|~/\.(?:claude|codex|gemini|opencode|cursor)\S*"
    r"|/home/\w[\w./-]*"
    r")"
)

RECIPIENT_LITERAL_SET = frozenset({
    "claude-cto",
    "codex-cto",
    "eggbot",
    "claude-a",
    "claude-b",
    "codex-a",
    "codex-b",
    "gemini-a",
    "gemini-b",
    "agy-a",
    "agy-b",
    "cto",
    "epics",
    "infra",
    "machinery",
    "learn-ukrainian",
})

RECIPIENT_SH_RE = re.compile(
    r"\b(claude-cto|codex-cto|eggbot|claude-a|claude-b|codex-a|codex-b|gemini-a|gemini-b)\b"
)

LIMIT_NAME_RE = re.compile(
    r"(?:^|_)(?:MAX|MIN|LIMIT|CAP|BUDGET|TIMEOUT|BYTES|GIB|MIB|MB|KB|THRESHOLD|FLOOR|CEILING|ROUNDS|RETRIES|QUOTA|DEPTH|SIZE|PORT)(?:$|_)"
)

INTERVAL_NAME_RE = re.compile(
    r"(?:^|_)(?:INTERVAL|TTL|POLL|WAIT|SLEEP|AGE|WINDOW|DAYS|SECONDS|SECS|MS|HOURS|MINUTES|DELAY|BACKOFF|STALE|EXPIRY|RETENTION|HEARTBEAT|LEASE|COOLDOWN|GRACE)(?:$|_)"
)

SH_ASSIGN_RE = re.compile(
    r"^\s*(?:export\s+|readonly\s+|local\s+)?([A-Z][A-Z0-9_]{2,})=(?:\$\{[A-Z0-9_]+:-)?([0-9]+(?:\.[0-9]+)?)\}?"
)
SH_SLEEP_RE = re.compile(r"\bsleep\s+(\d+(?:\.\d+)?)")
SH_TIMEOUT_RE = re.compile(r"(?:--timeout|--max-time|--connect-timeout|-m)\s+(\d+(?:\.\d+)?)")

# Redact any non-loopback IPv4 literals if encountered (P8 safety).
NON_LOOPBACK_IPV4_RE = re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b")


@dataclass
class Finding:
    category: str
    file: str
    line: int
    symbol: str
    value: str
    kind: str


def _is_excluded(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def _sanitize_value(val: str) -> str:
    val = NON_LOOPBACK_IPV4_RE.sub("<REDACTED_IP>", val)
    if len(val) > 120:
        return val[:117] + "..."
    return val


def _extract_numeric(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return repr(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _extract_numeric(node.operand)
        return f"-{inner}" if inner is not None else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Add, ast.Sub, ast.Div, ast.FloorDiv)):
        left = _extract_numeric(node.left)
        right = _extract_numeric(node.right)
        if left is not None and right is not None:
            op_map = {ast.Mult: "*", ast.Add: "+", ast.Sub: "-", ast.Div: "/", ast.FloorDiv: "//"}
            return f"{left} {op_map[type(node.op)]} {right}"
    return None


def scan_python(path: Path, rel: str) -> list[Finding]:
    findings: list[Finding] = []
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel)
    except SyntaxError:
        return findings

    # Map parent nodes and collect docstring expression nodes to ignore.
    docstring_exprs: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
        ):
            val = node.body[0].value
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                docstring_exprs.add(id(val))

    # Track enclosing function/class context via recursive walk.
    def walk(node: ast.AST, scope: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            next_scope = f"{scope}.{node.name}" if scope else node.name
        else:
            next_scope = scope

        # Check module-level or class-level constant assignments for limits / intervals / ports
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            val_node = node.value
            if val_node is not None:
                num_str = _extract_numeric(val_node)
                for tgt in targets:
                    if isinstance(tgt, ast.Name) and tgt.id.isupper() and num_str is not None:
                        if INTERVAL_NAME_RE.search(tgt.id):
                            findings.append(
                                Finding("intervals", rel, node.lineno, next_scope or tgt.id, f"{tgt.id}={num_str}", "const")
                            )
                        elif LIMIT_NAME_RE.search(tgt.id):
                            findings.append(
                                Finding("limits", rel, node.lineno, next_scope or tgt.id, f"{tgt.id}={num_str}", "const")
                            )

        # Check calls: time.sleep(...), timeout=..., default=... in argparse
        if isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            elif isinstance(node.func, ast.Name):
                func_name = node.func.id

            if func_name == "sleep" and node.args:
                num_str = _extract_numeric(node.args[0])
                if num_str is not None:
                    findings.append(
                        Finding("intervals", rel, node.lineno, next_scope or "<module>", f"sleep({num_str})", "call")
                    )

            for kw in node.keywords:
                if kw.arg in {"timeout", "connect_timeout", "read_timeout", "hard_timeout", "silence_timeout"}:
                    num_str = _extract_numeric(kw.value)
                    if num_str is not None:
                        findings.append(
                            Finding(
                                "limits",
                                rel,
                                node.lineno,
                                next_scope or "<module>",
                                f"{kw.arg}={num_str}",
                                "kwarg",
                            )
                        )
                elif kw.arg in {"ttl", "interval", "poll_interval", "max_age", "retry_delay", "backoff"}:
                    num_str = _extract_numeric(kw.value)
                    if num_str is not None:
                        findings.append(
                            Finding(
                                "intervals",
                                rel,
                                node.lineno,
                                next_scope or "<module>",
                                f"{kw.arg}={num_str}",
                                "kwarg",
                            )
                        )

        # Check string literals (excluding docstrings)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_exprs:
            s = node.value
            if len(s) <= 500:
                for m in MODEL_ID_RE.finditer(s):
                    findings.append(
                        Finding(
                            "model_ids",
                            rel,
                            node.lineno,
                            next_scope or "<module>",
                            _sanitize_value(m.group(0)),
                            "str",
                        )
                    )
                for m in HOST_URL_RE.finditer(s):
                    findings.append(
                        Finding(
                            "hosts_urls",
                            rel,
                            node.lineno,
                            next_scope or "<module>",
                            _sanitize_value(m.group(0)),
                            "str",
                        )
                    )
                for m in PATH_RE.finditer(s):
                    findings.append(
                        Finding(
                            "paths",
                            rel,
                            node.lineno,
                            next_scope or "<module>",
                            _sanitize_value(m.group(0)),
                            "str",
                        )
                    )
                if s in RECIPIENT_LITERAL_SET:
                    findings.append(
                        Finding(
                            "recipients",
                            rel,
                            node.lineno,
                            next_scope or "<module>",
                            s,
                            "str",
                        )
                    )

        for child in ast.iter_child_nodes(node):
            walk(child, next_scope)

    walk(tree, "")
    return findings


def scan_shell_or_unit(path: Path, rel: str) -> list[Finding]:
    findings: list[Finding] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return findings

    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Strip trailing comments conservatively (only if preceded by whitespace and outside quotes)
        code = stripped.split(" #", 1)[0]

        for m in MODEL_ID_RE.finditer(code):
            findings.append(Finding("model_ids", rel, lineno, "<shell>", _sanitize_value(m.group(0)), "shell"))
        for m in HOST_URL_RE.finditer(code):
            findings.append(Finding("hosts_urls", rel, lineno, "<shell>", _sanitize_value(m.group(0)), "shell"))
        for m in PATH_RE.finditer(code):
            findings.append(Finding("paths", rel, lineno, "<shell>", _sanitize_value(m.group(0)), "shell"))
        for m in RECIPIENT_SH_RE.finditer(code):
            findings.append(Finding("recipients", rel, lineno, "<shell>", m.group(1), "shell"))

        m_assign = SH_ASSIGN_RE.match(code)
        if m_assign:
            var_name, val = m_assign.group(1), m_assign.group(2)
            if INTERVAL_NAME_RE.search(var_name):
                findings.append(Finding("intervals", rel, lineno, var_name, f"{var_name}={val}", "shell_const"))
            elif LIMIT_NAME_RE.search(var_name):
                findings.append(Finding("limits", rel, lineno, var_name, f"{var_name}={val}", "shell_const"))

        for m in SH_SLEEP_RE.finditer(code):
            findings.append(Finding("intervals", rel, lineno, "<shell>", f"sleep {m.group(1)}", "shell_sleep"))
        for m in SH_TIMEOUT_RE.finditer(code):
            findings.append(Finding("limits", rel, lineno, "<shell>", m.group(0), "shell_timeout"))

    return findings


def collect_files(repo_root: Path) -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    exts = {".py", ".sh", ".mjs", ".service", ".timer", ".conf"}
    for root_name in SCAN_ROOTS:
        base = repo_root / root_name
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts:
                continue
            rel = p.relative_to(repo_root).as_posix()
            if _is_excluded(rel):
                continue
            if p.suffix in exts or p.parent.name == ".githooks":
                files.append((p, rel))
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit hardcoded configuration parameters.")
    parser.add_argument("--repo-root", default=".", help="Repository root directory")
    parser.add_argument("--json-out", help="Optional path to write full JSON output")
    parser.add_argument("--top", type=int, default=20, help="Top files/values per category to print")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    files = collect_files(repo_root)
    all_findings: list[Finding] = []
    for path, rel in files:
        if path.suffix == ".py":
            all_findings.extend(scan_python(path, rel))
        else:
            all_findings.extend(scan_shell_or_unit(path, rel))

    # Deduplicate identical (category, file, line, value)
    seen: set[tuple[str, str, int, str]] = set()
    unique_findings: list[Finding] = []
    for f in all_findings:
        key = (f.category, f.file, f.line, f.value)
        if key not in seen:
            seen.add(key)
            unique_findings.append(f)

    by_cat: dict[str, list[Finding]] = defaultdict(list)
    for f in unique_findings:
        by_cat[f.category].append(f)

    summary = {
        "files_scanned": len(files),
        "total_findings": len(unique_findings),
        "by_category_counts": {cat: len(items) for cat, items in sorted(by_cat.items())},
        "by_category_unique_files": {
            cat: len({f.file for f in items}) for cat, items in sorted(by_cat.items())
        },
        "top_values_by_category": {
            cat: Counter(f.value for f in items).most_common(args.top)
            for cat, items in sorted(by_cat.items())
        },
        "top_files_by_category": {
            cat: Counter(f.file for f in items).most_common(args.top)
            for cat, items in sorted(by_cat.items())
        },
        "top_files_overall": Counter(f.file for f in unique_findings).most_common(30),
        "findings": [asdict(f) for f in unique_findings],
    }

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"Files scanned: {summary['files_scanned']}")
    print(f"Total hardcoded parameter occurrences: {summary['total_findings']}")
    print("\nCategory counts (occurrences / unique files):")
    for cat in sorted(by_cat):
        print(f"  {cat:14s}: {len(by_cat[cat]):5d} occurrences across {len({f.file for f in by_cat[cat]}):4d} files")

    print("\nTop values per category:")
    for cat in sorted(by_cat):
        print(f"\n  [{cat}]")
        for val, cnt in summary["top_values_by_category"][cat][:15]:
            print(f"    {cnt:4d}x  {val}")

    print("\nTop files overall:")
    for fname, cnt in summary["top_files_overall"][:25]:
        cats = Counter(f.category for f in unique_findings if f.file == fname)
        cat_str = ", ".join(f"{k}={v}" for k, v in cats.most_common())
        print(f"  {cnt:4d}  {fname} ({cat_str})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
