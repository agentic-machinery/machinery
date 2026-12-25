#!/usr/bin/env python3
"""Estimate token usage and USD spend from dispatch meta logs."""

from __future__ import annotations

import argparse
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

from lu_machinery import state_paths
from lu_machinery.agent_runtime.usage import _iter_usage_records
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import product_root, state_root
from lu_machinery.config_layer.loader import load_config, load_runtime_config

MODEL_PRICES_CONFIG = "model_prices.yaml"
DEFAULT_DIVISOR = 3.8  # not-a-parameter: mixed Cyrillic/Latin tokenizer geometry between 3.5 and 4.0

_CYRILLIC_RE = re.compile("[А-Яа-яЇїІіЄєҐґ]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_AGENT_MODEL_RE = re.compile(r"\(([^()]+)\)\s*$")
_PHASE_SORT = {
    "pre-verify": 0,
    "skeleton": 1,
    "write": 2,
    "activities": 3,
    "vocab": 4,
    "enrich": 5,
    "review": 6,
}
_WINDOW_SPECS = (
    ("all_time", None),
    ("last_7_days", 7),  # not-a-parameter: duration named by the last_7_days window key
    ("last_30_days", 30),  # not-a-parameter: duration named by the last_30_days window key
)


@dataclass(slots=True)
class CostRecord:
    path: Path
    level: str
    slug: str
    phase: str
    agent: str
    model: str
    model_source: str
    ok: bool
    timestamp: str | None
    mtime: datetime
    prompt_chars: int
    response_chars: int
    prompt_tokens_est: int
    response_tokens_est: int
    prompt_tokens_source: str
    response_tokens_source: str
    rate_model: str
    used_default_rate: bool
    cost_usd_est: float | None
    codex_account: str | None = None


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _isoformat_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_since_date(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    except ValueError as exc:
        raise ValueError(f"Invalid --since date: {value!r}. Expected YYYY-MM-DD.") from exc


def _to_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return 0


def _token_divisor_for_text(text: str | None) -> float:
    if not text:
        return DEFAULT_DIVISOR
    cyrillic = len(_CYRILLIC_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    if cyrillic and not latin:
        return 3.5
    if latin and not cyrillic:
        return 4.0
    return DEFAULT_DIVISOR


def estimate_tokens(char_count: int, text: str | None = None) -> int:
    """Estimate tokens from chars using the shared heuristic."""
    if char_count <= 0:
        return 0
    return round(char_count / _token_divisor_for_text(text))


def _extract_model(agent: str, stored_model: Any) -> tuple[str, str]:
    model = str(stored_model).strip() if isinstance(stored_model, str) else ""
    if model:
        return model, "stored"
    match = _AGENT_MODEL_RE.search(agent or "")
    if match:
        return match.group(1).strip(), "agent"
    return "unknown", "missing"


def _load_price_document(path: Path | None = None) -> dict[str, Any]:
    if path is None:
        data = load_runtime_config(MODEL_PRICES_CONFIG).data
    else:
        data = load_config(MODEL_PRICES_CONFIG, base_path=path, env={}).data
    if not isinstance(data, dict):
        raise TypeError(f"{MODEL_PRICES_CONFIG}: expected a mapping, got {type(data).__name__}")
    return data


def load_cost_rates(path: Path | None = None) -> dict[str, dict[str, float]]:
    """Load per-model input/output USD-per-1M rates from ``model_prices.yaml``."""
    data = _load_price_document(path)
    rates: dict[str, dict[str, float]] = {}
    for model_id, raw in data["models"].items():
        rate = {
            "input": float(raw["input"]),
            "output": float(raw["output"]),
        }
        rates[str(model_id)] = rate
        for alias in raw.get("aliases") or ():
            rates[str(alias)] = rate
    return rates


def _prompt_bloat_threshold(rates_path: Path | None = None) -> int:
    data = _load_price_document(rates_path)
    return int(data["cost_report"]["prompt_bloat_threshold_chars"])


def _model_rate_keys(model: str) -> list[str]:
    keys: list[str] = []

    def add(candidate: str) -> None:
        if candidate and candidate not in keys:
            keys.append(candidate)

    add(model)
    stripped = model.split("/", 1)[1] if "/" in model else model
    add(stripped)
    base = stripped.split("[", 1)[0]
    add(base)
    for stem in (model, stripped, base):
        add(re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", stem))
        add(re.sub(r"-(\d+)\.(\d+)$", r"-\1-\2", stem))
    return keys


def _resolve_rate_model(model: str, rates: Mapping[str, Mapping[str, float]]) -> str | None:
    for candidate in _model_rate_keys(model):
        if candidate in rates:
            return candidate
    return None


def _iter_dispatch_meta_files(
    *,
    root: Path | None = None,
    level: str | None = None,
    slug: str | None = None,
) -> Iterable[Path]:
    curriculum_root = root or product_root() / "curriculum" / "l2-uk-en"
    level_part = level or "*"
    slug_part = slug or "*"
    pattern = f"{level_part}/orchestration/{slug_part}/dispatch/*-meta.json"
    yield from sorted(curriculum_root.glob(pattern))


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=json_depth.MAX_DEPTH_CEILING)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _record_from_meta(path: Path, meta: dict[str, Any], rates: Mapping[str, Mapping[str, float]]) -> CostRecord:
    level = path.parents[3].name
    slug = path.parents[1].name
    agent = str(meta.get("agent") or "")
    model, model_source = _extract_model(agent, meta.get("model"))

    prompt_chars = _to_int(meta.get("prompt_chars"))
    response_chars = _to_int(meta.get("response_chars"))

    if "prompt_tokens_est" in meta:
        prompt_tokens_est = _to_int(meta.get("prompt_tokens_est"))
        prompt_tokens_source = "stored"
    elif prompt_chars > 0:
        prompt_tokens_est = estimate_tokens(prompt_chars)
        prompt_tokens_source = "backfilled_chars"
    else:
        prompt_tokens_est = 0
        prompt_tokens_source = "missing"

    if "response_tokens_est" in meta:
        response_tokens_est = _to_int(meta.get("response_tokens_est"))
        response_tokens_source = "stored"
    elif response_chars > 0:
        response_tokens_est = estimate_tokens(response_chars)
        response_tokens_source = "backfilled_chars"
    else:
        response_tokens_est = 0
        response_tokens_source = "missing"

    rate_model = _resolve_rate_model(model, rates)
    if rate_model is None:
        rate_model_label = "unknown"
        cost_usd_est: float | None = None
    else:
        rate = rates[rate_model]
        rate_model_label = rate_model
        cost_usd_est = ((prompt_tokens_est * rate["input"]) + (response_tokens_est * rate["output"])) / 1_000_000

    return CostRecord(
        path=path,
        level=level,
        slug=slug,
        phase=str(meta.get("phase") or "unknown"),
        agent=agent,
        model=model,
        model_source=model_source,
        ok=bool(meta.get("ok")),
        timestamp=str(meta.get("timestamp")) if meta.get("timestamp") else None,
        mtime=datetime.fromtimestamp(path.stat().st_mtime, tz=UTC),
        prompt_chars=prompt_chars,
        response_chars=response_chars,
        prompt_tokens_est=prompt_tokens_est,
        response_tokens_est=response_tokens_est,
        prompt_tokens_source=prompt_tokens_source,
        response_tokens_source=response_tokens_source,
        rate_model=rate_model_label,
        used_default_rate=False,
        cost_usd_est=cost_usd_est,
        codex_account=meta.get("codex_account") if isinstance(meta.get("codex_account"), str) else None,
    )


def load_cost_records(
    *,
    root: Path | None = None,
    rates_path: Path | None = None,
    level: str | None = None,
    slug: str | None = None,
) -> list[CostRecord]:
    rates = load_cost_rates(rates_path)
    records: list[CostRecord] = []
    for path in _iter_dispatch_meta_files(root=root, level=level, slug=slug):
        meta = _read_json(path)
        if meta is None:
            continue
        records.append(_record_from_meta(path, meta, rates))
    return records


def _usage_day_from_name(path: Path) -> date | None:
    stem = path.stem
    if not stem.startswith("usage_"):
        return None
    try:
        return date.fromisoformat(stem.rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return None


def count_runtime_calls(
    *,
    days: int | None,
    now: datetime | None = None,
    usage_dir: Path | None = None,
    unreadable: dict[str, int] | None = None,
) -> int:
    """Count runtime usage rows (batch_state/api_usage/usage_*.jsonl) for a window.

    Runtime rows record every fleet invoke but carry no reliable token data,
    so they are surfaced as a call count only — never folded into USD estimates.
    Day granularity: a N-day window covers the last N calendar days, which is a
    slight superset of the cost window's exact N*24h mtime cutoff.
    """
    counts = unreadable if unreadable is not None else {"files": 0, "lines": 0, "records": 0}
    directory = usage_dir or state_paths.api_usage_dir(state_root())
    if not directory.exists():
        return 0
    today = (now or datetime.now(UTC)).date()
    earliest = None if days is None else today - timedelta(days=max(1, days) - 1)
    total = 0
    for path in sorted(directory.glob("usage_*.jsonl")):
        if earliest is not None:
            day = _usage_day_from_name(path)
            if day is None or day < earliest or day > today:
                continue
        total += sum(1 for _ in _iter_usage_records(path, counts))
    if any(counts.values()):
        logging.getLogger(__name__).warning("Runtime call count: unreadable usage records %s", counts)
    return total


def _filter_records(
    records: Iterable[CostRecord],
    *,
    track: str | None = None,
    level: str | None = None,
    slug: str | None = None,
    phase: str | None = None,
    since: datetime | None = None,
) -> list[CostRecord]:
    target_level = level or track
    filtered: list[CostRecord] = []
    for record in records:
        if target_level and record.level != target_level:
            continue
        if slug and record.slug != slug:
            continue
        if phase and record.phase != phase:
            continue
        if since and record.mtime < since:
            continue
        filtered.append(record)
    return filtered


def _new_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "ok_calls": 0,
        "prompt_chars": 0,
        "response_chars": 0,
        "prompt_tokens_est": 0,
        "response_tokens_est": 0,
        "cost_usd_est": 0.0,
        "unpriced_calls": 0,
    }


def _add_to_bucket(bucket: dict[str, Any], record: CostRecord) -> None:
    bucket["calls"] += 1
    bucket["ok_calls"] += int(record.ok)
    bucket["prompt_chars"] += record.prompt_chars
    bucket["response_chars"] += record.response_chars
    bucket["prompt_tokens_est"] += record.prompt_tokens_est
    bucket["response_tokens_est"] += record.response_tokens_est
    if record.cost_usd_est is None:
        bucket["unpriced_calls"] += 1
    else:
        bucket["cost_usd_est"] += record.cost_usd_est


def _bucket_to_dict(name: str, bucket: dict[str, Any]) -> dict[str, Any]:
    unpriced = int(bucket["unpriced_calls"])
    cost: float | str = "unknown" if unpriced > 0 else round(float(bucket["cost_usd_est"]), 6)
    return {
        "name": name,
        "calls": int(bucket["calls"]),
        "ok_calls": int(bucket["ok_calls"]),
        "prompt_chars": int(bucket["prompt_chars"]),
        "response_chars": int(bucket["response_chars"]),
        "prompt_tokens_est": int(bucket["prompt_tokens_est"]),
        "response_tokens_est": int(bucket["response_tokens_est"]),
        "cost_usd_est": cost,
        "unpriced_calls": unpriced,
    }


def build_cost_summary(
    *,
    records: Sequence[CostRecord] | None = None,
    root: Path | None = None,
    rates_path: Path | None = None,
    track: str | None = None,
    level: str | None = None,
    slug: str | None = None,
    phase: str | None = None,
    since: datetime | None = None,
) -> dict[str, Any]:
    source_records = list(records) if records is not None else load_cost_records(root=root, rates_path=rates_path)
    bloat_threshold = _prompt_bloat_threshold(rates_path)
    filtered = _filter_records(source_records, track=track, level=level, slug=slug, phase=phase, since=since)

    totals = _new_bucket()
    by_phase: dict[str, dict[str, Any]] = defaultdict(_new_bucket)
    by_model: dict[str, dict[str, Any]] = defaultdict(_new_bucket)
    by_module: dict[str, dict[str, Any]] = defaultdict(_new_bucket)
    phase_prompt_sizes: dict[str, list[int]] = defaultdict(list)
    unknown_models: set[str] = set()
    counts: Counter[str] = Counter()

    for record in filtered:
        _add_to_bucket(totals, record)
        _add_to_bucket(by_phase[record.phase], record)
        _add_to_bucket(by_model[record.model], record)
        _add_to_bucket(by_module[f"{record.level}/{record.slug}"], record)
        if record.prompt_chars > 0:
            phase_prompt_sizes[record.phase].append(record.prompt_chars)

        if record.prompt_tokens_source == "backfilled_chars":
            counts["backfilled_prompt"] += 1
        elif record.prompt_tokens_source == "missing":
            counts["missing_prompt"] += 1
        if record.response_tokens_source == "backfilled_chars":
            counts["backfilled_response"] += 1
        elif record.response_tokens_source == "missing":
            counts["missing_response"] += 1
        if record.model_source != "stored":
            counts[f"model_{record.model_source}"] += 1
        if record.cost_usd_est is None:
            unknown_models.add(record.model)

    warnings: list[str] = []
    if counts["backfilled_prompt"] or counts["backfilled_response"]:
        warnings.append(
            "Legacy meta without stored token estimates was backfilled from chars "
            f"({counts['backfilled_prompt']} prompt, {counts['backfilled_response']} response)."
        )
    if counts["missing_prompt"] or counts["missing_response"]:
        warnings.append(
            "Some legacy meta lacked both token estimates and char counts; those records contribute 0 est. tokens "
            f"({counts['missing_prompt']} prompt, {counts['missing_response']} response)."
        )
    if counts["model_agent"] or counts["model_missing"]:
        warnings.append(
            "Some meta lacked a stored model field; report inferred from agent label where possible "
            f"({counts['model_agent']} inferred, {counts['model_missing']} missing)."
        )
    if unknown_models:
        warnings.append(
            "Unknown model prices (cost reported as unknown) for: " + ", ".join(sorted(unknown_models))
        )

    prompt_bloat_watch = []
    for phase_name, values in sorted(
        phase_prompt_sizes.items(), key=lambda item: (_PHASE_SORT.get(item[0], 99), item[0])
    ):
        phase_median = round(median(values))
        if phase_median > bloat_threshold:
            prompt_bloat_watch.append(
                {
                    "phase": phase_name,
                    "median_prompt_chars": phase_median,
                    "calls": len(values),
                }
            )

    per_phase = [
        _bucket_to_dict(name, bucket)
        for name, bucket in sorted(by_phase.items(), key=lambda item: (_PHASE_SORT.get(item[0], 99), item[0]))
    ]
    per_model = [
        _bucket_to_dict(name, bucket)
        for name, bucket in sorted(
            by_model.items(),
            key=lambda item: (1 if item[1]["unpriced_calls"] > 0 else 0, -float(item[1]["cost_usd_est"]), item[0]),
        )
    ]
    top_modules = [
        _bucket_to_dict(name, bucket)
        for name, bucket in sorted(
            by_module.items(),
            key=lambda item: (1 if item[1]["unpriced_calls"] > 0 else 0, -float(item[1]["cost_usd_est"]), item[0]),
        )[:10]
    ]

    scope_parts = []
    if level or track:
        scope_parts.append(f"track={level or track}")
    if slug:
        scope_parts.append(f"module={slug}")
    if phase:
        scope_parts.append(f"phase={phase}")

    return {
        "scope": {
            "track": level or track,
            "slug": slug,
            "phase": phase,
            "label": ", ".join(scope_parts) if scope_parts else "all",
        },
        "since": _isoformat_z(since) if since else None,
        "records_total": len(filtered),
        "totals": _bucket_to_dict("total", totals),
        "per_phase": per_phase,
        "per_model": per_model,
        "top_modules": top_modules,
        "prompt_bloat_watch": prompt_bloat_watch,
        "warnings": warnings,
        "coverage": {
            "backfilled_prompt_records": counts["backfilled_prompt"],
            "backfilled_response_records": counts["backfilled_response"],
            "missing_prompt_records": counts["missing_prompt"],
            "missing_response_records": counts["missing_response"],
            "inferred_model_records": counts["model_agent"],
            "missing_model_records": counts["model_missing"],
        },
        "generated_at": _isoformat_z(datetime.now(UTC)),
    }


def build_cost_windows(
    *,
    root: Path | None = None,
    rates_path: Path | None = None,
    track: str | None = None,
    level: str | None = None,
    slug: str | None = None,
    phase: str | None = None,
    now: datetime | None = None,
    usage_dir: Path | None = None,
) -> dict[str, Any]:
    current_time = now or datetime.now(UTC)
    records = load_cost_records(root=root, rates_path=rates_path)
    windows: dict[str, Any] = {}
    for key, days in _WINDOW_SPECS:
        since = None if days is None else current_time - timedelta(days=days)
        window = build_cost_summary(
            records=records,
            rates_path=rates_path,
            track=track,
            level=level,
            slug=slug,
            phase=phase,
            since=since,
        )
        unreadable = {"files": 0, "lines": 0, "records": 0}
        runtime_calls = count_runtime_calls(days=days, now=current_time, usage_dir=usage_dir, unreadable=unreadable)
        window["runtime_calls_total"] = runtime_calls
        window["unreadable"] = unreadable
        if any(unreadable.values()):
            window["warnings"].append(f"Runtime usage data is incomplete: unreadable usage records {unreadable}.")
        ledger_empty = window["records_total"] == 0 and runtime_calls > 0
        window["ledger_empty"] = ledger_empty
        if ledger_empty:
            window["warnings"] = [
                *window["warnings"],
                f"Dispatch-meta cost ledger is empty for this window, but {runtime_calls} runtime "
                + "call(s) were recorded; those calls are not reflected in the cost estimates.",
            ]
        windows[key] = window
    return {
        "scope": {
            "track": level or track,
            "slug": slug,
            "phase": phase,
        },
        "generated_at": _isoformat_z(current_time),
        "windows": windows,
    }


def _fmt_int(value: int) -> str:
    return f"{value:,}"


def _fmt_cost(value: float | str | None, *, with_unit: bool = False) -> str:
    if value is None or value == "unknown":
        return "unknown"
    formatted = f"~${float(value):.2f}"
    return f"{formatted} USD" if with_unit else formatted


def _ansi(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m"


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))
    fmt = "  ".join("{:<" + str(width) + "}" for width in widths)
    lines = [fmt.format(*headers), fmt.format(*["-" * width for width in widths])]
    lines.extend(fmt.format(*row) for row in rows)
    return "\n".join(lines)


def render_terminal(summary: dict[str, Any]) -> str:
    totals = summary["totals"]
    lines = [
        _ansi("1;36", f"Estimated cost report [{summary['scope']['label']}]"),
        f"Calls: {totals['calls']}  Prompt est.: {_fmt_int(totals['prompt_tokens_est'])}  "
        + f"Output est.: {_fmt_int(totals['response_tokens_est'])}  "
        + f"Cost est.: {_ansi('1;32', _fmt_cost(totals['cost_usd_est'], with_unit=True))}",
    ]
    if summary["since"]:
        lines.append(f"Since mtime: {summary['since']}")
    if summary["warnings"]:
        lines.append(_ansi("1;33", "Warnings"))
        lines.extend(f"- {warning}" for warning in summary["warnings"])

    if summary["per_phase"]:
        phase_rows = [
            [
                item["name"],
                str(item["calls"]),
                _fmt_int(int(item["prompt_tokens_est"])),
                _fmt_int(int(item["response_tokens_est"])),
                _fmt_cost(item["cost_usd_est"]),
            ]
            for item in summary["per_phase"]
        ]
        lines.append(_ansi("1;34", "Per-Phase"))
        lines.append(_table(["phase", "calls", "prompt est.", "output est.", "usd est."], phase_rows))

    if summary["per_model"]:
        model_rows = [
            [
                item["name"],
                str(item["calls"]),
                _fmt_int(int(item["prompt_tokens_est"])),
                _fmt_int(int(item["response_tokens_est"])),
                _fmt_cost(item["cost_usd_est"]),
            ]
            for item in summary["per_model"]
        ]
        lines.append(_ansi("1;34", "Per-Model"))
        lines.append(_table(["model", "calls", "prompt est.", "output est.", "usd est."], model_rows))

    if summary["top_modules"]:
        module_rows = [
            [
                item["name"],
                str(item["calls"]),
                _fmt_int(int(item["prompt_tokens_est"])),
                _fmt_int(int(item["response_tokens_est"])),
                _fmt_cost(item["cost_usd_est"]),
            ]
            for item in summary["top_modules"]
        ]
        lines.append(_ansi("1;34", "Top 10 Modules"))
        lines.append(_table(["module", "calls", "prompt est.", "output est.", "usd est."], module_rows))

    if summary["prompt_bloat_watch"]:
        lines.append(_ansi("1;31", "Prompt Bloat Watch"))
        lines.extend(
            f"- {item['phase']}: median prompt_chars={_fmt_int(int(item['median_prompt_chars']))} across {item['calls']} call(s)"
            for item in summary["prompt_bloat_watch"]
        )

    return "\n".join(lines)


def render_markdown(summary: dict[str, Any]) -> str:
    totals = summary["totals"]
    lines = [
        f"## Estimated Cost Report `{summary['scope']['label']}`",
        "",
        f"- Calls: {totals['calls']}",
        f"- Prompt tokens est.: {_fmt_int(int(totals['prompt_tokens_est']))}",
        f"- Output tokens est.: {_fmt_int(int(totals['response_tokens_est']))}",
        f"- USD est.: {_fmt_cost(totals['cost_usd_est'], with_unit=True)}",
    ]
    if summary["since"]:
        lines.append(f"- Since mtime: {summary['since']}")
    if summary["warnings"]:
        lines.extend(["", "### Warnings"])
        lines.extend(f"- {warning}" for warning in summary["warnings"])

    def add_table(title: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        lines.extend(
            [
                "",
                f"### {title}",
                "",
                "| Name | Calls | Prompt est. | Output est. | USD est. |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in rows:
            lines.append(
                f"| {row['name']} | {row['calls']} | {_fmt_int(int(row['prompt_tokens_est']))} | "
                f"{_fmt_int(int(row['response_tokens_est']))} | {_fmt_cost(row['cost_usd_est'])} |"
            )

    add_table("Per-Phase", summary["per_phase"])
    add_table("Per-Model", summary["per_model"])
    add_table("Top 10 Most Expensive Modules", summary["top_modules"])

    if summary["prompt_bloat_watch"]:
        lines.extend(["", "### Prompt Bloat Watch"])
        lines.extend(
            f"- `{item['phase']}` median prompt_chars={_fmt_int(int(item['median_prompt_chars']))} across {item['calls']} call(s)"
            for item in summary["prompt_bloat_watch"]
        )
    return "\n".join(lines)


def _parse_module_arg(value: str) -> tuple[str, str]:
    level, sep, slug = value.partition("/")
    if not sep or not level or not slug:
        raise ValueError(f"Invalid --module value: {value!r}. Expected LEVEL/slug.")
    return level, slug


def _summary_from_args(args: argparse.Namespace) -> dict[str, Any]:
    since = _parse_since_date(args.since) if args.since else None
    if args.module:
        level, slug = _parse_module_arg(args.module)
        return build_cost_summary(level=level, slug=slug, since=since)
    if args.track:
        return build_cost_summary(track=args.track, since=since)
    if args.phase:
        return build_cost_summary(phase=args.phase, since=since)
    return build_cost_summary(since=since)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Estimate dispatch token usage and USD cost from meta logs.")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--track", help="Track / level id, e.g. a1")
    scope.add_argument("--module", help="Module path, e.g. a1/my-family")
    scope.add_argument("--phase", help="Phase name across all modules, e.g. write")
    scope.add_argument("--all", action="store_true", help="Grand total across all dispatch meta")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    output.add_argument("--markdown", action="store_true", help="Emit Markdown")
    parser.add_argument("--since", help="Filter by meta file mtime, YYYY-MM-DD")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        summary = _summary_from_args(args)
    except ValueError as exc:
        parser.error(str(exc))
        return 2

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    elif args.markdown:
        print(render_markdown(summary))
    else:
        print(render_terminal(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
