"""Truth test set for page versions, page history and check before publication (#14750 AC-07).

Runs every good case (all 57 public lives, history lessons and new A1 lesson plus 9
synthetic 0.9/1.0/1.1/2.0/rollback cases) and every broken case (62 named faults across
all 14 AC-02 categories) against all three parts:

1. Versions (`lu_machinery.api.page_life._page_versions` / `_release`, plus
   `scripts/review/page_versions.py` in the lesson repository when present)
2. Page history (`lu_machinery.api.page_life.collect_page_life_snapshot`,
   `lu_machinery.api.page_history`)
3. Check before publication (`lu_machinery.ops.page_proof.prove` / `publication`)

Every case that passes today is enforced strictly on every PR touching these parts.
Cases answered wrongly today are pinned with `pytest.mark.xfail(strict=True, raises=AssertionError)`
and checked against expected failure markers so any unexpected regression on a passing part
raises `RuntimeError` immediately while any full fix triggers `XPASS`. Running with
`--runxfail` runs all cases strictly for nightly verification.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api import page_history, page_life
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.common.repo_root import configured_product_root
from lu_machinery.ops import page_proof
from lu_machinery.review import closeout_cli

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "page_truth"
PUBLIC_PAGES_PATH = FIXTURES_DIR / "public_pages.json"
GOOD_SYNTHETIC_PATH = FIXTURES_DIR / "good_synthetic.json"
BROKEN_CASES_PATH = FIXTURES_DIR / "broken_cases.json"

REQUIRED_FAULT_CATEGORIES = frozenset({
    "missing_step",
    "proof_of_another_page",
    "text_changed_after_reading",
    "invented_reviewer",
    "impossible_time",
    "zero_sentences",
    "wrong_version",
    "v1_0_without_proof",
    "hidden_republish_old_approval",
    "damaged_or_cut_record",
    "unknown_field",
    "record_from_future",
    "two_faults_at_once",
    "switch_back_never_public",
})

# Defects present today in lu_machinery (page_life / page_history / page_proof / _page_versions),
# reported to claude-cto per AC-04 (#14750). Each maps case_id -> (reason, expected_error_substrings).
# Pinned with strict=True and raises=AssertionError; any unexpected error outside expected_error_substrings
# raises RuntimeError so regressions on currently-passing parts fail CI immediately.
KNOWN_MACHINERY_FAILURES: dict[str, tuple[str, tuple[str, ...]]] = {
    "public-bio-hryhorii-skovoroda": (
        "#14750: page_life marks language_check does-not-count on non-word citation edit (commit-date only)",
        ("step language_check expected done, got 'does not count'",),
    ),
    "public-hist-dignity-2014": (
        "#14750: page_life marks language_check does-not-count on non-word citation edit (commit-date only)",
        ("step language_check expected done, got 'does not count'",),
    ),
    "public-hist-granite-1990": (
        "#14750: page_life marks language_check does-not-count on non-word citation edit (commit-date only)",
        ("step language_check expected done, got 'does not count'",),
    ),
    "good-a1-release-1-0": (
        "#14750: page_life._release blocks 1.0 on optional live_check (required_for_publish=false) and rejects sound_sha256 in A1 owner_read receipt",
        ("page_life release.ready=False, expected True", "step owner_read expected done"),
    ),
    "good-bio-release-1-0": (
        "#14750: page_life._release blocks 1.0 on optional post-publish live_check (required_for_publish=false)",
        ("page_life release.ready=False, expected True",),
    ),
    "good-hist-release-1-0": (
        "#14750: page_life._release blocks 1.0 on optional post-publish live_check (required_for_publish=false)",
        ("page_life release.ready=False, expected True",),
    ),
    "good-bio-correction-1-1": (
        "#14750: page_life._release blocks 1.1 on optional post-publish live_check (required_for_publish=false)",
        ("page_life release.ready=False, expected True",),
    ),
    "good-hist-new-text-2-0": (
        "#14750: page_life._release blocks 2.0 on optional post-publish live_check (required_for_publish=false)",
        ("page_life release.ready=False, expected True",),
    ),
    "good-bio-rollback-to-formerly-public-1-0": (
        "#14750: page_life._release blocks 1.0 rollback on optional post-publish live_check (required_for_publish=false)",
        ("page_life release.ready=False, expected True",),
    ),
    "broken-10-other-page-source-check": (
        "#14750: page_life._evaluate_source_check does not verify data['page'] matches page",
        ("disagreement — page_proof refused source_check",),
    ),
    "broken-11-other-page-version-index": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-13-other-page-owner-read": (
        "#14750: page_proof.owner_read does not check rec['page'] and overrides page_life into release.ready",
        (
            "page_proof accepted a broken page (expected refusal at owner_read)",
            "page_life marked a broken page release-ready",
            "disagreement — page_life rejected owner_read",
        ),
    ),
    "broken-14-other-page-task-run": (
        "#14750: page_life._evaluate_teacher_read marks teacher_read done without checking task page before publication verdict",
        ("disagreement — page_proof refused teacher_read (missing) but page_life marked it 'done' before publication override",),
    ),
    "broken-15-text-changed-after-teacher-read": (
        "#14750: page_life._evaluate_teacher_read marks teacher_read done without checking response fingerprint before publication verdict",
        ("disagreement — page_proof refused teacher_read (missing) but page_life marked it 'done' before publication override",),
    ),
    "broken-18-text-changed-after-sound-check": (
        "#14750: page_life._evaluate_a1_receipt does not verify sound_sha256 against sound bytes",
        ("disagreement — page_proof refused sound",),
    ),
    "broken-22-invented-reviewer-two-same-family-source-checkers": (
        "#14750: page_life._evaluate_source_check counts model names, not unique companies",
        ("disagreement — page_proof refused source_check",),
    ),
    "broken-23-invented-reviewer-agent-as-owner": (
        "#14750: page_proof.owner_read ignores approved_by and overrides page_life reject_agents",
        (
            "page_proof accepted a broken page (expected refusal at owner_read)",
            "page_life marked a broken page release-ready",
            "disagreement — page_life rejected owner_read",
        ),
    ),
    "broken-24-invented-reviewer-unknown-model": (
        "#14750: page_life._evaluate_teacher_read marks teacher_read done without checking reviewer model against task runs",
        ("disagreement — page_proof refused teacher_read (missing) but page_life marked it 'done' before publication override",),
    ),
    "broken-25-impossible-time-start-after-end": (
        "#14750: page_life._evaluate_teacher_read marks teacher_read done without checking task start/finish ordering",
        ("disagreement — page_proof refused teacher_read (missing) but page_life marked it 'done' before publication override",),
    ),
    "broken-28-impossible-time-feb-31-version-date": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-29-impossible-time-claimed-outside-run-window": (
        "#14750: page_life._evaluate_teacher_read marks teacher_read done without checking recorded_at against task window",
        ("disagreement — page_proof refused teacher_read (missing) but page_life marked it 'done' before publication override",),
    ),
    "broken-32-zero-sentences-empty-teacher-response": (
        "#14750: page_life._evaluate_teacher_read marks teacher_read done on empty response string before publication verdict",
        ("disagreement — page_proof refused teacher_read (missing) but page_life marked it 'done' before publication override",),
    ),
    "broken-33-wrong-version-integer": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-34-wrong-version-invalid-number": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-35-wrong-version-semver-three-part": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-36-wrong-version-short-sha256": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-40-v1-0-untracked-dirty-index": (
        "#14750: page_proof.prove does not refuse an untracked dirty version index",
        ("page_proof accepted a broken page (expected refusal at publication)",),
    ),
    "broken-41-hidden-brought-back-old-source-check": (
        "#14750: page_life marks unproved source-check done before publication verdict runs",
        ("disagreement — page_proof refused source_check",),
    ),
    "broken-44-damaged-version-index-truncated": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-46-damaged-source-check-malformed-faults": (
        "#14750: page_proof.source_check ignores malformed faults and overrides page_life",
        (
            "page_proof accepted a broken page (expected refusal at source_check)",
            "page_life marked a broken page release-ready",
            "disagreement — page_life rejected source_check",
        ),
    ),
    "broken-48-unknown-field-version-index": (
        "#14750: page_life._page_versions and page_proof accept unknown top-level index fields",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
    "broken-49-unknown-field-version-entry": (
        "#14750: page_life._page_versions and page_proof accept unknown edition fields",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
    "broken-50-unknown-field-owner-read": (
        "#14750: page_proof.owner_read accepts unknown fields and overrides page_life",
        (
            "page_proof accepted a broken page (expected refusal at owner_read)",
            "page_life marked a broken page release-ready",
            "disagreement — page_life rejected owner_read",
        ),
    ),
    "broken-51-future-record-version-date": (
        "#14750: page_life._page_versions and page_proof accept future version dates",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
    "broken-52-future-record-teacher-read": (
        "#14750: page_proof.readings accepts future timestamps and overrides page_life",
        (
            "page_proof accepted a broken page (expected refusal at teacher_read)",
            "page_life marked a broken page release-ready",
            "disagreement — page_life rejected teacher_read",
        ),
    ),
    "broken-53-future-record-source-check": (
        "#14750: page_life._evaluate_source_check accepts future source-check dates",
        (
            "page_proof accepted a broken page (expected refusal at source_check)",
            "page_life marked a broken page release-ready",
            "disagreement — page_proof refused source_check",
        ),
    ),
    "broken-56-two-faults-future-date-and-unknown-field": (
        "#14750: page_life._page_versions and page_proof accept future date + unknown field",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
    "broken-57-switch-back-never-public-waiting-unread": (
        "#14750: page_life._page_versions accepts selecting an unread waiting edition",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
    "broken-58-switch-back-invalid-kept-state": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-59-switch-back-never-public-future-schema": (
        "#14750: page_proof.prove does not validate site/page-versions index",
        ("page_proof accepted a broken page (expected refusal at versions)",),
    ),
    "broken-60-open-source-check-fault": (
        "#14750: page_proof.source_check accepts unsettled open faults and overrides page_life",
        (
            "page_proof accepted a broken page (expected refusal at source_check)",
            "page_life marked a broken page release-ready",
            "disagreement — page_life rejected source_check",
        ),
    ),
    "broken-61-stale-version-digest-after-page-edit": (
        "#14750: page_life._page_versions and page_proof do not recompute page input sha256",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
    "broken-62-duplicate-field-version-index": (
        "#14750: page_life._page_versions and page_proof accept duplicate JSON keys",
        (
            "page_proof accepted a broken page (expected refusal at versions)",
            "page_life marked a broken page release-ready",
            "versions accepted a broken page-versions.v1 index",
            "page_life accepted a broken page-versions.v1 index",
        ),
    ),
}

# Defects present today in learn-ukrainian's scripts/review/page_versions.py (first PR of cto-pageversions2),
# which hardcodes version == "0.9" and kept == [] until release calculation & kept editions land (#14750).
KNOWN_PRODUCT_PAGE_VERSIONS_FAILURES: dict[str, str] = {
    "good-a1-release-1-0": "#14750: scripts/review/page_versions.py refuses 1.0 releases (hardcodes version == '0.9')",
    "good-bio-release-1-0-with-live-check": "#14750: scripts/review/page_versions.py refuses 1.0 releases (hardcodes version == '0.9')",
    "good-bio-release-1-0": "#14750: scripts/review/page_versions.py refuses 1.0 releases (hardcodes version == '0.9')",
    "good-hist-release-1-0-with-live-check": "#14750: scripts/review/page_versions.py refuses 1.0 releases (hardcodes version == '0.9')",
    "good-hist-release-1-0": "#14750: scripts/review/page_versions.py refuses 1.0 releases (hardcodes version == '0.9')",
    "good-bio-correction-1-1": "#14750: scripts/review/page_versions.py refuses 1.1 and kept editions",
    "good-hist-new-text-2-0": "#14750: scripts/review/page_versions.py refuses 2.0 and kept editions",
    "good-bio-rollback-to-formerly-public-1-0": "#14750: scripts/review/page_versions.py refuses 1.0 rollback and kept editions",
}

_OLD_FP = "a" * 64
_NEW_FP = "b" * 64
_PLAN_SHA = "e" * 64
_TUTOR_SHA = "f" * 64
_REVIEWER_MODEL = "gemini-4-neon-high"
_BASE_COMMIT_DATE = "2026-12-25T10:00:00Z"
_LATER_COMMIT_DATE = "2026-12-25T14:00:00Z"
_ORIG_COLLECT_GIT = page_life.collect_git_file_index

_PUBLIC_DATA = json.loads(PUBLIC_PAGES_PATH.read_text(encoding="utf-8"))
_GOOD_DATA = json.loads(GOOD_SYNTHETIC_PATH.read_text(encoding="utf-8"))
_BROKEN_DATA = json.loads(BROKEN_CASES_PATH.read_text(encoding="utf-8"))


def _sha(text: str | bytes) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _stamp(minute: int) -> str:
    return f"2026-12-25T10:{minute:02d}:00Z"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _version_fingerprint(root: Path, page: str) -> str:
    """Compute the page-versions.v1 content digest over the page's input files."""
    kind, slug = page.split("/", 1)
    if kind == "a1":
        dirs = [root / "site/src/data/a1/lessons" / slug, root / "site/public/audio" / page]
    elif kind == "bio":
        dirs = [root / "site/src/data/bio/entries" / slug]
    else:
        dirs = [root / "site/src/data/history/lessons" / slug]
    files: list[Path] = []
    for directory in dirs:
        if directory.is_dir():
            for path in directory.rglob("*"):
                if path.is_file():
                    files.append(path.relative_to(root))
    hashes = {rel.as_posix(): _sha((root / rel).read_bytes()) for rel in sorted(files)}
    return _sha(json.dumps([page, hashes], separators=(",", ":")))


