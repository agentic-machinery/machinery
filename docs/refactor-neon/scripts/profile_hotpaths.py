#!/usr/bin/env python3
"""Profile import latency, memory footprint, CLI startup, and hot internal paths
in dispatch, review, fleet_comms, and config_layer.

Separates clean wall-clock timings (without tracemalloc overhead) from peak-memory
measurements (in a dedicated tracemalloc pass). Strictly single-threaded and read-only.

Usage:
  .venv/bin/python docs/refactor-neon/scripts/profile_hotpaths.py --json-out /tmp/hotpaths.json
"""

from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import resource
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

IMPORT_TARGETS = (
    "lu_machinery.dispatch",
    "lu_machinery.dispatcher.cli",
    "lu_machinery.dispatcher.admission",
    "lu_machinery.dispatcher.agy_sandbox",
    "lu_machinery.dispatcher.git",
    "lu_machinery.dispatcher.worker",
    "lu_machinery.review.closeout_cli",
    "lu_machinery.review.tiers",
    "lu_machinery.review.record_cf_verdict",
    "lu_machinery.review.reviewer_resolver",
    "lu_machinery.fleet_comms.cli",
    "lu_machinery.fleet_comms.message_plane",
    "lu_machinery.fleet_comms.peer_relay",
    "lu_machinery.fleet_comms.authority",
    "lu_machinery.config_layer.loader",
    "lu_machinery.config_layer.schemas",
    "lu_machinery.release_cut",
)

CLI_PROBES: list[tuple[str, list[str]]] = [
    ("dispatch --help", ["-m", "lu_machinery.dispatch", "--help"]),
    ("dispatch list --status running", ["-m", "lu_machinery.dispatch", "list", "--status", "running"]),
    ("dispatch worktrees", ["-m", "lu_machinery.dispatch", "worktrees"]),
    ("review.closeout_cli --help", ["-m", "lu_machinery.review.closeout_cli", "--help"]),
    ("review.tiers --help", ["-m", "lu_machinery.review.tiers", "--help"]),
    ("review.record_cf_verdict --help", ["-m", "lu_machinery.review.record_cf_verdict", "--help"]),
    ("fleet_comms --help", ["-m", "lu_machinery.fleet_comms", "--help"]),
    ("fleet_comms plane-status", ["-m", "lu_machinery.fleet_comms", "plane-status"]),
    ("config_layer check", ["-m", "lu_machinery.config_layer", "check"]),
]


_WALL_PROBE = (
    "import importlib, json, resource, sys, time\n"
    "t0 = time.perf_counter()\n"
    "importlib.import_module(sys.argv[1])\n"
    "dt_ms = (time.perf_counter() - t0) * 1000.0\n"
    "rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
    "print(json.dumps({'wall_ms': round(dt_ms, 2), 'max_rss_mib': round(rss_kb/1024, 2)}))\n"
)

_MEM_PROBE = (
    "import importlib, json, sys, tracemalloc\n"
    "tracemalloc.start()\n"
    "importlib.import_module(sys.argv[1])\n"
    "cur, peak = tracemalloc.get_traced_memory()\n"
    "print(json.dumps({'traced_cur_kib': round(cur/1024, 1), 'traced_peak_kib': round(peak/1024, 1)}))\n"
)

_CLI_WRAPPER = (
    "import json, resource, subprocess, sys, time\n"
    "t0 = time.perf_counter()\n"
    "p = subprocess.run(sys.argv[1:], capture_output=True, text=True)\n"
    "dt_ms = (time.perf_counter() - t0) * 1000.0\n"
    "rss_kb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
    "print(json.dumps({'returncode': p.returncode, 'wall_ms': round(dt_ms, 2), "
    "'child_max_rss_mib': round(rss_kb/1024, 2), 'stdout_bytes': len(p.stdout), 'stderr_bytes': len(p.stderr)}))\n"
)


def measure_import(module: str) -> dict[str, object]:
    """Measure clean wall-clock import time (no tracemalloc) plus a separate tracemalloc/RSS pass."""
    proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [sys.executable, "-X", "importtime", "-c", _WALL_PROBE, module],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    metrics: dict[str, object] = {"module": module, "returncode": proc.returncode}
    if proc.returncode != 0:
        metrics["error"] = (proc.stderr or proc.stdout).strip().splitlines()[-1:]
        return metrics

    metrics.update(json.loads(proc.stdout.strip().splitlines()[-1]))

    top_self: list[tuple[int, int, str]] = []
    for ln in proc.stderr.splitlines():
        if not ln.startswith("import time:"):
            continue
        parts = [p.strip() for p in ln.split("import time:", 1)[1].split("|")]
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            top_self.append((int(parts[0]), int(parts[1]), parts[2].strip()))
    top_self.sort(key=lambda x: -x[0])
    metrics["top_self_imports_ms"] = [
        {"pkg": pkg, "self_ms": round(s / 1000.0, 2), "cum_ms": round(c / 1000.0, 2)}
        for s, c, pkg in top_self[:5]
    ]

    # Separate tracemalloc pass so memory measurement does not inflate wall_ms.
    mem_proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [sys.executable, "-c", _MEM_PROBE, module],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if mem_proc.returncode == 0 and mem_proc.stdout.strip():
        metrics.update(json.loads(mem_proc.stdout.strip().splitlines()[-1]))
    return metrics


