#!/usr/bin/env python3
"""Shrink-only Ruff bug-oriented ratchet for lu_machinery/ and tests/ (#3135).

Identity is line-number-free: ``(path, code, scope, line_fingerprint, occurrence)``.
``scope`` is the enclosing AST class/function/module path (``<module>`` at top
level), ``line_fingerprint`` is the SHA-256 hex digest of the whitespace-collapsed
offending source line at Ruff's reported row, and ``occurrence`` is the 0-based
count of ``(code, scope, line_fingerprint)`` within that file. Inserting or
deleting unrelated lines above a baselined violation never churns the baseline,
while adding a second identical violation in the same scope increments
``occurrence`` and fails.

Once ``origin/main`` contains the baseline, the committed multiset may only
shrink relative to ``HEAD``, ``HEAD^``, and ``origin/main``. Before that first
landing there is no predecessor; the baseline must still equal the live Ruff
census exactly, so stale or new violations fail.

``lu_machinery/lint/local_rules.py`` adds rules Ruff lacks (``LU...``) for
``lu_machinery/``. The baseline names the local rules it has frozen, and such a rule
may add rows only until ``origin/main`` names it.

Pass ``--project-config`` (optionally with a path) to run against the checked
repository's own Ruff configuration (``.ruff.toml``, ``ruff.toml``, or
``[tool.ruff]`` in ``pyproject.toml``) instead of the built-in machinery rule
profiles and local rules. The single resolved config applies to all targets
(nested Ruff configs are not read), auto-fix is disabled, and the config must
run without Ruff stderr warnings. With ``--project-config``, ``--root`` defaults
to the current working directory and ``--targets`` defaults to ``.``.

Examples:
  .venv/bin/python -m lu_machinery.lint.ruff_ratchet
  .venv/bin/python -m lu_machinery.lint.ruff_ratchet --ruff-bin /path/to/ruff
  .venv/bin/python -m lu_machinery.lint.ruff_ratchet --write-baseline
  .venv/bin/python -m lu_machinery.lint.ruff_ratchet --project-config --baseline lint/ruff_baseline.json

Outputs: one violation per new site, stale row, shrink failure, or fatal runner
error on stderr, or a one-line pass message on stdout. ``--write-baseline`` is
the only writer: on an existing baseline it refuses to write if any new
violation exists and only prunes resolved rows atomically.
Exit codes: 0 pass or baseline written; 1 violation, stale row, version
mismatch, growth, refused write, or Ruff error.
Related: #3135; docs/research/2026-12-21-lint-plan.md;
lu_machinery/lint/mypy_ratchet.py; lu_machinery/lint/lint_test_waits.py.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.lint.local_rules import LOCAL_RULES, unchecked_membership

SCHEMA = "ruff-ratchet-baseline.v1"
BASELINE_PATH = Path("lu_machinery/lint/ruff_baseline.json")
PINS_PATH = Path(".github/workflows/pins.txt")
RUFF_TIMEOUT_SECONDS = 300
_GIT_TIMEOUT_SECONDS = 30
_VERSION_TIMEOUT_SECONDS = 30
_SHRINK_REFS = ("HEAD", "HEAD^", "origin/main")
_DEFAULT_TARGET_CANDIDATES = ("lu_machinery", "tests")
_PROJECT_CONFIG_CANDIDATES = (".ruff.toml", "ruff.toml", "pyproject.toml")
_NO_PROJECT_CONFIG_DETAIL = (
    "no project Ruff configuration found (checked .ruff.toml, ruff.toml, and [tool.ruff] in pyproject.toml)"
)
_AUTO_PROJECT_CONFIG = object()
_PRUNE_COMMAND = "python -m lu_machinery.lint.ruff_ratchet --write-baseline"
_INSTALL_HINT = "uv sync --locked --no-build --only-group lint"
_VERSION_RE = re.compile(r"^ruff\s+(\S+)")
_PIN_RE = re.compile(r"^RUFF_VERSION=(.+)$")
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
_HEX_CHARS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class RuleProfile:
    """Ruff rule selection and ignores for one target class."""

    name: str
    select: str
    ignore: str


PROD_PROFILE = RuleProfile(
    name="production",
    select="DTZ,BLE,PLE,PLW,ASYNC,S",
    ignore="PLW0603,S105,S106,S107,S311,S603,S606,S607",
)

TEST_PROFILE = RuleProfile(
    name="tests",
    select="F,E,W,UP,B,SIM,RUF,DTZ,BLE,PLE,PLW,PT,ASYNC,S",
    ignore=(
        "RUF001,RUF002,RUF003,E402,E501,E741,F841,SIM117,"
        "PLW0603,PT001,PT006,PT007,PT018,PT019,PT028,"
        "S101,S105,S106,S107,S108,S311,S603,S606,S607"
    ),
)


@dataclass(frozen=True, order=True)
class RuffFinding:
    """One frozen Ruff violation. Line number is absent for shift stability."""

    path: str
    code: str
    scope: str
    line_fingerprint: str
    occurrence: int

    @property
    def identity(self) -> tuple[str, str, str, str, int]:
        return (self.path, self.code, self.scope, self.line_fingerprint, self.occurrence)


def _profile_for_target(target: str) -> RuleProfile:
    normalized = target.replace("\\", "/").strip("/")
    if normalized == "tests" or normalized.startswith("tests/"):
        return TEST_PROFILE
    return PROD_PROFILE


def _normalize_line_fingerprint(line: str) -> str:
    collapsed = " ".join(line.strip().split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def _scope_spans(source: str, filename: str) -> list[tuple[int, int, int, str]]:
    """Return ``(start_line, end_line, depth, qualname)`` spans for all classes/functions."""

    tree = ast.parse(source, filename=filename)
    spans: list[tuple[int, int, int, str]] = []

    def walk(node: ast.AST, stack: list[str], depth: int) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = ".".join((*stack, child.name))
                start = min((child.lineno, *(dec.lineno for dec in child.decorator_list)))
                end = child.end_lineno if child.end_lineno is not None else child.lineno
                spans.append((start, end, depth, qual))
                walk(child, [*stack, child.name], depth + 1)
            elif not isinstance(child, ast.expr):  # definitions are statements; expressions hold none
                walk(child, stack, depth)

    walk(tree, [], 1)
    return spans


def _enclosing_scope(spans: Sequence[tuple[int, int, int, str]], row: int) -> str:
    best: tuple[int, int, str] | None = None
    for start, end, depth, qual in spans:
        if start <= row <= end:
            candidate = (depth, -(end - start), qual)
            if best is None or candidate > best:
                best = candidate
    return best[2] if best is not None else "<module>"


def _read_pinned_ruff_version(root: Path) -> tuple[str | None, str | None]:
    """Return ``(pinned_version, error)`` from ``<root>/.github/workflows/pins.txt``."""

    pins = root / PINS_PATH
    if not pins.is_file():
        return None, None
    try:
        lines = pins.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        return None, f"{PINS_PATH.as_posix()}: cannot read: {exc}"
    matches: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PIN_RE.match(stripped)
        if match is not None:
            value = match.group(1).strip().strip('"').strip("'")
            matches.append(value)
    if not matches:
        return None, None
    if len(matches) > 1 or not matches[0]:
        return None, f"{PINS_PATH.as_posix()}: invalid or duplicate RUFF_VERSION pin"
    return matches[0], None


def resolve_ruff_bin(explicit: Path | None = None) -> tuple[Path | None, str | None]:
    """Locate Ruff: --ruff-bin, RUFF_BIN env, sibling of sys.executable, then PATH."""

    if explicit is not None:
        candidate = explicit
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            return None, f"ruff binary is not executable: {candidate}; run `{_INSTALL_HINT}`"
        return candidate.absolute(), None

    env_bin = os.environ.get("RUFF_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            return None, f"RUFF_BIN is not executable: {candidate}; run `{_INSTALL_HINT}`"
        return candidate.absolute(), None

    exe_name = "ruff.exe" if os.name == "nt" else "ruff"
    sibling = Path(sys.executable).parent / exe_name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling.absolute(), None

    which = shutil.which("ruff")
    if which is not None:
        return Path(which).absolute(), None

    return None, f"ruff binary not found; pass --ruff-bin, set RUFF_BIN, or run `{_INSTALL_HINT}`"


def detect_ruff_version(ruff_bin: Path) -> tuple[str | None, str | None]:
    """Return ``(version, error)`` from ``<ruff_bin> --version``."""

    try:
        # Validated executable path, fixed argv list, shell=False (default), bounded timeout.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [str(ruff_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"failed to run {ruff_bin} --version: {exc}; run `{_INSTALL_HINT}`"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return None, f"{ruff_bin} --version exited {result.returncode}: {detail}; run `{_INSTALL_HINT}`"
    match = _VERSION_RE.match(result.stdout.strip())
    if match is None:
        return None, f"unrecognized ruff version output from {ruff_bin}: {result.stdout.strip()!r}"
    return match.group(1), None


def check_ruff_version(root: Path, ruff_bin: Path) -> tuple[str | None, str | None]:
    """Verify Ruff runs and matches ``RUFF_VERSION`` in ``pins.txt`` when present."""

    version, error = detect_ruff_version(ruff_bin)
    if error is not None or version is None:
        return None, error or "ruff version unavailable"
    pinned, pin_error = _read_pinned_ruff_version(root)
    if pin_error is not None:
        return None, pin_error
    if pinned is not None and version != pinned:
        return (
            None,
            f"ruff version mismatch: {ruff_bin} reports {version}, "
            f"but {PINS_PATH.as_posix()} pins RUFF_VERSION={pinned}; run `{_INSTALL_HINT}`",
        )
    return version, None


def _validate_project_config_file(path: Path, *, require_ruff_table: bool) -> str | None:
    """Validate that ``path`` is a readable TOML file (with ``[tool.ruff]`` for pyproject.toml)."""

    try:
        stat_res = os.stat(path)
    except FileNotFoundError:
        if path.is_symlink():
            return f"{path}: project Ruff config is a broken symlink"
        return f"{path}: project Ruff config does not exist"
    except OSError as exc:
        return f"{path}: cannot read project Ruff config: {exc}"
    if not stat.S_ISREG(stat_res.st_mode):
        return f"{path}: project Ruff config is not a regular file"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except UnicodeError as exc:
        return f"{path}: project Ruff config is not valid UTF-8: {exc}"
    except OSError as exc:
        return f"{path}: cannot read project Ruff config: {exc}"
    except tomllib.TOMLDecodeError as exc:
        return f"{path}: invalid TOML in project Ruff config: {exc}"
    if require_ruff_table:
        tools = data.get("tool")
        if tools is not None and not isinstance(tools, dict):
            return f"{path}: [tool] in project Ruff config must be a table"
        ruff_table = tools.get("ruff") if isinstance(tools, dict) else None
        if ruff_table is None:
            return f"{path}: pyproject.toml has no [tool.ruff] table"
        if not isinstance(ruff_table, dict):
            return f"{path}: [tool.ruff] in project Ruff config must be a table"
    return None


def resolve_project_config(
    root: Path,
    project_config: bool | Path | None = True,
) -> tuple[Path | None, str | None]:
    """Resolve and validate the checked repository's Ruff configuration file."""

    if project_config is None or project_config is False:
        return None, None
    root_resolved = root.resolve()
    if isinstance(project_config, Path):
        if not str(project_config).strip():
            return None, "project Ruff config path must not be empty"
        raw_candidate = project_config if project_config.is_absolute() else root_resolved / project_config
        candidate = Path(os.path.normpath(raw_candidate.absolute()))
        error = _validate_project_config_file(candidate, require_ruff_table=candidate.name == "pyproject.toml")
        return (None, error) if error is not None else (candidate, None)

    for name in _PROJECT_CONFIG_CANDIDATES:
        candidate = root_resolved / name
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return None, f"{candidate}: cannot read project Ruff config: {exc}"
        is_pyproject = name == "pyproject.toml"
        error = _validate_project_config_file(candidate, require_ruff_table=is_pyproject)
        if error is None:
            return candidate, None
        if is_pyproject and error == f"{candidate}: pyproject.toml has no [tool.ruff] table":
            return None, f"{root_resolved}: {_NO_PROJECT_CONFIG_DETAIL}"
        return None, error

    return None, f"{root_resolved}: {_NO_PROJECT_CONFIG_DETAIL}"