def _product_checkout_root() -> Path | None:
    """Resolve optional lesson-repo checkout for running scripts/review/page_versions.py."""
    raw = os.environ.get("PAGE_TRUTH_PRODUCT_ROOT", "").strip()
    if raw:
        candidate = Path(raw).resolve()
        return candidate if candidate.is_dir() else None
    return configured_product_root()


def _has_product_page_versions() -> Path | None:
    """Return the lesson-repo root when it provides scripts/review/page_versions.py."""
    product = _product_checkout_root()
    if product is None:
        return None
    return product if (product / "scripts" / "review" / "page_versions.py").is_file() else None


def _run_product_page_versions_check(product_root: Path, target_repo: Path) -> tuple[list[str], int]:
    """Run learn-ukrainian's scripts/review/page_versions.check in an isolated child process."""
    code = (
        "import json, pathlib, sys; "
        "from scripts.review import page_versions as pv; "
        "faults, count = pv.check(pathlib.Path(sys.argv[1])); "
        "print(json.dumps({'faults': faults, 'count': count}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(target_repo)],
        cwd=product_root,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    payload = json.loads(proc.stdout)
    return list(payload["faults"]), int(payload["count"])


def _init_git(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, timeout=30)


def _git_commit(root: Path, message: str, *, when: str = _BASE_COMMIT_DATE) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", "add", "-A"], cwd=root, env=env, check=True, timeout=30)
    subprocess.run(
        ["git", "-c", "user.email=truth", "-c", "user.name=Truth",
         "commit", "-q", "--allow-empty", "-m", message],
        cwd=root, env=env, check=True, timeout=30,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, env=env, text=True, timeout=30).strip()


def _workflow_a1() -> dict[str, Any]:
    return {
        "schema": "page-workflow.v1",
        "kind": "a1",
        "title": "A1 lessons",
        "url_template": "/a1/{slug}/",
        "pages": {
            "page_file": "site/src/data/a1/lessons/{slug}/lesson.ts",
            "title_field": "title",
            "published_field": None,
            "discovery": [
                "plans/a1-course/lessons/{slug}/plan.md",
                "plans/a1-course/lessons/{slug}/receipt.json",
                "site/src/data/a1/lessons/{slug}/lesson.ts",
            ],
            "exclude_slugs": [],
        },
        "steps": [
            {"id": "sources", "title": "Sources", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": [], "prompt": None, "inputs": [],
             "proof": {"kind": "file", "path": "plans/a1-course/sources/unit-{unit}.md"}},
            {"id": "plan", "title": "Plan", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["sources"], "prompt": None, "inputs": [],
             "proof": {"kind": "file", "path": "plans/a1-course/lessons/{slug}/plan.md"}},
            {"id": "write", "title": "Write", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["plan"], "prompt": None, "inputs": [],
             "proof": {"kind": "file", "path": "site/src/data/a1/lessons/{slug}/lesson.ts"}},
            {"id": "edit", "title": "Edit", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["write"], "prompt": None, "inputs": [],
             "proof": {"kind": "file", "path": "plans/a1-course/lessons/{slug}/edit-notes.md"}},
            {"id": "auto_checks", "title": "Auto checks", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["edit"], "prompt": None, "inputs": [],
             "proof": {"kind": "a1_receipt", "path": "plans/a1-course/lessons/{slug}/receipt.json"}},
            {"id": "sound", "title": "Sound", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["auto_checks"], "prompt": None, "inputs": [],
             "proof": {"kind": "a1_sound", "path": "plans/a1-course/lessons/{slug}/receipt.json",
                       "section": "sound", "required_fields": ["word", "said", "instead", "by", "away", "vowels", "stress"]}},
            {"id": "teacher_read", "title": "Teacher read", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["sound"], "prompt": None, "inputs": [],
             "proof": {"kind": "teacher_read", "path": "plans/teacher-reads/a1/{slug}.json"}},
            {"id": "ukrainian_check", "title": "Ukrainian check", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["teacher_read"], "prompt": None, "inputs": [],
             "proof": {"kind": "github_verdict", "profile": "ukrainian"}},
            {"id": "teacher_repairs", "title": "Teacher repairs", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["ukrainian_check"], "prompt": None, "inputs": [],
             "proof": {"kind": "teacher_read", "path": "plans/teacher-reads/a1/{slug}.json", "require_settled": True}},
            {"id": "teacher_reread", "title": "Teacher reread", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["teacher_repairs"], "prompt": None, "inputs": [],
             "proof": {"kind": "teacher_read", "path": "plans/teacher-reads/a1/{slug}.json", "require_exact_fingerprint": True}},
            {"id": "final_read", "title": "Final read", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["teacher_reread"], "prompt": None, "inputs": [],
             "proof": {"kind": "github_verdict", "profile": "ukrainian"}},
            {"id": "owner_read", "title": "Owner read", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["final_read"], "prompt": None, "inputs": [],
             "proof": {"kind": "owner_read", "path": "plans/teacher-reads/owner-reads/a1/{slug}.json",
                       "reject_agents": True, "allowed_identities": ["owner", "site-owner", "operator"]}},
            {"id": "publish", "title": "Publish", "required_for_publish": True, "required_since": "2026-12-25",
             "needs": ["owner_read"], "prompt": None, "inputs": [],
             "proof": {"kind": "file", "path": "site/src/data/a1/lessons/{slug}/lesson.ts"}},
            {"id": "live_check", "title": "Live check", "required_for_publish": False, "required_since": "2026-12-25",
             "needs": ["publish"], "prompt": None, "inputs": [],
             "proof": {"kind": "live_check", "path": "plans/teacher-reads/live-checks/a1/{slug}.json",
                       "required_fields": ["page", "url", "checked_at", "fingerprint"]}},
        ],
        "removed_steps": [],
    }


def _workflow_story(kind: str) -> dict[str, Any]:
    is_life = kind == "life"
    route = "bio" if is_life else "hist"
    page_file = (
        "site/src/data/bio/entries/{slug}/entry.json"
        if is_life
        else "site/src/data/history/lessons/{slug}/lesson.json"
    )
    draft_dir = "plans/bio-drafts" if is_life else "plans/history-drafts"
    steps: list[dict[str, Any]] = [
        {"id": "sources", "title": "Sources", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": [], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}-sources/sources.md",
                   "paths": [f"{draft_dir}/{{slug}}/sources.md"]}},
        {"id": "scenes", "title": "Scenes", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["sources"], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}/scenes.md"}},
        {"id": "draft", "title": "Draft", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["scenes"], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}/draft.md"}},
        {"id": "fact_check", "title": "Fact check", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["draft"], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}/fact-check.md"}},
        {"id": "edit", "title": "Edit", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["fact_check"], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}/changes.md"}},
        {"id": "additions", "title": "Additions", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["edit"], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}/additions.md"}},
    ]
    prev = "additions"
    if not is_life:
        steps.append({
            "id": "render", "title": "Render", "required_for_publish": True, "required_since": "2026-12-26",
            "needs": ["additions"], "prompt": None, "inputs": [],
            "proof": {"kind": "file", "path": f"{draft_dir}/{{slug}}/render/draft.html"},
        })
        prev = "render"
    steps.extend([
        {"id": "hidden_page", "title": "Hidden page", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": [prev], "prompt": None, "inputs": [],
         "proof": {"kind": "file", "path": page_file}},
        {"id": "language_check", "title": "Language check", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["hidden_page"], "prompt": None, "inputs": [],
         "proof": {"kind": "language_check", "path": f"site/src/data/language-checks/{route}/{{slug}}.json"}},
        {"id": "source_check", "title": "Source check", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["language_check"], "prompt": None, "inputs": [],
         "proof": {"kind": "source_check", "path": f"site/src/data/source-checks/{route}/{{slug}}.json",
                   "min_checkers": 2, "one_checker_until": "2026-12-24T16:00:00Z"}},
        {"id": "teacher_read", "title": "Teacher read", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["source_check"], "prompt": None, "inputs": [],
         "proof": {"kind": "teacher_read", "path": f"plans/teacher-reads/{route}/{{slug}}.json"}},
        {"id": "teacher_repairs", "title": "Teacher repairs", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["teacher_read"], "prompt": None, "inputs": [],
         "proof": {"kind": "teacher_read", "path": f"plans/teacher-reads/{route}/{{slug}}.json", "require_settled": True}},
        {"id": "teacher_reread", "title": "Teacher reread", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["source_check", "teacher_repairs"], "prompt": None, "inputs": [],
         "proof": {"kind": "teacher_read", "path": f"plans/teacher-reads/{route}/{{slug}}.json", "require_exact_fingerprint": True}},
        {"id": "final_read", "title": "Final read", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["teacher_reread"], "prompt": None, "inputs": [],
         "proof": {"kind": "github_verdict", "profile": "ukrainian"}},
        {"id": "publish", "title": "Publish", "required_for_publish": True, "required_since": "2026-12-26",
         "needs": ["final_read"], "prompt": None, "inputs": [],
         "proof": {"kind": "json_field", "path": page_file, "field": "published", "equals": True}},
        {"id": "live_check", "title": "Live check", "required_for_publish": False, "required_since": "2026-12-26",
         "needs": ["publish"], "prompt": None, "inputs": [],
         "proof": {"kind": "live_check", "path": f"plans/teacher-reads/live-checks/{route}/{{slug}}.json",
                   "required_fields": ["page", "url", "checked_at", "fingerprint"]}},
    ])
    return {
        "schema": "page-workflow.v1",
        "kind": kind,
        "title": "Lives" if is_life else "History lessons",
        "url_template": f"/{route}/{{slug}}/",
        "pages": {
            "page_file": page_file,
            "title_field": "title",
            "published_field": "published",
            "discovery": [page_file],
            "exclude_slugs": ["olha-team"] if is_life else ["sofia-walls-team"],
        },
        "steps": steps,
        "removed_steps": [],
    }


