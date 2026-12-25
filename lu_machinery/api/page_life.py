"""Content-driven page workflow tracker and snapshot collector (#2805).

Workflow definitions live in the content repository under ``plans/workflow/*.json``
(schema ``page-workflow.v1``). This module hardcodes no page kinds and no workflow
steps: any curriculum that drops a workflow file in ``plans/workflow/`` appears
automatically once the collector refreshes the stored snapshot.

Every ``done`` step names explicit proof (file + git commit, structured check
record, task, or recorded review verdict). Unproved steps are ``missing`` when
due, else ``unknown`` — never guessed from a task name.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.api import opsec_scan
from lu_machinery.api.monitor_context import MonitorContext
from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import configured_product_root
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import reader as telemetry_reader

WORKFLOW_SCHEMA = "page-workflow.v1"
SNAPSHOT_SCHEMA = "page-life-snapshot.v1"
LIST_SCHEMA = "page-life-list.v1"
DETAIL_SCHEMA = "page-life-detail.v1"

WORKFLOW_DIR_REL = "plans/workflow"
FRESHNESS_NOTE = "Refreshes every 3 minutes; healthy data is at most 7 minutes old. Older data and missing sources are marked."
DEFAULT_STALE_AFTER_S = 420.0

_SAFE_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_SAFE_STEP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_PAGE_REF_RE = re.compile(r"^([a-z0-9][a-z0-9_-]{0,63})/([a-z0-9][a-z0-9_-]{0,127})$")
_PR_IN_SUBJECT_RE = re.compile(r"\(#([1-9][0-9]{0,7})\)")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")

_MAX_WORKFLOW_FILES = 64
_MAX_STEPS_PER_WORKFLOW = 64
_MAX_PAGES_PER_KIND = 2000
_MAX_JSON_DEPTH = 32
_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_PROMPT_CHARS = 32_768
_MAX_TOTAL_PROMPT_CHARS = 4 * 1024 * 1024
_MAX_POINTS_PER_STEP = 200
_MAX_RECORDINGS_PER_PAGE = 500
_MAX_TASK_FILES = 5000
_GIT_TIMEOUT_S = 15.0
_TELEMETRY_LOOKBACK_DAYS = 45

_PROOF_KINDS = frozenset({
    "file",
    "json_field",
    "source_check",
    "language_check",
    "teacher_read",
    "a1_receipt",
    "github_verdict",
})

# Markers that indicate a prompt contains private tutor material and must never be returned as text.
_PRIVATE_PROMPT_MARKERS = (
    "PRIVATE_TUTOR_PROMPT",
    "private-tutor",
    "tutor-prompt",
)


def valid_kind(value: object) -> str | None:
    if isinstance(value, str) and _SAFE_KIND_RE.fullmatch(value):
        return value
    return None


def valid_slug(value: object) -> str | None:
    if isinstance(value, str) and _SAFE_SLUG_RE.fullmatch(value):
        return value
    return None


def valid_step_id(value: object) -> str | None:
    if isinstance(value, str) and _SAFE_STEP_RE.fullmatch(value):
        return value
    return None


def parse_page_ref(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    m = _PAGE_REF_RE.fullmatch(value.strip())
    if not m:
        return None
    return m.group(1), m.group(2)


def _isoformat_z(dt: datetime | None = None) -> str:
    stamp = (dt or datetime.now(UTC)).astimezone(UTC)
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _has_control_or_bidi(text: str) -> bool:
    return any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in text)


def _strip_control_or_bidi(text: str) -> str:
    return "".join(" " if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch for ch in text)


def _from_a_place_word(word: str) -> bool:
    """Match Ukrainian place-derived adjectives like ``добжинських`` (``[сцз]ьк\\w{1,3}\\Z``)."""
    for suffix_len in (1, 2, 3):
        if len(word) >= suffix_len + 3:
            stem_end = len(word) - suffix_len
            if (
                word[stem_end - 3] in "сцз"
                and word[stem_end - 2 : stem_end] == "ьк"
                and all(ch.isalnum() or ch == "_" for ch in word[stem_end:])
            ):
                return True
    return False


def _safe_rel_path(raw: object) -> str | None:
    """Validate a repo-relative POSIX path without traversal, control chars, or absolute prefixes."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.startswith("/") or "\\" in text or _has_control_or_bidi(text):
        return None
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return "/".join(parts)


def _resolve_under(root: Path, rel_path: str) -> Path | None:
    """Resolve ``rel_path`` strictly inside ``root`` without following symlinks out of root."""
    clean = _safe_rel_path(rel_path)
    if clean is None:
        return None
    try:
        resolved_root = root.resolve()
        candidate = (resolved_root / clean).resolve()
        candidate.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    return candidate


