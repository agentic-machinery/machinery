"""Defect-class tests for publisher PR and issue creation, editing and close guards."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from lu_machinery.common import github_client
from lu_machinery.opsec import prepublish as gate
from lu_machinery.orchestration import issue_stream_audit
from lu_machinery.publish import github as pub
from tests.helpers import product_tree
from tests.opsec_fixtures import CATALOG

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
_TEST_CATALOG = {
    **CATALOG,
    "other": {
        "github": "other/repo",
        "default": False,
        "local_name": "other",
        "role": "public-labs",
        "verdict_recorder": True,
    },
}
configured_roots = product_tree.configured_roots


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("repo", "expected"),
    [
        ("unit/public", "PARENT_AMBIGUOUS"),
        ("unit/tracker", "unit/tracker#18"),
        ("unit/sibling", "unit/public#90"),
        ("other/repo", "PARENT_REFUSED"),
        ("unit/private", "PARENT_REFUSED"),
    ],
)
def test_issue_create_wrong_stream_parent(
    repo: str, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    """Defect class: a missing explicit parent links a task card to the wrong stream or no stream."""
    registry = tmp_path / "issue_streams.yaml"
    registry.write_text(
        "streams:\n  epics: {epics: [99]}\n  sibling: {epics: [90]}\n"
        "repos:\n  tracker:\n    streams:\n      epics: {epics: [18, 19, 20]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(issue_stream_audit, "REGISTRY_PATH", registry)
    monkeypatch.setattr(gate, "catalog", lambda: {
        **_TEST_CATALOG,
        "tracker": {"github": "unit/tracker", "local_name": "tracker", "role": "public-labs"},
        "sibling": {"github": "unit/sibling", "local_name": "sibling", "role": "public-labs"},
    })
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    issues = {
        (owner_repo, number): {
            "number": number,
            "state": state,
            "node_id": f"NODE_{number}",
            "html_url": f"https://github.com/{owner_repo}/issues/{number}",
            "sub_issues_summary": {"total": total},
        }
        for owner_repo, number, state, total in [
            ("unit/tracker", 20, "closed", 3),
            ("unit/tracker", 19, "open", 100),
            ("unit/tracker", 18, "open", 99),
            ("unit/public", 90, "open", 2),
        ]
    }
    runner, sent = _make_runner(issues=issues)
    args = [
        "issue-create", "--repo", repo, "--title", "Track work",
        "--body", "## Outcome\n\nDeliver the outcome.\u2028Keep it verified.\n\n- [ ] **AC-01** — Verify it.",
    ]
    status = pub.main([*args, "--dry-run"], runner=runner)
    captured = capsys.readouterr()
    if expected.startswith("PARENT_"):
        assert status == 2
        assert expected in captured.err
        assert not sent
    else:
        assert status == 0
        assert expected in captured.out
        assert sent and all(argv[:4] == ["gh", "api", "--method", "GET"] for argv in sent)
    if repo == "unit/tracker":
        sent.clear()
        issues[(repo, 21)] = {
            "number": 21, "state": "open", "node_id": "CHILD_21",
            "html_url": f"https://github.com/{repo}/issues/21",
        }
        created = []
        links = []

        def create_and_link(argv, **kwargs):
            if argv[:3] == ["gh", "issue", "create"]:
                assert argv[3:5] == ["--repo", repo]
                created.append(repo)
                return subprocess.CompletedProcess(argv, 0, f"https://github.com/{repo}/issues/21\n", "")
            if argv[:5] == ["gh", "api", "--method", "POST", "graphql"]:
                payload = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
                links.append(payload["variables"])
                return subprocess.CompletedProcess(argv, 0, '{"data":{"addSubIssue":{"issue":{"number":18}}}}', "")
            return runner(argv, **kwargs)

        assert pub.main(args, runner=create_and_link) == 0
        assert created == [repo]
        assert links == [{"p": "NODE_18", "c": "CHILD_21"}]

        # A newer open root with unknown capacity blocks before any older root is tried.
        del issues[(repo, 19)]["sub_issues_summary"]
        sent.clear()
        created.clear()
        links.clear()
        assert pub.main(args, runner=create_and_link) == 2
        assert "PARENT_UNVERIFIABLE" in capsys.readouterr().err
        assert [urlsplit(argv[4]).path for argv in sent] == [f"repos/{repo}/issues/20", f"repos/{repo}/issues/19"]
        assert not created and not links


@pytest.mark.parametrize(("prefix", "criteria"), [
    ("", ""),
    ("", "\n## Acceptance criteria\n\nThe operation works."),
    ("", "\n```markdown\n- [ ] **AC-01** — Example only.\n```"),
    ("## Notes\n\nThe icon uses <svg></svg>.\n\n", ""),
    ("> " * 24 + "Nested context.\n\n", ""),
    ("", "\n- Ordinary bullet.\u2028- [ ] **AC-01** — Text on the same Markdown line."),
])
def test_issue_create_refuses_task_card_without_stable_criteria(prefix: str, criteria: str, tmp_path: Path) -> None:
    """Defect class: a card publishes although GitHub shows no criterion (absent, prose, code, one line with U+2028)."""
    runner, sent = _make_runner()
    with pytest.raises(gate.PublishBlocked, match="ACCEPTANCE_CRITERIA_REFUSED"):
        pub.publish(
            "issue-create", repo="unit/public", title="Track work", parent=42,
            body=prefix + "## Outcome\n\nDeliver the outcome.\n" + criteria, cwd=tmp_path, runner=runner,
        )
    assert not sent


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("reason", "body", "refused"),
    [
        ("completed", "- [ ] **AC-01** — Check it.", True),
        (None, "- [ ] AC-01: Check it.", True),
        ("completed", "## Acceptance criteria\n\n- [ ] Check the output.", True),
        ("completed", "## Notes\n\nThe icon uses <svg></svg>.\n\n## Acceptance criteria\n\n- [ ] Verify it.", True),
        ("completed", "## Outcome\n\nCopied\u2028text.\n\n- [ ] **AC-01** — Still open.", True),
        ("completed", "## Acceptance criteria\n\n### Verification\n\n- [ ] Verify it.", True),
        ("completed", "## Acceptance criteria\n\n### Verification\n\n- [x] Verified.\n\n## Notes\n\n- [ ] Later.", False),
        ("completed", "- [x] **AC-01** — Check it.\n\n## Notes\n\n- [ ] Later.", False),
        ("completed", "```markdown\n- [ ] **AC-01** — Example only.\n```", False),
        ("completed", '## Scope and acceptance criteria <a name="ac"></a>\n\n- [ ] Verify it.', True),
        ("completed", "## Notes\n\n1. [ ] **AC-01** — Still open.", True),
        ("completed", "## Definition of  Done (DoD)\n\n- [ ] Verify it.", True),
        ("completed", "## Acceptance criteria\n\n- [x] Done.\n\n## Operational acceptance\n\n- [ ] Verify it.", True),
        ("completed", "## Card A: reader\n\n**Checks**\n\n- [ ] A01. Verify it.", True),
        ("completed", "## Acceptance criteria\n\n- [x] AC 1 done.\n- [ ]\n-     [ ] Example\n\n## After acceptance\n\n- [ ] Later.", False),
        ("completed", "> " * 24 + "- [ ] **AC-01** — Too deep to read.", True),
        ("not planned", "- [ ] **AC-01** — Check it.", False),
    ],
)
def test_issue_close_refuses_unchecked_criteria_only_for_completed(
    reason: str | None, body: str, refused: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a completed close misses a checkbox GitHub shows open, or a duplicate close loses its comment."""
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    document = {"number": 42, "state": "open", "body": body}
    reads, sent = _make_runner(issues={("unit/public", 42): document})

    def runner(argv, **kwargs):
        if argv[:3] == ["gh", "issue", "close"]:
            sent.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return reads(argv, **kwargs)

    fields = {"reason": reason} if reason is not None else {}
    args = {
        "repo": "unit/public", "number": 42, "comment": "Duplicate of #43",
        "cwd": tmp_path, "runner": runner, **fields,
    }
    if refused:
        with pytest.raises(gate.PublishBlocked, match=r"ISSUE_CLOSE_OPEN_CRITERIA|nests deeper"):
            pub.publish("issue-close", **args)
        assert len(sent) == 1
        assert sent[0][:4] == ["gh", "api", "--method", "GET"]
    else:
        assert pub.publish("issue-close", **args).returncode == 0
        assert sent[-1][:4] == ["gh", "issue", "close", "42"]
        assert "--comment=Duplicate of #43" in sent[-1]
        assert f"--reason={reason}" in sent[-1]
        assert len(sent) == (1 if reason == "not planned" else 2)