def ruff_command(
    ruff_bin: Path,
    target: str,
    profile: RuleProfile | None = None,
    *,
    config_path: Path | None = None,
) -> list[str]:
    """Build the cache-free Ruff invocation for one target."""

    if config_path is not None:
        return [
            str(ruff_bin),
            "check",
            "--no-cache",
            "--no-fix",
            "--no-fix-only",
            "--config",
            str(config_path),
            "--output-format",
            "json",
            target,
        ]
    if profile is None:
        raise ValueError("profile is required when config_path is not set")
    return [
        str(ruff_bin),
        "check",
        "--no-cache",
        "--isolated",
        "--target-version",
        "py314",
        "--select",
        profile.select,
        "--ignore",
        profile.ignore,
        "--output-format",
        "json",
        target,
    ]


def _relative_posix(root_resolved: Path, raw_filename: str) -> str | None:
    path = Path(raw_filename)
    resolved = path.resolve() if path.is_absolute() else (root_resolved / path).resolve()
    try:
        rel = resolved.relative_to(root_resolved).as_posix()
    except ValueError:
        return None
    if not rel or rel.startswith(("/", "../")) or rel == "..":
        return None
    return rel


def _resolve_targets(
    root: Path,
    targets: Sequence[str] | None,
    *,
    project_config: bool = False,
) -> tuple[list[str], list[str]]:
    if targets:
        normalized: list[str] = []
        fatal: list[str] = []
        root_resolved = root.resolve()
        for raw in targets:
            path = Path(raw)
            if path.is_absolute() or ".." in path.parts:
                fatal.append(f"{raw}: target must be relative to {root}")
                continue
            rel = path.as_posix().rstrip("/")
            target_path = (root_resolved / rel).resolve()
            try:
                target_path.relative_to(root_resolved)
            except ValueError:
                fatal.append(f"{raw}: target escapes {root}")
                continue
            if not target_path.exists():
                fatal.append(f"{rel}: target does not exist under {root}")
                continue
            normalized.append(rel)
        return normalized, fatal
    if project_config:
        return ["."], []
    defaults = [name for name in _DEFAULT_TARGET_CANDIDATES if (root / name).is_dir()]
    if not defaults:
        return [], [f"no default target directories ({', '.join(_DEFAULT_TARGET_CANDIDATES)}) found under {root}"]
    return defaults, []