@dataclass
class CaseEnv:
    case_id: str
    page: str
    wf_kind: str
    slug: str
    repo: Path
    batch_state: Path
    ctx: Any
    api: dict[str, Any]
    head_sha: str
    base_sha: str
    pr_comments: list[dict[str, Any]]
    local_changes: list[str]
    public_files: dict[str, bytes]
    untracked_version_index: bool = False
    skip_record_pub: bool = False


def _repo_reader(root: Path) -> page_proof.Reader:
    def fetch(rel: str) -> bytes | None:
        target = root / rel
        return target.read_bytes() if target.is_file() else None

    return page_proof.Reader(fetch)


def _git_tree_reader(root: Path, rev: str) -> page_proof.Reader:
    def fetch(rel: str) -> bytes | None:
        proc = subprocess.run(
            ["git", "show", f"{rev}:{rel}"],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=30,
        )
        return proc.stdout if proc.returncode == 0 else None

    return page_proof.Reader(fetch)


def _dict_reader(files: dict[str, bytes]) -> page_proof.Reader:
    return page_proof.Reader(files.get)


def _add_task(
    batch_state: Path,
    name: str,
    *,
    page: str | None,
    model: str,
    started_at: str,
    finished_at: str,
    prompt: str,
    result: str,
    extra: dict[str, Any] | None = None,
    record_history: bool = True,
) -> dict[str, Any]:
    tasks = batch_state / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    run: dict[str, Any] = {
        "task_id": name,
        "status": "done",
        "run_nonce": f"nonce-{name}",
        "page": page,
        "repo": "public",
        "model": model,
        "started_at": started_at,
        "finished_at": finished_at,
        "prompt_sha256": _sha(prompt),
        "result_sha256": _sha(result),
    }
    if extra:
        run.update(extra)
    _write_json(tasks / f"{name}.json", run)
    (tasks / f"{name}.prompt").write_text(prompt, encoding="utf-8")
    (tasks / f"{name}.result").write_text(result, encoding="utf-8")
    if record_history and page is not None:
        page_history.record_settled(run, batch_state)
    return run


