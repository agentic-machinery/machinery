"""Read-only CLI for inspecting and validating effective runtime configuration."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from lu_machinery.config_layer.loader import (
    NON_LIVE_CONFIGS,
    PACKAGED_SOURCE,
    ConfigLayerError,
    ConfigOverrideError,
    flatten_effective_values,
    list_packaged_configs,
    load_config,
    resolve_override_dir,
)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    raise TypeError(f"object of type {type(obj).__name__} is not JSON serializable")


def _cmd_list(args: argparse.Namespace) -> int:
    override_dir, _ = resolve_override_dir(override_dir=args.override_dir)
    names = list_packaged_configs()
    rows: list[dict[str, Any]] = []
    for name in names:
        reason = NON_LIVE_CONFIGS.get(name)
        path = None
        try:
            path = load_config(name, override_dir=args.override_dir).override_path
            status = "not_live_settable" if reason else ("override" if path else PACKAGED_SOURCE)
        except (ConfigLayerError, OSError) as exc:
            status = "refused"
            reason = str(exc)
        rows.append({
            "name": name,
            "has_override": path is not None,
            "override_path": str(path) if path else None,
            "status": status,
            "reason": reason,
        })
    result = int(any(row["status"] == "refused" for row in rows))
    if args.json:
        print(json.dumps({
            "override_dir": str(override_dir) if override_dir is not None else None,
            "configs": rows,
        }, indent=2))
        return result
    print(f"override_dir: {override_dir if override_dir is not None else '<none>'}")
    for row in rows:
        marker = row["status"]
        if detail := row["reason"] or row["override_path"]:
            marker += f" ({detail})"
        print(f"  {row['name']:36s} {marker}")
    return result


def _cmd_show(args: argparse.Namespace) -> int:
    names = [args.name] if args.name else list(list_packaged_configs())
    payload: list[dict[str, Any]] = []
    for name in names:
        res = load_config(name, override_dir=args.override_dir)
        entries = flatten_effective_values(res.data, res.sources)
        if args.overrides_only:
            entries = [row for row in entries if row["source"] != PACKAGED_SOURCE]
        if args.key:
            prefix = args.key + "."
            entries = [row for row in entries if row["key"] == args.key or row["key"].startswith(prefix)]
        if args.overrides_only and not entries:
            continue
        payload.append({
            "name": res.name,
            "merge_mode": res.merge_mode,
            "override_path": str(res.override_path) if res.override_path is not None else None,
            "entries": entries,
        })
    if args.json:
        print(json.dumps(payload, indent=2, default=_json_default))
        return 0
    for block in payload:
        header = f"=== {block['name']} ({block['merge_mode']}) ==="
        print(header)
        for entry in block["entries"]:
            val = json.dumps(entry["value"], default=_json_default)
            print(f"  {entry['key']} = {val}  [{entry['source']}]")
    return 0


def _find(node: Any, key: str) -> Any:
    """The value at dotted ``key``, or None. A list step picks the item with that ``name``; a mapping key may hold dots."""
    if not key:
        return node
    steps = key.split(".")
    for end in range(len(steps), 0, -1):
        step = ".".join(steps[:end])
        if isinstance(node, dict):
            child = node.get(step)
        elif isinstance(node, list):
            child = next((item for item in node if isinstance(item, dict) and item.get("name") == step), None)
        else:
            return None
        found = None if child is None else _find(child, ".".join(steps[end:]))
        if found is not None:
            return found
    return None


def config_values(name: str, keys: Sequence[str], *, override_dir: Path | str | None = None) -> list[str]:
    """The effective scalar at each key of config ``name``, as text; a missing or unusable one raises, naming file and key."""
    data = load_config(name, override_dir=override_dir).data
    values = []
    for key in keys:
        value = _find(data, key)
        if value is None:
            raise ConfigLayerError("unknown_key", f"{name}: no value at {key!r}")
        if not isinstance(value, (str, int, float)):
            raise ConfigLayerError("not_a_scalar", f"{name}: {key!r} is not a single value")
        text = str(value).lower() if isinstance(value, bool) else str(value)
        if text.splitlines() != [text]:
            raise ConfigLayerError("not_one_line", f"{name}: {key!r} is empty or holds a line break")
        values.append(text)
    return values


def _cmd_get(args: argparse.Namespace) -> int:
    print("\n".join(config_values(args.name, args.keys, override_dir=args.override_dir)))
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    names = [args.name] if args.name else list(list_packaged_configs())
    results: list[dict[str, Any]] = []
    ok = True
    for name in names:
        try:
            res = load_config(name, override_dir=args.override_dir)
            results.append({
                "name": name,
                "ok": True,
                "merge_mode": res.merge_mode,
                "override_path": str(res.override_path) if res.override_path is not None else None,
            })
        except ConfigOverrideError as exc:
            ok = False
            results.append({
                "name": name,
                "ok": False,
                "code": exc.code,
                "file": exc.file_path,
                "key": exc.key_path,
                "message": exc.detail,
            })
        except (ConfigLayerError, FileNotFoundError) as exc:
            ok = False
            results.append({
                "name": name,
                "ok": False,
                "code": getattr(exc, "code", "config_error"),
                "message": str(exc),
            })
    if args.json:
        print(json.dumps({"ok": ok, "results": results}, indent=2))
    else:
        for row in results:
            if row["ok"]:
                status = f"OK ({row['merge_mode']})"
                print(f"  {row['name']:36s} {status}")
            else:
                where = f"{row['file']} [{row['key']}]" if "file" in row and "key" in row else row["name"]
                print(f"  {row['name']:36s} FAIL: {where}: {row['message']}", file=sys.stderr)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.config_layer",
        description=(
            "Inspect and validate effective machinery configuration across packaged defaults "
            "and the operator runtime override directory."
        ),
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.config_layer list\n"
            "  .venv/bin/python -m lu_machinery.config_layer show pool_pace.yaml\n"
            "  .venv/bin/python -m lu_machinery.config_layer show --overrides-only --json\n"
            "  .venv/bin/python -m lu_machinery.config_layer get driver_lanes.json lanes.cto.model lanes.cto.effort\n"
            "  .venv/bin/python -m lu_machinery.config_layer check\n"
            "Outputs: effective values with provenance, validation receipts, or bare values (get) on stdout.\n"
            "No state or configuration file is modified (read-only).\n"
            "Exit codes: 0 valid, 1 invalid override, trust error or unknown key, 2 CLI syntax error.\n"
            "Related: agentic-machinery/machinery#2358, docs/runbooks/runtime-config-layer.md."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--override-dir",
        default=None,
        help="Explicit override directory path (defaults to LU_CONFIG_DIR or host context setting).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List packaged config files and whether an override is active.")
    p_list.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    p_show = sub.add_parser("show", help="Print effective values and their source (packaged or override).")
    p_show.add_argument("name", nargs="?", default=None, help="Optional packaged config filename (e.g. pool_pace.yaml).")
    p_show.add_argument("--key", default=None, help="Filter to an exact dotted key or prefix.")
    p_show.add_argument("--overrides-only", action="store_true", help="Show only keys supplied by runtime overrides.")
    p_show.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    p_get = sub.add_parser("get", help="Print effective values for a script, one per line in the order asked.")
    p_get.add_argument("name", help="Packaged config filename (e.g. driver_lanes.json).")
    p_get.add_argument(
        "keys", nargs="+", metavar="KEY",
        help="Dotted key of one value. In a list, a step is the item's name (e.g. lanes.cto.model).",
    )

    p_check = sub.add_parser("check", help="Validate packaged defaults merged with any active runtime overrides.")
    p_check.add_argument("name", nargs="?", default=None, help="Optional packaged config filename to check.")
    p_check.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "show":
            return _cmd_show(args)
        if args.command == "get":
            return _cmd_get(args)
        if args.command == "check":
            return _cmd_check(args)
    except (ConfigLayerError, FileNotFoundError) as exc:
        if getattr(args, "json", False):
            receipt: dict[str, Any] = {"ok": False, "code": getattr(exc, "code", "config_error"), "message": str(exc)}
            if isinstance(exc, ConfigOverrideError):
                receipt["file"] = exc.file_path
                receipt["key"] = exc.key_path
            print(json.dumps(receipt, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2