def _covers(path: str, target: str) -> bool:
    normalized = target.replace("\\", "/").strip("/")
    if normalized in ("", "."):
        return True
    return path == normalized or path.startswith(normalized + "/")


def _in_scope(path: str, targets: Sequence[str]) -> bool:
    return any(_covers(path, target) for target in targets)


def _parse_ruff_json(
    stdout: str,
    root_resolved: Path,
    file_cache: dict[str, tuple[list[str], list[tuple[int, int, int, str]]]],
) -> tuple[list[tuple[str, str, str, str, int, int]], list[str]]:
    """Parse Ruff JSON output into raw tuples ``(path, code, scope, line_fp, row, col)``."""

    try:
        payload = json_depth.loads(stdout, max_depth=128)
    except (json.JSONDecodeError, ValueError) as exc:
        return [], [f"ruff JSON output was not parseable: {exc}"]
    if not isinstance(payload, list):
        return [], ["ruff JSON output must be a list"]

    raw_rows: list[tuple[str, str, str, str, int, int]] = []
    fatal: list[str] = []
    for item in payload:
        if not isinstance(item, dict):
            fatal.append("ruff JSON diagnostic is not an object")
            continue
        code = item.get("code")
        filename = item.get("filename")
        location = item.get("location")
        if not isinstance(code, str) or not code:
            message = item.get("message", "syntax or parser error")
            where = filename if isinstance(filename, str) else "<unknown>"
            fatal.append(f"{where}: ruff reported uncoded diagnostic: {message}")
            continue
        if not isinstance(filename, str) or not filename:
            fatal.append(f"ruff diagnostic {code} missing filename")
            continue
        if item.get("cell") is not None or filename.endswith(".ipynb"):
            fatal.append(
                f"{filename}: notebook (.ipynb) diagnostics are not supported by ruff_ratchet; "
                "exclude *.ipynb in your Ruff config or pass --targets"
            )
            continue
        if not isinstance(location, dict):
            fatal.append(f"{filename}: ruff diagnostic {code} missing location")
            continue
        row = location.get("row")
        col = location.get("column")
        if (
            not isinstance(row, int)
            or isinstance(row, bool)
            or row < 1
            or not isinstance(col, int)
            or isinstance(col, bool)
            or col < 1
        ):
            fatal.append(f"{filename}: ruff diagnostic {code} has invalid location {location!r}")
            continue
        rel = _relative_posix(root_resolved, filename)
        if rel is None:
            fatal.append(f"{filename}: ruff diagnostic path is outside {root_resolved}")
            continue
        cached = file_cache.get(rel)
        if cached is None:
            source_path = root_resolved / rel
            try:
                source = source_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                fatal.append(f"{rel}: cannot read source for fingerprinting: {exc}")
                continue
            try:
                spans = _scope_spans(source, rel)
            except (SyntaxError, RecursionError) as exc:
                fatal.append(f"{rel}: cannot parse AST for scope: {exc}")
                continue
            cached = (_LINE_BREAK_RE.split(source), spans)
            file_cache[rel] = cached
        lines, spans = cached
        if row > len(lines):
            fatal.append(f"{rel}:{row}: ruff reported row beyond end of file ({len(lines)} lines)")
            continue
        scope = _enclosing_scope(spans, row)
        line_fp = _normalize_line_fingerprint(lines[row - 1])
        raw_rows.append((rel, code, scope, line_fp, row, col))
    return raw_rows, fatal