def _read_regular_bytes(path: Path, *, max_bytes: int = _MAX_JSON_BYTES) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(max_bytes + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _read_json_file(path: Path, *, max_bytes: int = _MAX_JSON_BYTES) -> Any | None:
    raw = _read_regular_bytes(path, max_bytes=max_bytes)
    if raw is None or len(raw) > max_bytes:
        return None
    try:
        return json_depth.loads(raw.decode("utf-8"), max_depth=_MAX_JSON_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _expand_template(template: str, *, kind: str, slug: str) -> str | None:
    try:
        expanded = template.format(kind=kind, slug=slug)
    except (KeyError, ValueError, IndexError):
        return None
    return _safe_rel_path(expanded)


def _safe_text(value: object, *, limit: int = 500) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _strip_control_or_bidi(value).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _parse_iso_day(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_DATE_RE.match(text):
        return None
    return text[:10]


def _resolve_content_root(ctx: MonitorContext, repo_root: Path | None = None) -> Path:
    if repo_root is not None:
        return repo_root
    if ctx.root is not None:
        return ctx.roots.project_root
    product = configured_product_root()
    if product is not None:
        return product
    return ctx.roots.project_root


# --- Workflow loading (plans/workflow/*.json) --------------------------------------------------


def _load_workflow_file(path: Path, repo_root: Path, *, rel_override: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    raw_bytes = _read_regular_bytes(path, max_bytes=512 * 1024)
    if raw_bytes is None:
        return None, "unreadable_or_too_large"
    suffix = path.suffix.lower()
    data: Any
    try:
        text = raw_bytes.decode("utf-8")
        if suffix == ".json":
            data = json_depth.loads(text, max_depth=_MAX_JSON_DEPTH)
        elif suffix in {".yaml", ".yml"}:
            import yaml  # noqa: PLC0415  # lazy-ok: JSON is primary; YAML supported only if present

            data = yaml.safe_load(text)
        else:
            return None, "unsupported_extension"
    except Exception:
        return None, "invalid_syntax"

    if not isinstance(data, dict):
        return None, "not_object"
    if data.get("schema") != WORKFLOW_SCHEMA:
        return None, f"unsupported_schema:{data.get('schema')!r}"
    kind = valid_kind(data.get("kind"))
    if kind is None:
        return None, "invalid_kind"
    if path.stem != kind:
        return None, f"filename_kind_mismatch:{path.stem}!={kind}"
    title = _safe_text(data.get("title"), limit=120)
    if not title:
        return None, "missing_title"
    url_template = data.get("url_template")
    if not isinstance(url_template, str) or not url_template.startswith("/") or "{slug}" not in url_template:
        return None, "invalid_url_template"
    pages_cfg = data.get("pages")
    if not isinstance(pages_cfg, dict):
        return None, "missing_pages_config"
    discovery = pages_cfg.get("discovery")
    if not isinstance(discovery, list) or not discovery or not all(isinstance(p, str) for p in discovery):
        return None, "invalid_discovery"
    steps_raw = data.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw or len(steps_raw) > _MAX_STEPS_PER_WORKFLOW:
        return None, "invalid_steps"

    seen_step_ids: set[str] = set()
    steps: list[dict[str, Any]] = []
    for idx, raw_step in enumerate(steps_raw):
        if not isinstance(raw_step, dict):
            return None, f"step_{idx}_not_object"
        sid = valid_step_id(raw_step.get("id"))
        if sid is None or sid in seen_step_ids:
            return None, f"step_{idx}_invalid_or_duplicate_id"
        seen_step_ids.add(sid)
        stitle = _safe_text(raw_step.get("title"), limit=120)
        if not stitle:
            return None, f"step_{sid}_missing_title"
        proof = raw_step.get("proof")
        if not isinstance(proof, dict) or proof.get("kind") not in _PROOF_KINDS:
            return None, f"step_{sid}_invalid_proof"
        needs_raw = raw_step.get("needs", [])
        if not isinstance(needs_raw, list) or not all(isinstance(n, str) for n in needs_raw):
            return None, f"step_{sid}_invalid_needs"
        inputs_raw = raw_step.get("inputs", [])
        if not isinstance(inputs_raw, list) or not all(isinstance(i, str) for i in inputs_raw):
            return None, f"step_{sid}_invalid_inputs"
        prompt_raw = raw_step.get("prompt")
        if prompt_raw is not None and not isinstance(prompt_raw, dict):
            return None, f"step_{sid}_invalid_prompt"
        steps.append({
            "id": sid,
            "title": stitle,
            "required_for_publish": bool(raw_step.get("required_for_publish", True)),
            "required_since": _parse_iso_day(raw_step.get("required_since")),
            "needs": list(needs_raw),
            "inputs": list(inputs_raw),
            "prompt": dict(prompt_raw) if isinstance(prompt_raw, dict) else None,
            "proof": dict(proof),
        })

    # Verify every needs reference points to a declared step.
    for step in steps:
        unknown_needs = [n for n in step["needs"] if n not in seen_step_ids]
        if unknown_needs:
            return None, f"step_{step['id']}_unknown_needs:{','.join(unknown_needs)}"

    rel_workflow = rel_override or path.relative_to(repo_root.resolve()).as_posix()
    return {
        "schema": WORKFLOW_SCHEMA,
        "kind": kind,
        "title": title,
        "url_template": url_template,
        "workflow_file": rel_workflow,
        "workflow_sha256": _sha256_bytes(raw_bytes),
        "pages": {
            "page_file": pages_cfg.get("page_file") if isinstance(pages_cfg.get("page_file"), str) else None,
            "title_field": pages_cfg.get("title_field") if isinstance(pages_cfg.get("title_field"), str) else None,
            "title_regex": pages_cfg.get("title_regex") if isinstance(pages_cfg.get("title_regex"), str) else None,
            "published_field": (
                pages_cfg.get("published_field") if isinstance(pages_cfg.get("published_field"), str) else None
            ),
            "discovery": list(discovery),
            "exclude_slugs": [
                s for s in (pages_cfg.get("exclude_slugs") or []) if isinstance(s, str)
            ],
        },
        "steps": steps,
    }, None


def load_workflows(
    repo_root: Path,
    *,
    workflow_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], str | None]:
    """Load every workflow definition from ``plans/workflow/`` (or an override directory)."""
    base = workflow_dir.resolve() if workflow_dir is not None else _resolve_under(repo_root, WORKFLOW_DIR_REL)
    if base is None or not base.is_dir():
        return [], [], "workflow_dir_missing"
    candidates = sorted(
        p for p in base.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in {".json", ".yaml", ".yml"}
    )[:_MAX_WORKFLOW_FILES]
    workflows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen_kinds: set[str] = set()
    for candidate in candidates:
        override = f"{WORKFLOW_DIR_REL}/{candidate.name}" if workflow_dir is not None else None
        wf, err = _load_workflow_file(candidate, repo_root, rel_override=override)
        if err is not None or wf is None:
            errors.append({"file": candidate.name, "error": err or "invalid"})
            continue
        if wf["kind"] in seen_kinds:
            errors.append({"file": candidate.name, "error": f"duplicate_kind:{wf['kind']}"})
            continue
        seen_kinds.add(wf["kind"])
        workflows.append(wf)
    if not workflows:
        return [], errors, "no_valid_workflows"
    return workflows, errors, None


# --- Page discovery ----------------------------------------------------------------------------


def _discover_pattern_slugs(repo_root: Path, pattern: str, *, kind: str) -> list[str]:
    """Discover slugs matching one ``{slug}`` template under ``repo_root`` without runaway globs."""
    resolved_pattern = pattern.replace("{kind}", kind)
    if "{slug}" not in resolved_pattern:
        return []
    parts = resolved_pattern.split("/")
    slug_indices = [i for i, part in enumerate(parts) if "{slug}" in part]
    if len(slug_indices) != 1:
        return []
    slug_idx = slug_indices[0]
    parent_parts = parts[:slug_idx]
    slug_segment = parts[slug_idx]
    tail_parts = parts[slug_idx + 1 :]

    if any(p in {"", ".", ".."} for p in (*parent_parts, *tail_parts)):
        return []

    prefix, _, suffix = slug_segment.partition("{slug}")
    parent_dir = repo_root.resolve()
    for p in parent_parts:
        parent_dir = parent_dir / p
    if not parent_dir.is_dir():
        return []

    found: list[str] = []
    try:
        entries = sorted(parent_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink():
            continue
        name = entry.name
        if not name.startswith(prefix) or not name.endswith(suffix):
            continue
        end = len(name) - len(suffix) if suffix else len(name)
        slug = name[len(prefix) : end]
        if valid_slug(slug) is None:
            continue
        target = entry
        ok = True
        for tail in tail_parts:
            target = target / tail
            if target.is_symlink():
                ok = False
                break
        if ok and target.exists():
            found.append(slug)
            if len(found) >= _MAX_PAGES_PER_KIND:
                break
    return found


def discover_pages(repo_root: Path, workflow: Mapping[str, Any]) -> list[str]:
    kind = str(workflow["kind"])
    pages_cfg = workflow["pages"]
    excluded = set(pages_cfg.get("exclude_slugs") or [])
    slugs: set[str] = set()
    for pattern in pages_cfg.get("discovery") or []:
        for slug in _discover_pattern_slugs(repo_root, pattern, kind=kind):
            if slug not in excluded:
                slugs.add(slug)
    return sorted(slugs)[:_MAX_PAGES_PER_KIND]


# --- Single-pass git history index -------------------------------------------------------------


def _workflow_git_prefixes(workflows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Derive top-level directory prefixes referenced by workflow files for one bounded git log."""
    prefixes: set[str] = set()

    def _add_template(tmpl: object, kind: str) -> None:
        if not isinstance(tmpl, str) or not tmpl.strip():
            return
        resolved = tmpl.replace("{kind}", kind)
        before_slug = resolved.split("{slug}", 1)[0].rstrip("/")
        if not before_slug:
            return
        # If the last segment was a prefix before {slug} (e.g. plans/bio-drafts/{slug}-sources),
        # take the directory part above it.
        if "{slug}" in resolved and not resolved.split("{slug}", 1)[0].endswith("/"):
            before_slug = before_slug.rsplit("/", 1)[0] if "/" in before_slug else ""
        clean = _safe_rel_path(before_slug)
        if clean:
            prefixes.add(clean)

    for wf in workflows:
        kind = str(wf["kind"])
        pages_cfg = wf["pages"]
        _add_template(pages_cfg.get("page_file"), kind)
        for pat in pages_cfg.get("discovery") or []:
            _add_template(pat, kind)
        for step in wf["steps"]:
            proof = step["proof"]
            _add_template(proof.get("path"), kind)
            for p in proof.get("paths") or []:
                _add_template(p, kind)
            _add_template(proof.get("waiting_list"), kind)
            for inp in step.get("inputs") or []:
                _add_template(inp, kind)
    return sorted(prefixes)


def collect_git_file_index(
    repo_root: Path,
    prefixes: Sequence[str],
) -> tuple[bool, dict[str, dict[str, Any]], dict[str, list[int]]]:
    """Run one ``git log`` pass over workflow path prefixes to map files to newest commits and PRs."""
    if not prefixes:
        return False, {}, {}
    existing_prefixes = [p for p in prefixes if (_resolve_under(repo_root, p) or Path()).exists()]
    if not existing_prefixes:
        return False, {}, {}
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "log",
                "--name-only",
                "--format=COMMIT\t%H\t%aI\t%s",
                "--",
                *existing_prefixes,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
            env=sanitized_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, {}, {}
    if proc.returncode != 0:
        return False, {}, {}

    latest_commit: dict[str, dict[str, Any]] = {}
    file_prs: dict[str, list[int]] = {}
    current: dict[str, Any] | None = None
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("COMMIT\t"):
            parts = line.split("\t", 3)
            if len(parts) == 4:
                sha, date_str, subject = parts[1], parts[2], parts[3]
                pr_match = _PR_IN_SUBJECT_RE.search(subject)
                pr_num = int(pr_match.group(1)) if pr_match else None
                current = {
                    "sha": sha,
                    "short_sha": sha[:12],
                    "date": date_str,
                    "subject": _safe_text(subject, limit=200),
                    "pr_number": pr_num,
                }
            else:
                current = None
            continue
        if current is None:
            continue
        if line not in latest_commit:
            latest_commit[line] = current
        pr_num = current.get("pr_number")
        if isinstance(pr_num, int):
            prs = file_prs.setdefault(line, [])
            if pr_num not in prs:
                prs.append(pr_num)
    return True, latest_commit, file_prs


# --- Task store & telemetry index --------------------------------------------------------------


def _is_private_task(record: Mapping[str, Any]) -> bool:
    dc = record.get("data_class")
    if isinstance(dc, str) and dc.lower().startswith("private"):
        return True
    repo = record.get("repo")
    return isinstance(repo, str) and repo.lower() in {"infra-private", "hramatka", "mnq-orb", "willow"}


def _prompt_looks_private(text: str, name: str = "") -> bool:
    low_name = name.lower()
    if "tutor" in low_name and "private" in low_name:
        return True
    return any(marker in text for marker in _PRIVATE_PROMPT_MARKERS)


def _read_bounded_prompt(path: Path) -> str | None:
    raw = _read_regular_bytes(path, max_bytes=_MAX_PROMPT_CHARS * 4)
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return None
    if _prompt_looks_private(text, path.name):
        return None
    if len(text) > _MAX_PROMPT_CHARS:
        return text[: _MAX_PROMPT_CHARS - 24] + "\n… [truncated in Monitor]"
    return text


def _extract_task_prs(record: Mapping[str, Any]) -> list[int]:
    prs: list[int] = []
    for key in ("pr",):
        val = record.get(key)
        if type(val) is int and val > 0 and val not in prs:
            prs.append(val)
    for key in ("delivery_prs", "opened_prs"):
        vals = record.get(key)
        if isinstance(vals, list):
            for val in vals:
                if type(val) is int and val > 0 and val not in prs:
                    prs.append(val)
    pr_scope = record.get("pr_scope")
    if isinstance(pr_scope, dict):
        num = pr_scope.get("number")
        if type(num) is int and num > 0 and num not in prs:
            prs.append(num)
    return prs


def _extract_task_paths(record: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for raw in record.get("owned_paths") or []:
        clean = _safe_rel_path(raw)
        if clean and clean not in paths:
            paths.append(clean)
    for grant in record.get("owned_path_grants") or []:
        if isinstance(grant, dict):
            for raw in grant.get("owned_paths") or []:
                clean = _safe_rel_path(raw)
                if clean and clean not in paths:
                    paths.append(clean)
    pr_scope = record.get("pr_scope")
    if isinstance(pr_scope, dict):
        for raw in pr_scope.get("paths") or []:
            clean = _safe_rel_path(raw)
            if clean and clean not in paths:
                paths.append(clean)
    return paths


def collect_task_and_verdict_index(
    ctx: MonitorContext,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Read local telemetry events and task records once per collector cycle (zero GitHub calls)."""
    clock = now or datetime.now(UTC)
    tasks_by_key: dict[str, dict[str, Any]] = {}
    verdicts_by_pr: dict[int, list[dict[str, Any]]] = {}
    verdicts_by_page: dict[str, list[dict[str, Any]]] = {}

    # 1. Read public telemetry events (task.settled and review.round) over retained window.
    batch_state = ctx.roots.batch_state_dir
    try:
        events = list(
            telemetry_reader.events(
                batch_state,
                telemetry_emit.PUBLIC,
                today=clock,
                trusted=True,
            )
        )
    except OSError:
        events = []

    task_models: dict[str, str] = {}
    for ev in events:
        etype = ev.get("event_type")
        if etype == telemetry_emit.SETTLEMENT_EVENT:
            tid = ev.get("task_id")
            if not isinstance(tid, str) or not tid:
                continue
            model = ev.get("model")
            if isinstance(model, str) and model:
                task_models[tid] = model
            prs = _extract_task_prs(ev)
            page_label = telemetry_emit.page_reference(ev.get("page")) if hasattr(telemetry_emit, "page_reference") else None
            if page_label is None and isinstance(ev.get("page"), str) and parse_page_ref(ev.get("page")):
                page_label = ev["page"].strip()
            tasks_by_key[tid] = {
                "task_id": tid,
                "run_nonce": ev.get("run_nonce"),
                "agent": ev.get("agent"),
                "model": model,
                "effort": ev.get("effort"),
                "mode": ev.get("mode"),
                "repo": ev.get("repo"),
                "status": ev.get("status"),
                "started_at": ev.get("running_at") or ev.get("admitted_at") or ev.get("requested_at"),
                "finished_at": ev.get("finished_at") or ev.get("ts"),
                "duration_s": ev.get("duration_s"),
                "vendor_cost_usd": ev.get("vendor_cost_usd"),
                "prs": prs,
                "owned_paths": [],
                "page": page_label,
                "prompt_sha256": None,
                "prompt_path": None,
                "result_sha256": None,
                "ticket": ev.get("ticket"),
            }
        elif etype == telemetry_emit.REVIEW_EVENT:
            pr = ev.get("pr")
            verdict = ev.get("verdict")
            tid = ev.get("task_id")
            if type(pr) is not int or not isinstance(verdict, str):
                continue
            row = {
                "task_id": tid if isinstance(tid, str) else None,
                "repo": ev.get("repo"),
                "pr": pr,
                "reviewed_sha": ev.get("reviewed_sha"),
                "review_round": ev.get("review_round"),
                "verdict": verdict,
                "ts": ev.get("ts"),
                "model": task_models.get(tid) if isinstance(tid, str) else None,
            }
            verdicts_by_pr.setdefault(pr, []).append(row)
            page_raw = ev.get("page")
            if isinstance(page_raw, str) and parse_page_ref(page_raw):
                verdicts_by_page.setdefault(page_raw.strip(), []).append(row)

    # Backfill reviewer model onto review.round rows from settled tasks.
    for rows in verdicts_by_pr.values():
        for row in rows:
            if row["model"] is None and isinstance(row["task_id"], str):
                row["model"] = task_models.get(row["task_id"])

    # 2. Enrich from local task store records (owned_paths, prompt_sha256, page label, live tasks).
    tasks_dir = ctx.roots.resolved_tasks_dir
    if tasks_dir.is_dir():
        try:
            task_files = sorted(
                (p for p in tasks_dir.iterdir() if p.name.endswith(".json") and not p.name.startswith(".")),
                key=lambda p: p.stat().st_mtime if not p.is_symlink() else 0.0,
                reverse=True,
            )[:_MAX_TASK_FILES]
        except OSError:
            task_files = []

        for path in task_files:
            if path.is_symlink():
                continue
            rec = _read_json_file(path, max_bytes=512 * 1024)
            if not isinstance(rec, dict) or _is_private_task(rec):
                continue
            tid = rec.get("task_id")
            if not isinstance(tid, str) or not tid:
                continue
            owned_paths = _extract_task_paths(rec)
            prs = _extract_task_prs(rec)
            page_val = rec.get("page")
            page_label = page_val.strip() if isinstance(page_val, str) and parse_page_ref(page_val) else None
            model = rec.get("resolved_model") or rec.get("model")
            if isinstance(model, str) and model and tid not in task_models:
                task_models[tid] = model
            prompt_sha = rec.get("prompt_sha256") if isinstance(rec.get("prompt_sha256"), str) else None
            prompt_candidate = tasks_dir / f"{tid}.prompt"
            prompt_path = prompt_candidate if prompt_candidate.is_file() and not prompt_candidate.is_symlink() else None

            existing = tasks_by_key.get(tid)
            if existing is None:
                tasks_by_key[tid] = {
                    "task_id": tid,
                    "run_nonce": rec.get("run_nonce"),
                    "agent": rec.get("agent"),
                    "model": model,
                    "effort": rec.get("effort"),
                    "mode": rec.get("mode"),
                    "repo": rec.get("repo"),
                    "status": rec.get("status"),
                    "started_at": rec.get("running_at") or rec.get("started_at") or rec.get("admitted_at"),
                    "finished_at": rec.get("finished_at"),
                    "duration_s": rec.get("duration_s"),
                    "vendor_cost_usd": None,
                    "prs": prs,
                    "owned_paths": owned_paths,
                    "page": page_label,
                    "prompt_sha256": prompt_sha,
                    "prompt_path": prompt_path,
                    "result_sha256": rec.get("result_sha256") if isinstance(rec.get("result_sha256"), str) else None,
                    "ticket": rec.get("ticket"),
                }
            else:
                merged_prs = list(existing["prs"])
                for p in prs:
                    if p not in merged_prs:
                        merged_prs.append(p)
                existing["prs"] = merged_prs
                existing["owned_paths"] = owned_paths or existing["owned_paths"]
                existing["page"] = page_label or existing["page"]
                existing["model"] = existing["model"] or model
                existing["prompt_sha256"] = prompt_sha or existing["prompt_sha256"]
                existing["prompt_path"] = prompt_path or existing["prompt_path"]
                existing["result_sha256"] = (
                    rec.get("result_sha256") if isinstance(rec.get("result_sha256"), str) else existing["result_sha256"]
                )

    for rows in verdicts_by_pr.values():
        for row in rows:
            if row["model"] is None and isinstance(row["task_id"], str):
                row["model"] = task_models.get(row["task_id"])

    return list(tasks_by_key.values()), verdicts_by_pr, verdicts_by_page


# --- Step proof evaluation ---------------------------------------------------------------------


def _get_nested_field(data: Mapping[str, Any], dotted: str) -> tuple[bool, Any]:
    cur: Any = data
    for part in dotted.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _is_md_table_sep(line: str) -> bool:
    stripped = line.strip().strip("|")
    if "|" not in stripped:
        return False
    cells = [cell.strip() for cell in stripped.split("|")]
    return len(cells) >= 2 and all(len(c.strip(":")) >= 2 and set(c.strip(":")) == {"-"} for c in cells)


def _extract_markdown_table_points(text: str, *, limit: int = 80) -> list[dict[str, Any]]:
    """Extract factual rows from a markdown table (e.g. edit-notes.md, changes.md, fact-check.md)."""
    lines = text.splitlines()
    points: list[dict[str, Any]] = []
    i = 0
    while i < len(lines) - 1 and len(points) < limit:
        line = lines[i].strip()
        nxt = lines[i + 1].strip()
        if "|" in line and _is_md_table_sep(nxt):
            headers = [h.strip() for h in line.strip("|").split("|")]
            i += 2
            while i < len(lines) and len(points) < limit:
                row_line = lines[i].strip()
                if not row_line or "|" not in row_line:
                    break
                cells = [c.strip() for c in row_line.strip("|").split("|")]
                if len(cells) >= 2:
                    summary = " — ".join(_safe_text(c, limit=180) for c in cells[:3] if c.strip())
                    if summary:
                        points.append({
                            "kind": "note",
                            "summary": summary,
                            "disposition": "recorded",
                            "columns": dict(zip(headers[:4], [_safe_text(c, limit=180) for c in cells[:4]], strict=False)),
                        })
                i += 1
            continue
        i += 1
    return points


def _evaluate_source_check(
    repo_root: Path,
    proof_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    published_day: str | None,
    file_commits: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    rel = _expand_template(str(proof_cfg.get("path") or ""), kind=kind, slug=slug)
    if rel is None:
        return {"proved": False, "reason": "invalid_proof_path"}
    path = _resolve_under(repo_root, rel)
    if path is None or not path.is_file():
        return {"proved": False, "reason": "proof_file_missing", "expected_path": rel}
    raw_bytes = _read_regular_bytes(path)
    if raw_bytes is None:
        return {"proved": False, "reason": "proof_file_unreadable", "expected_path": rel}
    data = _read_json_file(path)
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        return {"proved": False, "reason": "invalid_source_check_json", "expected_path": rel}

    checks = [c for c in data["checks"] if isinstance(c, dict)]
    completed_checkers: list[str] = []
    dates: list[str] = []
    points: list[dict[str, Any]] = []
    total_faults = 0
    corrected = 0
    kept = 0
    open_faults = 0

    for check in checks:
        checker = _safe_text(check.get("checker"), limit=80)
        wrote = {str(w) for w in (check.get("wrote") or []) if isinstance(w, str)}
        date_val = _parse_iso_day(check.get("date"))
        if date_val:
            dates.append(date_val)
        read_n = check.get("read")
        of_n = check.get("of")
        if (
            checker
            and checker not in wrote
            and type(read_n) is int
            and type(of_n) is int
            and of_n > 0
            and read_n == of_n
            and checker not in completed_checkers
        ):
            completed_checkers.append(checker)

        for fault in check.get("faults") or []:
            if not isinstance(fault, dict):
                continue
            total_faults += 1
            settled = fault.get("settled")
            if settled == "corrected":
                disposition = "corrected"
                detail_reason = None
                corrected += 1
            elif isinstance(settled, str) and settled.startswith("kept:"):
                disposition = "kept"
                detail_reason = _safe_text(settled[5:], limit=240)
                kept += 1
            else:
                disposition = "open"
                detail_reason = None
                open_faults += 1
            points.append({
                "kind": _safe_text(fault.get("kind"), limit=40) or "fault",
                "checker": checker or None,
                "said": _safe_text(fault.get("said"), limit=240),
                "why": _safe_text(fault.get("why"), limit=300),
                "disposition": disposition,
                "reason": detail_reason,
            })

    # Put open faults first, then settled, bounded.
    points.sort(key=lambda item: (0 if item["disposition"] == "open" else 1))
    bounded_points = points[:_MAX_POINTS_PER_STEP]

    one_until = _parse_iso_day(proof_cfg.get("one_checker_until"))
    min_checkers = int(proof_cfg.get("min_checkers", 2))
    required_checkers = 1 if (one_until and published_day and published_day <= one_until) else min_checkers
    commit = file_commits.get(rel)

    proved = len(completed_checkers) >= required_checkers and open_faults == 0
    reason: str | None = None
    if not proved:
        if open_faults > 0:
            reason = f"open_faults:{open_faults}"
        elif len(completed_checkers) == 0:
            reason = "no_completed_check"
        else:
            reason = f"needs_{required_checkers}_checkers_have_{len(completed_checkers)}"

    return {
        "proved": proved,
        "reason": reason,
        "who": completed_checkers,
        "when": max(dates) if dates else (commit["date"] if commit else None),
        "proof": {
            "kind": "source_check",
            "path": rel,
            "sha256": _sha256_bytes(raw_bytes),
            "commit": commit["sha"] if commit else None,
            "commit_date": commit["date"] if commit else None,
            "pr_number": commit["pr_number"] if commit else None,
            "checks_count": len(checks),
            "completed_checkers": completed_checkers,
            "required_checkers": required_checkers,
        },
        "points": bounded_points,
        "points_summary": {
            "total": total_faults,
            "settled": corrected + kept,
            "corrected": corrected,
            "kept": kept,
            "open": open_faults,
        },
    }


def _evaluate_language_check(
    repo_root: Path,
    proof_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    accepted_words: set[str],
    file_commits: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    rel = _expand_template(str(proof_cfg.get("path") or ""), kind=kind, slug=slug)
    if rel is None:
        return {"proved": False, "reason": "invalid_proof_path"}
    path = _resolve_under(repo_root, rel)
    if path is None or not path.is_file():
        return {"proved": False, "reason": "proof_file_missing", "expected_path": rel}
    raw_bytes = _read_regular_bytes(path)
    if raw_bytes is None:
        return {"proved": False, "reason": "proof_file_unreadable", "expected_path": rel}
    data = _read_json_file(path)
    if not isinstance(data, dict) or not isinstance(data.get("sha256"), str) or not data["sha256"].strip():
        return {"proved": False, "reason": "invalid_language_check_json", "expected_path": rel}

    not_in_vesum = data.get("not in VESUM")
    points: list[dict[str, Any]] = []
    open_faults = 0
    settled = 0
    if isinstance(not_in_vesum, dict):
        for word, info in sorted(not_in_vesum.items()):
            if not isinstance(word, str) or not isinstance(info, dict):
                continue
            marked_wrong = bool(info.get("marked wrong"))
            in_ulif = bool(info.get("ULIF"))
            accepted = word in accepted_words
            from_place = _from_a_place_word(word) and not in_ulif and not marked_wrong
            if in_ulif:
                disposition = "in_ulif"
                settled += 1
            elif accepted:
                disposition = "accepted"
                settled += 1
            elif from_place:
                disposition = "from_place"
                settled += 1
            else:
                disposition = "open"
                open_faults += 1
            points.append({
                "kind": "word",
                "word": _safe_text(word, limit=80),
                "in_ulif": in_ulif,
                "marked_wrong": marked_wrong,
                "disposition": disposition,
            })

    stress_map = data.get("stress")
    stress_count = len(stress_map) if isinstance(stress_map, dict) else 0
    commit = file_commits.get(rel)
    proved = open_faults == 0
    return {
        "proved": proved,
        "reason": f"open_language_faults:{open_faults}" if not proved else None,
        "who": [],
        "when": commit["date"] if commit else None,
        "proof": {
            "kind": "language_check",
            "path": rel,
            "sha256": _sha256_bytes(raw_bytes),
            "text_sha256": data["sha256"],
            "stress_entries": stress_count,
            "commit": commit["sha"] if commit else None,
            "commit_date": commit["date"] if commit else None,
            "pr_number": commit["pr_number"] if commit else None,
        },
        "points": points[:_MAX_POINTS_PER_STEP],
        "points_summary": {
            "total": len(points),
            "settled": settled,
            "open": open_faults,
        },
    }


def _evaluate_teacher_read(
    repo_root: Path,
    proof_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    waiting_set: Mapping[str, str],
    file_commits: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    rel = _expand_template(str(proof_cfg.get("path") or ""), kind=kind, slug=slug)
    if rel is None:
        return {"proved": False, "reason": "invalid_proof_path"}
    page_key = f"{kind}/{slug}"
    path = _resolve_under(repo_root, rel)
    if path is None or not path.is_file():
        in_waiting = page_key in waiting_set
        return {
            "proved": False,
            "reason": "waiting_in_before_check" if in_waiting else "proof_file_missing",
            "expected_path": rel,
            "in_waiting_list": in_waiting,
        }
    raw_bytes = _read_regular_bytes(path)
    if raw_bytes is None:
        return {"proved": False, "reason": "proof_file_unreadable", "expected_path": rel}
    data = _read_json_file(path)
    if not isinstance(data, dict):
        return {"proved": False, "reason": "invalid_teacher_read_json", "expected_path": rel}

    model = _safe_text(data.get("model"), limit=80)
    date_val = _parse_iso_day(data.get("date"))
    tutor_sha = data.get("tutor_sha256") if isinstance(data.get("tutor_sha256"), str) else None
    fp = data.get("fingerprint") if isinstance(data.get("fingerprint"), str) else None
    could_count = data.get("could_count") if type(data.get("could_count")) is int else 0
    must_raw = data.get("must")
    if not model or not date_val or not tutor_sha or not fp or not isinstance(must_raw, list):
        return {"proved": False, "reason": "incomplete_teacher_read_record", "expected_path": rel}

    points: list[dict[str, Any]] = []
    open_must = 0
    repaired = 0
    declined = 0
    for item in must_raw:
        if not isinstance(item, dict):
            open_must += 1
            continue
        status = item.get("status")
        proof_text = _safe_text(item.get("proof"), limit=300)
        if status == "repaired":
            disposition = "repaired"
            repaired += 1
        elif status == "declined" and len(proof_text) >= 8:
            disposition = "declined"
            declined += 1
        else:
            disposition = "open"
            open_must += 1
        points.append({
            "kind": "must",
            "place": _safe_text(item.get("place"), limit=120),
            "issue": _safe_text(item.get("issue"), limit=300),
            "disposition": disposition,
            "proof": proof_text or None,
        })

    commit = file_commits.get(rel)
    proved = open_must == 0
    return {
        "proved": proved,
        "reason": f"open_must_items:{open_must}" if not proved else None,
        "who": [model],
        "when": date_val,
        "tutor_sha256": tutor_sha,
        "proof": {
            "kind": "teacher_read",
            "path": rel,
            "sha256": _sha256_bytes(raw_bytes),
            "page_fingerprint": fp,
            "tutor_sha256": tutor_sha,
            "commit": commit["sha"] if commit else None,
            "commit_date": commit["date"] if commit else None,
            "pr_number": commit["pr_number"] if commit else None,
        },
        "points": points[:_MAX_POINTS_PER_STEP],
        "points_summary": {
            "total": len(points),
            "settled": repaired + declined,
            "repaired": repaired,
            "declined": declined,
            "open": open_must,
            "could_count": could_count,
        },
    }


def _evaluate_a1_receipt(
    repo_root: Path,
    proof_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    file_commits: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    rel = _expand_template(str(proof_cfg.get("path") or ""), kind=kind, slug=slug)
    if rel is None:
        return {"proved": False, "reason": "invalid_proof_path"}
    path = _resolve_under(repo_root, rel)
    if path is None or not path.is_file():
        return {"proved": False, "reason": "proof_file_missing", "expected_path": rel}
    raw_bytes = _read_regular_bytes(path)
    if raw_bytes is None:
        return {"proved": False, "reason": "proof_file_unreadable", "expected_path": rel}
    data = _read_json_file(path)
    if not isinstance(data, dict):
        return {"proved": False, "reason": "invalid_a1_receipt_json", "expected_path": rel}

    uk = data.get("ukrainian")
    sound = data.get("sound")
    uk_sha = uk.get("sha256") if isinstance(uk, dict) and isinstance(uk.get("sha256"), str) else None
    raw_russianisms = uk.get("russianisms") if isinstance(uk, dict) else None
    russianisms: list[Any] = raw_russianisms if isinstance(raw_russianisms, list) else []
    raw_words = uk.get("words") if isinstance(uk, dict) else None
    words_count = len(raw_words) if isinstance(raw_words, dict) else 0

    recordings: list[dict[str, Any]] = []
    if isinstance(sound, dict):
        for audio_path, meta in sorted(sound.items())[:_MAX_RECORDINGS_PER_PAGE]:
            if not isinstance(audio_path, str) or not isinstance(meta, dict):
                continue
            recordings.append({
                "path": _safe_text(audio_path, limit=200),
                "text": _safe_text(meta.get("text"), limit=120),
                "seconds": meta.get("seconds") if isinstance(meta.get("seconds"), (int, float)) else None,
                "heard": _safe_text(meta.get("heard"), limit=120) or None,
                "listened": bool(meta.get("listened", False)),
                "sha256": meta.get("sha256") if isinstance(meta.get("sha256"), str) else None,
            })

    points = [
        {"kind": "russianism", "summary": _safe_text(item, limit=200), "disposition": "open"}
        for item in russianisms
    ]
    commit = file_commits.get(rel)
    proved = bool(uk_sha) and len(russianisms) == 0
    return {
        "proved": proved,
        "reason": (
            f"russianisms:{len(russianisms)}" if russianisms else ("missing_ukrainian_sha256" if not uk_sha else None)
        ),
        "who": [],
        "when": commit["date"] if commit else None,
        "proof": {
            "kind": "a1_receipt",
            "path": rel,
            "sha256": _sha256_bytes(raw_bytes),
            "ukrainian_sha256": uk_sha,
            "words_count": words_count,
            "recordings_count": len(recordings),
            "commit": commit["sha"] if commit else None,
            "commit_date": commit["date"] if commit else None,
            "pr_number": commit["pr_number"] if commit else None,
        },
        "points": points[:_MAX_POINTS_PER_STEP],
        "points_summary": {
            "total": len(points),
            "settled": 0,
            "open": len(points),
        },
        "recordings": recordings,
    }


def _evaluate_file_proof(
    repo_root: Path,
    proof_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    file_commits: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    raw_candidates: list[str] = []
    if isinstance(proof_cfg.get("path"), str):
        raw_candidates.append(proof_cfg["path"])
    if isinstance(proof_cfg.get("paths"), list):
        raw_candidates.extend(p for p in proof_cfg["paths"] if isinstance(p, str))

    expected: list[str] = []
    for tmpl in raw_candidates:
        rel = _expand_template(tmpl, kind=kind, slug=slug)
        if rel is None:
            continue
        expected.append(rel)
        path = _resolve_under(repo_root, rel)
        if path is None or not path.is_file():
            continue
        raw_bytes = _read_regular_bytes(path)
        if raw_bytes is None or len(raw_bytes.strip()) == 0:
            continue
        commit = file_commits.get(rel)
        points: list[dict[str, Any]] = []
        if path.suffix.lower() == ".md" and proof_cfg.get("extract_points", False):
            points = _extract_markdown_table_points(raw_bytes.decode("utf-8", errors="replace"))
        return {
            "proved": True,
            "reason": None,
            "who": [],
            "when": commit["date"] if commit else None,
            "proof": {
                "kind": "file",
                "path": rel,
                "sha256": _sha256_bytes(raw_bytes),
                "size_bytes": len(raw_bytes),
                "commit": commit["sha"] if commit else None,
                "commit_date": commit["date"] if commit else None,
                "pr_number": commit["pr_number"] if commit else None,
            },
            "points": points,
            "points_summary": {"total": len(points), "settled": len(points), "open": 0} if points else None,
        }
    return {
        "proved": False,
        "reason": "proof_file_missing",
        "expected_path": expected[0] if expected else None,
    }


def _evaluate_json_field_proof(
    repo_root: Path,
    proof_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    file_commits: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    rel = _expand_template(str(proof_cfg.get("path") or ""), kind=kind, slug=slug)
    field_name = proof_cfg.get("field")
    expected_val = proof_cfg.get("equals", True)
    if rel is None or not isinstance(field_name, str) or not field_name.strip():
        return {"proved": False, "reason": "invalid_proof_spec"}
    path = _resolve_under(repo_root, rel)
    if path is None or not path.is_file():
        return {"proved": False, "reason": "proof_file_missing", "expected_path": rel}
    raw_bytes = _read_regular_bytes(path)
    data = _read_json_file(path)
    if raw_bytes is None or not isinstance(data, dict):
        return {"proved": False, "reason": "proof_file_unreadable", "expected_path": rel}
    found, actual = _get_nested_field(data, field_name)
    commit = file_commits.get(rel)
    if found and actual == expected_val:
        return {
            "proved": True,
            "reason": None,
            "who": [],
            "when": commit["date"] if commit else None,
            "proof": {
                "kind": "json_field",
                "path": rel,
                "field": field_name,
                "value": actual,
                "sha256": _sha256_bytes(raw_bytes),
                "commit": commit["sha"] if commit else None,
                "commit_date": commit["date"] if commit else None,
                "pr_number": commit["pr_number"] if commit else None,
            },
        }
    return {
        "proved": False,
        "reason": f"field_{field_name}_not_{expected_val!r}",
        "expected_path": rel,
    }


def _evaluate_github_verdict(
    page_prs: Sequence[int],
    page_key: str,
    verdicts_by_pr: Mapping[int, list[dict[str, Any]]],
    verdicts_by_page: Mapping[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    matched: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for row in verdicts_by_page.get(page_key, []):
        sig = (row.get("pr"), row.get("reviewed_sha"), row.get("review_round"), row.get("verdict"))
        if sig not in seen:
            seen.add(sig)
            matched.append(row)
    for pr in page_prs:
        for row in verdicts_by_pr.get(pr, []):
            sig = (row.get("pr"), row.get("reviewed_sha"), row.get("review_round"), row.get("verdict"))
            if sig not in seen:
                seen.add(sig)
                matched.append(row)

    approved = [row for row in matched if row.get("verdict") == "APPROVED"]
    approved.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    if approved:
        best = approved[0]
        who = [best["model"]] if isinstance(best.get("model"), str) and best["model"] else []
        return {
            "proved": True,
            "reason": None,
            "who": who,
            "when": best.get("ts"),
            "proof": {
                "kind": "github_verdict",
                "pr": best.get("pr"),
                "reviewed_sha": best.get("reviewed_sha"),
                "review_round": best.get("review_round"),
                "verdict": best.get("verdict"),
                "task_id": best.get("task_id"),
            },
            "verdicts": matched,
        }
    return {
        "proved": False,
        "reason": "no_recorded_approval",
        "who": [],
        "when": None,
        "verdicts": matched,
    }


# --- Page assembly & snapshot collection -------------------------------------------------------


def _read_page_meta(
    repo_root: Path,
    pages_cfg: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
) -> tuple[str, bool | None, str | None, str | None]:
    """Return ``(title, published, published_day, page_rel_path)`` from the page's data file."""
    tmpl = pages_cfg.get("page_file")
    if not isinstance(tmpl, str):
        return slug, None, None, None
    rel = _expand_template(tmpl, kind=kind, slug=slug)
    if rel is None:
        return slug, None, None, None
    path = _resolve_under(repo_root, rel)
    if path is None or not path.is_file():
        return slug, False, None, rel

    title = slug
    published: bool | None = None
    published_day: str | None = None
    pub_field = pages_cfg.get("published_field")
    title_field = pages_cfg.get("title_field")
    title_regex = pages_cfg.get("title_regex")

    if path.suffix.lower() == ".json":
        data = _read_json_file(path)
        if isinstance(data, dict):
            if isinstance(title_field, str):
                ok, val = _get_nested_field(data, title_field)
                if ok and isinstance(val, str) and val.strip():
                    title = _safe_text(val, limit=180)
            if isinstance(pub_field, str):
                if pub_field == "file_exists":
                    published = True
                else:
                    ok, val = _get_nested_field(data, pub_field)
                    published = bool(val) if ok else False
            wn = data.get("whats_new")
            if isinstance(wn, dict):
                published_day = _parse_iso_day(wn.get("date"))
    else:
        raw = _read_regular_bytes(path, max_bytes=256 * 1024)
        if raw is not None:
            text = raw.decode("utf-8", errors="replace")
            if isinstance(title_regex, str):
                try:
                    m = re.search(title_regex, text)
                    if m and m.group(1).strip():
                        title = _safe_text(m.group(1), limit=180)
                except re.error:
                    pass
            if pub_field == "file_exists":
                published = True
            elif isinstance(pub_field, str):
                pub_pattern = r"\b" + re.escape(pub_field) + r"\s*:\s*true\b"
                published = bool(re.search(pub_pattern, text))
    return title, published, published_day, rel


def _collect_page_paths_and_dirs(
    workflow: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
) -> tuple[set[str], set[str]]:
    """Return ``(exact_paths, directory_prefixes)`` belonging to ``(kind, slug)``."""
    exact: set[str] = set()
    dirs: set[str] = set()

    def _add(tmpl: object) -> None:
        if not isinstance(tmpl, str):
            return
        rel = _expand_template(tmpl, kind=kind, slug=slug)
        if rel is None:
            return
        exact.add(rel)
        if "/" in rel:
            parent = rel.rsplit("/", 1)[0]
            # Only treat the parent directory as page-specific when it contains the slug!
            if slug in parent:
                dirs.add(parent + "/")

    pages_cfg = workflow["pages"]
    _add(pages_cfg.get("page_file"))
    for pat in pages_cfg.get("discovery") or []:
        _add(pat)
    for step in workflow["steps"]:
        proof = step["proof"]
        _add(proof.get("path"))
        for p in proof.get("paths") or []:
            _add(p)
        for inp in step.get("inputs") or []:
            _add(inp)
    return exact, dirs


def _match_tasks_to_page(
    all_tasks: Sequence[dict[str, Any]],
    *,
    page_key: str,
    page_exact_paths: set[str],
    page_dir_prefixes: set[str],
    page_prs: set[int],
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for task in all_tasks:
        match_kind: str | None = None
        matched_by: str | None = None
        if task.get("page") == page_key:
            match_kind = "page_label"
            matched_by = page_key
        else:
            for op in task.get("owned_paths") or []:
                if op in page_exact_paths or any(op.startswith(pref) for pref in page_dir_prefixes):
                    match_kind = "found_by_path"
                    matched_by = op
                    break
            if match_kind is None and page_prs:
                for pr in task.get("prs") or []:
                    if pr in page_prs:
                        match_kind = "found_by_path"
                        matched_by = f"PR #{pr}"
                        break
        if match_kind is None:
            continue
        matched.append({
            "task_id": task["task_id"],
            "run_nonce": task.get("run_nonce"),
            "agent": task.get("agent"),
            "model": task.get("model"),
            "effort": task.get("effort"),
            "mode": task.get("mode"),
            "repo": task.get("repo"),
            "status": task.get("status"),
            "started_at": task.get("started_at"),
            "finished_at": task.get("finished_at"),
            "duration_s": task.get("duration_s"),
            "vendor_cost_usd": task.get("vendor_cost_usd"),
            "prs": list(task.get("prs") or []),
            "owned_paths": list(task.get("owned_paths") or []),
            "match_kind": match_kind,
            "matched_by": matched_by,
            "prompt_sha256": task.get("prompt_sha256"),
            "_prompt_path": task.get("prompt_path"),
            "result_sha256": task.get("result_sha256"),
        })
    matched.sort(key=lambda t: str(t.get("started_at") or t.get("finished_at") or ""), reverse=True)
    return matched


def _resolve_step_prompt(
    repo_root: Path,
    prompt_cfg: Mapping[str, Any] | None,
    *,
    tutor_sha256: str | None,
    prompt_store: dict[str, str],
    prompt_budget: list[int],
) -> dict[str, Any] | None:
    if prompt_cfg is None and tutor_sha256 is None:
        return None
    cfg = prompt_cfg or {}
    name = _safe_text(cfg.get("name"), limit=120) or None
    is_private = bool(cfg.get("private", False))
    explicit_sha = cfg.get("sha256") if isinstance(cfg.get("sha256"), str) else None

    if is_private:
        return {
            "name": name or "Private tutor prompt",
            "path": None,
            "sha256": tutor_sha256 or explicit_sha,
            "private": True,
            "readable": False,
        }

    rel = _safe_rel_path(cfg.get("path"))
    if rel is None:
        return {
            "name": name,
            "path": None,
            "sha256": tutor_sha256 or explicit_sha,
            "private": False,
            "readable": False,
        }
    resolved = _resolve_under(repo_root, rel)
    if resolved is None or not resolved.is_file():
        return {
            "name": name or rel,
            "path": rel,
            "sha256": explicit_sha,
            "private": False,
            "readable": False,
        }
    raw_bytes = _read_regular_bytes(resolved, max_bytes=_MAX_PROMPT_CHARS * 4)
    if raw_bytes is None:
        return {
            "name": name or rel,
            "path": rel,
            "sha256": explicit_sha,
            "private": False,
            "readable": False,
        }
    sha = _sha256_bytes(raw_bytes)
    text = raw_bytes.decode("utf-8", errors="replace")
    if _prompt_looks_private(text, name or rel):
        return {
            "name": name or "Private prompt",
            "path": None,
            "sha256": sha,
            "private": True,
            "readable": False,
        }
    if len(text) > _MAX_PROMPT_CHARS:
        text = text[: _MAX_PROMPT_CHARS - 24] + "\n… [truncated in Monitor]"
    if sha not in prompt_store and prompt_budget[0] >= len(text):
        prompt_store[sha] = text
        prompt_budget[0] -= len(text)
    return {
        "name": name or rel,
        "path": rel,
        "sha256": sha,
        "private": False,
        "readable": sha in prompt_store,
    }


def collect_page_life_snapshot(
    ctx: MonitorContext,
    *,
    repo_root: Path | None = None,
    workflow_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect the complete page-life snapshot from content workflows, git, and local task/telemetry stores."""
    clock = now or datetime.now(UTC)
    collected_at = _isoformat_z(clock)
    root = _resolve_content_root(ctx, repo_root)

    workflows, workflow_errors, wf_reason = load_workflows(root, workflow_dir=workflow_dir)
    if not workflows:
        return {
            "schema_version": SNAPSHOT_SCHEMA,
            "availability": "unavailable",
            "reason": wf_reason or "no_valid_workflows",
            "collected_at": collected_at,
            "git_available": False,
            "kinds": [],
            "pages": {},
            "prompts": {},
            "workflow_errors": workflow_errors,
        }

    prefixes = _workflow_git_prefixes(workflows)
    git_ok, file_commits, file_prs = collect_git_file_index(root, prefixes)
    all_tasks, verdicts_by_pr, verdicts_by_page = collect_task_and_verdict_index(ctx, now=clock)

    # Load shared language-checks accepted words if present ({"words": {...}} or flat mapping).
    accepted_words: set[str] = set()
    accepted_path = _resolve_under(root, "site/src/data/language-checks/accepted.json")
    if accepted_path is not None and accepted_path.is_file():
        acc = _read_json_file(accepted_path)
        if isinstance(acc, dict):
            nested = acc.get("words")
            source_map = nested if isinstance(nested, dict) else acc
            accepted_words = {k for k in source_map if isinstance(k, str)}

    # Cache waiting lists keyed by repo-relative path.
    waiting_lists: dict[str, dict[str, str]] = {}

    def _get_waiting_list(rel: object) -> dict[str, str]:
        clean = _safe_rel_path(rel)
        if clean is None:
            return {}
        if clean not in waiting_lists:
            path = _resolve_under(root, clean)
            raw = _read_json_file(path) if path is not None and path.is_file() else None
            waiting_lists[clean] = (
                {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(raw, dict)
                else {}
            )
        return waiting_lists[clean]

    prompt_store: dict[str, str] = {}
    prompt_budget = [_MAX_TOTAL_PROMPT_CHARS]

    kinds_summary: list[dict[str, Any]] = []
    pages_by_key: dict[str, dict[str, Any]] = {}

    for wf in workflows:
        kind = wf["kind"]
        slugs = discover_pages(root, wf)
        missing_by_step: dict[str, int] = {s["id"]: 0 for s in wf["steps"]}
        published_count = 0
        missing_pages_count = 0

        for slug in slugs:
            page_key = f"{kind}/{slug}"
            title, published, published_day, page_rel = _read_page_meta(root, wf["pages"], kind=kind, slug=slug)
            if published:
                published_count += 1
            if published_day is None and page_rel and page_rel in file_commits:
                published_day = _parse_iso_day(file_commits[page_rel].get("date"))

            page_exact_paths, page_dir_prefixes = _collect_page_paths_and_dirs(wf, kind=kind, slug=slug)
            page_pr_set: set[int] = set()
            page_commits_by_pr: dict[int, list[dict[str, Any]]] = {}
            for rel_p in page_exact_paths:
                for pr_num in file_prs.get(rel_p, []):
                    page_pr_set.add(pr_num)
                commit_info = file_commits.get(rel_p)
                if commit_info and isinstance(commit_info.get("pr_number"), int):
                    pr_num = commit_info["pr_number"]
                    page_pr_set.add(pr_num)
                    bucket = page_commits_by_pr.setdefault(pr_num, [])
                    if not any(c["sha"] == commit_info["sha"] for c in bucket):
                        bucket.append({
                            "sha": commit_info["sha"],
                            "short_sha": commit_info["short_sha"],
                            "date": commit_info["date"],
                            "subject": commit_info["subject"],
                        })
            # Also include commits of files inside page-specific directories.
            for rel_p, commit_info in file_commits.items():
                if any(rel_p.startswith(pref) for pref in page_dir_prefixes):
                    dir_pr = commit_info.get("pr_number")
                    if isinstance(dir_pr, int):
                        page_pr_set.add(dir_pr)
                        bucket = page_commits_by_pr.setdefault(dir_pr, [])
                        if not any(c["sha"] == commit_info["sha"] for c in bucket):
                            bucket.append({
                                "sha": commit_info["sha"],
                                "short_sha": commit_info["short_sha"],
                                "date": commit_info["date"],
                                "subject": commit_info["subject"],
                            })

            page_prs = sorted(page_pr_set, reverse=True)
            matched_tasks = _match_tasks_to_page(
                all_tasks,
                page_key=page_key,
                page_exact_paths=page_exact_paths,
                page_dir_prefixes=page_dir_prefixes,
                page_prs=page_pr_set,
            )

            # Store task prompt texts (deduplicated by sha256, non-private only) and strip host path.
            public_tasks: list[dict[str, Any]] = []
            for task in matched_tasks:
                prompt_path = task.pop("_prompt_path", None)
                psha = task.get("prompt_sha256")
                readable = False
                if isinstance(prompt_path, Path):
                    ptext = _read_bounded_prompt(prompt_path)
                    if ptext is not None:
                        if not psha:
                            psha = _sha256_bytes(ptext.encode("utf-8"))
                            task["prompt_sha256"] = psha
                        if psha not in prompt_store and prompt_budget[0] >= len(ptext):
                            prompt_store[psha] = ptext
                            prompt_budget[0] -= len(ptext)
                        readable = psha in prompt_store
                task["prompt_readable"] = readable
                public_tasks.append(task)

            # First pass: evaluate raw proof for every step.
            raw_evals: list[dict[str, Any]] = []
            recordings: list[dict[str, Any]] = []
            for step in wf["steps"]:
                proof_cfg = step["proof"]
                pkind = proof_cfg["kind"]
                if pkind == "file":
                    ev = _evaluate_file_proof(root, proof_cfg, kind=kind, slug=slug, file_commits=file_commits)
                elif pkind == "json_field":
                    ev = _evaluate_json_field_proof(root, proof_cfg, kind=kind, slug=slug, file_commits=file_commits)
                elif pkind == "source_check":
                    ev = _evaluate_source_check(
                        root, proof_cfg, kind=kind, slug=slug, published_day=published_day, file_commits=file_commits,
                    )
                elif pkind == "language_check":
                    ev = _evaluate_language_check(
                        root, proof_cfg, kind=kind, slug=slug, accepted_words=accepted_words, file_commits=file_commits,
                    )
                elif pkind == "teacher_read":
                    wlist = _get_waiting_list(proof_cfg.get("waiting_list"))
                    ev = _evaluate_teacher_read(
                        root, proof_cfg, kind=kind, slug=slug, waiting_set=wlist, file_commits=file_commits,
                    )
                elif pkind == "a1_receipt":
                    ev = _evaluate_a1_receipt(root, proof_cfg, kind=kind, slug=slug, file_commits=file_commits)
                    if ev.get("recordings"):
                        recordings = ev["recordings"]
                elif pkind == "github_verdict":
                    ev = _evaluate_github_verdict(page_prs, page_key, verdicts_by_pr, verdicts_by_page)
                else:
                    ev = {"proved": False, "reason": f"unsupported_proof_kind:{pkind}"}
                raw_evals.append(ev)

            proved_by_id = {step["id"]: bool(ev.get("proved")) for step, ev in zip(wf["steps"], raw_evals, strict=True)}
            # Highest index of any proved step (a published page means everything required before publish was due).
            last_proved_idx = max((i for i, ev in enumerate(raw_evals) if ev.get("proved")), default=-1)

            evaluated_steps: list[dict[str, Any]] = []
            sources_collected: list[dict[str, Any]] = []
            seen_sources: set[str] = set()
            missing_steps: list[str] = []
            done_count = 0
            unknown_count = 0
            step_dates: list[str] = []

            for idx, (step, ev) in enumerate(zip(wf["steps"], raw_evals, strict=True)):
                sid = step["id"]
                proved = bool(ev.get("proved"))
                needs = step["needs"]
                needs_done = all(proved_by_id.get(n, False) for n in needs)
                later_done = last_proved_idx > idx
                in_waiting = bool(ev.get("in_waiting_list", False))
                req_since = step.get("required_since")
                predates = bool(
                    req_since
                    and published_day
                    and published_day < req_since
                    and not step["required_for_publish"]
                    and not in_waiting
                )

                if proved:
                    status = "done"
                    reason = None
                    done_count += 1
                else:
                    is_due = (
                        in_waiting
                        or (published is True and step["required_for_publish"] and not predates)
                        or (needs_done and not predates)
                        or (later_done and step["required_for_publish"] and not predates)
                    )
                    if is_due:
                        status = "missing"
                        reason = ev.get("reason") or "proof_file_missing"
                        missing_steps.append(sid)
                        missing_by_step[sid] += 1
                    else:
                        status = "unknown"
                        reason = (
                            "predates_requirement"
                            if predates
                            else ("waiting_for_prerequisites" if not needs_done else (ev.get("reason") or "not_proved"))
                        )
                        unknown_count += 1

                # Match tasks specifically tied to this step's proof path or PR.
                proof_obj = ev.get("proof") if isinstance(ev.get("proof"), dict) else None
                step_path = proof_obj.get("path") if proof_obj else ev.get("expected_path")
                step_pr = proof_obj.get("pr_number") if proof_obj else (proof_obj.get("pr") if proof_obj else None)
                step_tasks = [
                    t for t in public_tasks
                    if (step_path and step_path in (t.get("owned_paths") or []))
                    or (isinstance(step_pr, int) and step_pr in (t.get("prs") or []))
                ]

                who = list(ev.get("who") or [])
                if not who:
                    pkind = step["proof"]["kind"]
                    preferred_tasks = (
                        [t for t in step_tasks if t.get("mode") != "read-only"]
                        if pkind in {"file", "json_field", "language_check", "a1_receipt"}
                        else step_tasks
                    ) or step_tasks
                    for t in preferred_tasks:
                        m = t.get("model")
                        if isinstance(m, str) and m and m not in who:
                            who.append(m)

                when = ev.get("when")
                if not when and step_tasks:
                    when = step_tasks[0].get("finished_at") or step_tasks[0].get("started_at")
                if isinstance(when, str) and when:
                    step_dates.append(when)

                # Inputs & sources.
                step_inputs: list[dict[str, Any]] = []
                for inp_tmpl in step.get("inputs") or []:
                    rel_inp = _expand_template(inp_tmpl, kind=kind, slug=slug)
                    if rel_inp is None:
                        continue
                    inp_path = _resolve_under(root, rel_inp)
                    exists = bool(inp_path is not None and inp_path.is_file())
                    inp_commit = file_commits.get(rel_inp)
                    inp_entry = {
                        "path": rel_inp,
                        "exists": exists,
                        "commit": inp_commit["short_sha"] if inp_commit else None,
                        "commit_date": inp_commit["date"] if inp_commit else None,
                    }
                    step_inputs.append(inp_entry)
                    if rel_inp not in seen_sources:
                        seen_sources.add(rel_inp)
                        sources_collected.append(inp_entry)

                prompt_info = _resolve_step_prompt(
                    root,
                    step.get("prompt"),
                    tutor_sha256=ev.get("tutor_sha256"),
                    prompt_store=prompt_store,
                    prompt_budget=prompt_budget,
                )

                evaluated_steps.append({
                    "id": sid,
                    "title": step["title"],
                    "required_for_publish": step["required_for_publish"],
                    "needs": needs,
                    "status": status,
                    "reason": reason,
                    "who": who,
                    "when": when,
                    "proof": proof_obj,
                    "prompt": prompt_info,
                    "inputs": step_inputs,
                    "points": ev.get("points") or [],
                    "points_summary": ev.get("points_summary"),
                    "tasks": step_tasks,
                })

            if missing_steps:
                missing_pages_count += 1

            first_missing_title = next(
                (s["title"] for s in evaluated_steps if s["status"] == "missing"),
                None,
            )
            first_unknown_title = next(
                (s["title"] for s in evaluated_steps if s["status"] == "unknown"),
                None,
            )
            waiting_for = first_missing_title or first_unknown_title

            pull_requests = [
                {
                    "number": pr_num,
                    "commits": page_commits_by_pr.get(pr_num, []),
                    "verdicts": verdicts_by_pr.get(pr_num, []),
                }
                for pr_num in page_prs
            ]

            url = wf["url_template"].format(kind=kind, slug=slug)
            pages_by_key[page_key] = {
                "kind": kind,
                "kind_title": wf["title"],
                "slug": slug,
                "title": title,
                "url": url,
                "published": published,
                "workflow_file": wf["workflow_file"],
                "workflow_sha256": wf["workflow_sha256"],
                "done_count": done_count,
                "missing_count": len(missing_steps),
                "unknown_count": unknown_count,
                "total_steps": len(evaluated_steps),
                "missing_steps": missing_steps,
                "waiting_for": waiting_for,
                "last_updated": max(step_dates) if step_dates else None,
                "steps": evaluated_steps,
                "pull_requests": pull_requests,
                "sources": sources_collected,
                "recordings": recordings,
                "tasks": public_tasks,
            }

        kinds_summary.append({
            "kind": kind,
            "title": wf["title"],
            "url_template": wf["url_template"],
            "workflow_file": wf["workflow_file"],
            "workflow_sha256": wf["workflow_sha256"],
            "steps": [
                {
                    "id": s["id"],
                    "title": s["title"],
                    "required_for_publish": s["required_for_publish"],
                }
                for s in wf["steps"]
            ],
            "total_pages": len(slugs),
            "published_pages": published_count,
            "missing_pages": missing_pages_count,
            "missing_by_step": missing_by_step,
        })

    return {
        "schema_version": SNAPSHOT_SCHEMA,
        "availability": "ok",
        "reason": None,
        "collected_at": collected_at,
        "git_available": git_ok,
        "kinds": kinds_summary,
        "pages": pages_by_key,
        "prompts": prompt_store,
        "workflow_errors": workflow_errors,
    }


# --- Pure read projections (O(1) over stored snapshot, zero git / GitHub) ----------------------


def _page_sort_key(page: Mapping[str, Any]) -> tuple[Any, ...]:
    """Missing steps first, then published pages missing steps, then kind and slug."""
    missing_count = int(page.get("missing_count") or 0)
    published = 0 if page.get("published") else 1
    return (
        0 if missing_count > 0 else 1,
        -missing_count,
        published,
        str(page.get("kind") or ""),
        str(page.get("slug") or ""),
    )


def project_list_response(
    snapshot: Mapping[str, Any],
    *,
    kind: str | None = None,
    missing: str | None = None,
    age_s: float | None = None,
    stale: bool = False,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
) -> dict[str, Any]:
    """Project the stored snapshot for ``GET /api/state/pages/v1`` (no prompt bodies)."""
    availability = str(snapshot.get("availability") or "unavailable")
    pages_map = snapshot.get("pages")
    all_pages = list(pages_map.values()) if isinstance(pages_map, Mapping) else []

    filtered: list[dict[str, Any]] = []
    for page in all_pages:
        if not isinstance(page, Mapping):
            continue
        if kind is not None and page.get("kind") != kind:
            continue
        missing_steps = list(page.get("missing_steps") or [])
        if missing is not None:
            if missing in {"any", "true", "1"}:
                if not missing_steps:
                    continue
            elif missing not in missing_steps:
                continue
        filtered.append({
            "kind": page.get("kind"),
            "kind_title": page.get("kind_title"),
            "slug": page.get("slug"),
            "title": page.get("title"),
            "url": page.get("url"),
            "published": page.get("published"),
            "done_count": page.get("done_count"),
            "missing_count": page.get("missing_count"),
            "unknown_count": page.get("unknown_count"),
            "total_steps": page.get("total_steps"),
            "missing_steps": missing_steps,
            "waiting_for": page.get("waiting_for"),
            "last_updated": page.get("last_updated"),
            "steps": [
                {
                    "id": s.get("id"),
                    "title": s.get("title"),
                    "required_for_publish": s.get("required_for_publish"),
                    "status": s.get("status"),
                    "reason": s.get("reason"),
                    "who": s.get("who") or [],
                    "when": s.get("when"),
                }
                for s in (page.get("steps") or [])
                if isinstance(s, Mapping)
            ],
        })

    filtered.sort(key=_page_sort_key)
    return {
        "schema_version": LIST_SCHEMA,
        "availability": availability,
        "reason": snapshot.get("reason"),
        "collected_at": snapshot.get("collected_at"),
        "age_s": None if age_s is None else round(max(0.0, age_s), 1),
        "stale": stale,
        "stale_after_s": stale_after_s,
        "freshness_note": FRESHNESS_NOTE,
        "git_available": bool(snapshot.get("git_available", False)),
        "filters": {"kind": kind, "missing": missing},
        "kinds": list(snapshot.get("kinds") or []),
        "total_pages": len(filtered),
        "pages_with_missing": sum(1 for p in filtered if (p.get("missing_count") or 0) > 0),
        "pages": filtered,
        "workflow_errors": list(snapshot.get("workflow_errors") or []),
    }


def project_detail_response(
    snapshot: Mapping[str, Any],
    *,
    kind: str,
    slug: str,
    age_s: float | None = None,
    stale: bool = False,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    include_prompts: bool = True,
) -> dict[str, Any] | None:
    """Project one page's full workflow detail for ``GET /api/state/page/v1/{kind}/{slug}``."""
    pages_map = snapshot.get("pages")
    if not isinstance(pages_map, Mapping):
        return None
    raw_page = pages_map.get(f"{kind}/{slug}")
    if not isinstance(raw_page, Mapping):
        return None
    raw_prompts = snapshot.get("prompts")
    prompt_store: Mapping[str, Any] = raw_prompts if isinstance(raw_prompts, Mapping) else {}

    def _hydrate_task(task: Mapping[str, Any]) -> dict[str, Any]:
        copy = dict(task)
        psha = copy.get("prompt_sha256")
        if include_prompts and copy.get("prompt_readable") and isinstance(psha, str) and psha in prompt_store:
            text = prompt_store[psha]
            copy["prompt_text"] = None if opsec_scan.scan_text(text) else text
        else:
            copy["prompt_text"] = None
        return copy

    hydrated_steps: list[dict[str, Any]] = []
    for step in raw_page.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        sc = dict(step)
        prompt = sc.get("prompt")
        if isinstance(prompt, Mapping):
            pc = dict(prompt)
            psha = pc.get("sha256")
            if (
                include_prompts
                and not pc.get("private")
                and pc.get("readable")
                and isinstance(psha, str)
                and psha in prompt_store
            ):
                pc["text"] = prompt_store[psha]
            else:
                pc["text"] = None
            sc["prompt"] = pc
        sc["tasks"] = [_hydrate_task(t) for t in (sc.get("tasks") or []) if isinstance(t, Mapping)]
        hydrated_steps.append(sc)

    page_payload = dict(raw_page)
    page_payload["steps"] = hydrated_steps
    page_payload["tasks"] = [_hydrate_task(t) for t in (raw_page.get("tasks") or []) if isinstance(t, Mapping)]

    return {
        "schema_version": DETAIL_SCHEMA,
        "availability": str(snapshot.get("availability") or "ok"),
        "reason": snapshot.get("reason"),
        "collected_at": snapshot.get("collected_at"),
        "age_s": None if age_s is None else round(max(0.0, age_s), 1),
        "stale": stale,
        "stale_after_s": stale_after_s,
        "freshness_note": FRESHNESS_NOTE,
        "git_available": bool(snapshot.get("git_available", False)),
        "page": page_payload,
    }


def warming_list_response(*, kind: str | None = None, missing: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": LIST_SCHEMA,
        "availability": "warming",
        "reason": "snapshot_not_ready",
        "collected_at": None,
        "age_s": None,
        "stale": True,
        "stale_after_s": DEFAULT_STALE_AFTER_S,
        "freshness_note": FRESHNESS_NOTE,
        "git_available": False,
        "filters": {"kind": kind, "missing": missing},
        "kinds": [],
        "total_pages": 0,
        "pages_with_missing": 0,
        "pages": [],
        "workflow_errors": [],
    }
