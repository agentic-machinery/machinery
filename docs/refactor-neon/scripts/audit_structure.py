#!/usr/bin/env python3
"""Audit module sizes, function complexity, duplicated helpers, and near-duplicate modules.

Measures:
  1. Oversized Python and shell modules (total LOC, code LOC, function/class counts, bytes)
  2. Oversized & high-complexity Python functions (LOC, McCabe cyclomatic complexity, nesting depth)
  3. Duplicated function names across modules + normalized AST structural clones
  4. Near-duplicate module pairs (shingle Jaccard similarity on normalized code tokens)

Usage:
  .venv/bin/python docs/refactor-neon/scripts/audit_structure.py --json-out /tmp/structure.json
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

SCAN_ROOTS = (
    "lu_machinery",
    "agents_extensions/shared/hooks",
    ".githooks",
)

EXCLUDED_PREFIXES = (
    "lu_machinery/review/planted_defects/",
    "lu_machinery/review/seeds/",
)

TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+|==|!=|<=|>=|->|[{}()\[\].,:;+-/*]")


@dataclass
class ModuleMetric:
    file: str
    lang: str
    bytes: int
    total_lines: int
    code_lines: int
    functions: int
    classes: int
    max_func_lines: int
    max_func_complexity: int


@dataclass
class FunctionMetric:
    file: str
    name: str
    line: int
    end_line: int
    lines: int
    complexity: int
    max_depth: int
    args: int
    ast_hash: str
    shingles: int


def _cyclomatic_complexity(node: ast.AST) -> int:
    score = 1
    for child in ast.walk(node):
        if isinstance(
            child,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.ExceptHandler,
                ast.With,
                ast.AsyncWith,
                ast.IfExp,
                ast.Match,
            ),
        ):
            score += 1
        elif isinstance(child, ast.BoolOp):
            score += max(0, len(child.values) - 1)
        elif isinstance(child, ast.comprehension):
            score += 1 + len(child.ifs)
    return score


def _max_nesting_depth(node: ast.AST, depth: int = 0) -> int:
    branch_types = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith, ast.Match)
    best = depth
    for child in ast.iter_child_nodes(node):
        next_depth = depth + 1 if isinstance(child, branch_types) else depth
        best = max(best, _max_nesting_depth(child, next_depth))
    return best


def _normalized_ast_tokens(node: ast.AST) -> list[str]:
    """Produce a structure-preserving token sequence ignoring identifier names and literal values."""
    tokens: list[str] = []

    def visit(n: ast.AST) -> None:
        tname = type(n).__name__
        if isinstance(n, ast.Name):
            tokens.append("NAME")
        elif isinstance(n, ast.Constant):
            tokens.append(f"CONST:{type(n.value).__name__}")
        elif isinstance(n, ast.arg):
            tokens.append("ARG")
        elif isinstance(n, ast.Attribute):
            tokens.append(f"ATTR:{n.attr}")
        else:
            tokens.append(tname)
        for child in ast.iter_child_nodes(n):
            # Skip docstrings
            if isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant) and isinstance(child.value.value, str):
                continue
            visit(child)

    visit(node)
    return tokens


def _shingle_set(tokens: list[str], k: int = 5) -> set[int]:
    if len(tokens) < k:
        return set()
    return {
        int.from_bytes(hashlib.blake2b(" ".join(tokens[i : i + k]).encode(), digest_size=8).digest(), "big")
        for i in range(len(tokens) - k + 1)
    }


def _count_code_lines(lines: list[str]) -> int:
    return sum(1 for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))


def analyze_python(path: Path, rel: str) -> tuple[ModuleMetric, list[FunctionMetric], dict[tuple[str, str, int], set[int]], set[int]]:
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    code_lines = _count_code_lines(lines)
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return ModuleMetric(rel, "py", len(raw), len(lines), code_lines, 0, 0, 0, 0), [], {}, set()

    funcs: list[FunctionMetric] = []
    func_shingles: dict[tuple[str, str, int], set[int]] = {}
    classes = 0

    def walk(node: ast.AST, prefix: str) -> None:
        nonlocal classes
        if isinstance(node, ast.ClassDef):
            classes += 1
            next_prefix = f"{prefix}.{node.name}" if prefix else node.name
            for child in node.body:
                walk(child, next_prefix)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qname = f"{prefix}.{node.name}" if prefix else node.name
            end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
            flines = end_line - node.lineno + 1
            comp = _cyclomatic_complexity(node)
            depth = _max_nesting_depth(node)
            arg_cnt = len(node.args.posonlyargs) + len(node.args.args) + len(node.args.kwonlyargs)
            toks = _normalized_ast_tokens(node)
            shingles = _shingle_set(toks, k=6)
            ast_hash = hashlib.sha256(" ".join(toks).encode()).hexdigest()[:16]
            funcs.append(
                FunctionMetric(rel, qname, node.lineno, end_line, flines, comp, depth, arg_cnt, ast_hash, len(shingles))
            )
            if flines >= 12 and len(shingles) >= 15:
                func_shingles[(rel, qname, node.lineno)] = shingles
            # Also walk nested functions? Skip nested closures to avoid skewing top-level clones.
            return
        for child in ast.iter_child_nodes(node):
            walk(child, prefix)

    walk(tree, "")
    mod_tokens = _normalized_ast_tokens(tree)
    mod_shingles = _shingle_set(mod_tokens, k=7) if code_lines >= 30 else set()
    mod = ModuleMetric(
        file=rel,
        lang="py",
        bytes=len(raw),
        total_lines=len(lines),
        code_lines=code_lines,
        functions=len(funcs),
        classes=classes,
        max_func_lines=max((f.lines for f in funcs), default=0),
        max_func_complexity=max((f.complexity for f in funcs), default=0),
    )
    return mod, funcs, func_shingles, mod_shingles


def analyze_shell(path: Path, rel: str) -> tuple[ModuleMetric, set[int]]:
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    code_lines = _count_code_lines(lines)
    fn_count = sum(1 for ln in lines if re.match(r"^\s*(?:function\s+)?[A-Za-z_][A-Za-z0-9_]*\s*\(\)\s*\{", ln))
    toks = TOKEN_RE.findall("\n".join(ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")))
    shingles = _shingle_set(toks, k=6) if code_lines >= 20 else set()
    return ModuleMetric(rel, "sh", len(raw), len(lines), code_lines, fn_count, 0, 0, 0), shingles


def find_near_duplicates(
    items: dict[tuple[str, ...], set[int]],
    *,
    threshold: float,
    max_pairs: int = 80,
) -> list[dict[str, object]]:
    """Find pairs with Jaccard >= threshold using inverted-index candidate pruning."""
    keys = sorted(items)
    # Build inverted index only on rare shingles (appearing in <= 25 items) for speed.
    posting: dict[int, list[int]] = defaultdict(list)
    for idx, k in enumerate(keys):
        for sh in items[k]:
            posting[sh].append(idx)

    pair_hits: Counter[tuple[int, int]] = Counter()
    for idxs in posting.values():
        if 2 <= len(idxs) <= 25:
            for i in range(len(idxs)):
                a = idxs[i]
                for j in range(i + 1, len(idxs)):
                    b = idxs[j]
                    # Different files only
                    if keys[a][0] != keys[b][0]:
                        pair_hits[(a, b)] += 1

    results: list[dict[str, object]] = []
    for (a, b), _hits in pair_hits.most_common(5000):
        sa = items[keys[a]]
        sb = items[keys[b]]
        # Quick upper bound
        min_len, max_len = (len(sa), len(sb)) if len(sa) <= len(sb) else (len(sb), len(sa))
        if min_len / max_len < threshold:
            continue
        inter = len(sa & sb)
        union = len(sa) + len(sb) - inter
        jaccard = inter / union if union else 0.0
        if jaccard >= threshold:
            results.append(
                {
                    "a": keys[a],
                    "b": keys[b],
                    "jaccard": round(jaccard, 3),
                    "shared_shingles": inter,
                    "size_a": len(sa),
                    "size_b": len(sb),
                }
            )
    results.sort(key=lambda r: (-float(r["jaccard"]), -int(r["shared_shingles"])))
    return results[:max_pairs]


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit structural size, complexity, and duplication.")
    parser.add_argument("--repo-root", default=".", help="Repository root")
    parser.add_argument("--json-out", help="Optional JSON output path")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    modules: list[ModuleMetric] = []
    all_funcs: list[FunctionMetric] = []
    func_shingles: dict[tuple[str, ...], set[int]] = {}
    py_mod_shingles: dict[tuple[str, ...], set[int]] = {}
    sh_mod_shingles: dict[tuple[str, ...], set[int]] = {}

    for root_name in SCAN_ROOTS:
        base = repo_root / root_name
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file() or "__pycache__" in p.parts:
                continue
            rel = p.relative_to(repo_root).as_posix()
            if any(rel.startswith(pref) for pref in EXCLUDED_PREFIXES):
                continue
            if p.suffix == ".py":
                mod, funcs, fsh, msh = analyze_python(p, rel)
                modules.append(mod)
                all_funcs.extend(funcs)
                for k, v in fsh.items():
                    func_shingles[k] = v
                if msh:
                    py_mod_shingles[(rel,)] = msh
            elif p.suffix == ".sh" or (p.parent.name == ".githooks" and not p.suffix):
                mod, msh = analyze_shell(p, rel)
                modules.append(mod)
                if msh:
                    sh_mod_shingles[(rel,)] = msh

    # Exact AST clone groups (functions >= 12 LOC)
    by_hash: dict[str, list[FunctionMetric]] = defaultdict(list)
    for f in all_funcs:
        if f.lines >= 12:
            by_hash[f.ast_hash].append(f)
    exact_clones = [
        [asdict(f) for f in group]
        for group in by_hash.values()
        if len({f.file for f in group}) >= 2
    ]
    exact_clones.sort(key=lambda g: (-len(g), -g[0]["lines"]))

    # Repeated helper names across distinct files (excluding dunder/main/trivial)
    ignore_names = {"main", "run", "cli", "build_parser", "parse_args", "load", "save", "close", "check", "status"}
    by_name: dict[str, list[FunctionMetric]] = defaultdict(list)
    for f in all_funcs:
        bare = f.name.split(".")[-1]
        if bare.startswith("__") and bare.endswith("__"):
            continue
        if bare in ignore_names or f.lines < 6:
            continue
        by_name[bare].append(f)
    repeated_names = [
        {
            "name": name,
            "file_count": len({f.file for f in group}),
            "total_lines": sum(f.lines for f in group),
            "locations": [f"{f.file}:{f.line} ({f.lines}L)" for f in group[:12]],
        }
        for name, group in by_name.items()
        if len({f.file for f in group}) >= 3
    ]
    repeated_names.sort(key=lambda r: (-int(r["file_count"]), -int(r["total_lines"])))

    near_dup_funcs = find_near_duplicates(func_shingles, threshold=0.72, max_pairs=60)
    near_dup_py_mods = find_near_duplicates(py_mod_shingles, threshold=0.35, max_pairs=40)
    near_dup_sh_mods = find_near_duplicates(sh_mod_shingles, threshold=0.35, max_pairs=40)

    modules_by_lines = sorted(modules, key=lambda m: -m.total_lines)
    funcs_by_lines = sorted(all_funcs, key=lambda f: -f.lines)
    funcs_by_comp = sorted(all_funcs, key=lambda f: (-f.complexity, -f.lines))

    report = {
        "total_modules": len(modules),
        "total_py_modules": sum(1 for m in modules if m.lang == "py"),
        "total_sh_modules": sum(1 for m in modules if m.lang == "sh"),
        "total_lines_all": sum(m.total_lines for m in modules),
        "modules_over_1000_loc": sum(1 for m in modules if m.total_lines >= 1000),
        "modules_over_500_loc": sum(1 for m in modules if m.total_lines >= 500),
        "functions_over_150_loc": sum(1 for f in all_funcs if f.lines >= 150),
        "functions_complexity_over_30": sum(1 for f in all_funcs if f.complexity >= 30),
        "top_modules": [asdict(m) for m in modules_by_lines[:40]],
        "top_functions_by_lines": [asdict(f) for f in funcs_by_lines[:40]],
        "top_functions_by_complexity": [asdict(f) for f in funcs_by_comp[:40]],
        "exact_ast_clones": exact_clones[:40],
        "repeated_helper_names": repeated_names[:40],
        "near_duplicate_functions": near_dup_funcs,
        "near_duplicate_py_modules": near_dup_py_mods,
        "near_duplicate_sh_modules": near_dup_sh_mods,
    }

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"Scanned {report['total_modules']} modules ({report['total_py_modules']} py, "
        f"{report['total_sh_modules']} sh), {report['total_lines_all']:,} total lines"
    )
    print(
        f"Oversized: {report['modules_over_1000_loc']} modules >=1000 LOC, "
        f"{report['modules_over_500_loc']} >=500 LOC; "
        f"{report['functions_over_150_loc']} funcs >=150 LOC, "
        f"{report['functions_complexity_over_30']} funcs CC>=30"
    )

    print("\nTop 20 largest modules:")
    for m in modules_by_lines[:20]:
        print(
            f"  {m.total_lines:5d} LOC ({m.code_lines:5d} code, {m.functions:3d} fns, maxCC={m.max_func_complexity:3d})  {m.file}"
        )

    print("\nTop 15 longest / most complex functions:")
    for f in funcs_by_comp[:15]:
        print(f"  CC={f.complexity:3d}  {f.lines:4d}L  depth={f.max_depth:2d}  {f.file}:{f.line} {f.name}")

    print(f"\nExact AST function clones (>=12L, >=2 files): {len(exact_clones)} groups")
    for grp in exact_clones[:15]:
        locs = ", ".join(f"{x['file']}:{x['line']}({x['name']})" for x in grp[:4])
        print(f"  [{len(grp)} copies, {grp[0]['lines']}L] {locs}")

    print("\nTop repeated helper names (>=3 files):")
    for r in repeated_names[:20]:
        print(f"  {r['file_count']:2d} files ({r['total_lines']:4d}L)  {r['name']}  e.g. {', '.join(r['locations'][:3])}")

    print("\nTop near-duplicate Python modules:")
    for p in near_dup_py_mods[:15]:
        print(f"  J={p['jaccard']:.3f} ({p['shared_shingles']:4d} shared)  {p['a'][0]}  <->  {p['b'][0]}")

    print("\nTop near-duplicate Shell scripts:")
    for p in near_dup_sh_mods[:15]:
        print(f"  J={p['jaccard']:.3f} ({p['shared_shingles']:4d} shared)  {p['a'][0]}  <->  {p['b'][0]}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