def _local_rows(root_resolved: Path, target: str) -> tuple[list[tuple[str, str, str, str, int, int]], list[str]]:
    """Run the local rules on one production target; rows have the shape of ``_parse_ruff_json``."""

    path = root_resolved / target
    rows: list[tuple[str, str, str, str, int, int]] = []
    fatal: list[str] = []
    for file in sorted(path.rglob("*.py")) if path.is_dir() else [path]:
        rel = file.relative_to(root_resolved).as_posix()
        try:
            source = file.read_text(encoding="utf-8")
            sites = unchecked_membership(source, rel)
            spans = _scope_spans(source, rel) if sites else []
        except (OSError, SyntaxError, ValueError, RecursionError) as exc:
            fatal.append(f"{rel}: local rules cannot read source: {exc}")
            continue
        lines = _LINE_BREAK_RE.split(source)
        for row, col in sites:
            fingerprint = _normalize_line_fingerprint(f"LU001 {lines[row - 1]}")  # one bare digest looks like a token
            rows.append((rel, "LU001", _enclosing_scope(spans, row), fingerprint, row, col))
    return rows, fatal


def _assign_occurrences(
    raw_rows: Sequence[tuple[str, str, str, str, int, int]],
) -> list[RuffFinding]:
    ordered = sorted(raw_rows, key=lambda item: (item[0], item[4], item[5], item[1], item[2], item[3]))
    counts: Counter[tuple[str, str, str, str]] = Counter()
    findings: list[RuffFinding] = []
    for rel, code, scope, line_fp, _row, _col in ordered:
        key = (rel, code, scope, line_fp)
        occurrence = counts[key]
        counts[key] += 1
        findings.append(RuffFinding(rel, code, scope, line_fp, occurrence))
    return sorted(findings)