def measure_cli(label: str, args: list[str]) -> dict[str, object]:
    """Run a single read-only CLI command and measure clean wall latency and child max RSS."""
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [sys.executable, "-c", _CLI_WRAPPER, sys.executable, *args],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"label": label, "cmd": " ".join(args), "returncode": 124, "wall_ms": 20000.0, "timeout": True}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"label": label, "returncode": proc.returncode, "error": proc.stderr.strip()[:200]}
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    data["label"] = label
    data["cmd"] = " ".join(args)
    return data


def benchmark_yaml_loaders() -> dict[str, object]:
    """Compare pure-Python SafeLoader vs libyaml CSafeLoader and strict duplicate-key CSafeLoader."""
    import yaml

    has_c = hasattr(yaml, "CSafeLoader")
    results: dict[str, object] = {"has_csafeloader": has_c, "files": []}

    class _StrictCSafeLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
        pass

    def _construct_unique(loader: object, node: object, deep: bool = False) -> dict[object, object]:
        loader.flatten_mapping(node)  # type: ignore[attr-defined]
        out: dict[object, object] = {}
        for k_node, v_node in node.value:  # type: ignore[attr-defined]
            k = loader.construct_object(k_node, deep=deep)  # type: ignore[attr-defined]
            if k in out:
                raise yaml.constructor.ConstructorError("dup", node.start_mark, f"dup {k!r}", k_node.start_mark)  # type: ignore[attr-defined]
            out[k] = loader.construct_object(v_node, deep=deep)  # type: ignore[attr-defined]
        return out

    _StrictCSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique)

    for rel in ("lu_machinery/config/model_catalog.yaml", "lu_machinery/config/signals.yaml", "lu_machinery/config/pool_pace.yaml"):
        p = Path(rel)
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8")
        t0 = time.perf_counter()
        yaml.load(text, Loader=yaml.SafeLoader)
        safe_ms = (time.perf_counter() - t0) * 1000.0
        row: dict[str, object] = {"file": rel, "bytes": len(text), "safe_loader_ms": round(safe_ms, 2)}
        if has_c:
            t1 = time.perf_counter()
            yaml.load(text, Loader=yaml.CSafeLoader)
            csafe_ms = (time.perf_counter() - t1) * 1000.0
            t2 = time.perf_counter()
            yaml.load(text, Loader=_StrictCSafeLoader)
            strict_c_ms = (time.perf_counter() - t2) * 1000.0
            row["csafe_loader_ms"] = round(csafe_ms, 2)
            row["strict_csafe_loader_ms"] = round(strict_c_ms, 2)
            row["speedup_csafe"] = round(safe_ms / csafe_ms, 1) if csafe_ms else None
            row["speedup_strict_csafe"] = round(safe_ms / strict_c_ms, 1) if strict_c_ms else None
        results["files"].append(row)  # type: ignore[union-attr]
    return results


