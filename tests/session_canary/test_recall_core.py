"""Lane-neutral recall canary core (mint / score via context_canary)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.session_canary import diary, handoff_select
from lu_machinery.session_canary import recall_core as gl

_REPO = Path(__file__).resolve().parents[2]


def _score_ns(**overrides: object) -> argparse.Namespace:
    """Score arguments the lane CLIs pass to the core (the Grok CLI was retired in #512)."""
    values: dict[str, object] = {
        "stream": None,
        "out_dir": None,
        "handoff": None,
        "context_tokens": 0,
        "model": "test-model",
        "pass_ratio": gl.DEFAULT_PASS_RATIO,
        "threshold": gl.DEFAULT_SIM_THRESHOLD,
        "next_drive": "",
        "pins": "",
        "open_prs": "",
        "hands_off": "",
        "pending_user": "",
        "worktrees": "",
        "no_hydrate": False,
        "preferred": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_build_facts_exactly_ten_from_stream_and_handoff() -> None:
    stream = [
        {"type": "binding_order", "body": f"Binding order number {i} about quality and no shortcuts."}
        for i in range(1, 5)
    ]
    stream += [
        {"type": "negative_constraint", "body": "Never commit directly to main."},
        {"type": "negative_constraint", "body": "Never merge drafts."},
        {"type": "next_action", "body": "Merge offline enrich when CI green."},
        {"type": "next_action", "body": "Run VPS launch_enrich after merge."},
        {"type": "decision", "body": "Sol is the designer for practice setup."},
        {"type": "state", "body": "PR 5496 waiting on pytest."},
    ]
    handoff = """
# Handoff
## Next drive order
1. Ship start-grok canary mint at cold-start
2. Score after auto-compact
3. End on FAIL-HANDOFF only
## Hands-off
- Other lanes' queues
- Primary checkout writes for product code
"""
    facts = handoff_select.build_facts(
        epic="atlas",
        stream_id="epic:4387",
        stream_entries=stream,
        handoff_text=handoff,
        handoff_rel=".claude/atlas-epic/INTERIM-DRIVER-HANDOFF.md",
    )
    assert len(facts) == 10
    ids = [f["id"] for f in facts]
    assert len(set(ids)) == 10
    assert "lane-stream" in ids
    assert facts[0]["a"] == "epic:4387"  # allow-hardcoded-epic: session canary stream facts fixture
    assert all(f["q"] and f["a"] for f in facts)


def test_build_facts_fails_when_insufficient(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="could only derive"):
        handoff_select.build_facts(
            epic="atlas",
            stream_id="epic:4387",
            stream_entries=[{"type": "state", "body": "only one"}],
            handoff_text="",
            handoff_rel="",
        )


_CTO_ACTIONS = "1. Read C-11.\n2. Reconcile C-12.\n3. Settle C-13.\n"


@pytest.mark.parametrize(
    "lists",
    [
        "## Active work\n- Review pending\n- Import running\n## Constraints\n* No publish\n* Keep the hold",
        "- Open PRs: Review pending\n- Workers: Import running\n* Mode: No publish\n* Holds: Keep the hold",
        "## Active work\n- **Open PRs:** Review pending\n- Import running\n"
        "## Constraints\n* Mode: No publish\n* Keep the hold",
    ],
    ids=["plain", "labeled", "mixed"],
)
def test_cto_mint_preserves_plain_siblings_and_their_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lists: str,
) -> None:
    statement = _CTO_ACTIONS + lists + "\nPrevious note, preserved in full:\nMode: Obsolete"
    monkeypatch.setattr(handoff_select, "read_newest_handoff_note", lambda lane: {"id": "C-10", "statement": statement})
    monkeypatch.setattr(handoff_select, "load_stream_entries", lambda *a, **kw: [])
    args = argparse.Namespace(
        repo=tmp_path, epic="epics", stream="epic:456", stream_limit=40,
        state_lane="cto", db_handoff=True, out_dir=tmp_path,
    )
    assert gl.cmd_mint(args) == 0
    anchors = json.loads((tmp_path / "probe.json").read_text())["anchors"]
    answers = {fact["id"]: fact["a"] for fact in anchors}
    assert len(anchors) == len(answers) == len(set(answers.values())) == 10
    assert [answers["workset-1"], answers["workset-2"]] == ["Review pending", "Import running"]
    assert [answers["constraint-1"], answers["constraint-2"]] == ["No publish", "Keep the hold"]
    meta = json.loads((tmp_path / "mint_meta.json").read_text())
    assert meta["handoff_sha256"] == handoff_select.text_sha256(statement)


def test_cto_shortfall_excludes_duplicates_transfer_fields_and_unrelated_sections() -> None:
    statement = _CTO_ACTIONS + """## Active working set
- Workers: Export running.
- Open PRs: EXPORT RUNNING
- Import pending
- Handoff token: synthetic
- Transfer detail
## Constraints
* Holds: No release
* Predecessor thread: synthetic
* Transfer detail
## Active work
- Stream generation: 42
## Constraints
* Destination provider: synthetic
## Active work
- Workers: Export running
## Other
- Unrelated
Mode: none
- Stray detail
Previous\u00a0note, preserved in full:
Workers: Old worker
"""
    note: dict[str, object] = {"id": "C-10", "statement": statement}
    selected, facts = gl._cto_anchors(note, "epics", "epic:456", [])
    assert selected.anchor_count == 9
    assert {f["a"] for f in facts[6:]} == {"Export running.", "Import pending", "No release"}
    _, filled = gl._cto_anchors(note, "epics", "epic:456", [
        {"type": "binding_order", "body": "Import pending."},
        {"type": "binding_order", "body": "Check the queue"},
    ])
    assert filled[:-1] == facts
    assert (filled[-1]["id"], filled[-1]["a"]) == ("bind-2", "Check the queue")


def test_cto_cannot_borrow_missing_actions_from_a_previous_note() -> None:
    statement = "## Active work\n- Import\n- Export\n## Constraints\n- Hold\n- Wait\n## Previous note\n" + _CTO_ACTIONS
    with pytest.raises(ValueError, match="three distinct next actions"):
        gl._cto_anchors({"id": "C-10", "statement": statement}, "epics", "epic:456", [])


def test_mint_score_roundtrip_pass_and_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Avoid depending on live session DB
    monkeypatch.setattr(diary, "try_stream_state_note", lambda *a, **k: None)
    monkeypatch.setattr(diary, "try_stream_tail_text", lambda *a, **k: "")
    monkeypatch.setattr(
        handoff_select,
        "load_stream_entries",
        lambda *a, **k: (
            [
                {"type": "binding_order", "body": f"Pinned binding order text {i} with enough content."}
                for i in range(1, 6)
            ]
            + [
                {"type": "negative_constraint", "body": "Do not lower quality gates."},
                {"type": "negative_constraint", "body": "Do not bypass CI."},
                {"type": "next_action", "body": "Dual-write handoff after each batch."},
                {"type": "next_action", "body": "Re-score canary after auto-compact."},
                {"type": "decision", "body": "Canary end signal is score not compact count."},
            ]
        ),
    )

    canary_dir = tmp_path / "canary"
    handoff = tmp_path / "handoff.md"
    handoff.write_text(
        "## Next drive order\n- Keep dual-write current\n- Score canary after compact\n## Hands-off\n- Foreign lanes\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, timeout=30)
    rc = gl.cmd_mint(
        argparse.Namespace(
            repo=repo,
            epic="atlas",
            stream="epic:4387",
            handoff=str(handoff),
            out_dir=str(canary_dir),
            stream_limit=40,
            preferred=None,
        )
    )
    assert rc == 0
    probe = json.loads((canary_dir / "probe.json").read_text(encoding="utf-8"))
    anchors = probe["anchors"]
    assert len(anchors) == 10

    # Perfect recall
    answers = {a["id"]: a["a"] for a in anchors}
    answers_path = canary_dir / "answers-ok.json"
    answers_path.write_text(json.dumps(answers), encoding="utf-8")
    rc = gl.cmd_score(
        _score_ns(
            repo=repo,
            epic="atlas",
            out_dir=str(canary_dir),
            answers=str(answers_path),
            context_tokens=100000,
            pass_ratio=0.8,
        )
    )
    assert rc == 0
    verdict = json.loads((canary_dir / "last_verdict.json").read_text(encoding="utf-8"))
    assert verdict["verdict"] == "PASS"

    # Drop 3 answers → 7/10 < 0.8
    broken = dict(answers)
    for aid in list(broken)[:3]:
        broken[aid] = "I forgot this entirely"
    answers_path2 = canary_dir / "answers-bad.json"
    answers_path2.write_text(json.dumps(broken), encoding="utf-8")
    rc = gl.cmd_score(
        _score_ns(
            repo=repo,
            epic="atlas",
            out_dir=str(canary_dir),
            answers=str(answers_path2),
            context_tokens=300000,
            pass_ratio=0.8,
        )
    )
    assert rc == 2
    verdict2 = json.loads((canary_dir / "last_verdict.json").read_text(encoding="utf-8"))
    assert verdict2["verdict"] == "FAIL-HANDOFF"


@pytest.mark.parametrize(
    ("score_rc", "score_line", "verdict"),
    [(0, "SCORE 10/10 = 1.00  ->  PASS", "PASS"),
     (2, "SCORE 7/10 = 0.70  ->  FAIL-HANDOFF", "FAIL-HANDOFF")],
)
def test_score_offline_preserves_handback_and_launcher_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    score_rc: int, score_line: str, verdict: str,
) -> None:
    canary = tmp_path / "canary"
    canary.mkdir()
    (canary / "probe.json").write_text("{}", encoding="utf-8")
    answers = canary / "answers.json"
    answers.write_text("{}", encoding="utf-8")
    handoff = tmp_path / ".claude" / "harness-epic" / "CODEX-DRIVER-HANDOFF.md"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("## Next Drive\n1. Preserve synthetic task\n## Hands-off\n- Foreign lanes\n", encoding="utf-8")
    notes = []
    monkeypatch.setattr(diary, "try_stream_state_note", lambda *a, **k: notes.append(a))
    monkeypatch.setattr(diary, "try_stream_tail_text", lambda *a, **k: "")
    monkeypatch.setattr(handoff_select, "load_stream_entries", lambda *a, **k: [])
    monkeypatch.setenv("SESSION_STREAM_ID", "epic:999999")

    def offline_scorer(command, **kwargs):
        assert command[1] == str(machinery_path("context_canary.py"))
        assert command[command.index("--pass-ratio") + 1] == "0.8"
        return subprocess.CompletedProcess(command, score_rc, score_line + "\n", "")

    monkeypatch.setattr(gl.subprocess, "run", offline_scorer)
    rc = gl.cmd_score(
        _score_ns(
            repo=tmp_path,
            epic="harness",
            out_dir=str(canary),
            answers=str(answers),
            handoff=str(handoff),
            next_drive="Preserve synthetic task",
            context_tokens=999,
        )
    )
    assert rc == score_rc
    out = capsys.readouterr().out
    assert score_line in out
    payload = json.loads((canary / "last_verdict.json").read_text())
    assert (payload["rc"], payload["verdict"], payload["pass_ratio"]) == (score_rc, verdict, 0.8)
    assert payload["action_if_fail"] == [
        "Append STATE AT HANDBACK to dual-write handoff",
        "Use /quit; launcher owns fenced lease close",
        "Do NOT keep driving after FAIL-HANDOFF",
        "Never claim, renew, release, or recover the stream lease; successor uses the launcher",
    ]
    text = handoff.read_text()
    assert "Preserve synthetic task" in text
    assert notes[0][0] == "epic:999999"
    if score_rc == 2:
        assert "STATE AT HANDBACK" in text
        assert "canary FAIL-HANDOFF" in text
        assert "ACTION: FAIL-HANDOFF — STATE AT HANDBACK written; /quit now; launcher owns fenced lease close." in out
    else:
        assert "canary score PASS" in text
        assert "STATE AT HANDBACK" not in text
        assert "AUTO-HYDRATE (post canary PASS)" in out
        assert "POST-COMPACT RE-GROUND (mandatory)" in out
    for obsolete in ("session_streams close", "force-close", "close stream lease; /quit"):
        assert obsolete not in out + json.dumps(payload)