def _set_mtime(path: Path, day_iso: str) -> None:
    dt = datetime.fromisoformat(f"{day_iso}T12:00:00+00:00")
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _make_base_env(
    tmp_path: Path,
    case_id: str,
    base: str,
    overrides: dict[str, Any] | None = None,
) -> CaseEnv:
    overrides = overrides or {}
    ctx = fixture_context(tmp_path)
    batch_state = ctx.roots.batch_state_dir
    (batch_state / "tasks").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "content"
    _init_git(repo)

    api: dict[str, Any] = {}
    pr_num = 42
    pr_head = "d" * 40
    public_files: dict[str, bytes] = {}

    if base == "a1_release":
        wf_kind, route_kind, slug = "a1", "a1", "lesson-05"
        page = f"{route_kind}/{slug}"
        _write_json(repo / "plans/workflow/a1.json", _workflow_a1())
        _write_text(repo / "plans/a1-course/lessons.tsv", "lesson\tunit\ttitle\n5\t1\tLesson 5\n")
        _write_text(repo / "plans/a1-course/sources/unit-01.md", "# Unit 1 sources\n")
        _write_text(repo / f"plans/a1-course/lessons/{slug}/plan.md", "# Plan\n")
        _write_text(repo / f"site/src/data/a1/lessons/{slug}/lesson.ts", "export const title = 'Lesson 5';\n")
        _write_text(repo / f"site/public/audio/{page}/mama.mp3", "audio-bytes")
        _write_text(repo / f"plans/a1-course/lessons/{slug}/edit-notes.md", "# Edit notes\n")
        sound_section = {
            "/audio/a1/lesson-05/mama.mp3": {
                "word": "мама",
                "said": "мама",
                "instead": "",
                "by": 0.0,
                "away": 0.0,
                "vowels": ["а", "а"],
                "stress": [1],
            }
        }
        sound_hash = _sha(json.dumps(sound_section, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        sound_check_run = {"runner": "sound", "run_id": "nonce-sound"}
        _write_json(repo / f"plans/a1-course/lessons/{slug}/receipt.json", {
            "ukrainian": {"sha256": _sha("мама"), "words": {"мама": {"lemmas": ["мама"]}}},
            "sound": sound_section,
            "sound_recorded_at": _stamp(1),
            "sound_check_run": {**sound_check_run, "recorded_at": _stamp(1), "sound_sha256": sound_hash},
        })
        _add_task(batch_state, "sound", page=page, model=_REVIEWER_MODEL,
                  started_at=_stamp(1), finished_at=_stamp(2),
                  prompt=f"Sound check {page} {_OLD_FP}",
                  result=f"Sound run: nonce-sound {sound_hash}")

        point = {"place": "1", "issue": "wrong word", "quote": "old"}
        inputs = {"plan_sha256": _PLAN_SHA, "tutor_sha256": _TUTOR_SHA}
        first_ans = json.dumps({**inputs, "fingerprint": _OLD_FP, "must": [point]})
        last_ans = json.dumps({**inputs, "fingerprint": _NEW_FP, "must": []})
        _add_task(batch_state, "first", page=page, model=_REVIEWER_MODEL,
                  started_at=_stamp(2), finished_at=_stamp(3),
                  prompt=f"Check {page} {_OLD_FP}", result=first_ans)
        _add_task(batch_state, "last", page=page, model=_REVIEWER_MODEL,
                  started_at=_stamp(6), finished_at=_stamp(7),
                  prompt=f"Check {page} {_NEW_FP}", result=last_ans)
        response = f"{first_ans}\n{last_ans}"
        teacher_rec: dict[str, Any] = {
            **inputs,
            "page": page,
            "model": "gemini-4-neon",
            "date": "2026-12-25",
            "recorded_at": _stamp(3),
            "task": ["first", "last"],
            "before_fingerprint": _OLD_FP,
            "fingerprint": _NEW_FP,
            "response": response,
            "response_sha256": _sha(response),
            "must_count": 1,
            "sound_check_run": sound_check_run,
            "sound_sha256": sound_hash,
            "must": [{**point, "status": "repaired", "proof": "corrected word"}],
            "writer": "claude-opus-5-6",
            "editor": "gpt-6.3-astra",
            "reviewer": _REVIEWER_MODEL,
            "verdicts": {},
            "step_timestamps": {"teacher_read": _stamp(3), "teacher_reread": _stamp(7)},
        }
        for minute, step_name, fp in [(4, "ukrainian_check", _OLD_FP), (8, "final_read", _NEW_FP)]:
            url = f"https://github.com/unit/public/pull/{pr_num}#issuecomment-{minute}"
            body = f"{page} {step_name} {fp}\nVERDICT: APPROVED"
            if step_name == "final_read":
                body += f"\nSound run: nonce-sound {sound_hash}"
            teacher_rec["verdicts"][step_name] = url
            teacher_rec["step_timestamps"][step_name] = _stamp(minute)
            api[f"issues/comments/{minute}"] = {
                "created_at": _stamp(minute), "html_url": url, "body": body, "author_association": "MEMBER",
            }
            _add_task(batch_state, step_name, page=page, model=_REVIEWER_MODEL,
                      started_at=_stamp(minute), finished_at=_stamp(minute + 1),
                      prompt=f"Verify {page} {fp}", result=body)
        _write_json(repo / f"plans/teacher-reads/a1/{slug}.json", teacher_rec)
        owner_url = f"https://github.com/unit/public/pull/{pr_num}#issuecomment-12"
        api["issues/comments/12"] = {
            "created_at": _stamp(12), "html_url": owner_url, "body": "Approved.", "author_association": "OWNER",
        }
        owner_payload: dict[str, Any] = {
            "page": page,
            "fingerprint": _NEW_FP,
            "approved_by": "owner",
            "recorded_at": _stamp(12),
            "source": owner_url,
            "note": "Read and approved",
        }
        if overrides.get("include_owner_sound_sha", True) and case_id == "good-a1-release-1-0":
            # Real plans/teacher-reads/owner-reads/a1/lesson-01.json carries sound_sha256.
            owner_payload["sound_sha256"] = sound_hash
        _write_json(repo / f"plans/teacher-reads/owner-reads/a1/{slug}.json", owner_payload)
        if overrides.get("include_live_check", case_id.startswith("broken-")):
            _write_json(repo / f"plans/teacher-reads/live-checks/a1/{slug}.json", {
                "page": page,
                "url": f"https://learn-ukrainian.github.io/a1/{slug}/",
                "checked_at": _stamp(13),
                "checked_by": "owner",
                "fingerprint": _NEW_FP,
            })
        sel_ver = overrides.get("selected_version", "1.0")
        _write_json(repo / f"site/page-versions/{page}/index.json", {
            "schema": "page-versions.v1",
            "page": page,
            "selected": {
                "version": sel_ver,
                "date": "2026-12-25",
                "sha256": _version_fingerprint(repo, page),
                "change": overrides.get("selected_change", "First full release."),
            },
            "kept": overrides.get("kept", []),
        })
    else:
        is_hist = base == "hist_release"
        wf_kind = "history" if is_hist else "life"
        route_kind = "hist" if is_hist else "bio"
        slug = "event-valid" if is_hist else ("story-early" if base == "bio_0_9" else "story-valid")
        page = f"{route_kind}/{slug}"
        page_file = (
            f"site/src/data/history/lessons/{slug}/lesson.json"
            if is_hist
            else f"site/src/data/bio/entries/{slug}/entry.json"
        )
        draft_dir = f"plans/history-drafts/{slug}" if is_hist else f"plans/bio-drafts/{slug}"
        _write_json(repo / f"plans/workflow/{wf_kind}.json", _workflow_story(wf_kind))
        _write_text(repo / f"{draft_dir}-sources/sources.md", "# Sources\n")
        _write_text(repo / f"{draft_dir}/scenes.md", "# Scenes\n")
        _write_text(repo / f"{draft_dir}/draft.md", "# Draft\n")
        _write_text(repo / f"{draft_dir}/fact-check.md", "# Fact check\n")
        _write_text(repo / f"{draft_dir}/changes.md", "# Changes\n")
        _write_text(repo / f"{draft_dir}/additions.md", "# Additions\n")
        if is_hist:
            _write_text(repo / f"{draft_dir}/render/draft.html", "<p>Draft</p>\n")
        pub_ts = overrides.get("published_at", "2026-12-26T09:00:00Z")
        _write_json(repo / page_file, {
            "title": slug,
            "published": True,
            "whats_new": {"published": pub_ts},
        })
        _write_json(repo / "site/src/data/language-checks/accepted.json", {"words": {}})
        _write_json(repo / f"site/src/data/language-checks/{route_kind}/{slug}.json", {
            "sha256": _sha(slug),
            "not in VESUM": {},
            "stress": {},
        })
        sent_ids = ["1111aaaa", "2222bbbb"]
        text_fp = _sha(" ".join(sent_ids))[:8]
        checkers = overrides.get("source_checkers", ["gemini-4-neon", "claude-opus-5-6"])
        sc_checks = []
        for idx, checker in enumerate(checkers):
            sc_checks.append({
                "date": "2026-12-25",
                "checker": checker,
                "wrote": ["gpt-6-3-astra"],
                "read": len(sent_ids),
                "of": len(sent_ids),
                "text": text_fp,
                "faults": [],
            })
            order_prompt = (
                f"## The page: {page}\n"
                + "".join(f"- [{sid}] Sentence {sid}.\n" for sid in sent_ids)
            )
            order_result = "\n".join(json.dumps({"id": sid, "verdict": "ok"}) for sid in sent_ids)
            task_name = f"src-{idx}"
            _add_task(batch_state, task_name, page=page, model=checker,
                      started_at=_stamp(1 + idx), finished_at=_stamp(2 + idx),
                      prompt=order_prompt, result=order_result)
            _set_mtime(batch_state / "tasks" / f"{task_name}.prompt", "2026-12-25")
        _write_json(repo / f"site/src/data/source-checks/{route_kind}/{slug}.json", {
            "page": page,
            "sentences": {"ch1": " ".join(sent_ids)},
            "checks": sc_checks,
        })

        if base != "bio_0_9":
            point = {"place": "1", "issue": "tighten phrase", "quote": "old"}
            inputs = {"plan_sha256": _PLAN_SHA, "tutor_sha256": _TUTOR_SHA}
            first_ans = json.dumps({**inputs, "fingerprint": _OLD_FP, "must": [point]})
            last_ans = json.dumps({**inputs, "fingerprint": _NEW_FP, "must": []})
            _add_task(batch_state, "first", page=page, model=_REVIEWER_MODEL,
                      started_at=_stamp(3), finished_at=_stamp(4),
                      prompt=f"Check {page} {_OLD_FP}", result=first_ans)
            _add_task(batch_state, "last", page=page, model=_REVIEWER_MODEL,
                      started_at=_stamp(6), finished_at=_stamp(7),
                      prompt=f"Check {page} {_NEW_FP}", result=last_ans)
            response = f"{first_ans}\n{last_ans}"
            url = f"https://github.com/unit/public/pull/{pr_num}#issuecomment-8"
            body = f"{page} final_read {_NEW_FP}\nVERDICT: APPROVED"
            api["issues/comments/8"] = {
                "created_at": _stamp(8), "html_url": url, "body": body, "author_association": "MEMBER",
            }
            _add_task(batch_state, "final_read", page=page, model=_REVIEWER_MODEL,
                      started_at=_stamp(8), finished_at=_stamp(9),
                      prompt=f"Verify {page} {_NEW_FP}", result=body)
            _write_json(repo / f"plans/teacher-reads/{route_kind}/{slug}.json", {
                **inputs,
                "page": page,
                "model": "gemini-4-neon",
                "date": "2026-12-25",
                "recorded_at": _stamp(4),
                "task": ["first", "last"],
                "before_fingerprint": _OLD_FP,
                "fingerprint": _NEW_FP,
                "response": response,
                "response_sha256": _sha(response),
                "must_count": 1,
                "must": [{**point, "status": "repaired", "proof": "repaired phrase"}],
                "writer": "claude-opus-5-6",
                "editor": "gpt-6.3-astra",
                "reviewer": _REVIEWER_MODEL,
                "verdicts": {"final_read": url},
                "step_timestamps": {"teacher_read": _stamp(4), "teacher_reread": _stamp(7), "final_read": _stamp(8)},
            })
            sel_ver = overrides.get("selected_version", "1.0")
            if overrides.get("include_live_check", case_id.startswith("broken-")):
                _write_json(repo / f"plans/teacher-reads/live-checks/{route_kind}/{slug}.json", {
                    "page": page,
                    "url": f"https://learn-ukrainian.github.io/{route_kind}/{slug}/",
                    "checked_at": _stamp(13),
                    "checked_by": "owner",
                    "fingerprint": _NEW_FP,
                })
            _write_json(repo / f"site/page-versions/{page}/index.json", {
                "schema": "page-versions.v1",
                "page": page,
                "selected": {
                    "version": sel_ver,
                    "date": "2026-12-25",
                    "sha256": _version_fingerprint(repo, page),
                    "change": overrides.get("selected_change", "First full release."),
                },
                "kept": overrides.get("kept", []),
            })
        else:
            _write_json(repo / "plans/teacher-reads/before-check.json", {page: _OLD_FP})
            _write_json(repo / f"site/page-versions/{page}/index.json", {
                "schema": "page-versions.v1",
                "page": page,
                "selected": {
                    "version": "0.9",
                    "date": "2026-12-24",
                    "sha256": _version_fingerprint(repo, page),
                    "change": "Published before full check.",
                },
                "kept": [],
            })

    head_sha = _git_commit(repo, f"Initial {case_id} (#{pr_num})")
    base_sha = head_sha

    _add_task(batch_state, "independent", page=None, model=_REVIEWER_MODEL,
              started_at=_stamp(9), finished_at=_stamp(10),
              prompt=f"Review {page} {_NEW_FP}", result="VERDICT: APPROVE",
              extra={"worktree_base_sha": pr_head, "pr": pr_num, "review_profile": "ukrainian"},
              record_history=False)
    api[f"pulls/{pr_num}"] = {"number": pr_num, "head": {"sha": pr_head}, "merge_commit_sha": base_sha}
    api[f"commits/{base_sha}/pulls"] = [api[f"pulls/{pr_num}"]]
    api["deployments?environment=github-pages&per_page=100"] = [{"id": 1, "sha": base_sha}]
    api["deployments/1/statuses?per_page=100"] = [{"state": "success"}]
    marker = (
        "### Cross-family review\nReview profile: ukrainian\nSources MCP calls: 1\n"
        f"head: {pr_head}\nReviewer family: google\nVERDICT: APPROVED\n"
        f"Reviewer model: {_REVIEWER_MODEL}\nReviewer effort: high\nAuthored by: gpt-6.3-astra\n"
        "Task id: independent\n\n"
        f"<!-- cf-verdict v1 sha={pr_head} task=independent started={_stamp(9)[:-1]}.000000Z "
        f"verdict=APPROVED model={_REVIEWER_MODEL} family=google review_profile=ukrainian "
        "sources_calls=1 effort=high -->"
    )
    pr_comments = [{
        "body": marker,
        "user": {"login": "seat"},
        "author_association": "MEMBER",
        "created_at": _stamp(11),
        "updated_at": _stamp(11),
        "id": 999,
        "html_url": f"https://github.com/unit/public/pull/{pr_num}#issuecomment-999",
    }]

    return CaseEnv(
        case_id=case_id,
        page=page,
        wf_kind=wf_kind,
        slug=slug,
        repo=repo,
        batch_state=batch_state,
        ctx=ctx,
        api=api,
        head_sha=head_sha,
        base_sha=base_sha,
        pr_comments=pr_comments,
        local_changes=[],
        public_files=public_files,
    )


def _apply_mutation(env: CaseEnv, mutation: dict[str, Any]) -> None:
    op = mutation["op"]
    repo = env.repo
    tasks = env.batch_state / "tasks"
    recommit = True
    commit_when = _BASE_COMMIT_DATE

    if op == "delete_file":
        (repo / mutation["path"]).unlink()
    elif op == "write_raw":
        target = repo / mutation["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mutation["content"], encoding="utf-8")
    elif op == "patch_json":
        target = repo / mutation["path"]
        data = json.loads(target.read_text(encoding="utf-8"))
        data.update(mutation["set"])
        _write_json(target, data)
    elif op == "patch_json_nested":
        target = repo / mutation["path"]
        data = json.loads(target.read_text(encoding="utf-8"))
        cur = data
        for key in mutation["keys"][:-1]:
            cur = cur[key]
        cur[mutation["keys"][-1]] = mutation["value"]
        _write_json(target, data)
    elif op == "delete_nested_key":
        target = repo / mutation["path"]
        data = json.loads(target.read_text(encoding="utf-8"))
        cur = data
        for key in mutation["keys"][:-1]:
            cur = cur[key]
        del cur[mutation["keys"][-1]]
        _write_json(target, data)
    elif op == "drop_reread":
        target = repo / f"plans/teacher-reads/{env.page}.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        first_line = data["response"].split("\n")[0]
        data["response"] = first_line
        data["response_sha256"] = _sha(first_line)
        data["task"] = [data["task"][0]]
        _write_json(target, data)
    elif op == "keep_one_source_checker":
        target = repo / f"site/src/data/source-checks/{env.page}.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        data["checks"] = data["checks"][:1]
        _write_json(target, data)
    elif op == "drop_head_review":
        env.pr_comments.clear()
        recommit = False
    elif op == "rewrite_verdict_page":
        step = mutation["step"]
        cid = "8" if step == "final_read" else "4"
        comment = env.api[f"issues/comments/{cid}"]
        comment["body"] = comment["body"].replace(env.page, mutation["other_page"])
        (tasks / f"{step}.result").write_text(comment["body"], encoding="utf-8")
        run = json.loads((tasks / f"{step}.json").read_text(encoding="utf-8"))
        run["result_sha256"] = _sha(comment["body"])
        _write_json(tasks / f"{step}.json", run)
        recommit = False
    elif op == "patch_task":
        tpath = tasks / f"{mutation['task']}.json"
        run = json.loads(tpath.read_text(encoding="utf-8"))
        run.update(mutation["set"])
        _write_json(tpath, run)
        recommit = False
    elif op == "delete_task":
        (tasks / f"{mutation['task']}.json").unlink()
        recommit = False
    elif op == "edit_page_after_source_check":
        page_path = repo / f"site/src/data/bio/entries/{env.slug}/entry.json"
        data = json.loads(page_path.read_text(encoding="utf-8"))
        data["title"] = "Edited after source check"
        _write_json(page_path, data)
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc["sentences"]["ch1"] += " 3333cccc"
        _write_json(sc_path, sc)
        commit_when = _LATER_COMMIT_DATE
    elif op == "mark_local_changes_after_review":
        env.local_changes.append(f"site/src/data/a1/lessons/{env.slug}/lesson.ts")
        recommit = False
    elif op == "mutate_sound_payload":
        rec_path = repo / f"plans/a1-course/lessons/{env.slug}/receipt.json"
        data = json.loads(rec_path.read_text(encoding="utf-8"))
        data["sound"]["/audio/a1/lesson-05/mama.mp3"]["word"] = "тато"
        _write_json(rec_path, data)
    elif op == "append_verdict_author":
        step = mutation["step"]
        cid = "8" if step == "final_read" else "4"
        comment = env.api[f"issues/comments/{cid}"]
        comment["body"] += f"\nAuthored by: {mutation['author']}"
        (tasks / f"{step}.result").write_text(comment["body"], encoding="utf-8")
        run = json.loads((tasks / f"{step}.json").read_text(encoding="utf-8"))
        run["result_sha256"] = _sha(comment["body"])
        _write_json(tasks / f"{step}.json", run)
        recommit = False
    elif op == "same_family_source_checkers":
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc["checks"][0]["checker"] = "gpt-6-2-sol"
        sc["checks"][1]["checker"] = "gpt-6-3-astra"
        sc["checks"][0]["wrote"] = ["claude-opus-5-6"]
        sc["checks"][1]["wrote"] = ["claude-opus-5-6"]
        _write_json(sc_path, sc)
        for idx, model in enumerate(("gpt-6.2-sol", "gpt-6.3-astra")):
            tpath = tasks / f"src-{idx}.json"
            run = json.loads(tpath.read_text(encoding="utf-8"))
            run["model"] = model
            _write_json(tpath, run)
    elif op == "comment_predates_run":
        step = mutation["step"]
        cid = "8" if step == "final_read" else "4"
        earlier = _stamp(5)
        env.api[f"issues/comments/{cid}"]["created_at"] = earlier
        tr_path = repo / f"plans/teacher-reads/{env.page}.json"
        tr = json.loads(tr_path.read_text(encoding="utf-8"))
        tr["step_timestamps"][step] = earlier
        _write_json(tr_path, tr)
    elif op == "zero_sentence_source_check":
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc["sentences"] = {}
        for chk in sc["checks"]:
            chk["read"] = 0
            chk["of"] = 0
        _write_json(sc_path, sc)
    elif op == "zero_read_count_source_check":
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        for chk in sc["checks"]:
            chk["read"] = 0
        _write_json(sc_path, sc)
    elif op == "empty_teacher_response":
        tr_path = repo / f"plans/teacher-reads/{env.page}.json"
        tr = json.loads(tr_path.read_text(encoding="utf-8"))
        tr["response"] = ""
        tr["response_sha256"] = _sha("")
        _write_json(tr_path, tr)
    elif op == "claim_v1_0_without_proof":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx["selected"]["version"] = "1.0"
        _write_json(idx_path, idx)
    elif op == "record_refused_publication":
        del env.api["issues/comments/8"]
        recommit = False
    elif op == "stale_publication_head":
        stale_pub = page_history.publication_result(
            "1" * 40,
            [
                ("source_check", "proved"),
                ("teacher_read", "proved"),
                ("teacher_repairs", "proved"),
                ("teacher_reread", "proved"),
                ("final_read", "proved"),
                ("ukrainian_review", "proved"),
            ],
        )
        page_history.add(env.batch_state, env.page, {}, publication=stale_pub)
        env.skip_record_pub = True
        recommit = False
    elif op == "untracked_version_index":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx_path.unlink()
        env.head_sha = _git_commit(repo, "Remove version index", when=_LATER_COMMIT_DATE)
        env.base_sha = env.head_sha
        env.api[f"commits/{env.base_sha}/pulls"] = [env.api["pulls/42"]]
        env.api["pulls/42"]["merge_commit_sha"] = env.base_sha
        _write_json(idx_path, idx)
        env.untracked_version_index = True
        recommit = False
    elif op == "hidden_brought_back_unproved_sources":
        env.public_files[f"site/src/data/bio/entries/{env.slug}/entry.json"] = json.dumps(
            {"title": env.slug, "published": False}
        ).encode("utf-8")
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        env.public_files[f"site/src/data/source-checks/{env.page}.json"] = sc_path.read_bytes()
        for idx in (0, 1):
            (tasks / f"src-{idx}.json").unlink()
            (tasks / f"src-{idx}.prompt").unlink()
            (tasks / f"src-{idx}.result").unlink()
        recommit = False
    elif op == "hidden_brought_back_old_head_review":
        env.public_files[f"site/src/data/bio/entries/{env.slug}/entry.json"] = json.dumps(
            {"title": env.slug, "published": False}
        ).encode("utf-8")
        tpath = tasks / "independent.json"
        run = json.loads(tpath.read_text(encoding="utf-8"))
        run["worktree_base_sha"] = "0" * 40
        _write_json(tpath, run)
        recommit = False
    elif op == "hidden_brought_back_old_verdict_fp":
        env.public_files[f"site/src/data/bio/entries/{env.slug}/entry.json"] = json.dumps(
            {"title": env.slug, "published": False}
        ).encode("utf-8")
        comment = env.api["issues/comments/8"]
        comment["body"] = comment["body"].replace(_NEW_FP, _OLD_FP)
        (tasks / "final_read.result").write_text(comment["body"], encoding="utf-8")
        run = json.loads((tasks / "final_read.json").read_text(encoding="utf-8"))
        run["result_sha256"] = _sha(comment["body"])
        _write_json(tasks / "final_read.json", run)
        recommit = False
    elif op == "malform_source_check_faults":
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc["checks"][0]["faults"] = "not-a-list"
        _write_json(sc_path, sc)
    elif op == "corrupt_page_history":
        hist_dir = env.batch_state / page_history.DIR_NAME / env.page.split("/")[0]
        hist_dir.mkdir(parents=True, exist_ok=True)
        (hist_dir / f"{env.slug}.json").write_text('{"schema_version": "page-history.v1", "tasks": [', encoding="utf-8")
        recommit = False
    elif op == "future_teacher_read":
        future_ts = "2099-01-01T10:00:00Z"
        future_end = "2099-01-01T10:01:00Z"
        for tname in ("first", "last"):
            tpath = tasks / f"{tname}.json"
            run = json.loads(tpath.read_text(encoding="utf-8"))
            run["started_at"] = future_ts if tname == "first" else "2099-01-01T10:05:00Z"
            run["finished_at"] = future_end if tname == "first" else "2099-01-01T10:06:00Z"
            _write_json(tpath, run)
        tr_path = repo / f"plans/teacher-reads/{env.page}.json"
        tr = json.loads(tr_path.read_text(encoding="utf-8"))
        tr["date"] = "2099-01-01"
        tr["recorded_at"] = future_end
        tr["step_timestamps"]["teacher_read"] = future_end
        tr["step_timestamps"]["teacher_reread"] = "2099-01-01T10:06:00Z"
        _write_json(tr_path, tr)
    elif op == "future_source_check":
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        for chk in sc["checks"]:
            chk["date"] = "2099-01-01"
        _write_json(sc_path, sc)
    elif op == "two_faults_v1_and_open_source":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx["selected"]["version"] = "1.0"
        _write_json(idx_path, idx)
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc["checks"][0]["faults"] = [{"words": "1111aaaa", "kind": "wrong", "said": "bad", "why": "unsettled"}]
        _write_json(sc_path, sc)
    elif op == "two_faults_future_and_unknown_field":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx["selected"]["date"] = "2099-05-01"
        idx["force_publish"] = True
        _write_json(idx_path, idx)
    elif op == "switch_back_never_public_waiting":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        fp = _version_fingerprint(repo, env.page)
        _write_json(idx_path, {
            "schema": "page-versions.v1",
            "page": env.page,
            "selected": {
                "version": "1.0",
                "date": "2026-12-25",
                "sha256": fp,
                "change": "Switched to waiting edition that was never public or read.",
            },
            "kept": [{
                "state": "waiting",
                "version": "1.0",
                "date": "2026-12-25",
                "sha256": fp,
                "change": "Never public.",
            }],
        })
    elif op == "invalid_kept_state":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx["kept"] = [{**idx["selected"], "state": "current"}]
        _write_json(idx_path, idx)
    elif op == "add_open_source_fault":
        sc_path = repo / f"site/src/data/source-checks/{env.page}.json"
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        sc["checks"][0]["faults"] = [{"words": "1111aaaa", "kind": "wrong", "said": "bad", "why": "unsettled"}]
        _write_json(sc_path, sc)
    elif op == "stale_version_sha":
        page_path = repo / f"site/src/data/bio/entries/{env.slug}/entry.json"
        data = json.loads(page_path.read_text(encoding="utf-8"))
        data["title"] = "Edited after version digest"
        _write_json(page_path, data)
    elif op == "duplicate_version_field":
        idx_path = repo / f"site/page-versions/{env.page}/index.json"
        fp = _version_fingerprint(repo, env.page)
        raw = (
            '{"schema": "page-versions.v1", "page": "' + env.page + '", '
            '"selected": {"version": "0.9", "version": "1.0", "date": "2026-12-25", '
            '"change": "Duplicate version key.", "sha256": "' + fp + '"}, "kept": []}\n'
        )
        idx_path.write_text(raw, encoding="utf-8")
    else:
        raise ValueError(f"Unknown mutation op: {op}")

    if recommit:
        env.head_sha = _git_commit(repo, f"Apply fault {env.case_id} (#42)", when=commit_when)
        env.base_sha = env.head_sha
        env.api["pulls/42"]["merge_commit_sha"] = env.base_sha
        env.api[f"commits/{env.base_sha}/pulls"] = [env.api["pulls/42"]]


def _evaluate_env(env: CaseEnv, monkeypatch: pytest.MonkeyPatch, *, record_pub: bool = True) -> dict[str, Any]:
    monkeypatch.setattr(page_proof, "batch_state_dir", lambda: env.batch_state)
    monkeypatch.setattr(page_proof, "product_root", lambda: env.repo)
    monkeypatch.setattr(page_proof, "SITE", "unit/public")
    monkeypatch.setattr(page_proof, "local_changes", lambda *_: list(env.local_changes))
    monkeypatch.setattr(closeout_cli, "load_pull_request_comments", lambda *_: (env.pr_comments, "seat"))
    monkeypatch.setattr(
        page_proof.page_life,
        "collect_git_file_index",
        lambda _root, files, **kw: (True, {f: {"pr_number": 42, "sha": env.base_sha} for f in files}, {})
        if _root == env.repo and len(files) == 1 and files[0].startswith("plans/teacher-reads/")
        else _ORIG_COLLECT_GIT(_root, files, **kw),
    )

    # 1. Versions part (machinery)
    versions = page_life._page_versions(env.repo, env.page)

    # 2. Check before publication part
    read = _git_tree_reader(env.repo, env.head_sha) if env.untracked_version_index else _repo_reader(env.repo)
    public_read = _dict_reader(env.public_files)
    proof_rows = list(page_proof.prove(env.page, read, env.api.get, pr=None, target_sha=env.head_sha, public=public_read))
    pub_result = page_history.publication_result(env.head_sha, ((r.step, r.outcome) for r in proof_rows))
    proof_may_publish = all(r.code == 0 for r in proof_rows) and pub_result["verdict"] == "proved"

    # 3. Page history + Page life part (both before and after publication verdict recording)
    history_error: str | None = None
    pre_snapshot = page_life.collect_page_life_snapshot(env.ctx, repo_root=env.repo)
    pre_page_row = pre_snapshot["pages"][f"{env.wf_kind}/{env.slug}"]
    pre_step_statuses = {s["id"]: s["status"] for s in pre_page_row["steps"]}
    try:
        page_history.read(env.batch_state, env.page)
        if record_pub and not env.untracked_version_index and not env.skip_record_pub:
            page_history.add(env.batch_state, env.page, {}, publication=pub_result)
    except page_history.HistoryError as exc:
        history_error = exc.code

    snapshot = page_life.collect_page_life_snapshot(env.ctx, repo_root=env.repo)
    page_row = snapshot["pages"][f"{env.wf_kind}/{env.slug}"]
    step_statuses = {s["id"]: s["status"] for s in page_row["steps"]}
    return {
        "versions": versions,
        "version_index_accepted": versions is not None,
        "selected_version": versions["selected"]["version"] if versions else None,
        "proof_may_publish": proof_may_publish,
        "proof_verdict": pub_result["verdict"],
        "proof_steps": pub_result["steps"],
        "proof_failures": [(r.step, r.outcome, r.reason) for r in proof_rows if r.code != 0],
        "history_error": history_error,
        "history_versions": page_row["versions"],
        "history_release": page_row["release"],
        "history_step_statuses": step_statuses,
        "pre_history_step_statuses": pre_step_statuses,
    }


def _check_machinery_case(case_id: str, expected: dict[str, Any], res: dict[str, Any], *, is_broken: bool) -> list[str]:
    errors: list[str] = []
    if is_broken:
        refusal_step = expected["refusal_step"]
        if refusal_step == "stale_publication_head":
            if res["history_release"]["ready"]:
                errors.append(f"{case_id}: page_life accepted a stale-head publication verdict as release-ready")
            if res["history_release"]["verdict"] != "unknown":
                errors.append(
                    f"{case_id}: page_life did not ignore stale-head publication verdict "
                    f"(got verdict={res['history_release']['verdict']!r}, expected 'unknown')"
                )
        else:
            if res["proof_may_publish"]:
                errors.append(f"{case_id}: page_proof accepted a broken page (expected refusal at {refusal_step})")
            if res["history_release"]["ready"]:
                errors.append(f"{case_id}: page_life marked a broken page release-ready")
        if expected["accept_version_index"] is False and res["version_index_accepted"]:
            errors.append(f"{case_id}: versions accepted a broken page-versions.v1 index ({res['selected_version']})")
        if expected["accept_version_index"] is False and res["history_versions"] is not None:
            errors.append(f"{case_id}: page_life accepted a broken page-versions.v1 index")
        if refusal_step == "page_history" and res["history_error"] is None:
            errors.append(f"{case_id}: page_history did not reject a corrupt history record")
        if refusal_step in ("source_check", "owner_read", "sound", "teacher_read", "teacher_repairs", "teacher_reread"):
            proof_out = res["proof_steps"].get(refusal_step)
            pre_hist = res["pre_history_step_statuses"].get(refusal_step)
            if proof_out != "proved" and pre_hist == "done":
                errors.append(
                    f"{case_id}: disagreement — page_proof refused {refusal_step} ({proof_out}) "
                    f"but page_life marked it 'done' before publication override"
                )
            elif proof_out == "proved" and pre_hist != "done":
                errors.append(
                    f"{case_id}: disagreement — page_life rejected {refusal_step} ({pre_hist}) "
                    f"but page_proof marked it 'proved' and overrode page_life"
                )
    else:
        if res["version_index_accepted"] != expected["accept_version_index"]:
            errors.append(
                f"{case_id}: versions acceptance mismatch (got {res['version_index_accepted']}, expected {expected['accept_version_index']})"
            )
        if expected["accept_version_index"] and res["selected_version"] != expected["version"]:
            errors.append(
                f"{case_id}: versions selected {res['selected_version']!r}, expected {expected['version']!r}"
            )
        if res["proof_may_publish"] != expected["may_be_published"]:
            errors.append(
                f"{case_id}: page_proof may_be_published={res['proof_may_publish']}, expected {expected['may_be_published']} "
                f"(failures={res['proof_failures']})"
            )
        if res["history_release"]["ready"] != expected["release_ready"]:
            errors.append(
                f"{case_id}: page_life release.ready={res['history_release']['ready']}, expected {expected['release_ready']} "
                f"(release={res['history_release']})"
            )
        for step_id in expected["proven_steps"]:
            if res["history_step_statuses"].get(step_id) != "done":
                errors.append(
                    f"{case_id}: step {step_id} expected done in page_life, got {res['history_step_statuses'].get(step_id)!r}"
                )
        for step_id in expected["missing_steps"]:
            if res["history_step_statuses"].get(step_id) == "done":
                errors.append(f"{case_id}: step {step_id} expected missing/unproved in page_life, got 'done'")
    return errors


def _materialize_all_public_pages(tmp_path: Path, cases: list[dict[str, Any]]) -> tuple[Any, Path, Path, str]:
    """Materialize all 57 public pages in one shared git repo matching raw record timestamps."""
    ctx = fixture_context(tmp_path)
    batch_state = ctx.roots.batch_state_dir
    (batch_state / "tasks").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "content"
    _init_git(repo)

    _write_json(repo / "plans/workflow/a1.json", _workflow_a1())
    _write_json(repo / "plans/workflow/life.json", _workflow_story("life"))
    _write_json(repo / "plans/workflow/history.json", _workflow_story("history"))
    _write_text(repo / "plans/a1-course/lessons.tsv", "lesson\tunit\ttitle\n1\t1\tLesson 1\n")
    _write_json(repo / "site/src/data/language-checks/accepted.json", {"words": {}})

    before_check: dict[str, str] = {}
    later_edits: list[dict[str, Any]] = []

    for case in cases:
        wf_kind = case["kind"]
        route_kind = case["route_kind"]
        slug = case["slug"]
        page = case["page"]
        ev = case["raw_evidence"]
        if case["in_before_check"]:
            before_check[page] = case["before_check_fingerprint"] or _OLD_FP
        for rel in ev["draft_files"].values():
            if rel:
                _write_text(repo / rel, f"# {slug}\n")
        if wf_kind == "a1":
            _write_text(repo / f"site/public/audio/{page}/abetka.mp3", "audio-bytes")
            sound_section = {
                "/audio/a1/lesson-01/abetka.mp3": {
                    "word": "абетка",
                    "said": "абетка",
                    "instead": "",
                    "by": 0.0,
                    "away": 0.0,
                    "vowels": ["а", "е", "а"],
                    "stress": [1],
                }
            }
            sound_hash = _sha(json.dumps(sound_section, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            _write_json(repo / f"plans/a1-course/lessons/{slug}/receipt.json", {
                "ukrainian": {"sha256": _sha(slug), "words": {"абетка": {"lemmas": ["абетка"]}}},
                "sound": sound_section,
                "sound_recorded_at": "2026-12-24T11:50:00Z",
                "sound_check_run": {
                    "run_id": "cto-l1sound1",
                    "runner": "gpt-6.2-sol",
                    "recorded_at": "2026-12-24T11:50:00Z",
                    "sound_sha256": sound_hash,
                },
            })
            if ev.get("teacher_read_present"):
                _write_json(repo / f"plans/teacher-reads/a1/{slug}.json", {
                    "page": page,
                    "model": "gemini-4-neon",
                    "date": "2026-12-24",
                    "recorded_at": "2026-12-24T11:55:00Z",
                    "step_timestamps": {"teacher_read": "2026-12-24T11:55:00Z"},
                    "tutor_sha256": _TUTOR_SHA,
                    "plan_sha256": _PLAN_SHA,
                    "fingerprint": _NEW_FP,
                    "before_fingerprint": _OLD_FP,
                    "must": [],
                    "must_count": 0,
                    "response": "",
                    "response_sha256": _sha(""),
                })
            if ev.get("owner_read_present"):
                own_payload: dict[str, Any] = {
                    "page": page,
                    "fingerprint": _NEW_FP,
                    "approved_by": "owner",
                    "recorded_at": "2026-12-24T11:58:00Z",
                    "source": "https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14741#issuecomment-8101305384",
                }
                if ev.get("owner_read_has_sound_sha256"):
                    own_payload["sound_sha256"] = sound_hash
                _write_json(repo / f"plans/teacher-reads/owner-reads/a1/{slug}.json", own_payload)
        else:
            lc = ev["language_check"]
            if lc["present"]:
                _write_json(repo / f"site/src/data/language-checks/{route_kind}/{slug}.json", {
                    "sha256": _sha(slug),
                    "not in VESUM": {},
                    "stress": {},
                })
            sc = ev["source_check"]
            if sc["present"]:
                checks = [
                    {
                        "date": "2026-12-24",
                        "checker": checker,
                        "wrote": ["other-writer"],
                        "read": sc["total_sentences"] or 1,
                        "of": sc["total_sentences"] or 1,
                        "text": _sha(slug)[:8],
                        "faults": [],
                    }
                    for checker in sc["whole_checkers"]
                ]
                _write_json(repo / f"site/src/data/source-checks/{route_kind}/{slug}.json", {
                    "page": page,
                    "sentences": {"ch1": "1111aaaa"},
                    "checks": checks,
                })
            _write_json(repo / ev["page_file"], {
                "title": slug,
                "published": True,
                "whats_new": {"published": case["published_at"]},
            })
            if sc["page_changed_after_check"] or lc["page_changed_after_check"]:
                later_edits.append(case)
        _write_json(repo / f"site/page-versions/{page}/index.json", {
            "schema": "page-versions.v1",
            "page": page,
            "selected": {
                "version": "0.9",
                "date": "2026-12-26",
                "change": "Added date and version number.",
                "sha256": _version_fingerprint(repo, page),
            },
            "kept": [],
        })

    _write_json(repo / "plans/teacher-reads/before-check.json", before_check)
    head_sha = _git_commit(repo, "Initial 57 public pages", when="2026-12-24T12:00:00Z")

    if later_edits:
        for case in later_edits:
            ev = case["raw_evidence"]
            route_kind = case["route_kind"]
            slug = case["slug"]
            page = case["page"]
            lc = ev["language_check"]
            sc = ev["source_check"]
            page_payload: dict[str, Any] = {
                "title": slug if lc["page_changed_after_check"] else f"{slug} (edited after check)",
                "published": True,
                "whats_new": {"published": case["published_at"]},
            }
            if lc["page_changed_after_check"]:
                # Non-word citation edit: page words and language-check sha256 stay identical.
                page_payload["citation_note"] = "n1, n2"
            _write_json(repo / ev["page_file"], page_payload)
            if lc["present"] and not lc["page_changed_after_check"]:
                _write_json(repo / f"site/src/data/language-checks/{route_kind}/{slug}.json", {
                    "sha256": _sha(f"{slug}-v2"),
                    "not in VESUM": {},
                    "stress": {},
                })
            if sc["present"] and not sc["page_changed_after_check"]:
                checks = [
                    {
                        "date": "2026-12-25",
                        "checker": checker,
                        "wrote": ["other-writer"],
                        "read": sc["total_sentences"] or 1,
                        "of": sc["total_sentences"] or 1,
                        "text": _sha(slug)[:8],
                        "faults": [],
                    }
                    for checker in sc["whole_checkers"]
                ]
                _write_json(repo / f"site/src/data/source-checks/{route_kind}/{slug}.json", {
                    "page": page,
                    "sentences": {"ch1": "1111aaaa"},
                    "checks": checks,
                })
            _write_json(repo / f"site/page-versions/{page}/index.json", {
                "schema": "page-versions.v1",
                "page": page,
                "selected": {
                    "version": "0.9",
                    "date": "2026-12-26",
                    "change": "Added date and version number.",
                    "sha256": _version_fingerprint(repo, page),
                },
                "kept": [],
            })
        head_sha = _git_commit(repo, "Apply later page edits", when="2026-12-25T02:39:34Z")

    return ctx, repo, batch_state, head_sha


def _param(case: dict[str, Any], known: dict[str, Any]) -> Any:
    cid = case["id"]
    if cid in known:
        entry = known[cid]
        reason = entry[0] if isinstance(entry, tuple) else entry
        return pytest.param(
            case,
            id=cid,
            marks=pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason),
        )
    return pytest.param(case, id=cid)


def _assert_truth_errors(
    case_id: str,
    wrong: list[str],
    known: dict[str, tuple[str, tuple[str, ...]]],
) -> None:
    if not wrong:
        return
    if case_id in known:
        expected_markers = known[case_id][1]
        unexpected = [err for err in wrong if not any(marker in err for marker in expected_markers)]
        if unexpected:
            raise RuntimeError(
                f"{case_id}: unexpected regression outside known failure(s): " + "; ".join(unexpected)
            )
    assert not wrong, "\n".join(wrong)


@pytest.fixture(scope="module")
def public57_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root_tmp = tmp_path_factory.mktemp("public57")
    ctx, repo, state, head = _materialize_all_public_pages(root_tmp, _PUBLIC_DATA["cases"])
    snapshot = page_life.collect_page_life_snapshot(ctx, repo_root=repo)
    return {"ctx": ctx, "repo": repo, "state": state, "head": head, "snapshot": snapshot}


def test_truth_fixture_inventory_covers_all_57_public_pages_and_all_14_fault_categories() -> None:
    """Guard against silent fixture shrinkage or missing AC-01/AC-02 coverage."""
    assert _PUBLIC_DATA["counts"] == {"total": 57, "bio": 41, "hist": 15, "a1": 1}
    assert len(_PUBLIC_DATA["cases"]) == 57
    assert len({c["page"] for c in _PUBLIC_DATA["cases"]}) == 57
    assert len(_GOOD_DATA["cases"]) >= 5
    assert len(_BROKEN_DATA["cases"]) >= 40
    assert len({c["id"] for c in _BROKEN_DATA["cases"]}) == len(_BROKEN_DATA["cases"])
    categories = {c["category"] for c in _BROKEN_DATA["cases"]}
    assert categories >= REQUIRED_FAULT_CATEGORIES, f"Missing categories: {REQUIRED_FAULT_CATEGORIES - categories}"


@pytest.mark.parametrize("case", [_param(c, KNOWN_MACHINERY_FAILURES) for c in _PUBLIC_DATA["cases"]])
def test_public_57_page_truth(
    case: dict[str, Any],
    public57_bundle: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject wrong version, proven-step, or publication verdicts across all 57 real public pages."""
    repo: Path = public57_bundle["repo"]
    state: Path = public57_bundle["state"]
    head: str = public57_bundle["head"]
    snapshot: dict[str, Any] = public57_bundle["snapshot"]

    monkeypatch.setattr(page_proof, "batch_state_dir", lambda: state)
    monkeypatch.setattr(page_proof, "product_root", lambda: repo)
    monkeypatch.setattr(page_proof, "SITE", "unit/public")

    exp = case["expected"]
    page_row = snapshot["pages"][f"{case['kind']}/{case['slug']}"]
    step_statuses = {s["id"]: s["status"] for s in page_row["steps"]}
    versions = page_life._page_versions(repo, case["page"])
    proof_rows = list(
        page_proof.prove(case["page"], _repo_reader(repo), lambda _ep: None, pr=None, target_sha=head, public=_dict_reader({}))
    )
    proof_may_publish = all(r.code == 0 for r in proof_rows)

    wrong: list[str] = []
    if versions is None or versions["selected"]["version"] != exp["version"]:
        wrong.append(f"{case['id']}: versions={versions}, expected {exp['version']!r}")
    if proof_may_publish != exp["may_be_published_new_change"]:
        wrong.append(f"{case['id']}: page_proof may_be_published={proof_may_publish}, expected {exp['may_be_published_new_change']}")
    if page_row["release"]["ready"] != exp["release_ready"]:
        wrong.append(f"{case['id']}: page_life release.ready={page_row['release']['ready']}, expected {exp['release_ready']}")
    for sid in exp["proven_steps"]:
        if step_statuses.get(sid) != "done":
            wrong.append(f"{case['id']}: step {sid} expected done, got {step_statuses.get(sid)!r}")
    for sid in exp["missing_for_1_0"]:
        if step_statuses.get(sid) == "done":
            wrong.append(f"{case['id']}: step {sid} expected not-done (missing for 1.0), got 'done'")

    _assert_truth_errors(case["id"], wrong, KNOWN_MACHINERY_FAILURES)


@pytest.mark.parametrize("case", [_param(c, KNOWN_MACHINERY_FAILURES) for c in _GOOD_DATA["cases"]])
def test_good_synthetic_page_truth(
    case: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject false refusal or cross-part disagreement on good 0.9/1.0/1.1/2.0/rollback pages."""
    env = _make_base_env(tmp_path, case["id"], case["base"], case.get("overrides"))
    res = _evaluate_env(env, monkeypatch, record_pub=True)
    wrong = _check_machinery_case(case["id"], case["expected"], res, is_broken=False)
    _assert_truth_errors(case["id"], wrong, KNOWN_MACHINERY_FAILURES)


@pytest.mark.parametrize("case", [_param(c, KNOWN_MACHINERY_FAILURES) for c in _BROKEN_DATA["cases"]])
def test_broken_page_truth(
    case: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject false acceptance or cross-part disagreement on broken pages across all 14 fault categories."""
    env = _make_base_env(tmp_path, case["id"], case["base"])
    _apply_mutation(env, case["mutation"])
    res = _evaluate_env(env, monkeypatch, record_pub=True)
    wrong = _check_machinery_case(case["id"], case["expected"], res, is_broken=True)
    _assert_truth_errors(case["id"], wrong, KNOWN_MACHINERY_FAILURES)


@pytest.mark.parametrize("case", [_param(c, KNOWN_PRODUCT_PAGE_VERSIONS_FAILURES) for c in _GOOD_DATA["cases"]])
def test_product_page_versions_good_cases(case: dict[str, Any], tmp_path: Path) -> None:
    """Reject false-positive refusals by scripts/review/page_versions.py on valid 0.9/1.0/1.1/2.0/rollback pages."""
    product = _has_product_page_versions()
    if product is None:
        pytest.skip("product checkout with scripts/review/page_versions.py not present in isolated machinery CI")
    env = _make_base_env(tmp_path, case["id"], case["base"], case.get("overrides"))
    faults, count = _run_product_page_versions_check(product, env.repo)
    assert count == 1, f"{case['id']}: expected 1 public page, got {count}"
    assert not faults, f"{case['id']}: scripts/review/page_versions.py refused a good page: {faults}"


@pytest.mark.parametrize("case", [pytest.param(c, id=c["id"]) for c in _BROKEN_DATA["cases"] if c["expected"]["accept_version_index"] is False])
def test_product_page_versions_broken_version_records(case: dict[str, Any], tmp_path: Path) -> None:
    """Reject false acceptance of broken page-versions.v1 records by scripts/review/page_versions.py."""
    product = _has_product_page_versions()
    if product is None:
        pytest.skip("product checkout with scripts/review/page_versions.py not present in isolated machinery CI")
    env = _make_base_env(tmp_path, case["id"], case["base"])
    _apply_mutation(env, case["mutation"])
    faults, _ = _run_product_page_versions_check(product, env.repo)
    assert faults, f"{case['id']}: scripts/review/page_versions.py accepted broken version record ({case['fault']})"


def test_product_page_versions_all_57_public_pages(public57_bundle: dict[str, Any]) -> None:
    """Reject false-positive refusals or missed pages by scripts/review/page_versions.py across all 57 public pages."""
    product = _has_product_page_versions()
    if product is None:
        pytest.skip("product checkout with scripts/review/page_versions.py not present in isolated machinery CI")
    faults, count = _run_product_page_versions_check(product, public57_bundle["repo"])
    assert count == 57
    assert not faults, f"scripts/review/page_versions.py refused public 0.9 pages: {faults}"


def test_product_live_checkout_page_versions() -> None:
    """Reject broken or missing version records on the live lesson repository checkout."""
    product = _has_product_page_versions()
    if product is None:
        pytest.skip("product checkout with scripts/review/page_versions.py not present in isolated machinery CI")
    faults, count = _run_product_page_versions_check(product, product)
    assert count >= 57, f"expected at least 57 public pages in live checkout, got {count}"
    assert not faults, f"live checkout page_versions.py faults: {faults}"
