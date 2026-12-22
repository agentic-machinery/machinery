#!/usr/bin/env python3
"""Audit unreachable / dead modules, shell scripts, and unreferenced packaged configs.

Checks EVERY module in lu_machinery/ against:
  1. Python AST imports (import / from ... import / relative imports) across lu_machinery/, tests/,
     agents_extensions/, .githooks/, packaging/, drill/
  2. String/CLI references (python -m <mod>, importlib, shell calls, systemd units, GitHub workflows,
     agents_extensions/ skills/rules/hooks, pyproject.toml, MANIFEST.in, docs/)
  3. Shell script references across the whole repo

Separates findings into:
  - zero_ref_modules: no production importer, no CLI/shell/systemd/CI/skill reference, AND no test reference
  - test_only_modules: imported/referenced ONLY in tests/ (zero production/CLI/CI/systemd/skill callers)
  - zero_ref_shell: shell scripts with zero references across repo (excluding top-level start-*.sh entrypoints unless checked)
  - unused_configs: files in lu_machinery/config/ with zero references outside config_layer/tests

Usage:
  .venv/bin/python docs/refactor-neon/scripts/audit_dead_code.py --json-out /tmp/dead_code.json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from collections import defaultdict
from pathlib import Path

EXCLUDED_MODULE_PREFIXES = (
    "lu_machinery/review/planted_defects/",
    "lu_machinery/review/seeds/",
)

# Directories searched for production/operational references (non-test).
PROD_TEXT_DIRS = (
    "lu_machinery",
    "agents_extensions",
    "packaging",
    ".github",
    ".githooks",
    "drill",
)
PROD_ROOT_FILES = ("pyproject.toml", "MANIFEST.in", "package.json", ".pre-commit-config.yaml")


def _module_name(rel: str) -> str:
    if rel.endswith("/__init__.py"):
        return rel[: -len("/__init__.py")].replace("/", ".")
    if rel.endswith(".py"):
        return rel[:-3].replace("/", ".")
    return rel


def _resolve_relative(cur_mod: str, is_pkg: bool, level: int, target: str | None) -> str | None:
    parts = cur_mod.split(".")
    pkg_parts = parts if is_pkg else parts[:-1]
    if level > len(pkg_parts):
        return None
    base = pkg_parts[: len(pkg_parts) - (level - 1)]
    if target:
        base.extend(target.split("."))
    return ".".join(base)


def collect_py_imports(path: Path, rel: str) -> set[str]:
    """Return candidate fully-qualified module names imported by path."""
    imports: set[str] = set()
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel)
    except SyntaxError:
        return imports

    cur_mod = _module_name(rel)
    is_pkg = rel.endswith("/__init__.py")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = _resolve_relative(cur_mod, is_pkg, node.level, node.module)
                if base:
                    imports.add(base)
                    for alias in node.names:
                        if alias.name != "*":
                            imports.add(f"{base}.{alias.name}")
            elif node.module:
                imports.add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        imports.add(f"{node.module}.{alias.name}")
    return imports


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit dead / unreachable modules, scripts, and configs.")
    parser.add_argument("--repo-root", default=".", help="Repository root")
    parser.add_argument("--json-out", help="Optional JSON output path")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()

    # 1. Discover all lu_machinery Python modules (excluding __init__.py and __main__.py which are structural).
    py_modules: dict[str, dict[str, object]] = {}
    all_lu_py: list[tuple[Path, str]] = []
    for p in sorted((repo_root / "lu_machinery").rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(repo_root).as_posix()
        if any(rel.startswith(pref) for pref in EXCLUDED_MODULE_PREFIXES):
            continue
        all_lu_py.append((p, rel))
        if p.name in {"__init__.py", "__main__.py"}:
            continue
        mod = _module_name(rel)
        lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
        has_main = 'if __name__ == "__main__"' in p.read_text(encoding="utf-8", errors="replace") or (
            "if __name__ == '__main__'" in p.read_text(encoding="utf-8", errors="replace")
        )
        py_modules[mod] = {"file": rel, "module": mod, "lines": lines, "has_main": has_main}

    # 2. Build AST import graphs for production vs tests.
    prod_importers: dict[str, set[str]] = defaultdict(set)
    test_importers: dict[str, set[str]] = defaultdict(set)

    # Scan production python files
    prod_py_files: list[tuple[Path, str]] = list(all_lu_py)
    for extra in ("agents_extensions", ".githooks", "packaging", "drill"):
        base = repo_root / extra
        if base.exists():
            for p in base.rglob("*.py"):
                if "__pycache__" not in p.parts:
                    prod_py_files.append((p, p.relative_to(repo_root).as_posix()))

    for p, rel in prod_py_files:
        self_mod = _module_name(rel)
        for imp in collect_py_imports(p, rel):
            if imp in py_modules and imp != self_mod:
                prod_importers[imp].add(rel)

    for p in (repo_root / "tests").rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(repo_root).as_posix()
        for imp in collect_py_imports(p, rel):
            if imp in py_modules:
                test_importers[imp].add(rel)

    # 3. Load text corpus for dynamic / CLI / shell / systemd / CI / skill references.
    prod_corpus: list[tuple[str, str]] = []
    for d in PROD_TEXT_DIRS:
        base = repo_root / d
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts:
                continue
            if p.suffix in {".png", ".jpg", ".sqlite", ".db", ".pyc", ".whl", ".tar", ".gz"}:
                continue
            rel = p.relative_to(repo_root).as_posix()
            try:
                prod_corpus.append((rel, p.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    for rf in PROD_ROOT_FILES:
        p = repo_root / rf
        if p.is_file():
            prod_corpus.append((rf, p.read_text(encoding="utf-8", errors="replace")))

    test_corpus: list[tuple[str, str]] = []
    for p in (repo_root / "tests").rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in {".py", ".sh", ".yaml", ".json", ".txt"}:
            rel = p.relative_to(repo_root).as_posix()
            test_corpus.append((rel, p.read_text(encoding="utf-8", errors="replace")))

    docs_corpus: list[tuple[str, str]] = []
    for p in (repo_root / "docs").rglob("*.md"):
        rel = p.relative_to(repo_root).as_posix()
        if rel.startswith("docs/refactor-neon/"):
            continue
        docs_corpus.append((rel, p.read_text(encoding="utf-8", errors="replace")))

    # 4. Evaluate each module for zero-ref vs test-only.
    zero_ref_modules: list[dict[str, object]] = []
    test_only_modules: list[dict[str, object]] = []

    for mod, info in sorted(py_modules.items()):
        rel = str(info["file"])
        if prod_importers[mod]:
            continue
        # Check text references in production corpus (module path OR file path OR stem with lu_machinery)
        short_rel = rel.removeprefix("lu_machinery/")
        prod_text_refs: list[str] = []
        for other_rel, text in prod_corpus:
            if other_rel == rel:
                continue
            if mod in text or rel in text or short_rel in text:
                prod_text_refs.append(other_rel)
        if prod_text_refs:
            continue

        # Also check bare filename reference for scripts invoked via path or dynamic loader
        fname = Path(rel).name
        stem = Path(rel).stem
        # Check if same-package __init__.py or sibling references stem dynamically
        pkg_dir = Path(rel).parent.as_posix()
        sibling_refs = [
            other_rel
            for other_rel, text in prod_corpus
            if other_rel != rel
            and (other_rel.startswith(pkg_dir + "/") or other_rel.startswith("agents_extensions/"))
            and (fname in text or re.search(rf"\b{re.escape(stem)}\b", text))
        ]
        if sibling_refs:
            continue

        test_refs = sorted(test_importers[mod])
        if not test_refs:
            test_refs = [other_rel for other_rel, text in test_corpus if mod in text or rel in text or short_rel in text]
        doc_refs = [other_rel for other_rel, text in docs_corpus if mod in text or rel in text or short_rel in text]

        entry = {
            **info,
            "test_refs": test_refs[:10],
            "test_ref_count": len(test_refs),
            "doc_refs": doc_refs[:10],
        }
        if not test_refs:
            zero_ref_modules.append(entry)
        else:
            test_only_modules.append(entry)

    # 5. Check shell scripts in lu_machinery/ and agents_extensions/shared/hooks/
    shell_candidates: list[dict[str, object]] = []
    for root in ("lu_machinery", "agents_extensions/shared/hooks"):
        base = repo_root / root
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.sh")):
            rel = p.relative_to(repo_root).as_posix()
            fname = p.name
            prod_refs = [other_rel for other_rel, text in prod_corpus if other_rel != rel and fname in text]
            test_refs = [other_rel for other_rel, text in test_corpus if fname in text]
            doc_refs = [other_rel for other_rel, text in docs_corpus if fname in text]
            if not prod_refs:
                lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
                shell_candidates.append(
                    {
                        "file": rel,
                        "lines": lines,
                        "test_refs": test_refs[:10],
                        "doc_refs": doc_refs[:10],
                    }
                )

    # 6. Check packaged config files in lu_machinery/config/
    unused_configs: list[dict[str, object]] = []
    cfg_dir = repo_root / "lu_machinery/config"
    for p in sorted(cfg_dir.iterdir()):
        if not p.is_file():
            continue
        fname = p.name
        prod_refs = [
            other_rel
            for other_rel, text in prod_corpus
            if not other_rel.startswith("lu_machinery/config/")
            and not other_rel.startswith("lu_machinery/config_layer/")
            and fname in text
        ]
        test_refs = [other_rel for other_rel, text in test_corpus if fname in text]
        if not prod_refs:
            unused_configs.append(
                {
                    "file": f"lu_machinery/config/{fname}",
                    "bytes": p.stat().st_size,
                    "test_refs": test_refs[:10],
                }
            )

    zero_ref_modules.sort(key=lambda x: -int(x["lines"]))
    test_only_modules.sort(key=lambda x: -int(x["lines"]))

    report = {
        "total_py_modules_checked": len(py_modules),
        "zero_ref_modules_count": len(zero_ref_modules),
        "zero_ref_modules_lines": sum(int(x["lines"]) for x in zero_ref_modules),
        "test_only_modules_count": len(test_only_modules),
        "test_only_modules_lines": sum(int(x["lines"]) for x in test_only_modules),
        "zero_ref_modules": zero_ref_modules,
        "test_only_modules": test_only_modules,
        "unreferenced_shell_scripts": shell_candidates,
        "unused_packaged_configs": unused_configs,
    }

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"Python modules checked: {report['total_py_modules_checked']}")
    print(
        f"Zero-reference modules (no prod, no CLI/CI/skill, no test): "
        f"{report['zero_ref_modules_count']} ({report['zero_ref_modules_lines']:,} LOC)"
    )
    for m in zero_ref_modules[:30]:
        print(f"  {m['lines']:4d}L  main={m['has_main']!s:5s}  {m['file']}  docs={len(m['doc_refs'])}")

    print(
        f"\nTest-only modules (zero prod/CLI/CI/skill refs, only tests): "
        f"{report['test_only_modules_count']} ({report['test_only_modules_lines']:,} LOC)"
    )
    for m in test_only_modules[:30]:
        print(f"  {m['lines']:4d}L  main={m['has_main']!s:5s}  tests={m['test_ref_count']:2d}  {m['file']}")

    print(f"\nShell scripts with zero prod references: {len(shell_candidates)}")
    for s in shell_candidates:
        print(f"  {s['lines']:4d}L  {s['file']}  tests={len(s['test_refs'])}  docs={len(s['doc_refs'])}")

    print(f"\nPackaged configs with zero non-config_layer prod refs: {len(unused_configs)}")
    for c in unused_configs:
        print(f"  {c['bytes']:6d}B  {c['file']}  tests={len(c['test_refs'])}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