@pytest.fixture(autouse=True)
def _catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "catalog", lambda: _TEST_CATALOG)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_runner(
    *,
    compare_files: dict[str, list[dict[str, object]]] | None = None,
    pr_files: dict[int, list[dict[str, object]]] | None = None,
    pulls_by_number: dict[int, dict[str, object]] | None = None,
    issues: dict[tuple[str, int], dict[str, object]] | None = None,
    open_prs: list[dict[str, object]] | None = None,
    closed_prs: list[dict[str, object]] | None = None,
    fail_endpoints: dict[str, subprocess.CompletedProcess[str]] | None = None,
):
    sent: list[list[str]] = []
    compare_map = compare_files or {}
    pr_files_map = pr_files or {}
    pulls_map = pulls_by_number or {}
    issue_map = issues or {}
    open_list = list(open_prs or [])
    closed_list = list(closed_prs or [])
    failures = fail_endpoints or {}

    def runner(argv, **_kwargs):
        sent.append(list(argv))
        if argv[:4] == ["gh", "api", "--method", "GET"]:
            endpoint = argv[4]
            for prefix, response in failures.items():
                if prefix in endpoint:
                    return response
            parsed = urlsplit(endpoint)
            path = parsed.path
            query = parse_qs(parsed.query)
            if "/compare/" in path:
                spec = path.split("/compare/", 1)[1]
                rows = compare_map.get(spec, [{"filename": "lu_machinery/example.py", "status": "modified"}])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"files": rows}), "")
            if "/pulls/" in path and path.endswith("/files"):
                num = int(path.split("/pulls/", 1)[1].split("/", 1)[0])
                rows = pr_files_map.get(num, [{"filename": "lu_machinery/example.py", "status": "modified"}])
                return subprocess.CompletedProcess(argv, 0, json.dumps([rows]), "")
            if "/pulls/" in path:
                num = int(path.split("/pulls/", 1)[1])
                if num in pulls_map:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(pulls_map[num]), "")
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 404 Not Found")
            if path.endswith("/pulls"):
                state = query.get("state", ["open"])[0]
                if state == "open":
                    return subprocess.CompletedProcess(argv, 0, json.dumps([open_list]), "")
                page = int(query.get("page", ["1"])[0])
                per_page = int(query.get("per_page", ["100"])[0])
                start = (page - 1) * per_page
                return subprocess.CompletedProcess(argv, 0, json.dumps(closed_list[start : start + per_page]), "")
            if "/issues/" in path:
                repo_slug = path.removeprefix("repos/").split("/issues/", 1)[0].lower()
                num = int(path.split("/issues/", 1)[1])
                if (repo_slug, num) in issue_map:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(issue_map[(repo_slug, num)]), "")
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 404 Not Found")
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(argv, 0, "https://github.com/unit/public/pull/500\n", "")
        if argv[:3] == ["gh", "pr", "edit"]:
            return subprocess.CompletedProcess(argv, 0, "https://github.com/unit/public/pull/500\n", "")
        if argv[:4] == ["gh", "api", "--method", "PATCH"] and "/issues/" in argv[4]:
            payload = json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"number": 500, "milestone": {"number": payload["milestone"]}}), "",
            )
        raise AssertionError(f"unexpected argv: {argv!r}")

    return runner, sent


