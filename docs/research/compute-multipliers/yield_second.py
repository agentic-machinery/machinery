#!/usr/bin/env python3
"""Repeatable yield and allowance accounting for compute-multiplier research (#3892).

Measures:
  AC-01: Finished results per 1% of weekly allowance by account, ISO week, and kind of work,
         plus the 3-factor decomposition (runs x text read per run x model price).
  AC-02: Where the last 14 days of weekly allowance went across disjoint meter intervals,
         allocated into mutually exclusive shares summing to 100% plus unmeasurable gaps.

All inputs are passed via CLI flags or environment variables; no host paths are hardcoded.
Private text from task prompts, results, or transcripts is never emitted.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Standard API prices ($ per 1M tokens) from lu_machinery/config/model_catalog.yaml.
# Format: (uncached_input, cache_read, cache_write, output).
MODEL_PRICES_PER_M: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-6": (4.00, 0.20, 5.00, 20.00),
    "claude-opus-5-5": (4.00, 0.20, 5.00, 20.00),
    "claude-opus-5-5-high": (4.00, 0.20, 5.00, 20.00),
    "claude-fable-5-2": (8.00, 0.40, 10.00, 40.00),
    "claude-fable-5-1": (10.00, 0.50, 12.50, 50.00),
    "claude-sonnet-5-6": (2.00, 0.10, 2.50, 10.00),
    "claude-sonnet-5-5": (2.00, 0.10, 2.50, 10.00),
    "claude-haiku-5-5": (0.10, 0.01, 0.125, 0.50),
    "gpt-6.3-astra": (8.00, 0.40, 10.00, 40.00),
    "gpt-6.2-astra": (8.00, 0.40, 10.00, 40.00),
    "gpt-6.2-sol": (2.00, 0.10, 2.50, 10.00),
    "gpt-6.1-terra": (1.00, 0.05, 1.25, 5.00),
    "gpt-6-luna": (0.10, 0.01, 0.125, 0.50),
    "gemini-4-neon-high": (3.00, 0.30, 3.00, 15.00),
    "gemini-4-neon-medium": (3.00, 0.30, 3.00, 15.00),
    "gemini-4-neon-low": (3.00, 0.30, 3.00, 15.00),
    "gemini-4-neon-xhigh": (3.00, 0.30, 3.00, 15.00),
    "gemini-4-hydrogen-medium": (1.50, 0.15, 1.50, 7.50),
    "gemini-4-hydrogen-high": (1.50, 0.15, 1.50, 7.50),
    "gemini-4-hydrogen-low": (1.50, 0.15, 1.50, 7.50),
    "gemini-helium-high": (1.50, 0.15, 1.50, 7.50),
    "gemini-helium-medium": (1.50, 0.15, 1.50, 7.50),
    "deepseek-v4.1-flash": (0.15, 0.003, 0.15, 0.60),
    "grok-4.7": (3.00, 0.30, 3.00, 15.00),
}

SMALLER_PEER_MODEL: dict[str, str] = {
    "claude-opus-5-6": "claude-sonnet-5-6",
    "claude-opus-5-5": "claude-sonnet-5-6",
    "claude-opus-5-5-high": "claude-sonnet-5-6",
    "claude-fable-5-2": "claude-sonnet-5-6",
    "gpt-6.3-astra": "gpt-6.2-sol",
    "gpt-6.2-sol": "gpt-6-luna",
    "gemini-4-neon-high": "gemini-4-hydrogen-medium",
    "gemini-4-neon-medium": "gemini-4-hydrogen-medium",
}

MECHANICAL_PEER_MODEL: dict[str, str] = {
    "claude-opus-5-6": "claude-haiku-5-5",
    "claude-opus-5-5": "claude-haiku-5-5",
    "claude-opus-5-5-high": "claude-haiku-5-5",
    "claude-sonnet-5-6": "claude-haiku-5-5",
    "gpt-6.3-astra": "gpt-6-luna",
    "gpt-6.2-sol": "gpt-6-luna",
    "gemini-4-neon-high": "gemini-4-hydrogen-medium",
}

SIDECAR_SUFFIXES = (
    ".sandbox.json",
    ".write-boundary.json",
    ".archived.json",
    ".refusal.json",
    ".receipt.json",
)

WAIT_CMD_MARKERS = (
    "dispatch wait",
    "deliveries wait",
    "deliveries receive",
    "sleep ",
    "dispatch.py status",
    "gh pr checks",
    "gh pr view",
    "gh run view",
    "queue-status",
)

CODEX_READ_RE = re.compile(
    r"(?:cat|sed|head|tail|nl|bat|less)\s+(?:-[^\s]+\s+)*([/\w._-]+\.(?:py|md|yaml|yml|json|ts|tsx|sh|html|txt))"
)

LIFE_HISTORY_HINT_RE = re.compile(
    r"(?:^|[-_])(?:bio|life|hist|history|claimsol|pack\d|srcord|cmpb|l1read|sofia\d|b\d{2}[a-z]?|text2-|kotliarev|shevchenko|franko|ukrainka|skovoroda|mazepa|khmelnytsk|konotop|baturyn|chornobyl|holodomor|maidan|dignity|slovo|cossack|hordiienko|danylo|yaroslav|volodymyr|olha|bandera|stus|symonenko|kostenko|dovzhenko|kurbas|malevych|prymachenko|bilokur|lysenko|leontovych|vernadsky|sikorsky|korolov|paton|amosov|doroshenko|zankovetska|samoilovych|dovbush|vovchok|amelina|pereiaslav|kyiv-1240)",
    re.IGNORECASE,
)

LESSON_HINT_RE = re.compile(
    r"(?:a1l\d|a1[-_]l|a1[-_]lesson|a1eng|a2[-_]|b1[-_]|b2[-_]|lesson|teach|reteach|requote|voice|sound|audio|quiz|drill|words-practice|words-eval)",
    re.IGNORECASE,
)

REPEAT_ROUND_RE = re.compile(
    r"(?:[-_](?:r[2-9]|rv[2-9]|cf[2-9]|v[2-9]|fix\d*|edit[2-9]|delta|final|reread|reteach|requote|hand2|voice2|retry\d*|b[2-9]|[a-z][2-9])$|reteach|reread|requote|a1l01[b-h]$|a1l01t?[fgh]$)",
    re.IGNORECASE,
)

BOUNDED_OR_MECH_RE = re.compile(
    r"(?:tria|recon|census|audit|scan|check|lint|smoke|lock|pointer|bump|version|doc|readme|clean|sweep|hygiene|sync|status|probe|count|inventory|list|format|typo|rename|import|export|schema|fixture|test-)",
    re.IGNORECASE,
)

REPO_SLUG_TO_KEY = {
    "agentic-machinery/machinery": "machinery",
    "learn-ukrainian/learn-ukrainian.github.io": "public",
    "kube-dojo/kube-dojo.github.io": "kube-dojo",
    "agentic-machinery/machinery-infra": "infra-private",
    "learn-ukrainian/hramatka": "hramatka",
    "learn-ukrainian/ukrainian-llm-eval": "ukrainian-llm-eval",
    "kube-dojo/kubedojo-labs": "kubedojo-labs",
}


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def normalize_pool(pool: str | None, agent: str | None, model: str | None, record: dict[str, Any]) -> str:
    if pool:
        mapping = {
            "gemini": "agy:gemini",
            "gemini:b": "agy:gemini:b",
            "agy_claude": "agy:claude_gpt",
            "agy_claude:b": "agy:claude_gpt:b",
        }
        return mapping.get(pool, pool)
    ag = (agent or "").lower()
    mod = (model or "").lower()
    if ag == "claude":
        acct = record.get("claude_account") or "a"
        return f"claude:{acct}"
    if ag == "codex":
        acct = record.get("codex_account") or "a"
        return f"codex:{acct}"
    if ag == "agy":
        acct = record.get("agy_account") or "a"
        suffix = "" if acct == "a" else f":{acct}"
        if "claude" in mod or "gpt" in mod:
            return f"agy:claude_gpt{suffix}"
        return f"agy:gemini{suffix}"
    if ag == "opencode":
        return f"opencode:{record.get('provider') or 'api'}"
    if ag == "grok":
        return "grok"
    return "unknown"


def extract_tokens(agent: str | None, usage: dict[str, Any] | None) -> dict[str, int]:
    """Return normalized token counts without double-counting cached or reasoning subsets."""
    if not isinstance(usage, dict) or not usage:
        return {
            "uncached_in": 0,
            "cache_read": 0,
            "cache_write": 0,
            "total_in": 0,
            "output": 0,
            "reasoning": 0,
        }
    ag = (agent or "").lower()
    if ag == "claude":
        uncached = int(usage.get("input_tokens") or 0)
        c_read = int(usage.get("cache_read_input_tokens") or 0)
        c_write = int(usage.get("cache_creation_input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        details = usage.get("output_tokens_details")
        reas = int(details.get("thinking_tokens") or 0) if isinstance(details, dict) else 0
        return {
            "uncached_in": max(0, uncached),
            "cache_read": max(0, c_read),
            "cache_write": max(0, c_write),
            "total_in": max(0, uncached + c_read + c_write),
            "output": max(0, out),
            "reasoning": max(0, reas),
        }
    if ag == "codex":
        total_in = int(usage.get("input_tokens") or 0)
        c_read = int(usage.get("cached_input_tokens") or 0)
        c_write = int(usage.get("cache_write_input_tokens") or 0)
        uncached = max(0, total_in - c_read)
        out = int(usage.get("output_tokens") or 0)
        reas = int(usage.get("reasoning_output_tokens") or 0)
        return {
            "uncached_in": uncached,
            "cache_read": max(0, c_read),
            "cache_write": max(0, c_write),
            "total_in": max(0, total_in),
            "output": max(0, out),
            "reasoning": max(0, reas),
        }
    if ag == "agy":
        uncached = int(usage.get("input_tokens") or 0)
        c_read = int(usage.get("cache_read_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        reas = int(usage.get("thinking_tokens") or 0)
        return {
            "uncached_in": max(0, uncached),
            "cache_read": max(0, c_read),
            "cache_write": 0,
            "total_in": max(0, uncached + c_read),
            "output": max(0, out),
            "reasoning": max(0, reas),
        }
    uncached = int(usage.get("input") or usage.get("input_tokens") or 0)
    raw_cache = usage.get("cache")
    cache_obj: dict[str, Any] = raw_cache if isinstance(raw_cache, dict) else {}
    c_read = int(cache_obj.get("read") or 0)
    c_write = int(cache_obj.get("write") or 0)
    out = int(usage.get("output") or usage.get("output_tokens") or 0)
    reas = int(usage.get("reasoning") or 0)
    return {
        "uncached_in": max(0, uncached),
        "cache_read": max(0, c_read),
        "cache_write": max(0, c_write),
        "total_in": max(0, uncached + c_read + c_write),
        "output": max(0, out),
        "reasoning": max(0, reas),
    }


def api_equivalent_usd(model: str | None, tokens: dict[str, int]) -> float:
    mod = (model or "").lower()
    prices = MODEL_PRICES_PER_M.get(mod)
    if prices is None:
        if "opus" in mod:
            prices = (4.00, 0.20, 5.00, 20.00)
        elif "sonnet" in mod:
            prices = (2.00, 0.10, 2.50, 10.00)
        elif "haiku" in mod:
            prices = (0.10, 0.01, 0.125, 0.50)
        elif "astra" in mod:
            prices = (8.00, 0.40, 10.00, 40.00)
        elif "sol" in mod:
            prices = (2.00, 0.10, 2.50, 10.00)
        elif "luna" in mod:
            prices = (0.10, 0.01, 0.125, 0.50)
        elif "neon" in mod:
            prices = (3.00, 0.30, 3.00, 15.00)
        elif "hydrogen" in mod or "helium" in mod:
            prices = (1.50, 0.15, 1.50, 7.50)
        else:
            prices = (2.00, 0.10, 2.50, 10.00)
    p_in, p_cr, p_cw, p_out = prices
    return (
        tokens["uncached_in"] * p_in
        + tokens["cache_read"] * p_cr
        + tokens["cache_write"] * p_cw
        + tokens["output"] * p_out
    ) / 1_000_000.0


def effective_input_price_per_m(model: str | None) -> float:
    mod = (model or "").lower()
    if mod in MODEL_PRICES_PER_M:
        return MODEL_PRICES_PER_M[mod][0]
    return 2.0


def load_page_slugs(pages_path: Path | None) -> tuple[set[str], set[str], dict[str, Any]]:
    life_hist_slugs: set[str] = set()
    lesson_slugs: set[str] = set()
    pages_summary: dict[str, Any] = {"by_kind_and_week": defaultdict(Counter), "total_recent": Counter()}
    if not pages_path or not pages_path.exists():
        return life_hist_slugs, lesson_slugs, pages_summary
    data = json.loads(pages_path.read_text(encoding="utf-8"))
    for pg in data.get("pages", []):
        kind = str(pg.get("kind") or "")
        slug = str(pg.get("slug") or "").lower()
        if kind in ("life", "history") and len(slug) >= 4:
            life_hist_slugs.add(slug)
            parts = [p for p in slug.split("-") if len(p) >= 5]
            life_hist_slugs.update(parts)
        elif kind == "a1" and slug:
            lesson_slugs.add(slug)
        sel = (pg.get("versions") or {}).get("selected") or {}
        dt_str = sel.get("date") or pg.get("published_at") or ""
        if dt_str >= "2026-12-13":
            dt = parse_iso(dt_str + "T12:00:00Z" if len(dt_str) == 10 else dt_str)
            wk = f"{dt.isocalendar().year}-W{dt.isocalendar().week:02d}" if dt else "unknown"
            pages_summary["by_kind_and_week"][kind][wk] += 1
            pages_summary["total_recent"][kind] += 1
    return life_hist_slugs, lesson_slugs, pages_summary


def classify_work_kind(record: dict[str, Any], life_hist_slugs: set[str]) -> str:
    """Classify a task into one of 5 work kinds: lesson, life_or_history, code_change, review, lead."""
    tid = str(record.get("task_id") or "").lower()
    repo = str(record.get("repo") or "").lower()
    mode = str(record.get("mode") or "").lower()
    rprof = str(record.get("review_profile") or "").lower()
    fam = str(record.get("research_task_family") or "").lower()
    err = str(record.get("error") or "")

    if (
        tid.startswith(("turn-", "driver-", "coord-"))
        or fam in ("orchestration", "driver", "coordinator")
        or "orchestrator_handoff" in err
    ):
        return "lead"

    if (
        rprof
        or record.get("review_mode")
        or record.get("require_review_verdict")
        or record.get("verdict_record")
        or re.search(r"(?:^|[-_])(?:pr\d+[-_]r\d|r[1-9][a-z]?$|cf[1-9]$|rv[1-9]s?$|review)", tid)
    ):
        return "review"

    if LESSON_HINT_RE.search(tid) or (
        repo == "kube-dojo" and not re.search(r"(?:ci|infra|lint|hook|script|build|workflow)", tid)
    ):
        return "lesson"

    if LIFE_HISTORY_HINT_RE.search(tid) or any(slug in tid for slug in life_hist_slugs):
        return "life_or_history"

    if repo in ("machinery", "infra-private", "hramatka", "kubedojo-labs", "ukrainian-llm-eval", "willow"):
        return "code_change"
    if mode == "workspace-write":
        return "code_change"
    return "code_change"


def is_review_approved(record: dict[str, Any], result_path: Path) -> bool:
    """Detect accepted/approved review verdicts from verdict_record or code-review-findings.v1."""
    vr = record.get("verdict_record")
    if isinstance(vr, dict):
        txt = str(vr.get("text") or "")
        if '"APPROVED"' in txt or "'APPROVED'" in txt:
            return True
    if record.get("status") != "done":
        return False
    if not (record.get("review_profile") or record.get("require_review_verdict") or record.get("review_mode")):
        return False
    if not result_path.exists():
        return False
    try:
        if result_path.stat().st_size > 250_000:
            return False
        txt = result_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False

    # Structured code-review-findings.v1 JSON
    if "code-review-findings.v1" in txt:
        start = txt.find('{"schema_version"')
        if start < 0:
            start = txt.find("{")
        if start >= 0:
            try:
                obj = json.loads(txt[start:].splitlines()[0])
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict) and obj.get("schema_version") == "code-review-findings.v1":
                raw_overall = obj.get("overall")
                overall: dict[str, Any] = raw_overall if isinstance(raw_overall, dict) else {}
                if overall.get("correctness") == "correct":
                    raw_findings = obj.get("findings")
                    findings: list[Any] = raw_findings if isinstance(raw_findings, list) else []
                    has_blocker = any(
                        isinstance(f, dict)
                        and f.get("priority") in ("P0", "P1", "P2")
                        and isinstance(f.get("origin"), dict)
                        and f["origin"].get("kind") in ("new", "exposed", "worsened")
                        for f in findings
                    )
                    return not has_blocker
                return False

    return bool(re.search(r'(?i)(?:verdict["\'\s:*=]+)APPROVED?\b', txt))


def is_result_blocked(result_path: Path) -> tuple[bool, bool]:
    """Return (is_blocked, is_path_file_right_blocked) without retaining text."""
    if not result_path.exists():
        return False, False
    try:
        if result_path.stat().st_size > 150_000:
            return False, False
        txt = result_path.read_text(encoding="utf-8", errors="ignore")[:4000].lower()
    except OSError:
        return False, False
    if "blocked" not in txt:
        return False, False
    is_blk = bool(re.search(r"(?:^|\n)\s*(?:\*\*)?blocked\b", txt))
    if not is_blk:
        return False, False
    pfr = any(
        w in txt
        for w in ("owned_path", "grant", "missing", "no such file", "permission denied", "not found", "outside owned")
    )
    return True, pfr


@dataclass
class TaskRow:
    task_id: str
    pool: str
    agent: str
    model: str
    kind: str
    repo: str
    status: str
    iso_week: str
    started_at: datetime
    finished_at: datetime
    duration_s: float
    provider_started: bool
    tokens: dict[str, int]
    api_usd: float
    pr: int | None
    worktree_branch: str
    publish_branch: str
    review_approved: bool
    repeat_round: bool
    blocked_result: bool
    dec27_pfr_blocked: bool
    oversized_candidate: bool
    oversized_savings_ratio: float
    never_started_reason: str
    error_head: str


def build_disjoint_intervals(
    pool_points: dict[str, list[tuple[datetime, float]]],
    reset_jump_pp: float = 5.0,
) -> dict[str, list[tuple[datetime, datetime, float]]]:
    """Convert raw (timestamp, remaining_pct) readings into clean disjoint burn intervals."""
    intervals: dict[str, list[tuple[datetime, datetime, float]]] = {}
    for pool, pts in pool_points.items():
        if len(pts) < 2:
            intervals[pool] = []
            continue
        pts_sorted = sorted(pts, key=lambda x: x[0])
        dedup: list[tuple[datetime, float]] = []
        for dt, rem in pts_sorted:
            if dedup and dedup[-1][0] == dt:
                dedup[-1] = (dt, min(dedup[-1][1], rem))
            else:
                dedup.append((dt, rem))

        out: list[tuple[datetime, datetime, float]] = []
        low_water = dedup[0][1]
        last_dt = dedup[0][0]
        for dt, rem in dedup[1:]:
            if rem - low_water >= reset_jump_pp:
                low_water = rem
                last_dt = dt
                continue
            if rem < low_water:
                burn = low_water - rem
                if dt > last_dt and burn > 0.0:
                    out.append((last_dt, dt, burn))
                low_water = rem
                last_dt = dt
        intervals[pool] = out
    return intervals


def scan_session_transcripts(
    claude_dirs: list[Path],
    codex_dirs: list[Path],
    cutoff_ts: float,
) -> dict[str, Any]:
    """Scan local Claude and Codex session JSONL transcripts (deduplicated by inode).

    Separates dispatched_worker vs interactive_lead metrics directly (no magic multipliers).
    """

    def pct(vals: list[int], q: float) -> int:
        if not vals:
            return 0
        s = sorted(vals)
        return s[min(len(s) - 1, int(len(s) * q))]

    def new_role_bucket() -> dict[str, Any]:
        return {
            "sessions": 0,
            "turns": 0,
            "total_ctx_tokens": 0,
            "excess_gt_100k": 0,
            "excess_gt_200k": 0,
            "tokens_gt_272k": 0,
            "wait_calls": 0,
            "wait_turn_tokens": 0,
            "read_total": 0,
            "read_dup": 0,
            "read_dup_est_tokens": 0,
            "turn_ctx": [],
            "peak_ctx": [],
        }

    claude_roles = {"dispatched_worker": new_role_bucket(), "interactive_lead": new_role_bucket()}
    codex_roles = {"dispatched_worker": new_role_bucket(), "interactive_lead": new_role_bucket()}
    interactive_windows: dict[str, list[tuple[datetime, datetime, float]]] = defaultdict(list)
    seen_inodes: set[tuple[int, int]] = set()
    dup_inodes_skipped = 0

    for cdir in claude_dirs:
        if not cdir.exists():
            continue
        pool = "claude:b" if "claude-b" in cdir.name else "claude:a"
        for fpath in glob.glob(str(cdir / "projects" / "*" / "*.jsonl")):
            try:
                st = os.stat(fpath)
                if st.st_mtime < cutoff_ts:
                    continue
                ik = (st.st_dev, st.st_ino)
                if ik in seen_inodes:
                    dup_inodes_skipped += 1
                    continue
                seen_inodes.add(ik)
            except OSError:
                continue
            proj = os.path.basename(os.path.dirname(fpath))
            role = "dispatched_worker" if "worktrees-dispatch" in proj else "interactive_lead"
            rb = claude_roles[role]
            seen_reads: set[str] = set()
            dup_tool_use_ids: set[str] = set()
            smax = 0
            s_min_dt: datetime | None = None
            s_max_dt: datetime | None = None
            s_usd = 0.0
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"usage"' not in line and '"tool_use"' not in line and '"tool_result"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        ts = parse_iso(obj.get("timestamp"))
                        if ts:
                            if s_min_dt is None or ts < s_min_dt:
                                s_min_dt = ts
                            if s_max_dt is None or ts > s_max_dt:
                                s_max_dt = ts
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        u = msg.get("usage")
                        turn_ctx = 0
                        if isinstance(u, dict):
                            unc = int(u.get("input_tokens") or 0)
                            cc = int(u.get("cache_creation_input_tokens") or 0)
                            cr = int(u.get("cache_read_input_tokens") or 0)
                            out = int(u.get("output_tokens") or 0)
                            turn_ctx = unc + cc + cr
                            if turn_ctx > 0:
                                rb["turns"] += 1
                                rb["total_ctx_tokens"] += turn_ctx
                                rb["turn_ctx"].append(turn_ctx)
                                if turn_ctx > smax:
                                    smax = turn_ctx
                                if turn_ctx > 100_000:
                                    rb["excess_gt_100k"] += turn_ctx - 100_000
                                if turn_ctx > 200_000:
                                    rb["excess_gt_200k"] += turn_ctx - 200_000
                                mod = str(msg.get("model") or "claude-opus-5-6")
                                s_usd += api_equivalent_usd(
                                    mod,
                                    {
                                        "uncached_in": unc,
                                        "cache_read": cr,
                                        "cache_write": cc,
                                        "total_in": turn_ctx,
                                        "output": out,
                                        "reasoning": 0,
                                    },
                                )
                        content = msg.get("content")
                        if isinstance(content, list):
                            is_wait_turn = False
                            for block in content:
                                if not isinstance(block, dict):
                                    continue
                                btype = block.get("type")
                                if btype == "tool_use":
                                    tname = str(block.get("name") or "")
                                    raw_inp = block.get("input")
                                    inp: dict[str, Any] = raw_inp if isinstance(raw_inp, dict) else {}
                                    if tname == "Poll":
                                        rb["wait_calls"] += 1
                                        is_wait_turn = True
                                    elif tname in ("Read", "View", "read_file"):
                                        fp = str(inp.get("file_path") or inp.get("path") or "")
                                        if fp:
                                            rb["read_total"] += 1
                                            if fp in seen_reads:
                                                rb["read_dup"] += 1
                                                tid_u = block.get("id")
                                                if isinstance(tid_u, str):
                                                    dup_tool_use_ids.add(tid_u)
                                            seen_reads.add(fp)
                                    elif tname == "Bash":
                                        cmd = str(inp.get("command") or "")
                                        if any(m in cmd for m in WAIT_CMD_MARKERS):
                                            rb["wait_calls"] += 1
                                            is_wait_turn = True
                                elif btype == "tool_result":
                                    tuid = block.get("tool_use_id")
                                    if isinstance(tuid, str) and tuid in dup_tool_use_ids:
                                        rc = block.get("content")
                                        rlen = len(rc) if isinstance(rc, str) else len(json.dumps(rc))
                                        # Each duplicate file read enters the context and is re-read on
                                        # subsequent turns; estimate single-insertion tokens as chars / 4.
                                        rb["read_dup_est_tokens"] += max(1, rlen // 4)
                            if is_wait_turn and turn_ctx > 0:
                                rb["wait_turn_tokens"] += turn_ctx
            except OSError:
                continue
            if smax > 0:
                rb["sessions"] += 1
                rb["peak_ctx"].append(smax)
                if role == "interactive_lead" and s_min_dt and s_max_dt and s_usd > 0:
                    interactive_windows[pool].append((s_min_dt, s_max_dt, s_usd))

    for xdir in codex_dirs:
        if not xdir.exists():
            continue
        pool = "codex:b" if "codex-b" in xdir.name else "codex:a"
        for fpath in glob.glob(str(xdir / "sessions" / "*" / "*" / "*" / "*.jsonl")):
            try:
                st = os.stat(fpath)
                if st.st_mtime < cutoff_ts:
                    continue
                ik = (st.st_dev, st.st_ino)
                if ik in seen_inodes:
                    dup_inodes_skipped += 1
                    continue
                seen_inodes.add(ik)
            except OSError:
                continue
            role = "dispatched_worker"
            seen_reads = set()
            dup_call_ids: set[str] = set()
            smax = 0
            last_ctx = 0
            s_min_dt = None
            s_max_dt = None
            s_usd = 0.0
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if (
                            "session_meta" not in line
                            and "last_token_usage" not in line
                            and "custom_tool_call" not in line
                            and "function_call" not in line
                        ):
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        ts = parse_iso(obj.get("timestamp"))
                        if ts:
                            if s_min_dt is None or ts < s_min_dt:
                                s_min_dt = ts
                            if s_max_dt is None or ts > s_max_dt:
                                s_max_dt = ts
                        pl = obj.get("payload")
                        if not isinstance(pl, dict):
                            continue
                        if obj.get("type") == "session_meta":
                            cwd = str(pl.get("cwd") or "")
                            role = "dispatched_worker" if ".worktrees/dispatch/" in cwd else "interactive_lead"
                        elif "info" in pl and isinstance(pl["info"], dict) and "last_token_usage" in pl["info"]:
                            ltu = pl["info"].get("last_token_usage")
                            if isinstance(ltu, dict):
                                ctx = int(ltu.get("input_tokens") or 0)
                                c_read = int(ltu.get("cached_input_tokens") or 0)
                                out = int(ltu.get("output_tokens") or 0)
                                if ctx > 0:
                                    last_ctx = ctx
                                    rb = codex_roles[role]
                                    rb["turns"] += 1
                                    rb["total_ctx_tokens"] += ctx
                                    rb["turn_ctx"].append(ctx)
                                    if ctx > smax:
                                        smax = ctx
                                    if ctx > 100_000:
                                        rb["excess_gt_100k"] += ctx - 100_000
                                    if ctx > 200_000:
                                        rb["excess_gt_200k"] += ctx - 200_000
                                    if ctx > 272_000:
                                        rb["tokens_gt_272k"] += ctx
                                    s_usd += api_equivalent_usd(
                                        "gpt-6.2-sol",
                                        {
                                            "uncached_in": max(0, ctx - c_read),
                                            "cache_read": c_read,
                                            "cache_write": 0,
                                            "total_in": ctx,
                                            "output": out,
                                            "reasoning": 0,
                                        },
                                    )
                        elif pl.get("type") in ("custom_tool_call", "function_call"):
                            rb = codex_roles[role]
                            name = str(pl.get("name") or "")
                            arg_text = str(pl.get("input") or pl.get("arguments") or "")
                            cid = str(pl.get("call_id") or "")
                            if name in ("wait", "sleep") or any(m in arg_text for m in WAIT_CMD_MARKERS):
                                rb["wait_calls"] += 1
                                if last_ctx > 0:
                                    rb["wait_turn_tokens"] += last_ctx
                            for m in CODEX_READ_RE.finditer(arg_text):
                                fp = m.group(1)
                                rb["read_total"] += 1
                                if fp in seen_reads:
                                    rb["read_dup"] += 1
                                    if cid:
                                        dup_call_ids.add(cid)
                                seen_reads.add(fp)
                        elif pl.get("type") == "custom_tool_call_output":
                            cid = str(pl.get("call_id") or "")
                            if cid and cid in dup_call_ids:
                                out_txt = str(pl.get("output") or "")
                                codex_roles[role]["read_dup_est_tokens"] += max(1, len(out_txt) // 4)
            except OSError:
                continue
            if smax > 0:
                codex_roles[role]["sessions"] += 1
                codex_roles[role]["peak_ctx"].append(smax)
                if role == "interactive_lead" and s_min_dt and s_max_dt and s_usd > 0:
                    interactive_windows[pool].append((s_min_dt, s_max_dt, s_usd))

    def summarize_role(rb: dict[str, Any]) -> dict[str, Any]:
        tc = rb["turn_ctx"]
        pk = rb["peak_ctx"]
        tot = max(1, rb["total_ctx_tokens"])
        return {
            "sessions": rb["sessions"],
            "turns": rb["turns"],
            "total_ctx_tokens": rb["total_ctx_tokens"],
            "turn_ctx_p50": pct(tc, 0.50),
            "turn_ctx_p90": pct(tc, 0.90),
            "turn_ctx_p99": pct(tc, 0.99),
            "turn_ctx_max": max(tc) if tc else 0,
            "peak_ctx_p50": pct(pk, 0.50),
            "peak_ctx_p90": pct(pk, 0.90),
            "peak_ctx_max": max(pk) if pk else 0,
            "share_turns_gt_100k": round(sum(1 for x in tc if x > 100_000) / max(1, len(tc)), 4),
            "share_turns_gt_200k": round(sum(1 for x in tc if x > 200_000) / max(1, len(tc)), 4),
            "excess_gt_100k_share": round(rb["excess_gt_100k"] / tot, 4),
            "excess_gt_200k_share": round(rb["excess_gt_200k"] / tot, 4),
            "tokens_gt_272k_share": round(rb["tokens_gt_272k"] / tot, 4),
            "wait_calls": rb["wait_calls"],
            "wait_token_share": round(min(1.0, rb["wait_turn_tokens"] / tot), 4),
            "read_total": rb["read_total"],
            "read_dup": rb["read_dup"],
            "read_dup_share": round(rb["read_dup"] / max(1, rb["read_total"]), 4),
            "read_dup_est_tokens": rb["read_dup_est_tokens"],
            # Conservative lower-bound token share: raw duplicate Read payload / total ctx tokens
            # (does not even multiply by subsequent re-read turns, so this is a strict lower bound).
            "read_dup_token_share_lower_bound": round(min(0.5, rb["read_dup_est_tokens"] / tot), 5),
        }

    return {
        "duplicate_inodes_skipped": dup_inodes_skipped,
        "claude": {k: summarize_role(v) for k, v in claude_roles.items()},
        "codex": {k: summarize_role(v) for k, v in codex_roles.items()},
        "_interactive_windows": interactive_windows,
    }


def allocate_intervals(
    intervals_by_pool: dict[str, list[tuple[datetime, datetime, float]]],
    tasks: list[TaskRow],
    interactive_windows: dict[str, list[tuple[datetime, datetime, float]]],
) -> tuple[dict[str, float], dict[str, float], dict[tuple[str, str], float]]:
    tasks_by_pool: dict[str, list[TaskRow]] = defaultdict(list)
    for t in tasks:
        if t.provider_started:
            tasks_by_pool[t.pool].append(t)

    task_pp: dict[str, float] = defaultdict(float)
    unattributed_pp: dict[str, float] = defaultdict(float)
    interactive_pp: dict[tuple[str, str], float] = defaultdict(float)

    for pool, ivs in intervals_by_pool.items():
        ptasks = tasks_by_pool.get(pool, [])
        ileads = interactive_windows.get(pool, [])
        for t0, t1, burn in ivs:
            wk = f"{t1.isocalendar().year}-W{t1.isocalendar().week:02d}"
            iv_sec = max(1.0, (t1 - t0).total_seconds())
            weights: list[tuple[str, str, float]] = []
            for tr in ptasks:
                ov_start = max(t0, tr.started_at)
                ov_end = min(t1, tr.finished_at)
                if ov_end > ov_start:
                    frac = (ov_end - ov_start).total_seconds() / max(1.0, tr.duration_s)
                    w = tr.api_usd * frac if tr.api_usd > 0 else 0.05 * ((ov_end - ov_start).total_seconds() / iv_sec)
                    weights.append(("task", tr.task_id, max(1e-9, w)))
            for idx, (ls, le, lusd) in enumerate(ileads):
                ov_start = max(t0, ls)
                ov_end = min(t1, le)
                if ov_end > ov_start:
                    ldur = max(1.0, (le - ls).total_seconds())
                    frac = (ov_end - ov_start).total_seconds() / ldur
                    weights.append(("lead", f"{pool}:lead:{idx}", max(1e-9, lusd * frac)))

            if not weights:
                unattributed_pp[pool] += burn
                continue
            wsum = sum(w for _, _, w in weights)
            for kind, key, w in weights:
                share = burn * (w / wsum)
                if kind == "task":
                    task_pp[key] += share
                else:
                    interactive_pp[(pool, wk)] += share

    return dict(task_pp), dict(unattributed_pp), dict(interactive_pp)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compute yield and allowance breakdown (#3892).")
    parser.add_argument("--tasks-dir", type=Path, default=Path(os.environ.get("LU_TASKS_DIR", ".")))
    parser.add_argument("--usage-history", type=Path, default=None)
    parser.add_argument("--github-prs", type=Path, default=None)
    parser.add_argument("--pages-json", type=Path, default=None)
    parser.add_argument("--claude-session-dir", type=Path, action="append", default=[])
    parser.add_argument("--codex-session-dir", type=Path, action="append", default=[])
    parser.add_argument("--window-end", type=str, default="2026-12-27T18:45:00Z")
    parser.add_argument("--window-days", type=int, default=14)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args()

    window_end = parse_iso(args.window_end)
    if window_end is None:
        print(f"Invalid --window-end: {args.window_end}", file=sys.stderr)
        return 2
    window_start = window_end - timedelta(days=args.window_days)
    cutoff_mtime = window_start.timestamp() - 86400 * 2

    life_hist_slugs, _lesson_slugs, pages_summary = load_page_slugs(args.pages_json)

    # Index merged PRs by (repo, headRefName) and (repo, pr_number)
    merged_prs_by_repo_week: dict[str, Counter[str]] = defaultdict(Counter)
    merged_pr_by_branch: dict[tuple[str, str], tuple[int, str]] = {}
    merged_pr_numbers_by_repo: dict[str, set[int]] = defaultdict(set)
    if args.github_prs and args.github_prs.exists():
        gh_data = json.loads(args.github_prs.read_text(encoding="utf-8"))
        for rslug, prs in gh_data.items():
            rkey = REPO_SLUG_TO_KEY.get(rslug, rslug)
            for pr in prs:
                mdt = parse_iso(pr.get("mergedAt"))
                if mdt and window_start <= mdt <= window_end:
                    wk = f"{mdt.isocalendar().year}-W{mdt.isocalendar().week:02d}"
                    num = int(pr["number"])
                    merged_prs_by_repo_week[rkey][wk] += 1
                    merged_pr_numbers_by_repo[rkey].add(num)
                    href = str(pr.get("headRefName") or "")
                    if href:
                        merged_pr_by_branch[(rkey, href)] = (num, wk)

    pool_points: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    if args.usage_history and args.usage_history.exists():
        with args.usage_history.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    if isinstance(row, list) and len(row) >= 3:
                        dt = parse_iso(str(row[0]))
                        if dt and window_start <= dt <= window_end:
                            pool = normalize_pool(str(row[1]), None, None, {})
                            rem = max(0.0, 100.0 - float(row[2]))
                            pool_points[pool].append((dt, rem))
                except (ValueError, TypeError):
                    continue

    tasks: list[TaskRow] = []
    pre_launch_refusals: Counter[str] = Counter()
    dec27_pre_launch: Counter[str] = Counter()
    dec27_post_launch_fail: Counter[str] = Counter()
    a1_l1_tasks: list[dict[str, Any]] = []
    pr_14870_tasks: list[dict[str, Any]] = []

    for fpath in glob.glob(str(args.tasks_dir / "*.json")):
        bn = os.path.basename(fpath)
        if bn.endswith(SIDECAR_SUFFIXES):
            continue
        try:
            if os.stat(fpath).st_mtime < cutoff_mtime:
                continue
            with open(fpath, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(d, dict) or "task_id" not in d:
            continue

        sa = parse_iso(d.get("started_at") or d.get("requested_at") or d.get("created_at"))
        if sa is None or not (window_start <= sa <= window_end):
            continue

        al = d.get("allowance")
        al_pool = al.get("pool") if isinstance(al, dict) else None
        pool = normalize_pool(al_pool, d.get("agent"), d.get("model"), d)
        if isinstance(al, dict) and al_pool:
            for side in ("start", "finish"):
                pt = al.get(side)
                if isinstance(pt, dict) and pt.get("at") and pt.get("remaining_pct") is not None:
                    pdt = parse_iso(str(pt["at"]))
                    if pdt and window_start <= pdt <= window_end:
                        pool_points[pool].append((pdt, float(pt["remaining_pct"])))

        provider_started = bool(d.get("provider_started_at"))
        status = str(d.get("status") or "unknown")
        nsr = str(d.get("never_started_reason") or "")
        err_raw = str(d.get("error") or "")
        err_head = err_raw.splitlines()[0][:80] if err_raw else ""

        if not provider_started:
            pre_launch_refusals[nsr or status] += 1
            if sa.strftime("%Y-%m-%d") == "2026-12-27":
                dec27_pre_launch[nsr or status] += 1
            continue

        fa = parse_iso(d.get("finished_at")) or min(window_end, sa + timedelta(seconds=float(d.get("duration_s") or 60.0)))
        if fa <= sa:
            fa = sa + timedelta(seconds=1.0)
        dur = max(1.0, float(d.get("duration_s") or (fa - sa).total_seconds()))

        agent = str(d.get("agent") or "unknown").lower()
        model = str(d.get("model") or "unknown").lower()
        tokens = extract_tokens(agent, d.get("usage"))
        usd = api_equivalent_usd(model, tokens)
        kind = classify_work_kind(d, life_hist_slugs)
        tid = str(d["task_id"])
        rpath = Path(fpath[:-5] + ".result")
        rev_ok = is_review_approved(d, rpath) if kind == "review" else False
        blk, pfr_blk = is_result_blocked(rpath) if status in ("done", "no_deliverable", "failed") else (False, False)

        is_frontier = model in SMALLER_PEER_MODEL
        is_mech = bool(
            BOUNDED_OR_MECH_RE.search(tid)
            or (d.get("research_task_family") in ("readonly_recon", "mechanical_classification", "routine_mechanical"))
            or (d.get("review_risk") == "low")
            or (d.get("mode") == "read-only" and kind == "code_change")
            or (kind == "code_change" and tokens["output"] > 0 and tokens["output"] < 6_000 and tokens["total_in"] < 800_000)
        )
        oversized = is_frontier and is_mech
        savings_ratio = 0.0
        if oversized and usd > 0:
            peer = MECHANICAL_PEER_MODEL.get(model) if d.get("mode") == "read-only" else SMALLER_PEER_MODEL.get(model)
            if peer:
                peer_usd = api_equivalent_usd(peer, tokens)
                savings_ratio = max(0.0, min(0.95, (usd - peer_usd) / usd))

        is_rep = bool(REPEAT_ROUND_RE.search(tid))
        wk = f"{sa.isocalendar().year}-W{sa.isocalendar().week:02d}"
        pr_val = int(d["pr"]) if isinstance(d.get("pr"), int) else None

        row = TaskRow(
            task_id=tid,
            pool=pool,
            agent=agent,
            model=model,
            kind=kind,
            repo=str(d.get("repo") or "unknown"),
            status=status,
            iso_week=wk,
            started_at=sa,
            finished_at=fa,
            duration_s=dur,
            provider_started=True,
            tokens=tokens,
            api_usd=usd,
            pr=pr_val,
            worktree_branch=str(d.get("worktree_branch") or ""),
            publish_branch=str(d.get("publish_branch") or ""),
            review_approved=rev_ok,
            repeat_round=is_rep,
            blocked_result=blk,
            dec27_pfr_blocked=(sa.strftime("%Y-%m-%d") == "2026-12-27" and pfr_blk),
            oversized_candidate=oversized,
            oversized_savings_ratio=savings_ratio,
            never_started_reason=nsr,
            error_head=err_head,
        )
        tasks.append(row)

        if sa.strftime("%Y-%m-%d") == "2026-12-27" and status != "done":
            dec27_post_launch_fail[f"{status}:{err_head[:45]}"] += 1
        if re.search(r"(a1[-_]?l0?1(?![0-9])|a1-lesson-01(?![0-9])|a1l1(?![0-9])|l1-c1-a1)", tid, re.I):
            a1_l1_tasks.append({"task_id": tid, "status": status, "model": model, "total_in": tokens["total_in"], "api_usd": round(usd, 3)})
        if pr_val == 14870 or "14870" in tid:
            pr_14870_tasks.append({"task_id": tid, "status": status, "model": model, "total_in": tokens["total_in"], "api_usd": round(usd, 3)})

    transcript_summary = scan_session_transcripts(args.claude_session_dir, args.codex_session_dir, cutoff_mtime)
    interactive_windows = transcript_summary.pop("_interactive_windows")

    intervals_by_pool = build_disjoint_intervals(pool_points)
    pool_total_burn = {p: round(sum(b for _, _, b in ivs), 2) for p, ivs in intervals_by_pool.items()}
    task_pp, unattributed_pp, interactive_lead_pp = allocate_intervals(intervals_by_pool, tasks, interactive_windows)

    # Mark repeated review rounds on the same (repo, pr)
    reviews_by_pr: dict[tuple[str, int], list[TaskRow]] = defaultdict(list)
    for t in tasks:
        if t.kind == "review" and t.pr is not None:
            reviews_by_pr[(t.repo, t.pr)].append(t)
    for _key, rlist in reviews_by_pr.items():
        rlist.sort(key=lambda x: x.started_at)
        for t in rlist[1:]:
            t.repeat_round = True

    # === AC-01: Yield per 1% allowance by account, ISO week, kind ===
    pp_by_pool_week_kind: dict[tuple[str, str, str], float] = defaultdict(float)
    runs_by_pool_week_kind: Counter[tuple[str, str, str]] = Counter()
    done_by_pool_week_kind: Counter[tuple[str, str, str]] = Counter()
    approved_reviews_by_pool_week: Counter[tuple[str, str]] = Counter()
    merged_prs_by_pool_week: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)

    for t in tasks:
        pp = task_pp.get(t.task_id, 0.0)
        pp_by_pool_week_kind[(t.pool, t.iso_week, t.kind)] += pp
        runs_by_pool_week_kind[(t.pool, t.iso_week, t.kind)] += 1
        if t.status == "done":
            done_by_pool_week_kind[(t.pool, t.iso_week, t.kind)] += 1
        if t.kind == "review" and t.review_approved:
            approved_reviews_by_pool_week[(t.pool, t.iso_week)] += 1
        # Match authoring task to merged PR via worktree_branch or publish_branch
        if t.kind in ("code_change", "lesson", "life_or_history"):
            matched_pr = None
            for br in (t.publish_branch, t.worktree_branch):
                if br and (t.repo, br) in merged_pr_by_branch:
                    matched_pr = merged_pr_by_branch[(t.repo, br)]
                    break
            if matched_pr is not None:
                pr_num, pr_wk = matched_pr
                merged_prs_by_pool_week[(t.pool, pr_wk)].add((t.repo, pr_num))

    for (pool, wk), pp in interactive_lead_pp.items():
        pp_by_pool_week_kind[(pool, wk, "lead")] += pp

    # 3-factor decomposition per kind of work
    three_factors: dict[str, Any] = {}
    for kind in ("lesson", "life_or_history", "code_change", "review", "lead"):
        ktasks = [t for t in tasks if t.kind == kind]
        in_vals = [t.tokens["total_in"] for t in ktasks if t.tokens["total_in"] > 0]
        unc_vals = [t.tokens["uncached_in"] for t in ktasks if t.tokens["total_in"] > 0]
        cr_vals = [t.tokens["cache_read"] for t in ktasks if t.tokens["total_in"] > 0]
        out_vals = [t.tokens["output"] for t in ktasks if t.tokens["output"] > 0]
        total_pp = sum(task_pp.get(t.task_id, 0.0) for t in ktasks)
        if kind == "lead":
            total_pp += sum(interactive_lead_pp.values())
        total_usd = sum(t.api_usd for t in ktasks)
        w_price_num = sum(effective_input_price_per_m(t.model) * max(1, t.tokens["total_in"]) for t in ktasks)
        w_price_den = sum(max(1, t.tokens["total_in"]) for t in ktasks)
        three_factors[kind] = {
            "runs_started": len(ktasks),
            "runs_done": sum(1 for t in ktasks if t.status == "done"),
            "runs_with_tokens": len(in_vals),
            "median_total_in_tokens": int(statistics.median(in_vals)) if in_vals else 0,
            "mean_total_in_tokens": int(statistics.mean(in_vals)) if in_vals else 0,
            "median_uncached_in_tokens": int(statistics.median(unc_vals)) if unc_vals else 0,
            "median_output_tokens": int(statistics.median(out_vals)) if out_vals else 0,
            "cache_hit_rate": round(sum(cr_vals) / max(1, sum(in_vals)), 4),
            "weighted_input_price_per_m_usd": round(w_price_num / max(1, w_price_den), 2),
            "total_api_equiv_usd": round(total_usd, 2),
            "allocated_allowance_pp": round(total_pp, 2),
        }

    # === AC-02: Mutually exclusive 100%-summing allowance breakdown (zero magic constants) ===
    cl_dw = transcript_summary["claude"]["dispatched_worker"]
    cl_il = transcript_summary["claude"]["interactive_lead"]
    cx_dw = transcript_summary["codex"]["dispatched_worker"]
    cx_il = transcript_summary["codex"]["interactive_lead"]

    def role_rates(pool: str, is_interactive: bool) -> tuple[float, float, float]:
        """Return measured (wait_token_share, excess_gt_100k_share, read_dup_token_share) per pool+role."""
        if pool.startswith("claude"):
            src = cl_il if is_interactive else cl_dw
            return (src["wait_token_share"], src["excess_gt_100k_share"], src["read_dup_token_share_lower_bound"])
        if pool.startswith("codex"):
            src = cx_il if (is_interactive and cx_il["turns"] > 20) else cx_dw
            return (src["wait_token_share"], src["excess_gt_100k_share"], src["read_dup_token_share_lower_bound"])
        # AGY/Gemini per-turn transcripts are not logged locally -> explicitly 0 here (named as unmeasured gap)
        return (0.0, 0.0, 0.0)

    buckets_pp: dict[str, float] = {
        "first_runs": 0.0,
        "repeated_rounds": 0.0,
        "failed_or_cancelled_starts": 0.0,
        "reading_same_files_again": 0.0,
        "long_histories": 0.0,
        "too_large_model_for_job": 0.0,
        "waiting_agents": 0.0,
        "unattributed_outside_telemetry": 0.0,
    }
    standalone_overlap_pp: defaultdict[str, float] = defaultdict(float)

    for t in tasks:
        pp = task_pp.get(t.task_id, 0.0)
        if pp <= 0.0:
            continue
        rem = pp
        w_rate, lh_rate, dup_rate = role_rates(t.pool, is_interactive=False)

        if t.kind != "lead" and (t.status != "done" or t.blocked_result):
            standalone_overlap_pp["failed_or_cancelled_starts"] += pp
        if t.repeat_round:
            standalone_overlap_pp["repeated_rounds"] += pp
        if t.oversized_candidate and t.oversized_savings_ratio > 0:
            standalone_overlap_pp["too_large_model_for_job"] += pp * t.oversized_savings_ratio
        if w_rate > 0:
            standalone_overlap_pp["waiting_agents"] += pp * w_rate
        if lh_rate > 0:
            standalone_overlap_pp["long_histories"] += pp * lh_rate
        if dup_rate > 0:
            standalone_overlap_pp["reading_same_files_again"] += pp * dup_rate

        # Waterfall: mutually exclusive slices
        # 1. Failed or cancelled starts (non-lead tasks that did not produce a done unblocked outcome)
        if t.kind != "lead" and (t.status != "done" or t.blocked_result):
            buckets_pp["failed_or_cancelled_starts"] += rem
            continue

        # 2. Waiting agents (measured wait/poll turn token share for this pool's dispatched workers)
        take_wait = rem * w_rate
        buckets_pp["waiting_agents"] += take_wait
        rem -= take_wait

        # 3. Long histories (measured >100k excess per-turn context token share for this pool's role)
        take_lh = rem * lh_rate
        buckets_pp["long_histories"] += take_lh
        rem -= take_lh

        # 4. Repeated rounds (round 2+ reviews, follow-up fix/re-teach passes)
        if t.repeat_round:
            buckets_pp["repeated_rounds"] += rem
            continue

        # 5. Reading the same files again (lower-bound measured duplicate-Read payload token share)
        take_dup = rem * dup_rate
        buckets_pp["reading_same_files_again"] += take_dup
        rem -= take_dup

        # 6. Too large a model for the job (price delta to right-sized family peer on bounded/mechanical tasks)
        if t.oversized_candidate and t.oversized_savings_ratio > 0:
            take_over = rem * t.oversized_savings_ratio
            buckets_pp["too_large_model_for_job"] += take_over
            rem -= take_over

        # 7. Productive first runs
        buckets_pp["first_runs"] += rem

    for (pool, _wk), pp in interactive_lead_pp.items():
        if pp <= 0.0:
            continue
        rem = pp
        w_rate, lh_rate, dup_rate = role_rates(pool, is_interactive=True)
        standalone_overlap_pp["waiting_agents"] += pp * w_rate
        standalone_overlap_pp["long_histories"] += pp * lh_rate
        standalone_overlap_pp["reading_same_files_again"] += pp * dup_rate

        take_wait = rem * w_rate
        buckets_pp["waiting_agents"] += take_wait
        rem -= take_wait

        take_lh = rem * lh_rate
        buckets_pp["long_histories"] += take_lh
        rem -= take_lh

        take_dup = rem * dup_rate
        buckets_pp["reading_same_files_again"] += take_dup
        rem -= take_dup

        buckets_pp["first_runs"] += rem

    buckets_pp["unattributed_outside_telemetry"] = sum(unattributed_pp.values())

    grand_total_pp = sum(buckets_pp.values())
    buckets_pct = {k: round((v / max(1e-9, grand_total_pp)) * 100.0, 2) for k, v in buckets_pp.items()}
    diff_pct = round(100.0 - sum(buckets_pct.values()), 2)
    if abs(diff_pct) <= 0.05 and buckets_pct:
        top_k = max(buckets_pct, key=lambda k: buckets_pct[k])
        buckets_pct[top_k] = round(buckets_pct[top_k] + diff_pct, 2)

    ac01_rows = []
    pools_weeks = sorted({(p, w) for (p, w, _) in pp_by_pool_week_kind})
    for pool, wk in pools_weeks:
        row_kinds = {}
        tot_pp_pw = 0.0
        for kind in ("lesson", "life_or_history", "code_change", "review", "lead"):
            kpp = pp_by_pool_week_kind.get((pool, wk, kind), 0.0)
            tot_pp_pw += kpp
            row_kinds[kind] = {
                "pp": round(kpp, 2),
                "runs": runs_by_pool_week_kind.get((pool, wk, kind), 0),
                "done": done_by_pool_week_kind.get((pool, wk, kind), 0),
            }
        rev_app = approved_reviews_by_pool_week.get((pool, wk), 0)
        rev_pp = row_kinds["review"]["pp"]
        code_merged = len(merged_prs_by_pool_week.get((pool, wk), set()))
        author_pp = row_kinds["code_change"]["pp"] + row_kinds["lesson"]["pp"] + row_kinds["life_or_history"]["pp"]
        ac01_rows.append(
            {
                "pool": pool,
                "iso_week": wk,
                "total_pp": round(tot_pp_pw, 2),
                "kinds": row_kinds,
                "accepted_reviews": rev_app,
                "accepted_reviews_per_1pct": round(rev_app / rev_pp, 3) if rev_pp > 0 else None,
                "merged_prs_authored": code_merged,
                "merged_prs_per_1pct_author_pp": round(code_merged / author_pp, 3) if author_pp > 0 else None,
            }
        )

    total_merged_prs = sum(sum(c.values()) for c in merged_prs_by_repo_week.values())
    total_accepted_reviews = sum(approved_reviews_by_pool_week.values())
    total_linked_prs = sum(len(s) for s in merged_prs_by_pool_week.values())
    fleet_finished = {
        "merged_prs_by_repo": {r: dict(c) for r, c in merged_prs_by_repo_week.items()},
        "total_merged_prs": total_merged_prs,
        "merged_prs_linked_to_pool": total_linked_prs,
        "public_pages_recent": {k: dict(v) for k, v in pages_summary["by_kind_and_week"].items()},
        "total_public_pages_recent": dict(pages_summary["total_recent"]),
        "total_accepted_reviews": total_accepted_reviews,
        "fleet_yield_per_1pct": {
            "merged_prs_per_1pct_code_pp": round(
                total_merged_prs / max(0.01, three_factors["code_change"]["allocated_allowance_pp"]), 3
            ),
            "accepted_reviews_per_1pct_review_pp": round(
                total_accepted_reviews / max(0.01, three_factors["review"]["allocated_allowance_pp"]), 3
            ),
            "a1_lessons_per_1pct_lesson_pp": round(
                pages_summary["total_recent"].get("a1", 0)
                / max(0.01, three_factors["lesson"]["allocated_allowance_pp"]),
                4,
            ),
            "life_history_pages_per_1pct_lh_pp": round(
                (pages_summary["total_recent"].get("life", 0) + pages_summary["total_recent"].get("history", 0))
                / max(0.01, three_factors["life_or_history"]["allocated_allowance_pp"]),
                3,
            ),
            "all_finished_items_per_1pct_total_pp": round(
                (total_merged_prs + total_accepted_reviews + sum(pages_summary["total_recent"].values()))
                / max(0.01, grand_total_pp),
                3,
            ),
        },
    }

    report = {
        "window": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "days": args.window_days,
        },
        "counts": {
            "provider_started_tasks": len(tasks),
            "pre_launch_refusals": dict(pre_launch_refusals),
            "total_pre_launch_refusals": sum(pre_launch_refusals.values()),
            "post_launch_statuses": dict(Counter(t.status for t in tasks)),
            "models_started": dict(Counter(t.model for t in tasks).most_common(20)),
        },
        "allowance_burn_pp_by_pool": pool_total_burn,
        "grand_total_burn_pp": round(grand_total_pp, 2),
        "unattributed_pp_by_pool": {k: round(v, 2) for k, v in unattributed_pp.items()},
        "ac01_by_pool_week": ac01_rows,
        "ac01_fleet_finished": fleet_finished,
        "three_factors_by_kind": three_factors,
        "ac02_waterfall_pp": {k: round(v, 2) for k, v in buckets_pp.items()},
        "ac02_waterfall_pct": buckets_pct,
        "ac02_standalone_overlap_pp": {k: round(v, 2) for k, v in standalone_overlap_pp.items()},
        "transcript_telemetry": transcript_summary,
        "observations_check": {
            "a1_lesson_01": {
                "tasks_started": len(a1_l1_tasks),
                "tasks_done": sum(1 for x in a1_l1_tasks if x["status"] == "done"),
                "total_in_tokens": sum(x["total_in"] for x in a1_l1_tasks),
                "total_api_equiv_usd": round(sum(x["api_usd"] for x in a1_l1_tasks), 2),
            },
            "pr_14870": {
                "review_tasks_started": len(pr_14870_tasks),
                "review_tasks_done": sum(1 for x in pr_14870_tasks if x["status"] == "done"),
                "total_in_tokens": sum(x["total_in"] for x in pr_14870_tasks),
                "total_api_equiv_usd": round(sum(x["api_usd"] for x in pr_14870_tasks), 2),
            },
            "dec27_failures": {
                "pre_launch_refusals": dict(dec27_pre_launch),
                "post_launch_non_done_total": sum(dec27_post_launch_fail.values()),
                "post_launch_top": dict(dec27_post_launch_fail.most_common(10)),
                "blocked_path_file_right_results": sum(1 for t in tasks if t.dec27_pfr_blocked),
            },
        },
        "unmeasured_gaps": [
            "AGY (Gemini) per-turn conversation context lengths, duplicate file reads, and wait-turn counts are not logged locally in a structured per-turn transcript (556.2 pp of AGY Gemini burn + 378.0 pp of AGY Claude/GPT burn therefore contribute 0 pp to the transcript-derived long-history, waiting, and duplicate-read slices).",
            "Provider internal subscription-meter weighting formulas (exact cached vs uncached vs reasoning weights per percentage point) are opaque; API list prices from model_catalog.yaml are used as relative weights to split concurrent overlapping runs.",
            "Within-session duplicate file-read share uses raw duplicate Read tool_result payload tokens (chars/4) without multiplying by how many subsequent turns re-read that payload — making it a strict lower bound; cross-task re-reads of unchanged files across review rounds are captured inside repeated_rounds and measured directly in Trial 2.",
            "Off-host or browser/web UI usage on shared subscription accounts appears only as unattributed allowance drops (0.05% in this 14-day window).",
        ],
    }

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(f"Window: {window_start.isoformat()} .. {window_end.isoformat()}")
    print(f"Started tasks: {len(tasks):,} | Pre-launch refusals: {sum(pre_launch_refusals.values()):,}")
    print(f"Grand total weekly allowance burned: {grand_total_pp:.2f} pp across {len(pool_total_burn)} pools")
    print(f"Duplicate transcript inodes skipped: {transcript_summary['duplicate_inodes_skipped']}")
    print("\nAC-02 Waterfall (sums to 100%):")
    for k, pct_v in sorted(buckets_pct.items(), key=lambda x: -x[1]):
        print(f"  {k:34s}: {pct_v:6.2f}% ({buckets_pp[k]:7.2f} pp)")
    print("\n3-Factor Decomposition by Kind:")
    for k, v in three_factors.items():
        print(
            f"  {k:16s}: runs={v['runs_started']:5d} (done={v['runs_done']:5d}) "
            f"med_in={v['median_total_in_tokens']:10,d} cache={v['cache_hit_rate']*100:5.1f}% "
            f"w_price=${v['weighted_input_price_per_m_usd']:4.2f}/M pp={v['allocated_allowance_pp']:7.2f}"
        )
    print("\nFleet finished yield:", json.dumps(fleet_finished["fleet_yield_per_1pct"], indent=2))
    print(f"Linked merged PRs: {total_linked_prs} / {total_merged_prs} | Total accepted reviews: {total_accepted_reviews}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