def profile_config_layer() -> dict[str, object]:
    """Measure clean wall-clock cold load, yaml.load call count, warm deepcopy, and peak memory."""
    import yaml

    from lu_machinery.config_layer import loader

    names = loader.list_packaged_configs()
    per_file: list[dict[str, object]] = []
    orig_yaml_load = yaml.load
    yaml_calls = 0

    def _counting_load(*args: object, **kwargs: object) -> object:
        nonlocal yaml_calls
        yaml_calls += 1
        return orig_yaml_load(*args, **kwargs)  # type: ignore[arg-type]

    yaml.load = _counting_load  # type: ignore[assignment]
    try:
        for name in names:
            loader.clear_runtime_cache(name)
            before_calls = yaml_calls
            t0 = time.perf_counter()
            try:
                res = loader.load_runtime_config(name)
                cold_ms = (time.perf_counter() - t0) * 1000.0
                calls_used = yaml_calls - before_calls
                t1 = time.perf_counter()
                for _ in range(5):
                    loader.load_runtime_config(name)
                warm_ms = ((time.perf_counter() - t1) * 1000.0) / 5.0
                per_file.append(
                    {
                        "name": name,
                        "bytes": res.packaged_path.stat().st_size,
                        "cold_ms": round(cold_ms, 2),
                        "yaml_load_calls": calls_used,
                        "warm_deepcopy_ms": round(warm_ms, 2),
                    }
                )
            except Exception as exc:
                per_file.append({"name": name, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        yaml.load = orig_yaml_load  # type: ignore[assignment]

    # Separate tracemalloc peak measurement for top 8 configs
    per_file.sort(key=lambda x: -float(x.get("cold_ms", 0.0)))
    tracemalloc.start()
    for row in per_file[:10]:
        if "error" in row:
            continue
        name = str(row["name"])
        loader.clear_runtime_cache(name)
        tracemalloc.reset_peak()
        loader.load_runtime_config(name)
        _, peak = tracemalloc.get_traced_memory()
        row["cold_peak_kib"] = round(peak / 1024.0, 1)
    tracemalloc.stop()

    loader.clear_runtime_cache("model_catalog.yaml")
    prof = cProfile.Profile()
    prof.enable()
    loader.load_runtime_config("model_catalog.yaml")
    prof.disable()
    sio = io.StringIO()
    pstats.Stats(prof, stream=sio).sort_stats("cumulative").print_stats(12)

    return {
        "packaged_config_count": len(names),
        "total_cold_ms": round(sum(float(x.get("cold_ms", 0.0)) for x in per_file), 2),
        "total_yaml_load_calls": sum(int(x.get("yaml_load_calls", 0)) for x in per_file),
        "top_configs_by_cold_ms": per_file[:15],
        "model_catalog_cprofile_top12": sio.getvalue(),
    }


def profile_subsystem_operations() -> dict[str, object]:
    """Benchmark targeted in-process operations for dispatch, review, and fleet_comms."""
    out: dict[str, object] = {}

    # 1. Dispatch admission threshold loading + host probe
    from lu_machinery.orchestration import dispatch_admission

    t0 = time.perf_counter()
    limits = dispatch_admission.load_thresholds()
    dt_ms = (time.perf_counter() - t0) * 1000.0
    tracemalloc.start()
    dispatch_admission.load_thresholds()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    out["dispatch_admission_load_thresholds"] = {
        "wall_ms": round(dt_ms, 2),
        "peak_kib": round(peak / 1024.0, 1),
        "max_live_write_workers": limits.max_live_write_workers,
    }

    # 2. Review: resolve_reviewer + ledger scan size
    from lu_machinery.api import model_stats_rows
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount
    from lu_machinery.review import reviewer_resolver

    ledger_stats: dict[str, dict[str, object]] = {}
    batch_dir = reviewer_resolver._default_batch_state_dir()
    if batch_dir is not None:
        stats_dir = batch_dir / model_stats_rows.ROWS_DIR
        for fname in (model_stats_rows.PUBLICATIONS_FILE, model_stats_rows.ROWS_FILE):
            fpath = stats_dir / fname
            if fpath.is_file():
                with fpath.open("rb") as fh:
                    line_count = sum(1 for _ in fh)
                ledger_stats[fname] = {
                    "lines": line_count,
                    "mib": round(fpath.stat().st_size / (1024 * 1024), 2),
                }

    inputs = reviewer_resolver.ResolverInputs(
        author_model="gemini-4-neon-high",
        review_profile="code",
        risk="low",
        claude_account=ClaudeAccount("a", "builtin"),
    )
    t0 = time.perf_counter()
    res = reviewer_resolver.resolve_reviewer(inputs)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    tracemalloc.start()
    reviewer_resolver.resolve_reviewer(inputs)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    out["review_resolve_reviewer"] = {
        "wall_ms": round(dt_ms, 2),
        "peak_kib": round(peak / 1024.0, 1),
        "selected": res.selected.name if res.selected else None,
        "ledger_files": ledger_stats,
    }

    # 2b. Dispatch: task store hot directory size & list_tasks timing
    import os

    from lu_machinery.dispatcher import store

    t_root = store.tasks_dir()
    t0 = time.perf_counter()
    entries = list(os.scandir(t_root)) if t_root.is_dir() else []
    json_entries = [e for e in entries if e.name.endswith(".json") and e.is_file()]
    json_bytes = sum(e.stat().st_size for e in json_entries)
    scandir_ms = (time.perf_counter() - t0) * 1000.0
    t1 = time.perf_counter()
    hot_tasks = store.list_tasks(include_archive=False)
    list_ms = (time.perf_counter() - t1) * 1000.0
    out["dispatch_store_list_tasks"] = {
        "scandir_ms": round(scandir_ms, 2),
        "dir_entries": len(entries),
        "json_files": len(json_entries),
        "json_mib": round(json_bytes / (1024 * 1024), 2),
        "list_tasks_wall_ms": round(list_ms, 2),
        "parsed_records": len(hot_tasks),
    }

    # 3. Fleet Comms: isolated temp SQLite authority schema init + 20 publish/receive cycles
    from lu_machinery.fleet_comms.message_plane import read_plane_status

    t0 = time.perf_counter()
    status = read_plane_status()
    dt_ms = (time.perf_counter() - t0) * 1000.0
    out["fleet_comms_read_plane_status"] = {
        "wall_ms": round(dt_ms, 2),
        "mode": getattr(status, "mode", None),
    }

    with tempfile.TemporaryDirectory(prefix="fc-bench-") as tmpdir:
        import sqlite3

        from lu_machinery.fleet_comms.migrations import apply_migrations

        db_path = Path(tmpdir) / "authority.db"
        t0 = time.perf_counter()
        conn = sqlite3.connect(db_path)
        ver = apply_migrations(conn)
        init_ms = (time.perf_counter() - t0) * 1000.0
        conn.close()
        out["fleet_comms_sqlite_schema_init"] = {"wall_ms": round(init_ms, 2), "schema_version": ver}

    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Profile dispatch, review, fleet_comms, and config hotpaths.")
    parser.add_argument("--json-out", help="Optional JSON output path")
    args = parser.parse_args()

    imports = [measure_import(mod) for mod in IMPORT_TARGETS]
    imports.sort(key=lambda x: -float(x.get("wall_ms", 0.0)))

    clis = [measure_cli(label, cli_args) for label, cli_args in CLI_PROBES]
    clis.sort(key=lambda x: -float(x.get("wall_ms", 0.0)))

    yaml_bench = benchmark_yaml_loaders()
    config_prof = profile_config_layer()
    subsys_prof = profile_subsystem_operations()

    report = {
        "python": Path(sys.executable).name,
        "self_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2),
        "imports": imports,
        "cli_probes": clis,
        "yaml_loader_benchmark": yaml_bench,
        "config_layer_profile": config_prof,
        "subsystem_operations": subsys_prof,
    }

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("=== IMPORT LATENCY (CLEAN WALL-CLOCK) & MEMORY (SEPARATE TRACEMALLOC) ===")
    for row in imports:
        if "error" in row:
            print(f"  ERR  {row['module']}: {row['error']}")
            continue
        top_pkg = row["top_self_imports_ms"][0]["pkg"] if row.get("top_self_imports_ms") else ""
        top_ms = row["top_self_imports_ms"][0]["self_ms"] if row.get("top_self_imports_ms") else 0
        print(
            f"  {row['wall_ms']:7.1f} ms | peak {row.get('traced_peak_kib', 0):8.1f} KiB | "
            f"RSS {row['max_rss_mib']:5.1f} MiB | {row['module']} (top self: {top_pkg} {top_ms}ms)"
        )

    print("\n=== REAL READ-ONLY CLI PROBES ===")
    for row in clis:
        if "error" in row:
            print(f"  ERR  {row['label']}: {row['error']}")
            continue
        print(
            f"  {row['wall_ms']:7.1f} ms | rc={row['returncode']} | RSS {row['child_max_rss_mib']:5.1f} MiB | "
            f"out={row['stdout_bytes']:6d}B | {row['label']}"
        )

    print("\n=== YAML LOADER BENCHMARK ===")
    for row in yaml_bench["files"]:  # type: ignore[index]
        print(
            f"  {row['file']}: SafeLoader={row['safe_loader_ms']}ms | "
            f"CSafeLoader={row.get('csafe_loader_ms')}ms ({row.get('speedup_csafe')}x) | "
            f"StrictCSafeLoader={row.get('strict_csafe_loader_ms')}ms ({row.get('speedup_strict_csafe')}x)"
        )

    print(
        f"\n=== CONFIG LAYER LOAD ({config_prof['packaged_config_count']} configs, "
        f"total cold {config_prof['total_cold_ms']} ms, total yaml.load calls: {config_prof['total_yaml_load_calls']}) ==="
    )
    for row in config_prof["top_configs_by_cold_ms"][:10]:
        if "error" in row:
            print(f"  ERR  {row['name']}: {row['error']}")
            continue
        print(
            f"  cold {row['cold_ms']:6.2f} ms | yaml_calls={row['yaml_load_calls']} | "
            f"warm deepcopy {row['warm_deepcopy_ms']:5.2f} ms | "
            f"peak {row.get('cold_peak_kib', 0):7.1f} KiB | {row['bytes']:6d}B | {row['name']}"
        )

    print("\n=== SUBSYSTEM OPERATIONS ===")
    for k, v in subsys_prof.items():
        print(f"  {k}: {v}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
