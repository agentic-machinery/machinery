"""The auto mode table counts what the transcripts recorded (#3456 AC-07)."""

from __future__ import annotations

import json
from pathlib import Path

from lu_machinery.ops import auto_mode_report

CLASSIFIER = {"source": "config", "reasonType": "classifier"}


def _call(minute: int, number: int, command: str, decision: dict, **extra: object) -> list[dict]:
    stamp = f"2026-12-28T10:{minute:02d}:00.000Z"
    use = {"type": "tool_use", "id": f"t{number}", "name": "Bash", "input": {"command": command}}
    result = {"type": "tool_result", "tool_use_id": f"t{number}", "content": "x"}
    return [
        {"type": "assistant", "timestamp": stamp, "message": {"content": [use]}},
        {"type": "user", "timestamp": stamp, "message": {"content": [result]}, "permissionDecision": decision, **extra},
    ]


def _write(path: Path, lane: str, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    start = {"type": "user", "timestamp": "2026-12-28T10:00:00.000Z",
             "message": {"content": f"The launcher already claimed the {lane} lease; go"}}
    path.write_text("".join(json.dumps(r) + "\n" for r in [start, *records]) + '{"cut', encoding="utf-8")


def test_the_table_separates_blocks_from_failed_checks_hooks_and_other_lanes(tmp_path: Path, capsys) -> None:
    """A miscount would keep or drop auto mode on wrong numbers."""
    accept, reject = {**CLASSIFIER, "decision": "accept"}, {**CLASSIFIER, "decision": "reject"}
    hook = {"decision": "reject", "source": "hook", "reasonType": "hook"}
    blocked = {**reject, "classifierCategory": "git_destructive"}
    _write(tmp_path / "p" / "a.jsonl", "kube-dojo", [
        *_call(1, 1, "make x", accept),
        *_call(2, 2, "git push --force", blocked, toolDenialKind="automode-blocked"),
        *_call(3, 3, "make y", reject, toolDenialKind="other"),
        *_call(4, 4, "gh pr merge 1 --admin", hook, toolDenialKind="permission-rule"),
        *_call(34, 5, "ls", {"decision": "accept", "source": "config", "reasonType": "mode"}),
    ])
    _write(tmp_path / "p" / "a" / "subagents" / "s.jsonl", "none", _call(5, 6, "make z", accept))
    _write(tmp_path / "p" / "b.jsonl", "practice", [])
    args = ["--projects", str(tmp_path), "--lane", "kube-dojo", "--lane", "practice", "--wrong", "1",
            "--landed", "7", "--since", "2026-12-28", "--until", "2026-12-29"]

    assert auto_mode_report.main(args) == 0
    out = capsys.readouterr().out
    assert "| kube-dojo | 1 | 4 | 1 | 1 | 1 | 1 | 30 | 7 |" in out
    assert "| practice | 1 | 0 | 0 | 0 | 0 | 0 | 0 | not given |" in out
    assert "[git_destructive] Bash: git push --force" in out

    assert auto_mode_report.main([*args[:-3], "2027-01-01", "--until", "2027-01-02"]) == 1  # an empty week is no result