@pytest.mark.usefixtures("configured_roots")
def test_pr_create_and_edit_refuse_missing_or_invalid_issue_link_on_non_trivial_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: non-Trivial pr-create or pr-edit succeeds without an open linked issue (or with closed/404/PR/quoted refs)."""
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    monkeypatch.setattr(pub, "_utc_now", lambda: _NOW)

    issues = {
        ("unit/public", 42): {
            "number": 42,
            "state": "open",
            "milestone": {"number": 13, "title": "v0.11.0", "state": "open"},
        },
        ("unit/public", 43): {"number": 43, "state": "closed"},
        ("unit/public", 44): {"number": 44, "state": "open", "pull_request": {"url": "https://api.github.com/x"}},
        ("unit/public", 99): {"number": 99, "state": "closed"},
        ("other/repo", 55): {"number": 55, "state": "open"},
    }
    compare_files = {
        "main...feat%2Ftrivial": [{"filename": "README.md", "status": "modified"}],
        "main...feat%2Fcode": [{"filename": "lu_machinery/example.py", "status": "modified"}],
        "main...feat%2Fhuge": [{"filename": f"README-{i}.md", "status": "modified"} for i in range(300)],
    }
    pr_files = {
        70: [{"filename": "lu_machinery/example.py", "status": "modified"}],
        71: [{"filename": "README.md", "status": "modified"}],
    }
    pulls_by_number = {
        70: {"number": 70, "state": "closed", "merged_at": _iso(_NOW - timedelta(hours=1)), "body": "Closes #43\n"},
    }
    runner, sent = _make_runner(
        compare_files=compare_files, pr_files=pr_files, pulls_by_number=pulls_by_number, issues=issues,
    )

    # 1. Trivial PR without any issue link passes.
    res = pub.publish(
        "pr-create", repo="unit/public", title="docs: fix typo", body="No issue link",
        base="main", head="feat/trivial", runner=runner, cwd=tmp_path, capture_output=True, text=True,
    )
    assert res.returncode == 0

    # 2. Non-Trivial PR without link, with quoted/commented link, closed issue, 404, or PR ref is refused before create.
    for head, body in (
        ("feat/code", "No issue link here"),
        ("feat/code", "<!-- Closes #42 -->\n```md\nFixes #42\n```\n`Refs #42`"),
        # Every CommonMark/GFM code form hides its link: tilde fence, unclosed fence, a shorter closing
        # fence that does not close, space- and tab-indented blocks (also inside a list), a fence inside a
        # blockquote, a double-backtick span holding a backtick, and inline or block HTML code.
        ("feat/code", "~~~\nCloses #42\n~~~\n"),
        ("feat/code", "```\nCloses #42\n"),
        ("feat/code", "````\nx\n```\nCloses #42\n````\n"),
        ("feat/code", "Intro\n\n    Closes #42\n"),
        ("feat/code", "Intro\n\n\tCloses #42\n"),
        ("feat/code", "- item\n\n      Closes #42\n"),
        ("feat/code", "> ```\n> Closes #42\n> ```\n"),
        ("feat/code", "Example ``Closes ` #42`` here"),
        ("feat/code", "See <code>Closes #42</code>"),
        ("feat/code", "<pre>\nCloses #42\n</pre>\n"),
        # Text around a dropped span never joins into a reference the raw body lacks, and an escaped or
        # character-reference hash is not a reference: each body below would read as "Closes #42" if joined.
        ("feat/code", "Closes #4`2`"),
        ("feat/code", "Closes <!-- hidden --> #42"),
        ("feat/code", "Closes \\#42"),
        ("feat/code", "Closes &#35;42"),
        ("feat/code", "Closes\n\n```\ncode\n```\n\n#42"),
        ("feat/code", "Closes #43"),
        ("feat/code", "Refs #99999"),
        ("feat/code", "Refs #44"),
        ("feat/huge", "300 files cannot be proved Trivial without an issue link"),
    ):
        sent.clear()
        with pytest.raises(gate.PublishBlocked, match="PR_ISSUE_LINK_REQUIRED"):
            pub.publish(
                "pr-create", repo="unit/public", title="feat: work", body=body,
                base="main", head=head, runner=runner, cwd=tmp_path, capture_output=True, text=True,
            )
        assert all(call[:3] != ["gh", "pr", "create"] for call in sent), (head, body, sent)

    # 3. Non-Trivial PR with open issue (same-repo closing, same-repo Refs, or cross-repo Refs) passes and caches issue read.
    sent.clear()
    res = pub.publish(
        "pr-create", repo="unit/public", title="feat: linked", body="Closes #42\n",
        base="main", head="feat/code", runner=runner, cwd=tmp_path, capture_output=True, text=True,
    )
    assert res.returncode == 0
    issue_gets = [call for call in sent if call[:4] == ["gh", "api", "--method", "GET"] and "/issues/42" in call[4]]
    assert len(issue_gets) == 1, f"expected cached single issue GET, got {issue_gets!r}"

    # Prose after a closing fence longer than the opening fence is outside the code block and counts.
    # Emphasis is not a gap: "Closes **#42**" is a reference.
    for body in ("Refs #42\n", "Refs other/repo#55\n", "```\nexample\n`````\nCloses #42\n", "Closes **#42**\n"):
        res = pub.publish(
            "pr-create", repo="unit/public", title=f"feat: {body.strip()}", body=body,
            base="main", head="feat/code", runner=runner, cwd=tmp_path, capture_output=True, text=True,
        )
        assert res.returncode == 0

    # 4. pr-edit removing the issue link on a non-Trivial PR is refused; Trivial PR and merged PR keeping its closed issue pass.
    sent.clear()
    with pytest.raises(gate.PublishBlocked, match="PR_ISSUE_LINK_REQUIRED"):
        pub.publish(
            "pr-edit", repo="unit/public", number=70, body="Removed the issue link",
            runner=runner, cwd=tmp_path, capture_output=True, text=True,
        )
    assert all(call[:3] != ["gh", "pr", "edit"] for call in sent)

    # Unrelated closed issue #99 is still refused on merged PR #70.
    with pytest.raises(gate.PublishBlocked, match="PR_ISSUE_LINK_REQUIRED"):
        pub.publish(
            "pr-edit", repo="unit/public", number=70, body="Closes #99\n",
            runner=runner, cwd=tmp_path, capture_output=True, text=True,
        )

    # Merged PR #70 keeping its own closed issue #43 passes; Trivial PR #71 without link passes.
    assert pub.publish(
        "pr-edit", repo="unit/public", number=70, body="Updated summary.\n\nCloses #43\n",
        runner=runner, cwd=tmp_path, capture_output=True, text=True,
    ).returncode == 0
    assert pub.publish(
        "pr-edit", repo="unit/public", number=71, body="Plain README edit",
        runner=runner, cwd=tmp_path, capture_output=True, text=True,
    ).returncode == 0


@pytest.mark.usefixtures("configured_roots")
def test_publisher_requires_a_visible_card_to_create_or_edit_an_unlinked_low_pr(tmp_path, monkeypatch):
    """Defect class: the issue-link gate blocks real Low cards or accepts placeholders and higher-tier cards."""
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    low = [{"filename": "docs/guide.md", "status": "modified"}]
    higher = [{"filename": "lu_machinery/example.py", "status": "modified"}]
    runner, sent = _make_runner(
        compare_files={"main...feat%2Flow": low, "main...feat%2Fcode": higher},
        pr_files={70: low, 71: higher},
    )
    card = "## Card\n\nCorrect the command example.\n\n- [ ] AC-01: The command runs as documented.\n"
    for verb, low_fields, higher_fields in (
        ("pr-create", {"head": "feat/low"}, {"head": "feat/code"}),
        ("pr-edit", {"number": 70}, {"number": 71}),
    ):
        common = {"title": "docs: correct command"}
        if verb == "pr-create":
            common["base"] = "main"
        sent.clear()
        result = pub.publish(
            verb, repo="unit/public", body=card, runner=runner, cwd=tmp_path,
            capture_output=True, text=True, **common, **low_fields,
        )
        assert result.returncode == 0
        assert any(call[:3] == ["gh", "pr", verb.removeprefix("pr-")] for call in sent)
        assert not any("/issues/" in arg for call in sent for arg in call)

        for fields, body in (
            (low_fields, "No card"),
            (low_fields, "## Card\n\n## Verification\n\n- [ ] AC-01: unrelated criterion."),
            (low_fields, "## Card\n\n### Outcome\n\n### Acceptance criteria"),
            (low_fields, "## Card\n\n\u200b\ufeff\u2800"),
            (low_fields, f"```md\n{card}```"),
            (low_fields, f"<!--\n{card}-->"),
            (low_fields, f"Example <kbd>\n\n{card}"),
            (higher_fields, card),
        ):
            sent.clear()
            with pytest.raises(gate.PublishBlocked, match="PR_ISSUE_LINK_REQUIRED"):
                pub.publish(verb, repo="unit/public", body=body, runner=runner, cwd=tmp_path, **common, **fields)
            assert not any(call[:3] == ["gh", "pr", verb.removeprefix("pr-")] for call in sent)


def test_pr_create_refuses_duplicate_pr_by_linked_issue_without_supersedes_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: pr-create opens a second PR for an issue already claimed by an open or recent unmerged-closed PR."""
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    monkeypatch.setattr(pub, "_utc_now", lambda: _NOW)

    issues = {
        ("unit/public", 100): {"number": 100, "state": "open"},
        ("unit/public", 101): {"number": 101, "state": "open"},
        ("unit/public", 102): {"number": 102, "state": "open"},
        ("unit/public", 103): {"number": 103, "state": "open"},
        ("unit/public", 104): {"number": 104, "state": "open"},
    }
    open_prs = [
        {"number": 10, "state": "open", "title": "feat: first attempt", "body": "Closes #100\n", "updated_at": _iso(_NOW - timedelta(days=30))},
    ]
    closed_prs = [
        # Closed unmerged 3 days ago with a closing claim -> conflict on #101.
        {
            "number": 11, "state": "closed", "merged_at": None,
            "closed_at": _iso(_NOW - timedelta(days=3)), "updated_at": _iso(_NOW - timedelta(days=3)),
            "title": "feat: abandoned attempt", "body": "Fixes #101\n",
        },
        # Closed unmerged 1 day ago with non-closing Refs (shared tracking/epic issue) -> NOT a conflict on #104.
        {
            "number": 14, "state": "closed", "merged_at": None,
            "closed_at": _iso(_NOW - timedelta(days=1)), "updated_at": _iso(_NOW - timedelta(days=1)),
            "title": "chore(deps): adopt lu-machinery 0.1.87", "body": "Refs #104\n",
        },
        # Merged 2 days ago -> NOT a conflict on #102.
        {
            "number": 12, "state": "closed", "merged_at": _iso(_NOW - timedelta(days=2)),
            "closed_at": _iso(_NOW - timedelta(days=2)), "updated_at": _iso(_NOW - timedelta(days=2)),
            "title": "feat: part 1", "body": "Closes #102\n",
        },
        # Closed unmerged 15 days ago (outside 14-day window) -> NOT a conflict on #103.
        {
            "number": 13, "state": "closed", "merged_at": None,
            "closed_at": _iso(_NOW - timedelta(days=15)), "updated_at": _iso(_NOW - timedelta(days=15)),
            "title": "feat: old closed", "body": "Closes #103\n",
        },
    ]
    runner, sent = _make_runner(issues=issues, open_prs=open_prs, closed_prs=closed_prs)

    # 1. Duplicate against open PR #10 (via closing or Refs keyword) and recent closed-unmerged PR #11 refuse and list the PR.
    for body, expected_pr in (("Fixes #100\n", "#10"), ("Refs #100\n", "#10"), ("Closes #101\n", "#11")):
        sent.clear()
        with pytest.raises(gate.PublishBlocked, match=rf"PR_DUPLICATE_REFUSED.*{expected_pr}"):
            pub.publish(
                "pr-create", repo="unit/public", title="feat: distinct title", body=body,
                base="main", head="feat/new", runner=runner, cwd=tmp_path, capture_output=True, text=True,
            )
        assert all(call[:3] != ["gh", "pr", "create"] for call in sent)

    # 2. Incomplete overrides (missing reason, short/invisible-char reason, wrong PR number, or code-fenced) still refuse.
    for bad_override in (
        "Closes #100\nSupersedes #10\n",
        "Closes #100\nSupersedes #10\nReplacement reason: too short\n",
        "Closes #100\nSupersedes #10\nReplacement reason: " + "\u200b" * 25 + "\n",
        "Closes #100\nSupersedes #999\nReplacement reason: Citing an unrelated PR number must not pass.\n",
        "Closes #100\n```md\nSupersedes #10\nReplacement reason: Hidden inside a fenced code block.\n```\n",
        "Closes #100\n\n    Supersedes #10\n    Replacement reason: Hidden inside an indented code block.\n",
        "Closes #100\nSuper`x`sedes #10\nReplacement rea`x`son: Split by code spans must not pass the check.\n",
    ):
        with pytest.raises(gate.PublishBlocked, match="PR_DUPLICATE_REFUSED"):
            pub.publish(
                "pr-create", repo="unit/public", title="feat: distinct title", body=bad_override,
                base="main", head="feat/new", runner=runner, cwd=tmp_path, capture_output=True, text=True,
            )

    # 3. Valid Supersedes #N + Replacement reason (>= 20 visible chars), shared non-closing Refs (#14), merged PR #12, and >14d closed PR #13 all pass.
    for body in (
        "Closes #100\nSupersedes #10\nReplacement reason: Prior PR #10 hit the review cap; CTO approved a fresh branch.\n",
        "Closes #101\nSupersedes #11\nReplacement reason: Prior PR #11 was closed unmerged after base refactor.\n",
        "Refs #104\n",
        "Closes #102\n",
        "Closes #103\n",
    ):
        res = pub.publish(
            "pr-create", repo="unit/public", title="feat: distinct title", body=body,
            base="main", head="feat/new", runner=runner, cwd=tmp_path, capture_output=True, text=True,
        )
        assert res.returncode == 0


