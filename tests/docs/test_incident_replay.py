"""End-to-end replay tests for the 2026-12-25 docs-as-code incident (#14138).

Replays all three failure modes against a trusted base commit:
(a) publication with missing required proof (pre-publish and post-publish live check),
(b) a Living document placing a decided step under a negative heading or wording,
(c) a PR deleting both the active standing decision and the required step together.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from lu_machinery.api import page_life
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.docs import policy

CONFIG = "docs/knowledge/docs-as-code.yaml"
REGISTER = "docs/decisions/decisions.yaml"
FLOW = "plans/workflow/bio.json"
GUIDE = "docs/bio/guide.md"


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        text=True,
        timeout=30,
    ).strip()


def _write(root: Path, rel: str, value: object) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    text = value if isinstance(value, str) else json.dumps(value, indent=2) + "\n"
    target.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str = "change") -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _policy_check(root: Path, capsys: pytest.CaptureFixture[str], expected_rc: int) -> dict:
    rc = policy.main(["--repo", str(root), "--base", "base", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == expected_rc, data
    assert bool(data["errors"]) == bool(expected_rc)
    return data


def _workflow_payload() -> dict:
    return {
        "schema": "page-workflow.v1",
        "kind": "bio",
        "title": "Lives",
        "url_template": "/bio/{slug}/",
        "pages": {
            "page_file": "site/src/data/bio/entries/{slug}/entry.json",
            "title_field": "title",
            "published_field": "published",
            "discovery": ["site/src/data/bio/entries/{slug}/entry.json"],
        },
        "steps": [
            {
                "id": "write",
                "title": "Write biography",
                "required_for_publish": True,
                "needs": [],
                "proof": {"kind": "file", "path": "site/src/data/bio/entries/{slug}/entry.json"},
            },
            {
                "id": "review",
                "title": "Language review",
                "required_for_publish": True,
                "needs": ["write"],
                "proof": {"kind": "json_field", "path": "reports/bio/{slug}.json", "field": "ok", "equals": True},
            },
            {
                "id": "live_outside_reader",
                "title": "Outside reader live check",
                "required_for_publish": False,
                "needs": ["review"],
                "proof": {"kind": "file", "path": "evidence/live/bio-{slug}.json"},
            },
        ],
    }


@pytest.fixture
def incident_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    flow = _workflow_payload()
    _write(repo, FLOW, flow)
    _write(
        repo,
        CONFIG,
        {
            "version": 1,
            "mappings": {FLOW: [GUIDE]},
            "tables": {"bio": [GUIDE]},
            "exclusions": [],
        },
    )
    _write(
        repo,
        REGISTER,
        {
            "decisions": [
                {
                    "id": "dec-outside-reader",
                    "kind": "standing",
                    "authority": "owner",
                    "status": "active",
                    "date": "2026-12-25",
                    "review_by": "2099-01-01",
                    "link": "#14138",
                    "title": "Every published biography undergoes an outside-reader check on the live page",
                    "applies_to": [FLOW, GUIDE],
                }
            ]
        },
    )
    rendered = policy.table({**flow, "workflow_file": FLOW})
    _write(repo, GUIDE, f"# How biographies are made\n\n{rendered}\n")
    _write(repo, "site/src/data/bio/entries/demo/entry.json", {"title": "Demo", "published": True})
    _write(repo, "reports/bio/demo.json", {"ok": True})
    _write(repo, "evidence/live/bio-demo.json", {"checked": True})
    _commit(repo, "trusted base")
    _git(repo, "tag", "base")
    return repo


def test_incident_replay_refuses_publication_with_missing_required_proof(
    incident_repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: publishing without required pre-publish or post-publish proof or dropping proof config passes."""
    ctx = fixture_context(tmp_path / "ctx")
    clean = page_life.collect_page_life_snapshot(ctx, repo_root=incident_repo)
    assert clean["pages"]["bio/demo"]["missing_steps"] == []
    _policy_check(incident_repo, capsys, 0)

    # (a1) Published page missing required pre-publish review proof is flagged missing.
    (incident_repo / "reports/bio/demo.json").unlink()
    _commit(incident_repo, "publish without review proof")
    snap = page_life.collect_page_life_snapshot(ctx, repo_root=incident_repo)
    assert "review" in snap["pages"]["bio/demo"]["missing_steps"]

    # (a2) Published page with post-publish live check pointing at a pre-publish teacher reading is flagged missing.
    _git(incident_repo, "reset", "--hard", "-q", "base")
    flow = _workflow_payload()
    flow["steps"][1]["proof"] = {"kind": "teacher_read", "path": "reports/bio/{slug}-teacher.md"}
    flow["steps"][2]["proof"] = {"kind": "file", "path": "reports/bio/{slug}-teacher.md"}
    _write(incident_repo, FLOW, flow)
    _write(incident_repo, "reports/bio/demo-teacher.md", "Teacher notes")
    _commit(incident_repo, "point live step at teacher reading")
    snap_live = page_life.collect_page_life_snapshot(ctx, repo_root=incident_repo)
    assert "live_outside_reader" in snap_live["pages"]["bio/demo"]["missing_steps"]
    live_step = next(s for s in snap_live["pages"]["bio/demo"]["steps"] if s["id"] == "live_outside_reader")
    assert live_step["reason"] == "missing_live_receipt"

    # (a3) Dropping the proof file requirement from the workflow fails the trusted-base policy CLI with exit 1.
    _git(incident_repo, "reset", "--hard", "-q", "base")
    weakened = _workflow_payload()
    weakened["steps"][1]["proof"] = {"kind": "file"}
    _write(incident_repo, FLOW, weakened)
    _commit(incident_repo, "drop proof path")
    data = _policy_check(incident_repo, capsys, 1)
    assert FLOW in str(data["errors"]) or "review" in str(data["errors"])


@pytest.mark.parametrize(
    "contradiction",
    [
        "## Steps That Are Not Part of the Work Today\n\n- Outside reader live check",
        "## Optional checks\n\n- Outside reader live check",
        "Outside reader live check can be skipped.",
    ],
)
def test_incident_replay_refuses_document_claiming_step_not_part_of_work(
    incident_repo: Path, capsys: pytest.CaptureFixture[str], contradiction: str
) -> None:
    """Defect class: Living doc places a decided step under a negative heading or marks it optional/skipped and passes."""
    current = (incident_repo / GUIDE).read_text(encoding="utf-8")
    _write(incident_repo, GUIDE, f"{current}\n{contradiction}\n")
    _commit(incident_repo, "mark decided step outside the work")
    data = _policy_check(incident_repo, capsys, 1)
    assert "live_outside_reader" in str(data["errors"])


def test_incident_replay_refuses_removing_decision_and_step_together(
    incident_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: deleting both an active standing decision and its workflow step in one PR bypasses the gate."""
    _write(incident_repo, REGISTER, {"decisions": []})
    reduced = _workflow_payload()
    reduced["steps"] = [step for step in reduced["steps"] if step["id"] != "live_outside_reader"]
    _write(incident_repo, FLOW, reduced)
    rendered = policy.table({**reduced, "workflow_file": FLOW})
    _write(incident_repo, GUIDE, f"# How biographies are made\n\n{rendered}\n")
    _commit(incident_repo, "remove standing decision and live check step together")
    errors = str(_policy_check(incident_repo, capsys, 1)["errors"])
    assert "dec-outside-reader" in errors
    assert "step:bio:live_outside_reader" in errors
