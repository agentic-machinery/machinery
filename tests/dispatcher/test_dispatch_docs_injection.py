"""Tests for delivering onboarding pages and runbooks with write task orders.

Defect class: write tasks dispatched for a configured role start without their
onboarding page and runbooks, fail to surface overdue review dates, or fail open
when ``dispatch_injection`` points at missing, malformed, or symlinked files.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from lu_machinery.docs import order_docs, policy
from tests.dispatcher.test_real_run import World
from tests.dispatcher.worker_reap import pids_under
from tests.wait_helpers import wait_until


def _write_doc(repo: Path, rel: str, *, last_verified: str = "2026-12-25", review_in_days: int = 60, body: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"---\n"
        f"doc_type: runbook\n"
        f"lifecycle: active\n"
        f"owner: docs-knowledge\n"
        f"last_verified: {last_verified}\n"
        f"review_in_days: {review_in_days}\n"
        f"---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )


def _setup_writer_repo(repo: Path, *, runbook_verified: str = "2026-12-25") -> None:
    config = {
        "version": 1,
        "code_roots": ["site/src/"],
        "mappings": {},
        "tables": {},
        "exclusions": [],
        "dispatch_injection": [
            {
                "role": "writer",
                "path_globs": ["site/src/data/**", "plans/**"],
                "onboarding": "docs/onboarding/writer.md",
                "runbooks": [
                    "docs/runbooks/new-page.md",
                    "docs/runbooks/repair-page.md",
                ],
            }
        ],
    }
    cfg = repo / order_docs.SETTINGS
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    _write_doc(repo, "docs/onboarding/writer.md", body="# Writer Onboarding\nRead this first.")
    _write_doc(repo, "docs/runbooks/new-page.md", last_verified=runbook_verified, review_in_days=30,
               body="# New Page Runbook\nFollow the 5 parts.")
    _write_doc(repo, "docs/runbooks/repair-page.md", body="# Repair Page Runbook\nVerify the fault first.")


def test_deliver_appends_onboarding_and_runbooks_for_matching_writer_path(tmp_path: Path) -> None:
    """Defect: writer write task starts without onboarding page and two runbooks."""
    _setup_writer_repo(tmp_path)
    base = b"Write a new biography page."
    delivered = order_docs.deliver(
        tmp_path,
        "workspace-write",
        ["site/src/data/bio/shevchenko.yaml"],
        base,
        today=date(2026, 12, 25),
    ).decode("utf-8")
    assert delivered.startswith("Write a new biography page.\n\n---")
    assert "Matched role(s): writer" in delivered
    assert "### Onboarding: `docs/onboarding/writer.md`" in delivered
    assert "Read this first." in delivered
    assert "### Runbook: `docs/runbooks/new-page.md`" in delivered
    assert "Follow the 5 parts." in delivered
    assert "### Runbook: `docs/runbooks/repair-page.md`" in delivered
    assert "Verify the fault first." in delivered
    assert "Review-Date Notes" not in delivered


def test_deliver_matches_directory_owned_path(tmp_path: Path) -> None:
    """Defect: directory-scoped --owned-path fails to match path_globs."""
    _setup_writer_repo(tmp_path)
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    for owned in (["plans"], ["plans/"], ["site/src/"]):
        delivered = order_docs.deliver(
            tmp_path,
            "workspace-write",
            owned,
            b"Plan work.",
            today=date(2026, 12, 25),
        ).decode("utf-8")
        assert "### Onboarding: `docs/onboarding/writer.md`" in delivered


def test_deliver_emits_staleness_note_when_review_date_passed(tmp_path: Path) -> None:
    """Defect: overdue runbook starts silently without surfacing a visible review-date note."""
    _setup_writer_repo(tmp_path, runbook_verified="2026-10-01")
    delivered = order_docs.deliver(
        tmp_path,
        "workspace-write",
        ["plans/a1/lesson-01.yaml"],
        b"Build lesson 1.",
        today=date(2026, 12, 25),
    ).decode("utf-8")
    assert "### Review-Date Notes" in delivered
    assert "`docs/runbooks/new-page.md` review date passed on 2026-10-31" in delivered
    assert "the task still starts" in delivered
    assert "Follow the 5 parts." in delivered


def test_deliver_leaves_prompt_unchanged_when_unmatched_or_non_write_or_unconfigured(tmp_path: Path) -> None:
    """Defect: unrelated, read-only, orchestrator, or unconfigured tasks get unsolicited doc injection."""
    base = b"Inspect logs."
    # Repository without docs-as-code.yaml
    assert order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/x.yaml"], base) == base

    _setup_writer_repo(tmp_path)
    # Unmatched owned path
    assert order_docs.deliver(tmp_path, "workspace-write", ["scripts/other.py"], base) == base
    # Read-only mode
    assert order_docs.deliver(tmp_path, "read-only", ["plans/a1/x.yaml"], base) == base
    # Orchestrator mode
    assert order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/x.yaml"], base, orchestrator=True) == base

    # Configured docs-as-code.yaml without dispatch_injection
    (tmp_path / order_docs.SETTINGS).write_text("version: 1\nmappings: {}\n", encoding="utf-8")
    assert order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/x.yaml"], base) == base


def test_deliver_fails_closed_on_missing_symlink_or_invalid_config(tmp_path: Path) -> None:
    """Defect: missing, symlinked, or malformed dispatch_injection files silently fail open."""
    _setup_writer_repo(tmp_path)
    # Missing runbook fails closed
    (tmp_path / "docs/runbooks/repair-page.md").unlink()
    with pytest.raises(ValueError, match="missing order document"):
        order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/x.yaml"], b"Work.")

    # Symlinked runbook fails closed even if target is outside repo
    outside = tmp_path.parent / "outside-secret.md"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "docs/runbooks/repair-page.md").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/x.yaml"], b"Work.")

    # Invalid glob fails closed
    (tmp_path / order_docs.SETTINGS).write_text(
        yaml.safe_dump({
            "version": 1,
            "dispatch_injection": [
                {"role": "writer", "path_globs": ["../escape/**"], "onboarding": "docs/onboarding/writer.md"}
            ],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="glob"):
        order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/x.yaml"], b"Work.")


def test_deliver_enforces_size_cap_and_deduplicates_overlapping_rules(tmp_path: Path) -> None:
    """Defect: overlapping rules duplicate documents or oversized documents blow up the prompt budget."""
    _setup_writer_repo(tmp_path)
    cfg = yaml.safe_load((tmp_path / order_docs.SETTINGS).read_text(encoding="utf-8"))
    cfg["dispatch_injection"].append({
        "role": "editor",
        "path_globs": ["plans/**"],
        "onboarding": "docs/onboarding/writer.md",
        "runbooks": ["docs/runbooks/repair-page.md"],
    })
    (tmp_path / order_docs.SETTINGS).write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    delivered = order_docs.deliver(
        tmp_path,
        "workspace-write",
        ["plans/a1/lesson-01.yaml"],
        b"Edit lesson.",
        today=date(2026, 12, 25),
    ).decode("utf-8")
    assert "Matched role(s): writer, editor" in delivered
    assert delivered.count("### Onboarding: `docs/onboarding/writer.md`") == 1
    assert delivered.count("### Runbook: `docs/runbooks/repair-page.md`") == 1

    # Oversized document fails closed
    (tmp_path / "docs/runbooks/new-page.md").write_bytes(b"x" * (order_docs.MAX_DOC_BYTES + 1))
    with pytest.raises(ValueError, match="Reduce the size"):
        order_docs.deliver(tmp_path, "workspace-write", ["plans/a1/lesson-01.yaml"], b"Edit lesson.")


def test_dispatcher_cli_delivers_onboarding_and_runbooks_in_real_prompt(tmp_path: Path) -> None:
    """Defect: dispatcher CLI fails to invoke order_docs.deliver into the task prompt sent to a worker."""
    world = World(tmp_path)
    world.git(world.repo, "pull", "-q", "--ff-only", "origin", "main")
    _setup_writer_repo(world.repo, runbook_verified="2026-10-01")
    (world.repo / "plans/a1").mkdir(parents=True, exist_ok=True)
    (world.repo / "plans/a1/demo.yaml").write_text("slug: demo\n", encoding="utf-8")
    world.git(world.repo, "add", ".")
    world.git(world.repo, "commit", "-qm", "add docs-as-code injection")
    world.git(world.origin, "fetch", "-q", str(world.repo), "main:main")

    started = world.python(
        "-m", "lu_machinery.dispatch", "dispatch",
        "--agent", "claude", "--model", "claude-opus-5-6", "--mode", "workspace-write",
        "--repo", "demo", "--task-id", "writer-order-demo",
        "--prompt", "Write demo lesson.",
        "--owned-path", "plans/a1/demo.yaml",
        "--owned-path", "delivered.txt",
        "--worktree", "--hard-timeout", "60",
    )
    assert started.returncode == 0, f"dispatch failed: stdout={started.stdout}\nstderr={started.stderr}"
    task_id, nonce = started.stdout.splitlines()
    waited = world.python(
        "-m", "lu_machinery.dispatch", "wait", task_id, "--run-nonce", nonce,
        "--timeout", "45", "--poll-interval", "0.1",
    )
    assert waited.returncode == 0, waited.stdout + waited.stderr
    wait_until(lambda: not pids_under(str(world.root)), timeout=20, message="end of every process of the task")
    prompt_file = world.tasks / "writer-order-demo.prompt"
    assert prompt_file.is_file(), "dispatcher did not write task prompt file"
    delivered = prompt_file.read_text(encoding="utf-8")
    assert "Write demo lesson." in delivered
    assert "### Onboarding: `docs/onboarding/writer.md`" in delivered
    assert "### Runbook: `docs/runbooks/new-page.md`" in delivered
    assert "### Runbook: `docs/runbooks/repair-page.md`" in delivered
    assert "review date passed on 2026-10-31" in delivered


def test_dispatcher_cli_refuses_when_configured_runbook_missing(tmp_path: Path) -> None:
    """Defect: dispatcher CLI fails open when a configured dispatch_injection runbook is missing."""
    world = World(tmp_path)
    _setup_writer_repo(world.repo)
    (world.repo / "docs/runbooks/repair-page.md").unlink()

    refused = world.python(
        "-m", "lu_machinery.dispatch", "dispatch",
        "--agent", "claude", "--model", "claude-opus-5-6", "--mode", "workspace-write",
        "--repo", "demo", "--task-id", "writer-missing-runbook",
        "--prompt", "Write demo lesson.",
        "--owned-path", "plans/a1/demo.yaml",
        "--worktree", "--dry-run", "--hard-timeout", "60",
    )
    assert refused.returncode == 2, f"expected refusal rc=2: {refused}"
    assert "missing order document" in refused.stderr
    assert not list(world.tasks.glob("writer-missing-runbook*"))


def test_policy_settings_accepts_and_validates_dispatch_injection(tmp_path: Path) -> None:
    """Defect: lu_machinery.docs.policy rejects valid dispatch_injection or accepts invalid rules."""
    world = World(tmp_path)
    world.git(world.repo, "pull", "-q", "--ff-only", "origin", "main")
    _setup_writer_repo(world.repo)
    world.git(world.repo, "add", ".")
    world.git(world.repo, "commit", "-qm", "valid dispatch_injection")
    parsed = policy.settings(policy.Tree.resolve(world.repo, "HEAD"))
    assert len(parsed["dispatch_injection"]) == 1
    assert parsed["dispatch_injection"][0]["role"] == "writer"

    (world.repo / order_docs.SETTINGS).write_text(
        yaml.safe_dump({"version": 1, "dispatch_injection": [{"role": "writer", "path_globs": ["plans/**"]}]}),
        encoding="utf-8",
    )
    world.git(world.repo, "add", order_docs.SETTINGS)
    world.git(world.repo, "commit", "-qm", "invalid dispatch_injection without docs")
    with pytest.raises(ValueError, match="Name an onboarding page or runbook"):
        policy.settings(policy.Tree.resolve(world.repo, "HEAD"))