def collect(
    root: Path,
    ruff_bin: Path,
    targets: Sequence[str] | None = None,
    *,
    project_config: bool | Path | None = False,
) -> tuple[list[RuffFinding], list[str]]:
    """Run Ruff on the selected targets and return normalized findings and fatal errors."""

    config_path, config_error = resolve_project_config(root, project_config)
    if config_error is not None:
        return [], [config_error]

    resolved_targets, fatal = _resolve_targets(root, targets, project_config=config_path is not None)
    if fatal:
        return [], fatal

    root_resolved = root.resolve()
    file_cache: dict[str, tuple[list[str], list[tuple[int, int, int, str]]]] = {}
    all_raw: list[tuple[str, str, str, str, int, int]] = []
    for target in resolved_targets:
        if config_path is not None:
            command = ruff_command(ruff_bin, target, config_path=config_path)
            run_local_rules = False
        else:
            profile = _profile_for_target(target)
            command = ruff_command(ruff_bin, target, profile)
            run_local_rules = profile is PROD_PROFILE
        try:
            # Validated executable path, fixed Ruff argv list, shell=False (default), bounded timeout.
            result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                command,
                cwd=root_resolved,
                capture_output=True,
                text=True,
                timeout=RUFF_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return [], [f"ruff timed out after {RUFF_TIMEOUT_SECONDS}s on {target}"]
        except (OSError, subprocess.SubprocessError) as exc:
            return [], [f"ruff failed to run on {target}: {exc}"]
        if result.returncode not in (0, 1):
            detail = (result.stderr or result.stdout).strip()
            return [], [f"ruff failed on {target} ({result.returncode}): {detail}"]
        if result.stderr.strip():
            return [], [f"ruff emitted stderr on {target}: {result.stderr.strip()}"]
        raw_rows, parse_fatal = _parse_ruff_json(result.stdout, root_resolved, file_cache)
        if parse_fatal:
            return [], parse_fatal
        all_raw.extend(raw_rows)
        if run_local_rules:
            local_rows, local_fatal = _local_rows(root_resolved, target)
            if local_fatal:
                return [], local_fatal
            all_raw.extend(local_rows)

    return _assign_occurrences(all_raw), []


def _entries_from_rows(rows: object, where: str) -> list[RuffFinding]:
    if not isinstance(rows, list):
        raise ValueError(f"{where}: entries must be a list")
    entries: list[RuffFinding] = []
    seen: set[RuffFinding] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{where}: an entry is not an object")
        path = row.get("path")
        code = row.get("code")
        scope = row.get("scope")
        line_fingerprint = row.get("line_fingerprint")
        occurrence = row.get("occurrence")
        path_ok = (
            isinstance(path, str)
            and bool(path)
            and not path.startswith(("/", "\\"))
            and "\\" not in path
            and ".." not in Path(path).parts
            and "\n" not in path
            and "\r" not in path
        )
        code_ok = isinstance(code, str) and bool(code) and not any(ch.isspace() for ch in code)
        scope_ok = isinstance(scope, str) and bool(scope) and "\n" not in scope and "\r" not in scope
        fp_ok = (
            isinstance(line_fingerprint, str)
            and len(line_fingerprint) == 64
            and all(ch in _HEX_CHARS for ch in line_fingerprint)
        )
        if not (
            path_ok
            and code_ok
            and scope_ok
            and fp_ok
            and isinstance(occurrence, int)
            and not isinstance(occurrence, bool)
            and occurrence >= 0
        ):
            raise ValueError(
                f"{where}: an entry needs path, code, scope, 64-hex line_fingerprint, and non-negative int occurrence"
            )
        finding = RuffFinding(
            str(path),
            str(code),
            str(scope),
            str(line_fingerprint),
            occurrence,
        )
        if finding in seen:
            raise ValueError(
                f"{where}: duplicate entry {path} {code} {scope} {line_fingerprint} occurrence {occurrence}"
            )
        seen.add(finding)
        entries.append(finding)
    return entries


def _frozen_local_rules(payload: dict[str, object], where: str) -> frozenset[str]:
    rules = payload.get("local_rules", [])
    if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
        raise ValueError(f"{where}: local_rules must be a list of strings")
    return frozenset(rules)


def _load_baseline(path: Path) -> tuple[str | None, list[RuffFinding], frozenset[str]]:
    payload = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ValueError(f"{path}: schema must be {SCHEMA}")
    entries = _entries_from_rows(payload.get("entries"), str(path))
    frozen = _frozen_local_rules(payload, str(path))
    if "ruff" in payload:
        recorded = payload["ruff"]
        if not isinstance(recorded, str) or not recorded.strip():
            raise ValueError(f"{path}: ruff version must be a non-empty string")
        return recorded, entries, frozen
    return None, entries, frozen


def load_entries(path: Path) -> list[RuffFinding]:
    """Load baseline entries from JSON."""

    return _load_baseline(path)[1]


