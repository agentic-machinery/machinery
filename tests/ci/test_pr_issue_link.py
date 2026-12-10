"""The issue-link check admits the tracking forms and exemptions in #1742 and #2424.

Defect classes: a PR body with no issue link is admitted (or a valid link form is refused),
including text that renders as code or raw text counted as a link,
and the no-issue exception is ignored or any other label or author bypasses the check.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lu_machinery.ci import pr_issue_link

DEPENDABOT = {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"}
HUMAN = {"login": "someone", "id": 7, "type": "User"}


@pytest.mark.parametrize(("body", "links"), [
    ("Closes #12", True),
    ("fixes: #12", True),
    ("Resolved #12.", True),
    ("Some text.\n\nRefs #1742", True),
    ("References other-owner/other.repo#5", True),
    ("Closes **#42**", True),
    ("Refs https://github.com/agentic-machinery/machinery/issues/1742", True),
    ("- Fixes #3 and #4", True),
    ("```\ntext\n`````\nCloses #42", True),
    (None, False),
    ("", False),
    ("No issue here.", False),
    ("#1742", False),
    ("See agentic-machinery/machinery#1742", False),
    ("See https://github.com/agentic-machinery/machinery/issues/1742", False),
    ("Refs https://github.com/agentic-machinery/machinery/pull/1742", False),
    ("Closes #0", False),
    ("Prefixes #12", False),
    ("Closes ../..#12", False),
    ("```\nCloses #12\n```", False),
    ("    Closes #12", False),
    ("Inline `Closes #12` only", False),
    ("Closes `#12`", False),
    ("<!-- Closes #12 -->", False),
    ("<code>Closes #12</code>", False),
    ('<code data-x="/>">Closes #12</code>', False),
    ("<kbd title='a/>b'>Closes #12</kbd>", False),
    ("<code/> Closes #12", False),
    ('<pre a="x"/> Closes #12', False),
    ("<code></pre>Closes #12</code>", False),
    ("<code>x</code> Closes #12", True),
    ("<code>unclosed\n\nCloses #12", False),
    ("<code>\n\nCloses #12", False),
    ("<code>\nx\n</code>\n\nCloses #12", True),
    ("<!-- <code> -->\n\nCloses #12", True),
    ("<code a=/>Closes #12</code>", False),
    # Tag spellings that are not tags (attribute value, comment, CDATA, PI), raw text, and markup a
    # renderer could read differently all leave the code element open or hide the rest.
    ('<code title="</code>">Closes #12</code>', False),
    ('<code title="</code>">\n\nCloses #12', False),
    ("<code><!-- </code> -->Closes #12</code>", False),
    ("<code><![CDATA[</code>]]>Closes #12</code>", False),
    ("<code><?x </code> ?>Closes #12</code>", False),
    ("<!-- --!> <code> -->\n\nCloses #12", False),
    ("<code>a <xmp></code>Closes #12</xmp>", False),
    ("<xmp/></code>Closes #12", False),
    ("<plaintext>x</plaintext>Closes #12", False),
    ("<div>\n<!--\n\nCloses #12", False),
    ("<svg>\n</svg>\n\nCloses #12", False),
    ("<div>\n<![CDATA[ x ]]>\n</div>\n\nCloses #12", False),
    ("<script>\n<!--<script></script>\n\nCloses #12", False),
    # A closed raw-text example does not hide the tracking line after it.
    ("Example: <textarea><b>sample</b></textarea>\n\nCloses #12", True),
    ("<xmp>\nfoo\n\n</xmp>\n\nCloses #12", True),
    ("Closes \\#12", False),
    ("Closes &#35;12", False),
    ("Closes\n\n```\ncode\n```\n\n#12", False),
    ("Closes <https://github.com/o/r/issues/12>", False),
    ("> " * 200 + "Closes #12", False),
])
def test_body_links_an_issue_only_in_prose_after_a_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str | None, links: bool,
) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 9}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    reads: list[str] = []

    def get(path: str) -> object:
        reads.append(path)
        return {"number": 9, "body": body, "labels": [{"name": "bug"}], "user": HUMAN}

    assert pr_issue_link.main([], github_get=get) == (0 if links else 1)
    assert reads == ["repos/owner/repo/pulls/9"]


@pytest.mark.parametrize(("labels", "user", "admitted"), [
    (["no-issue"], HUMAN, True),
    (["bug", "no-issue"], HUMAN, True),
    ([], DEPENDABOT, True),
    ([], HUMAN, False),
    (["No-Issue"], HUMAN, False),
    (["no-issue "], HUMAN, False),
    (["no_issue"], HUMAN, False),
    (["trivial", "dependencies", "hold"], HUMAN, False),
    ([], {**DEPENDABOT, "id": 1}, False),
    ([], {**DEPENDABOT, "type": "User"}, False),
    ([], {**DEPENDABOT, "id": "49699333"}, False),
    ([], {**DEPENDABOT, "login": "dependabot"}, False),
])
def test_only_the_no_issue_label_or_verified_dependabot_exempts_an_unlinked_pr(
    labels: list[str], user: dict, admitted: bool,
) -> None:
    pull = {"number": 9, "body": "Bump a dependency.", "labels": [{"name": name} for name in labels], "user": user}
    decided, reason = pr_issue_link.admit(pull, 9)
    assert decided is admitted
    if not admitted:
        assert "no-issue" in reason and "Closes #N" in reason


@pytest.mark.parametrize("case", ["low", "high", "truncated", "unreadable", "moved-head", "retargeted", "invisible-card"])
def test_ci_card_requires_a_complete_low_tier_comparison_at_the_event_head(tmp_path, monkeypatch, capsys, case):
    """Defect class: CI accepts invisible cards or unproven Low tiers, or refuses valid Low cards."""
    base, head = "a" * 40, "b" * 40
    target = {"number": 9, "base": {"ref": "main", "sha": base}, "head": {"sha": head}}
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": target}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    pull = {**target, "body": "## Card\n\nCorrect the command example.", "labels": [], "user": HUMAN}
    if case == "invisible-card":
        pull["body"] = "## Card\n\n\u200b\ufeff\u2800"
    if case == "moved-head":
        pull["head"] = {"sha": "c" * 40}
    if case == "retargeted":
        pull["base"] = {"ref": "other", "sha": base}
    reads = []

    def get(path):
        reads.append(path)
        if path == "repos/owner/repo/pulls/9":
            return pull
        assert path == f"repos/owner/repo/compare/{base}...{head}?per_page=1"
        if case == "unreadable":
            raise RuntimeError("GitHub comparison unavailable")
        if case == "high":
            return {"files": [{"filename": ".github/workflows/ci.yml", "status": "modified"}]}
        count = 300 if case == "truncated" else 1
        return {"files": [{"filename": f"docs/guide-{idx}.md", "status": "modified"} for idx in range(count)]}

    assert pr_issue_link.main([], github_get=get) == (0 if case == "low" else 1)
    if case in {"moved-head", "retargeted", "invisible-card"}:
        assert reads == ["repos/owner/repo/pulls/9"]
    else:
        assert len(reads) == 2
    if case == "low":
        assert "Low-tier PR body has a Card section" in capsys.readouterr().out