def test_pr_create_refuses_duplicate_pr_by_normalized_title_without_replacement_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: pr-create allows same-title replacement chains (including case/whitespace variants) or fails open on unreadable APIs."""
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    monkeypatch.setattr(pub, "_utc_now", lambda: _NOW)

    issues = {("unit/public", 200): {"number": 200, "state": "open"}}
    closed_prs = [
        {
            "number": 20, "state": "closed", "merged_at": None,
            "closed_at": _iso(_NOW - timedelta(days=1)), "updated_at": _iso(_NOW - timedelta(days=1)),
            "title": "fix(api): publish lease digest", "body": "Closes #999\n",
        },
    ]
    runner, sent = _make_runner(issues=issues, open_prs=[], closed_prs=closed_prs)

    # 1. Normalized title collision (uppercase, extra whitespace, zero-width char, trailing period) refuses and names #20.
    sent.clear()
    with pytest.raises(gate.PublishBlocked, match=r"PR_DUPLICATE_REFUSED.*#20.*same title"):
        pub.publish(
            "pr-create", repo="unit/public", title="  FIX(API):  publish\u200b lease   digest.  ",
            body="Closes #200\n", base="main", head="feat/title",
            runner=runner, cwd=tmp_path, capture_output=True, text=True,
        )
    assert all(call[:3] != ["gh", "pr", "create"] for call in sent)

    # 2. Same title WITH Supersedes #20 and valid Replacement reason passes.
    res = pub.publish(
        "pr-create", repo="unit/public", title="fix(api): publish lease digest",
        body="Closes #200\nSupersedes #20\nReplacement reason: Prior PR #20 diverged after merge-queue rewrite.\n",
        base="main", head="feat/title", runner=runner, cwd=tmp_path, capture_output=True, text=True,
    )
    assert res.returncode == 0

    # 3. Unreadable compare/pulls fails closed; rate-limited compare propagates exit 75 without creating a PR.
    bad_compare, _ = _make_runner(
        fail_endpoints={"/compare/": subprocess.CompletedProcess([], 1, "", "HTTP 500 Internal Server Error")},
    )
    with pytest.raises(gate.PublishBlocked, match="PR_TIER_UNVERIFIABLE"):
        pub.publish(
            "pr-create", repo="unit/public", title="feat: err", body="Closes #200\n",
            base="main", head="feat/err", runner=bad_compare, cwd=tmp_path, capture_output=True, text=True,
        )

    bad_pulls, _ = _make_runner(
        issues=issues,
        fail_endpoints={"/pulls?state=open": subprocess.CompletedProcess([], 1, "", "HTTP 500 Internal Server Error")},
    )
    with pytest.raises(gate.PublishBlocked, match="PR_DUPLICATE_UNVERIFIABLE"):
        pub.publish(
            "pr-create", repo="unit/public", title="feat: err2", body="Closes #200\n",
            base="main", head="feat/err2", runner=bad_pulls, cwd=tmp_path, capture_output=True, text=True,
        )

    rl_body = json.dumps({"error": "github_rate_limited", "reset_at": "2099-01-01T00:00:00Z", "reason": "secondary"})
    rl_runner, rl_sent = _make_runner(
        fail_endpoints={"/compare/": subprocess.CompletedProcess([], 75, "", rl_body)},
    )
    rl_res = pub.publish(
        "pr-create", repo="unit/public", title="feat: rl", body="Closes #200\n",
        base="main", head="feat/rl", runner=rl_runner, cwd=tmp_path, capture_output=True, text=True,
    )
    assert rl_res.returncode == 75
    assert github_client.refusal_of(rl_res) is not None
    assert all(call[:3] != ["gh", "pr", "create"] for call in rl_sent)