def write_baseline(
    path: Path,
    entries: Sequence[RuffFinding],
    *,
    ruff_version: str,
    local_rules: Iterable[str] | None = None,
) -> None:
    """Replace the baseline atomically: a failed write leaves the old file intact."""

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": SCHEMA,
        "ruff": ruff_version,
        "local_rules": sorted(LOCAL_RULES if local_rules is None else local_rules),
        "entries": [
            {
                "path": item.path,
                "code": item.code,
                "scope": item.scope,
                "line_fingerprint": item.line_fingerprint,
                "occurrence": item.occurrence,
            }
            for item in sorted(entries)
        ],
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _format_stale(item: RuffFinding, *, prune_command: str = _PRUNE_COMMAND) -> str:
    return (
        f"{item.path}: stale baseline {item.code} in {item.scope} occurrence {item.occurrence} "
        f"({item.line_fingerprint}); run {prune_command}"
    )


def _version_mismatch_message(baseline: Path, recorded: str, version: str) -> str:
    return (
        f"{baseline}: baseline records ruff {recorded}, "
        f"installed is {version}: not a comparable analysis; run `{_INSTALL_HINT}`"
    )


def compare(
    current: Iterable[RuffFinding],
    baseline: Iterable[RuffFinding],
    *,
    prune_command: str = _PRUNE_COMMAND,
) -> list[str]:
    """A census site absent from the baseline is new; a baseline row absent from census is stale."""

    current_set = set(current)
    baseline_set = set(baseline)
    violations = [
        f"{item.path}: new {item.code} in {item.scope} occurrence {item.occurrence} ({item.line_fingerprint})"
        + (f": {LOCAL_RULES[item.code]}" if item.code in LOCAL_RULES else "")
        for item in sorted(current_set - baseline_set)
    ]
    violations.extend(_format_stale(item, prune_command=prune_command) for item in sorted(baseline_set - current_set))
    return violations


def _git_show(root: Path, ref: str, rel: str) -> bytes | None:
    result = subprocess.run(
        ["git", "show", f"{ref}:{rel}"],
        cwd=root,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _baseline_at(root: Path, ref: str, rel: str) -> tuple[list[RuffFinding], frozenset[str]] | None:
    """The baseline rows at ``ref`` and the local rules it had frozen."""

    raw = _git_show(root, ref, rel)
    if raw is None:
        return None
    payload = json_depth.loads(raw, max_depth=512)
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ValueError(f"{ref}:{rel}: schema must be {SCHEMA}")
    where = f"{ref}:{rel}"
    return _entries_from_rows(payload.get("entries"), where), _frozen_local_rules(payload, where)


def _first_freeze(
    root: Path,
    baseline: Path,
    frozen: frozenset[str],
    *,
    local_rules: Iterable[str] | None = None,
) -> set[str]:
    """Local rules that may still add rows: ``origin/main`` has not frozen them, or without one this baseline."""

    active = set(LOCAL_RULES) if local_rules is None else set(local_rules)
    if not active:
        return set()
    path, base = baseline.resolve(), root.resolve()
    if (root / ".git").exists() and path.is_relative_to(base):
        landed = _baseline_at(root, "origin/main", path.relative_to(base).as_posix())
        if landed is not None:
            frozen = landed[1]
    return active - frozen


def _counts(entries: Iterable[RuffFinding]) -> Counter[tuple[str, str, str, str, int]]:
    return Counter(item.identity for item in entries)


def _is_subset(current: Sequence[RuffFinding], previous: Sequence[RuffFinding]) -> bool:
    current_counts = _counts(current)
    previous_counts = _counts(previous)
    return all(count <= previous_counts[key] for key, count in current_counts.items())


def shrink_violations(
    root: Path,
    baseline: Path,
    entries: Sequence[RuffFinding],
    *,
    local_rules: Iterable[str] | None = None,
) -> list[str]:
    """Reject growth against ``HEAD``, ``HEAD^``, and ``origin/main`` once landed on ``origin/main``."""

    if not (root / ".git").exists():
        return []
    try:
        rel = baseline.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return []
    try:
        origin_baseline = _baseline_at(root, "origin/main", rel)
    except (json.JSONDecodeError, ValueError, subprocess.SubprocessError) as exc:
        return [f"{rel}: baseline at origin/main is unreadable: {exc}"]
    if origin_baseline is None:
        return []
    active = set(LOCAL_RULES) if local_rules is None else set(local_rules)
    violations: list[str] = []
    for ref in _SHRINK_REFS:
        try:
            previous = origin_baseline if ref == "origin/main" else _baseline_at(root, ref, rel)
        except (json.JSONDecodeError, ValueError, subprocess.SubprocessError) as exc:
            return [f"{rel}: baseline at {ref} is unreadable: {exc}"]
        if previous is None:
            continue
        rows, frozen = previous
        first_freeze = active - (frozen & origin_baseline[1])
        if not _is_subset([entry for entry in entries if entry.code not in first_freeze], rows):
            violations.append(f"{rel}: baseline may only shrink; freeze/growth differs from {ref}")
    return violations


def _missing_default_targets(root: Path, entries: Sequence[RuffFinding]) -> list[str]:
    return [
        target
        for target in _DEFAULT_TARGET_CANDIDATES
        if not (root / target).is_dir() and any(_covers(entry.path, target) for entry in entries)
    ]


def evaluate(
    root: Path,
    baseline: Path,
    *,
    ruff_bin: Path | None = None,
    targets: Sequence[str] | None = None,
    project_config: bool | Path | None = False,
) -> list[str]:
    """Return violation strings. An empty list is a pass."""

    resolved_bin, bin_error = resolve_ruff_bin(ruff_bin)
    if bin_error is not None or resolved_bin is None:
        return [bin_error or "ruff binary not found"]
    version, version_error = check_ruff_version(root, resolved_bin)
    if version_error is not None or version is None:
        return [version_error or "ruff version check failed"]
    config_path, config_error = resolve_project_config(root, project_config)
    if config_error is not None:
        return [config_error]
    active_local_rules: frozenset[str] = frozenset() if config_path is not None else frozenset(LOCAL_RULES)
    recorded, entries, frozen = _load_baseline(baseline)
    if recorded is not None and recorded != version:
        return [_version_mismatch_message(baseline, recorded, version)]
    resolved_targets, target_fatal = _resolve_targets(root, targets, project_config=config_path is not None)
    if target_fatal:
        return target_fatal
    if not targets and config_path is None:
        missing_targets = _missing_default_targets(root, entries)
        if missing_targets:
            return [f"missing default target directory with baseline entries: {', '.join(missing_targets)}"]
    current, fatal = collect(root, resolved_bin, targets=resolved_targets, project_config=config_path)
    if fatal:
        return fatal
    baseline_scope = [entry for entry in entries if _in_scope(entry.path, resolved_targets)] if targets else entries
    prune_hint = "the same command with --write-baseline" if config_path is not None else _PRUNE_COMMAND
    violations = compare(current, baseline_scope, prune_command=prune_hint)
    if unnamed := sorted(active_local_rules - frozen):
        violations.append(f"{baseline}: local_rules must name {', '.join(unnamed)}; run {_PRUNE_COMMAND}")
    violations.extend(shrink_violations(root, baseline, entries, local_rules=active_local_rules))
    return violations


def prune_baseline(
    root: Path,
    baseline: Path,
    *,
    ruff_bin: Path | None = None,
    allow_initial_write: bool = False,
    targets: Sequence[str] | None = None,
    project_config: bool | Path | None = False,
) -> tuple[int, list[str]]:
    """Write an initial baseline (with ``allow_initial_write``) or prune stale rows atomically."""

    resolved_bin, bin_error = resolve_ruff_bin(ruff_bin)
    if bin_error is not None or resolved_bin is None:
        return 0, [bin_error or "ruff binary not found"]
    version, version_error = check_ruff_version(root, resolved_bin)
    if version_error is not None or version is None:
        return 0, [version_error or "ruff version check failed"]
    config_path, config_error = resolve_project_config(root, project_config)
    if config_error is not None:
        return 0, [config_error]
    if targets and config_path is None:
        return 0, ["--write-baseline analyses the full target set; --targets would prune on a partial census"]
    active_local_rules: frozenset[str] = frozenset() if config_path is not None else frozenset(LOCAL_RULES)
    resolved_targets, target_fatal = _resolve_targets(root, targets, project_config=config_path is not None)
    if target_fatal:
        return 0, target_fatal

    if not baseline.exists():
        if not allow_initial_write:
            return 0, [f"{baseline}: baseline does not exist; pass --allow-initial-write to create it"]
        current, fatal = collect(root, resolved_bin, targets=resolved_targets, project_config=config_path)
        if fatal:
            return 0, fatal
        refused = shrink_violations(root, baseline, current, local_rules=active_local_rules)
        if refused:
            return 0, refused
        write_baseline(baseline, current, ruff_version=version, local_rules=active_local_rules)
        return len(current), []

    recorded, entries, frozen = _load_baseline(baseline)
    if recorded is not None and recorded != version:
        return 0, [_version_mismatch_message(baseline, recorded, version)]
    if config_path is None:
        missing_targets = _missing_default_targets(root, entries)
        if missing_targets:
            return 0, [f"missing default target directory with baseline entries: {', '.join(missing_targets)}"]
    elif targets:
        outside = sorted({entry.path for entry in entries if not _in_scope(entry.path, resolved_targets)})
        if outside:
            detail = (
                f"{baseline}: --write-baseline with --targets cannot prune while baseline has out-of-scope entries "
                f"(e.g. {outside[0]})"
            )
            return 0, [detail]
    current, fatal = collect(root, resolved_bin, targets=resolved_targets, project_config=config_path)
    if fatal:
        return 0, fatal
    first_freeze = _first_freeze(root, baseline, frozen, local_rules=active_local_rules)
    new_items = sorted(item for item in set(current) - set(entries) if item.code not in first_freeze)
    if new_items:
        return 0, [
            f"{item.path}: new {item.code} in {item.scope} occurrence {item.occurrence} ({item.line_fingerprint})"
            for item in new_items
        ]
    refused = shrink_violations(root, baseline, current, local_rules=active_local_rules)
    if refused:
        return 0, refused
    removed = len(set(entries) - set(current))
    if set(entries) != set(current) or active_local_rules - frozen:
        write_baseline(baseline, current, ruff_version=version, local_rules=active_local_rules)
    return removed, []


def _default_root() -> Path:
    cwd = Path.cwd().resolve()
    if (cwd / "pyproject.toml").is_file() and (
        (cwd / "lu_machinery").is_dir() or (cwd / "tests").is_dir()
    ):
        return cwd
    return Path(__file__).resolve().parents[2]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Shrink-only Ruff bug-oriented ratchet for lu_machinery/ and tests/.\n"
            "Uses pinned Ruff with line-number-free (path, code, scope, line_fingerprint, occurrence) "
            "identities so unrelated line shifts never churn the baseline."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.lint.ruff_ratchet\n"
            "  .venv/bin/python -m lu_machinery.lint.ruff_ratchet --ruff-bin /path/to/ruff\n"
            "  .venv/bin/python -m lu_machinery.lint.ruff_ratchet --write-baseline\n"
            "  .venv/bin/python -m lu_machinery.lint.ruff_ratchet --project-config --baseline lint/ruff_baseline.json\n"
            "\n"
            "Exit codes:\n"
            "  0  census matches the baseline, or baseline written/pruned\n"
            "  1  new violation, stale row, version mismatch, growth, refused write, or Ruff error\n"
        ),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help=(
            "Repository root to scan (default: cwd with --project-config, or cwd if it contains "
            "pyproject.toml and lu_machinery/ or tests/)."
        ),
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Baseline JSON (default: <root>/lu_machinery/lint/ruff_baseline.json).",
    )
    parser.add_argument(
        "--ruff-bin",
        type=Path,
        default=None,
        help="Path to the pinned Ruff executable (default: RUFF_BIN, sibling of sys.executable, then PATH).",
    )
    parser.add_argument(
        "--targets",
        nargs="+",
        default=None,
        help=(
            "Relative target directories or files to scan "
            "(default: '.' with --project-config, else existing of lu_machinery, tests)."
        ),
    )
    parser.add_argument(
        "--project-config",
        nargs="?",
        const=_AUTO_PROJECT_CONFIG,
        default=None,
        metavar="PATH",
        help=(
            "Use the checked repository's own Ruff configuration instead of the built-in rules "
            "(discovers .ruff.toml, ruff.toml, or [tool.ruff] in pyproject.toml under --root, "
            "or uses PATH when given; applies that single config to all targets without reading "
            "nested Ruff configs, disables auto-fix, and requires zero Ruff stderr warnings)."
        ),
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Prune resolved rows from an existing baseline atomically; refuses to write on any new violation.",
    )
    parser.add_argument(
        "--allow-initial-write",
        action="store_true",
        help="Allow --write-baseline to create a missing baseline from scratch (initial freeze or tests).",
    )
    args = parser.parse_args(argv)
    use_project_config = args.project_config is not None
    if args.write_baseline and args.targets and not use_project_config:
        parser.error("--write-baseline analyses the full target set; --targets would prune on a partial census")
    if args.allow_initial_write and not args.write_baseline:
        parser.error("--allow-initial-write requires --write-baseline")
    if args.project_config is None:
        project_config: bool | Path = False
    elif args.project_config is _AUTO_PROJECT_CONFIG:
        project_config = True
    else:
        raw_config = str(args.project_config)
        if not raw_config.strip():
            print("ruff ratchet could not run: project Ruff config path must not be empty", file=sys.stderr)
            return 1
        project_config = Path(raw_config)
    try:
        root = (
            args.root
            if args.root is not None
            else (Path.cwd().resolve() if use_project_config else _default_root())
        ).resolve()
        baseline = args.baseline if args.baseline is not None else root / BASELINE_PATH
        if not baseline.is_absolute():
            baseline = root / baseline
        if args.write_baseline:
            existed = baseline.exists()
            count, refusals = prune_baseline(
                root,
                baseline,
                ruff_bin=args.ruff_bin,
                allow_initial_write=args.allow_initial_write,
                targets=args.targets,
                project_config=project_config,
            )
            if refusals:
                print("baseline not written:\n" + "\n".join(refusals), file=sys.stderr)
                return 1
            if existed:
                print(f"Removed {count} stale ruff ratchet entries from {baseline}")
            else:
                print(f"Wrote {count} ruff ratchet entries to {baseline}")
            return 0
        violations = evaluate(
            root,
            baseline,
            ruff_bin=args.ruff_bin,
            targets=args.targets,
            project_config=project_config,
        )
        total = 0 if violations else len(load_entries(baseline))
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        print(f"ruff ratchet could not run: {exc}", file=sys.stderr)
        return 1
    if violations:
        print("\n".join(violations), file=sys.stderr)
        return 1
    print(f"OK: ruff ratchet matches the baseline ({total} frozen)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
