"""Defect-class tests for publisher PR and issue creation, editing and close guards."""

from __future__ import annotations

import json
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from lu_machinery.common import github_client
from lu_machinery.dispatcher import checks
from lu_machinery.opsec import prepublish as gate
from lu_machinery.orchestration import issue_stream_audit, task_closeout, task_lifecycle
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
    timelines: dict[tuple[str, int], list[dict[str, object]]] | None = None,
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
            if path.endswith("/timeline"):
                repo_slug, num_text = path.removeprefix("repos/").removesuffix("/timeline").split("/issues/", 1)
                events = (timelines or {}).get((repo_slug.lower(), int(num_text)), [])
                # One event per page: the gate must read past the first page.
                return subprocess.CompletedProcess(argv, 0, json.dumps([[event] for event in events] or [[]]), "")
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


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
def test_issue_create_wrong_stream_parent(tmp_path, monkeypatch, capsys):
    """The publisher must link to the newest open root with capacity in the right stream."""
    registry = tmp_path / "issue_streams.yaml"
    registry.write_text(
        "streams:\n  epics: {epics: [99]}\n  sibling: {epics: [90]}\n"
        "repos:\n  tracker:\n    streams:\n      epics: {epics: [18, 19, 20]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(issue_stream_audit, "REGISTRY_PATH", registry)
    monkeypatch.setattr(gate, "catalog", lambda: {
        **_TEST_CATALOG,
        "tracker": {"github": "unit/tracker", "role": "public-labs"},
        "sibling": {"github": "unit/sibling", "role": "public-labs"},
    })
    issues = {
        (repo, number): {
            "number": number, "state": state, "node_id": f"NODE_{number}",
            "html_url": f"https://github.com/{repo}/issues/{number}", "sub_issues_summary": {"total": total},
        }
        for repo, number, state, total in [
            ("unit/tracker", 20, "closed", 3), ("unit/tracker", 19, "open", 100),
            ("unit/tracker", 18, "open", 99), ("unit/public", 90, "open", 2),
            ("unit/tracker", 21, "open", 0),
        ]
    }
    reads, sent = _make_runner(issues=issues)
    links = []

    def runner(argv, **kwargs):
        if argv[:3] == ["gh", "issue", "create"]:
            sent.append(argv)
            return subprocess.CompletedProcess(argv, 0, "https://github.com/unit/tracker/issues/21\n", "")
        if argv[:5] == ["gh", "api", "--method", "POST", "graphql"]:
            links.append(json.loads(Path(argv[argv.index("--input") + 1]).read_text())["variables"])
            return subprocess.CompletedProcess(argv, 0, '{"data":{"addSubIssue":{"issue":{"number":18}}}}', "")
        return reads(argv, **kwargs)

    args = [
        "issue-create", "--title", "Track work", "--milestone", "v1",
        "--body", "## Outcome\n\n- [ ] **AC-01** — Verify it.",
    ]
    for repo, parent in [("unit/tracker", "unit/tracker#18"), ("unit/sibling", "unit/public#90"), ("other/repo", None)]:
        sent.clear()
        assert pub.main([*args, "--repo", repo, "--dry-run"], runner=runner) == 0
        result = capsys.readouterr()
        assert json.loads(result.out) == {"repository": repo, "parent": parent}
        assert result.err.count("Add a stream entry to issue_streams.yaml") == (parent is None)
        assert all(argv[1:4] == ["api", "--method", "GET"] for argv in sent)
    assert pub.main([*args, "--repo", "unit/public", "--dry-run"], runner=runner) == 2
    assert "PARENT_AMBIGUOUS" in capsys.readouterr().err
    assert pub.main([*args, "--repo", "unit/tracker"], runner=runner) == 0
    assert links == [{"p": "NODE_18", "c": "NODE_21"}]
    del issues[("unit/tracker", 19)]["sub_issues_summary"]
    sent.clear()
    assert pub.main([*args, "--repo", "unit/tracker"], runner=runner) == 2
    assert "PARENT_UNVERIFIABLE" in capsys.readouterr().err
    assert [urlsplit(argv[4]).path for argv in sent] == ["repos/unit/tracker/issues/20", "repos/unit/tracker/issues/19"]


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
def test_issue_create_full_parent_rolls_over_to_newest_open_overflow_epic_and_fails_closed_when_full(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: issue-create under a parent at the 100 sub-issue cap fails to link instead of rolling over to the newest open overflow epic of the same stream (#2984 AC-03)."""
    registry = tmp_path / "issue_streams.yaml"
    registry.write_text(
        "streams:\n  epics: {epics: [99]}\n"
        "repos:\n  tracker:\n    streams:\n      epics: {epics: [1532, 2631, 2862, 2870, 2900, 2950]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(issue_stream_audit, "REGISTRY_PATH", registry)
    monkeypatch.setattr(gate, "catalog", lambda: {
        **_TEST_CATALOG,
        "tracker": {"github": "unit/tracker", "role": "public-labs"},
    })
    issues = {
        ("unit/tracker", number): {
            "number": number,
            "state": state,
            "title": title,
            "node_id": f"NODE_{number}",
            "html_url": f"https://github.com/unit/tracker/issues/{number}",
            "sub_issues_summary": {"total": total},
        }
        for number, state, total, title in [
            (1532, "open", 100, "[EPIC][epics] Stabilize first: machinery side"),
            (2631, "open", 100, "[EPIC][epics] Stabilize first: machinery side (overflow 5)"),
            (2862, "open", 42, "[EPIC][epics] Stabilize first: machinery side (overflow 6)"),
            (2870, "open", 100, "[EPIC][epics] Stabilize first: machinery side (overflow 7)"),
            (2900, "closed", 5, "[EPIC][epics] Stabilize first: machinery side (overflow 8)"),
            (2950, "open", 0, "[EPIC][epics] A separate program of the same stream"),
            (2981, "open", 0, "New child task"),
        ]
    }
    reads, sent = _make_runner(issues=issues)
    links = []

    def runner(argv, **kwargs):
        if argv[:3] == ["gh", "issue", "create"]:
            sent.append(argv)
            return subprocess.CompletedProcess(argv, 0, "https://github.com/unit/tracker/issues/2981\n", "")
        if argv[:5] == ["gh", "api", "--method", "POST", "graphql"]:
            links.append(json.loads(Path(argv[argv.index("--input") + 1]).read_text())["variables"])
            return subprocess.CompletedProcess(argv, 0, '{"data":{"addSubIssue":{"issue":{"number":2862}}}}', "")
        return reads(argv, **kwargs)

    base_args = [
        "issue-create", "--repo", "unit/tracker", "--parent", "2631", "--milestone", "Stabilize",
        "--title", "Track work", "--body", "## Outcome\n\n- [ ] **AC-01** — Verify it.",
    ]
    assert pub.main([*base_args, "--dry-run"], runner=runner) == 0
    dry = capsys.readouterr()
    assert json.loads(dry.out) == {
        "repository": "unit/tracker",
        "parent": "unit/tracker#2862",
        "rolled_over_from": "unit/tracker#2631",
    }
    assert "PARENT_OVERFLOW" in dry.err and "unit/tracker#2862" in dry.err

    sent.clear()
    assert pub.main(base_args, runner=runner) == 0
    live = capsys.readouterr()
    assert live.out.strip() == "https://github.com/unit/tracker/issues/2981"
    assert "PARENT_OVERFLOW" in live.err and "unit/tracker#2862" in live.err
    assert links == [{"p": "NODE_2862", "c": "NODE_2981"}]

    # A parent without a readable count could be full, so nothing is created under it (review of #3281).
    summary = issues[("unit/tracker", 2631)].pop("sub_issues_summary")
    sent.clear()
    links.clear()
    for unreadable in ({}, {"sub_issues_summary": None}, {"sub_issues_summary": {}}):
        issues[("unit/tracker", 2631)].update(unreadable)
        assert pub.main(base_args, runner=runner) == 2
        assert "PARENT_UNVERIFIABLE" in capsys.readouterr().err
    assert not any(argv[:3] == ["gh", "issue", "create"] for argv in sent) and links == []
    issues[("unit/tracker", 2631)]["sub_issues_summary"] = summary

    # Fail closed when no open overflow epic in the same stream has capacity: #2950 has space but is no overflow epic.
    issues[("unit/tracker", 2862)]["sub_issues_summary"]["total"] = 100
    sent.clear()
    links.clear()
    assert pub.main(base_args, runner=runner) == 2
    assert "PARENT_UNAVAILABLE" in capsys.readouterr().err
    assert not any(argv[:3] == ["gh", "issue", "create"] for argv in sent)
    assert links == []


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
def test_issue_create_full_parent_rolls_over_with_stream_alias_tag_and_rejects_foreign_stream_tag(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: overflow rollover rejects a registered overflow epic whose [EPIC][<tag>] uses a stream alias (e.g. atlas for atlas-practice), or accepts a foreign-stream [EPIC][other-stream] candidate (#2984 F2)."""
    registry = tmp_path / "issue_streams.yaml"
    registry.write_text(
        "streams:\n"
        "  atlas-practice: {epics: [4387, 12166, 12999]}\n"
        "  devops: {epics: [5703]}\n"
        "  custom-stream: {epics: [100, 200, 300]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(issue_stream_audit, "REGISTRY_PATH", registry)
    issues = {
        ("unit/public", number): {
            "number": number,
            "state": "open",
            "title": title,
            "node_id": f"NODE_{number}",
            "html_url": f"https://github.com/unit/public/issues/{number}",
            "sub_issues_summary": {"total": total},
        }
        for number, total, title in [
            (4387, 100, "[EPIC][atlas] Word Atlas + Practice Hub — umbrella drive board"),
            (12166, 12, "[EPIC][atlas] Atlas program 2: nested epic for the atlas-practice stream (#4387 is at the 100 sub-issue limit)"),
            (12999, 3, "[EPIC][other-stream] Misregistered foreign stream epic (overflow 2)"),
            (100, 100, "[EPIC][custom] Custom work"),
            (200, 5, "[EPIC][custom] Custom work (overflow 2)"),
            (300, 5, "[EPIC][custom] Custom program (overflow 3)"),
        ]
    }
    reads, sent = _make_runner(issues=issues)

    base_args = [
        "issue-create", "--repo", "unit/public", "--parent", "4387", "--milestone", "Stabilize",
        "--title", "Track atlas work", "--body", "## Outcome\n\n- [ ] **AC-01** — Verify it.", "--dry-run",
    ]
    assert pub.main(base_args, runner=reads) == 0
    dry = capsys.readouterr()
    assert json.loads(dry.out) == {
        "repository": "unit/public",
        "parent": "unit/public#12166",
        "rolled_over_from": "unit/public#4387",
    }
    assert "PARENT_OVERFLOW" in dry.err and "unit/public#12166" in dry.err

    # When #12166 is also full, foreign-stream #12999 must still be rejected (both unregistered and registered foreign tags).
    issues[("unit/public", 12166)]["sub_issues_summary"]["total"] = 100
    assert pub.main(base_args, runner=reads) == 2
    assert "PARENT_UNAVAILABLE" in capsys.readouterr().err

    for foreign in (
        "[EPIC][devops] DevOps epic accidentally listed under atlas-practice (overflow 2)",
        "[EPIC][atlas] Program 3: nested epic for the devops stream (#5703 is at the 100 sub-issue limit)",
        None,
    ):
        issues[("unit/public", 12999)]["title"] = foreign
        assert pub.main(base_args, runner=reads) == 2
        assert "PARENT_UNAVAILABLE" in capsys.readouterr().err

    # A non-foreign tag carried by the full parent itself also rolls over within that stream, to the newest overflow epic.
    custom_args = [
        "issue-create", "--repo", "unit/public", "--parent", "100", "--milestone", "Stabilize",
        "--title", "Track custom work", "--body", "## Outcome\n\n- [ ] **AC-01** — Verify it.", "--dry-run",
    ]
    assert pub.main(custom_args, runner=reads) == 0
    custom_dry = capsys.readouterr()
    assert json.loads(custom_dry.out) == {
        "repository": "unit/public",
        "parent": "unit/public#300",
        "rolled_over_from": "unit/public#100",
    }
    assert not any(argv[:3] == ["gh", "issue", "create"] for argv in sent)


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
@pytest.mark.parametrize("milestone_flags", [
    [],
    ["--milestone", ""],
    ["--milestone", "   "],
    ["--milestone", "line1\nline2"],
    ["--epic"],
    ["--dry-run"],
])
def test_issue_create_refuses_missing_or_blank_milestone_before_transport(
    tmp_path, monkeypatch, capsys, milestone_flags,
):
    """Defect class: issue-create opens an issue without a valid milestone (violating owner rule #2997 / #2984 AC-03b)."""
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.setattr(gate, "catalog", lambda: _TEST_CATALOG)
    registry = tmp_path / "issue_streams.yaml"
    registry.write_text("streams:\n  epics: {epics: [42]}\n", encoding="utf-8")
    monkeypatch.setattr(issue_stream_audit, "REGISTRY_PATH", registry)
    calls = []

    def forbid(argv, **_kwargs):
        calls.append(argv)
        raise AssertionError(f"unexpected transport call: {argv}")

    title = "[EPIC][epics] Coordination" if "--epic" in milestone_flags else "Track work"
    parent_flags = [] if "--epic" in milestone_flags else ["--parent", "42"]
    assert pub.main(
        ["issue-create", "--repo", "unit/public", "--title", title, "--body", "Body", *parent_flags, *milestone_flags],
        runner=forbid,
    ) == 2
    assert "MILESTONE_REQUIRED" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("criteria", [
    "", "\n## Acceptance criteria\n\nProse only.", "\n```markdown\n- [ ] **AC-01** — Example.\n```",
    "\n- A bullet.\u2028- [ ] **AC-01** — Same Markdown line.",
])
def test_issue_create_refuses_cards_without_visible_stable_criteria(criteria, tmp_path):
    runner, sent = _make_runner()
    with pytest.raises(gate.PublishBlocked, match="ACCEPTANCE_CRITERIA_REFUSED"):
        pub.publish("issue-create", repo="unit/public", title="Track work", parent=42, milestone="v1",
                    body="## Outcome\n\nDeliver the outcome.\n" + criteria, cwd=tmp_path, runner=runner)
    assert not sent


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
@pytest.mark.parametrize("body,entries,kept", [
    ("Body", [], "Body\n\n"),
    ("", [], ""),
    ("Body\n\n## Dependencies\n\n## Notes\nText\n", [], "## Notes\nText\n"),
    ("Body\n\n## Dependencies", [], "Body\n\n"),
    ("Body\r\n\r\n## Dependencies\r\n\r\n- #12\r\n", ["#12"], "- #12\r\n"),
    ("## Dependencies\nNone. A new file only.\n", [], "None. A new file only.\n"),
    ("Dependencies are pinned in the lock file.", [], "Dependencies are pinned in the lock file.\n\n"),
    ("```text\nDepends on #12\n```", [], "Depends on #12\n```\n\n"),
    ("**No dependencies.** Build on merged #12.", [], "merged #12.\n\n"),
    ("It has no dependencies\n\n#12 is background.", [], "background.\n\n"),
    ("Dependencies are pinned in the lock file. See #12 for background.", [], "See #12 for background.\n\n"),
    ("Body\n\n<!--\nDepends on #12\n-->\n\n## Dependencies\nNone. An example only.\n", [], "Depends on #12\n-->"),
    ("Fix #12: the page lists its dependencies twice.", [], "twice.\n\n"),
    ("Depends on #12\n\n## Dependencies\nNone. It can start now.\n", [], "Depends on #12\n\n"),
    ("Lockfile dependencies follow `<!--`.\n\nThey end at `-->`, see #12.", [], "see #12.\n\n"),
    ("Cards list dependencies after `<!--`. Close with `-->` as in #12.", [], "as in #12.\n\n"),
    ("Dependencies are pinned. <!-- note --> See #12.", [], "See #12.\n\n"),
    ("Dependencies follow <!--\n\n--> as in #12.\n\n<!-- -->", [], "<!-- -->\n\n"),
    ("- [Dependencies](docs/pins.md)\n- #12 is background", [], "background\n\n"),
    ("## Dependencies\n- #12\n---\n```sh\n# note\n```\n## Notes", ["#12", "---", "sh", "# note"], "## Notes"),
])
def test_issue_create_always_writes_the_dependencies_section_dispatch_reads(body, entries, kept, tmp_path, monkeypatch):
    """Defect: a new card has no section, so its first dispatch is refused, or the added section hides a dependency."""
    created = []

    def runner(argv, **_kwargs):
        created.append(Path(argv[argv.index("--body-file") + 1]).read_bytes().decode())
        return subprocess.CompletedProcess(argv, 0, "https://github.com/unit/public/issues/23\n", "")

    monkeypatch.setattr(pub, "_parent_epic_node", lambda *_args, **_kwargs: None)
    pub.publish("issue-create", repo="unit/public", title="Track work", milestone="v1", body=body, cwd=tmp_path, runner=runner)
    card, = created
    assert checks.card_dependencies(card) == entries and card.count("## Dependencies") == 1 and kept in card
    assert ("\n\nNone.\n" in card) is (not entries and "None. " not in body)
    assert checks.with_dependencies(card) == card


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
@pytest.mark.parametrize("example", ["```md\n## Dependencies\n- #12\n```", "~~~\n## Dependencies\n~~~", "<!--\n## Dependencies\n- #12\n-->"])
def test_issue_create_does_not_take_an_example_heading_for_the_section(example):
    """Defect: a heading in a fence or comment counts as the section, so none is written and dispatch reads the example."""
    assert checks.card_dependencies(example) is None
    card = checks.with_dependencies(example)
    assert card == example + "\n\n## Dependencies\n\nNone.\n" and checks.card_dependencies(card) == []
    filled = f"{example}\n\n## Dependencies\n- #13\n"
    assert checks.card_dependencies(filled) == ["#13"] and checks.with_dependencies(filled) == filled


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
@pytest.mark.parametrize("line", ["### Dependencies\n- #12", "**Dependencies:** #12", "- Depends on #12", "Blocked by unit/public#12",
                                  "Dependencies:\n- #12", "Depends on https://github.com/unit/public/issues/12",
                                  "- [ ] Depends on #12", "- [x] **Blocked by** #12", "1. Depends on #12", "| Depends on | #12 |",
                                  "This card depends on the parser work in #12.", "The page is blocked by\n#12.",
                                  "Dependencies are #12 and #13", "Dependencies include #12.",
                                  "Its dependencies, e.g. #12, come first.", "Dependencies include the parser and\n#12.",
                                  "It depends on the parser work\r\nfrom #12.", "Depends on the parser. Tracked in #12.",
                                  "Between `<!--` it depends on #12 and `-->` the text shows.", "<!--\nDepends on #12\n-->",
                                  "Dependencies <!-- keep current -->:\n- #12", "It depends <!-- a\nb --> on #12",
                                  "Write `<!-- x -->`.\n\nDependencies <!-- x -->:\n- #12",
                                  "Write \\<!-- x -->.\n\nDependencies <!-- x -->:\n- #12",
                                  "[a](https://unit.test '<!-- x -->')\n\nDependencies <!-- x -->:\n- #12",
                                  "Depends on [the parser][p].\n\n[p]: https://github.com/unit/public/issues/12",
                                  "Dependencies <!-- a\n\nb -->:\n- #12", "It depends on\n<!-- note -->\n#12.",
                                  "It depends on\n  <!-- a --> <!-- b --> \n#12.", "It depends on\n    <!-- in a paragraph -->\n#12.",
                                  "<details>\nIt depends on\n<!-- note -->\n#12.\n</details>",
                                  "```text\nleft open"])
@pytest.mark.parametrize("section", ["", "\n## Dependencies\n\n## Notes\n"], ids=["no-section", "empty-section"])
def test_issue_create_never_writes_none_over_a_dependency_stated_elsewhere(line, section, tmp_path):
    """Defect: the added section says None while the body names an open dependency, and dispatch starts the work early."""
    runner, sent = _make_runner()
    with pytest.raises(gate.PublishBlocked, match="DEPENDENCIES_REFUSED"):
        pub.publish("issue-create", repo="unit/public", title="Track work", parent=42, milestone="v1",
                    body=f"Body\n\n{line}\n{section}", cwd=tmp_path, runner=runner)
    assert not sent


@pytest.mark.usefixtures("synthetic_opsec")
def test_issue_close_refuses_unreadable_checklist_instead_of_assuming_all_boxes_checked(tmp_path):
    for fields, error in [({}, "ISSUE_CLOSE_UNVERIFIABLE"),
                          ({"body": "> " * 24 + "- [ ] Too deeply nested."}, "ISSUE_CHECKLIST_UNVERIFIABLE")]:
        runner, sent = _make_runner(issues={("unit/public", 42): {"number": 42, "state": "open", **fields}})
        with pytest.raises(gate.PublishBlocked, match=error):
            pub.publish("issue-close", repo="unit/public", number=42, cwd=tmp_path, runner=runner)
        assert len(sent) == 1 and sent[0][1:4] == ["api", "--method", "GET"]


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
@pytest.mark.parametrize("outside", ["## After final acceptance\n\n- Context\n  - [ ] Follow up.",
                                    "## Release criteria\n\n> 1. [ ] Follow up.", ""])
def test_issue_close_lifecycle_sync_cannot_skip_boxes_outside_criteria(outside, tmp_path, monkeypatch):
    """Sync must tick evidenced criteria, and the same close guard must still see other open boxes."""
    body = ("## Operational acceptance\n\n- [ ] **AC-01** — Verify it.\n\n"
            "```markdown\n- [ ] Fenced example.\n```\n\n-     [ ] Indented example.\n- [ ]\n\n" + outside)
    document = {"number": 42, "state": "open", "body": body}
    reads, sent = _make_runner(issues={("unit/public", 42): document})

    def runner(argv, **kwargs):
        if argv[:3] == ["gh", "issue", "edit"]:
            document["body"] = Path(argv[argv.index("--body-file") + 1]).read_text()
        elif argv[:3] == ["gh", "issue", "close"]:
            document["state"] = "closed"
        else:
            return reads(argv, **kwargs)
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(task_closeout, "request_run", lambda request, **kwargs: pub.request_run(request, runner=runner, **kwargs))
    adapter = task_closeout.GhGitHubAdapter(tmp_path)
    with pytest.raises(gate.PublishBlocked, match=r"ISSUE_CLOSE_OPEN_CHECKBOXES.*AC-01"):
        pub.publish("issue-close", repo="unit/public", number=42, runner=runner)

    criterion = {"id": "AC-01", "applicable": True, "required_evidence": ["test"]}
    monkeypatch.setattr(task_lifecycle, "evaluate", lambda *_: {"valid_evidence": {"AC-01": ["test"]}})
    updated, checked = task_closeout.evidenced_issue_body(
        {"ac_snapshot": {"criteria": [criterion]}}, {"github": {"issue": document, "pr": {"state": "OPEN"}}},
    )
    adapter.update_issue_body("unit/public", 42, updated)
    assert checked == ["AC-01"]
    assert "- [x] **AC-01**" in document["body"]
    if outside:
        with pytest.raises(task_lifecycle.LifecycleError, match=r"ISSUE_CLOSE_OPEN_CHECKBOXES.*Follow up") as refused:
            adapter.close_issue("unit/public", 42)
        assert all(text in str(refused.value) for text in ("Tick a box", "named issue", "with a reason", "not planned"))
        assert document["state"] == "open"
        pub.publish("issue-close", repo="unit/public", number=42, reason="not planned", comment="Duplicate of #43", runner=runner)
        assert "--comment=Duplicate of #43" in sent[-1] and "--reason=not planned" in sent[-1]
    else:
        adapter.close_issue("unit/public", 42)
        assert "--reason=completed" in sent[-1]
    assert document["state"] == "closed"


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
    issue_gets = [call for call in sent if call[:4] == ["gh", "api", "--method", "GET"] and "/issues/42?" in call[4]]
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


def _failed_pr(number, title, body, closed_at, *, merged=False, state="closed", repo="unit/public", association="MEMBER"):
    return {
        "event": "cross-referenced",
        "source": {"type": "issue", "issue": {
            "number": number, "title": title, "body": body, "state": state, "closed_at": _iso(closed_at),
            "author_association": association,
            "repository": {"full_name": repo}, "pull_request": {"merged_at": _iso(closed_at) if merged else None},
        }},
    }


def _comment(created_at, body, association="MEMBER"):
    return {"event": "commented", "body": body, "author_association": association, "created_at": _iso(created_at)}


_DIAGNOSIS = f"{pub.RETRY_DIAGNOSIS_MARKER}\nBoth attempts rebuilt every card; the third changes one source only.\n"
_FIRST_CLOSED, _SECOND_CLOSED = _NOW - timedelta(days=40), _NOW - timedelta(days=30)
_TWO_FAILED = [
    _failed_pr(31, "[hold] feat: build the card (attempt 1)", "Refs #300\n", _FIRST_CLOSED),
    _failed_pr(32, "feat: build the card (retry 2)", "Closes #300\n", _SECOND_CLOSED),
]


def _open_pr(
    tmp_path, monkeypatch, timeline, *, title="feat: build the card", body="Refs #300\n", catalog=None, **kwargs,
):
    """Run pr-create against *timeline* of issue #300; a refusal must create nothing."""
    monkeypatch.setattr(gate, "check_texts", lambda *_a, **_kw: None)
    monkeypatch.setattr(pub, "_utc_now", lambda: _NOW)
    if catalog is not None:
        monkeypatch.setattr(gate, "catalog", lambda: catalog)
    runner, sent = _make_runner(
        issues={("unit/public", 300): {"number": 300, "state": "open"}},
        timelines={("unit/public", 300): timeline}, **kwargs,
    )
    try:
        pub.publish(
            "pr-create", repo="unit/public", title=title, body=body, base="main", head="feat/three",
            runner=runner, cwd=tmp_path, capture_output=True, text=True,
        )
    except gate.PublishBlocked:
        assert all(call[:3] != ["gh", "pr", "create"] for call in sent)
        raise
    assert any(call[:3] == ["gh", "pr", "create"] for call in sent)


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param([], id="no-diagnosis"),
        pytest.param([_comment(_SECOND_CLOSED - timedelta(days=1), _DIAGNOSIS)], id="before-second-closure"),
        pytest.param([_comment(_SECOND_CLOSED, _DIAGNOSIS)], id="at-second-closure"),
        pytest.param([_comment(_NOW, _DIAGNOSIS, "NONE")], id="untrusted-author"),
        pytest.param([_comment(_NOW, pub.RETRY_DIAGNOSIS_MARKER + "\n")], id="marker-without-text"),
        pytest.param([_comment(_NOW, f"pr-create asks for `{pub.RETRY_DIAGNOSIS_MARKER}` here")], id="marker-quoted"),
    ],
)
def test_pr_create_refuses_third_pr_after_two_closed_unmerged_without_diagnosis(tmp_path, monkeypatch, extra) -> None:
    """Defect class: retry counters disguise two failed attempts at the same deliverable."""
    with pytest.raises(gate.PublishBlocked, match="PR_RETRY_REFUSED") as refused:
        _open_pr(tmp_path, monkeypatch, [*_TWO_FAILED, *extra])
    for named in ("#31", "#32", "#300", pub.RETRY_DIAGNOSIS_MARKER):
        assert named in str(refused.value)


def test_pr_create_allows_one_old_same_title_failure(tmp_path, monkeypatch) -> None:
    """Defect class: one old failure triggers the diagnosis gate before two attempts have failed."""
    _open_pr(tmp_path, monkeypatch, [
        _failed_pr(31, "  Feat: build the card. ", "Refs #300\n", _FIRST_CLOSED),
    ])


def test_pr_create_requires_a_fresh_diagnosis_on_the_fifth_attempt(tmp_path, monkeypatch) -> None:
    """Defect class: a diagnosis of the first pair also clears the next two failed attempts."""
    third = _failed_pr(33, "feat: build the card (attempt 3)", "Refs #300\n", _NOW - timedelta(days=20))
    fourth = _failed_pr(34, "feat: build the card (attempt 4)", "Refs #300\n", _NOW - timedelta(days=10))
    diagnosed_between = [*_TWO_FAILED, _comment(_NOW - timedelta(days=25), _DIAGNOSIS), third]
    _open_pr(tmp_path, monkeypatch, diagnosed_between, title="feat: build the card (attempt 4)")

    before_fifth = [fourth, *diagnosed_between]
    with pytest.raises(gate.PublishBlocked, match=r"PR_RETRY_REFUSED.*#33.*#34"):
        _open_pr(tmp_path, monkeypatch, before_fifth, title="feat: build the card (attempt 5)")
    _open_pr(tmp_path, monkeypatch, [
        *before_fifth, _comment(_NOW, _DIAGNOSIS),
    ], title="feat: build the card (attempt 5)")


@pytest.mark.parametrize("title", ["docs(bio): source pack for Olha", "docs(a1): source pack for unit 2"])
def test_pr_create_keeps_other_deliverables_on_the_same_ticket_separate(tmp_path, monkeypatch, title) -> None:
    """Defect class: two failed attempts at another life or lesson unit block work on the same epic."""
    other_title = {
        "docs(bio): source pack for Olha": "docs(bio): source pack for Anna",
        "docs(a1): source pack for unit 2": "docs(a1): source pack for unit 1",
    }[title]
    _open_pr(tmp_path, monkeypatch, [
        _failed_pr(31, other_title, "Refs #300\n", _FIRST_CLOSED),
        _failed_pr(32, other_title, "Refs #300\n", _SECOND_CLOSED),
    ], title=title)


@pytest.mark.parametrize(
    "merged, association, exempt",
    [
        pytest.param(True, "MEMBER", True, id="trusted-and-merged"),
        pytest.param(True, "NONE", False, id="untrusted-replacement"),
        pytest.param(False, "MEMBER", False, id="reworded-failed-retry"),
    ],
)
def test_pr_create_counts_failures_unless_a_trusted_replacement_landed(tmp_path, monkeypatch, merged, association, exempt):
    """Defect class: a replacement claim from a failed or untrusted PR clears an earlier failure."""
    replacement = "Refs #300\nSupersedes #31\nReplacement reason: The base moved during a planned migration.\n"
    successor = _failed_pr(
        34, "feat: finish the migration", replacement, _NOW, merged=merged, association=association,
    )
    if exempt:
        _open_pr(tmp_path, monkeypatch, [*_TWO_FAILED, successor])
    else:
        with pytest.raises(gate.PublishBlocked, match=r"PR_RETRY_REFUSED.*#31.*#32"):
            _open_pr(tmp_path, monkeypatch, [*_TWO_FAILED, successor])


def test_pr_create_duplicate_replacement_paperwork_does_not_clear_two_failed_retries(tmp_path, monkeypatch) -> None:
    """Defect class: the same documentation required for recent duplicates clears the diagnosis gate."""
    title = "feat: build the card"
    reason = "Replacement reason: The updated card keeps the existing article links.\n"
    second_body = f"Refs #300\nSupersedes #31\n{reason}"
    third_body = f"Refs #300\nSupersedes #31, #32\n{reason}"
    first = _failed_pr(31, title, "Refs #300\n", _NOW - timedelta(days=3))
    second = _failed_pr(32, title, second_body, _NOW - timedelta(days=2))
    closed = []
    for event in (first, second):
        pull = event["source"]["issue"]
        closed.append(dict(pull, updated_at=pull["closed_at"], merged_at=None))
    _open_pr(tmp_path, monkeypatch, [first], body=second_body, closed_prs=closed[:1])
    with pytest.raises(gate.PublishBlocked, match=r"PR_RETRY_REFUSED.*#31.*#32"):
        _open_pr(tmp_path, monkeypatch, [first, second], body=third_body, closed_prs=closed)
    _open_pr(tmp_path, monkeypatch, [first, second, _comment(_NOW, _DIAGNOSIS)], body=third_body, closed_prs=closed)


def test_pr_create_retry_refusal_points_to_the_open_pr_first(tmp_path, monkeypatch) -> None:
    """Defect class: the retry gate sends an author to create another PR while a correction can go in #35."""
    open_pr = _failed_pr(35, "feat: build the card (retry 3)", "Refs #300\n", _NOW, state="open")
    with pytest.raises(gate.PublishBlocked, match=r"PR_RETRY_REFUSED.*#35.*#31.*#32"):
        _open_pr(tmp_path, monkeypatch, [*_TWO_FAILED, open_pr])


def test_pr_create_retry_gate_counts_only_failed_attempts_at_the_linked_issue(tmp_path, monkeypatch) -> None:
    """Defect class: merged, open, unrelated or release-tracker PRs block a legitimate PR, or a read error opens one."""
    _open_pr(tmp_path, monkeypatch, [*_TWO_FAILED, _comment(_NOW, _DIAGNOSIS)])
    _open_pr(tmp_path, monkeypatch, [
        _TWO_FAILED[0],
        _failed_pr(34, "feat: build the card", "Refs #300\n", _NOW, merged=True),
        _failed_pr(35, "feat: build the card", "Refs #300\n", _NOW, state="open"),
        _failed_pr(36, "feat: build the card", "Closes #301, see #300\n", _NOW),
        _failed_pr(37, "feat: build the card", "Refs unit/public#300\n", _NOW, repo="other/repo"),
        {"event": "labeled"},
    ])
    tracked = {**_TEST_CATALOG, "public": {**_TEST_CATALOG["public"], "release_issue": "unit/public#300"}}
    _open_pr(tmp_path, monkeypatch, _TWO_FAILED, catalog=tracked)


@pytest.mark.parametrize(
    "returncode, stdout",
    [(1, ""), (0, "[{}]"), (0, '[[], ""]'), (0, "[]"), (0, "{}"), (0, "[[{}, null]]")],
)
def test_pr_create_refuses_when_the_timeline_is_unreadable(tmp_path, monkeypatch, returncode, stdout) -> None:
    """Defect class: a failed or malformed timeline read counts as "no earlier PRs" and opens the retry."""
    reply = subprocess.CompletedProcess([], returncode, stdout, "HTTP 500" if returncode else "")
    with pytest.raises(gate.PublishBlocked, match="PR_RETRY_UNVERIFIABLE"):
        _open_pr(tmp_path, monkeypatch, [], fail_endpoints={"/timeline": reply})


def _closed_pages(count: int) -> list[dict[str, object]]:
    """Closed merged PRs filling *count* pages inside the duplicate window, newest first."""
    stamps = [_iso(_NOW - timedelta(minutes=index)) for index in range(count * 100)]
    return [
        {
            "number": 9000 - index, "state": "closed", "merged_at": stamp, "closed_at": stamp, "updated_at": stamp,
            "title": f"feat: part {index}", "body": "",
        }
        for index, stamp in enumerate(stamps)
    ]


def _abandoned(row: dict[str, object]) -> dict[str, object]:
    return {**row, "merged_at": None, "title": "feat: the double"}


def _page_of(argv: list[str]) -> int | None:
    """The page a full read of closed PRs asks for; ``None`` for open PRs and for the short last look."""
    query = parse_qs(urlsplit(argv[4]).query)
    return int(query["page"][0]) if query["state"] == ["closed"] and query["per_page"] == ["100"] else None


def _conflict_numbers(runner) -> list[int]:
    return [row[0] for row in pub.pr_duplicate_conflicts("unit/public", "feat: the double", "", runner=runner)]


@pytest.fixture
def _frozen_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pub, "_utc_now", lambda: _NOW)


@pytest.mark.usefixtures("_frozen_now")
def test_duplicate_check_reads_closed_pages_together_within_limit_and_caller_context() -> None:
    """Defect class: closed pages are read one after the other, too many at once, or outside the caller's budget."""
    rows = _closed_pages(6)
    rows[450] = _abandoned(rows[450])
    answer, _ = _make_runner(closed_prs=rows)
    budget = github_client.CallerBudget(max_core_calls=1000)
    first_asked, together, lock = threading.Event(), threading.Event(), threading.Lock()
    active, most, budgets = 0, 0, []

    def runner(argv, **kwargs):
        nonlocal active, most
        with lock:
            active += 1
            most = max(most, active)
            budgets.append(github_client.active_caller_budget())
            if active == 4:
                together.set()
        try:
            page = _page_of(argv)
            if page == 1:
                first_asked.set()
            if "state=open" in argv[4]:
                assert first_asked.wait(5), "page 1 waited for the open PRs"
            elif page is not None and page > 1:
                assert together.wait(5), "no four pages were ever under way together"
            return answer(argv, **kwargs)
        finally:
            with lock:
                active -= 1

    with github_client.caller_budget_scope(budget):
        assert _conflict_numbers(runner) == [rows[450]["number"]]
    assert most == 4
    assert all(seen is budget for seen in budgets)


_LIMITED = json.dumps({"error": "github_rate_limited", "reset_at": 4070908800, "reason": "secondary"})


@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
        ((1, "", "HTTP 502"), gate.PublishBlocked, r"PR_DUPLICATE_UNVERIFIABLE.*unreadable"),
        ((0, '[{"number": "x"}]', ""), gate.PublishBlocked, r"PR_DUPLICATE_UNVERIFIABLE.*malformed"),
        ((75, "", _LIMITED), github_client.GitHubRateLimited, "github_rate_limited"),
    ],
    ids=["failed", "malformed", "rate-limited"],
)
def test_duplicate_check_refuses_a_bad_page_only_before_the_cutoff(answer, error, message) -> None:
    """Defect class: a bad page inside the window is passed over, or one past the cutoff refuses the PR."""
    rows = _closed_pages(3)
    rows[150] = _abandoned(rows[150])
    rows[250]["updated_at"] = _iso(_NOW - timedelta(days=15))  # The window ends on page 3.
    good, _ = _make_runner(closed_prs=rows)

    def with_bad(page):
        asked = threading.Event()

        def runner(argv, **kwargs):
            if _page_of(argv) == page:
                asked.set()
                return subprocess.CompletedProcess(argv, *answer)
            if _page_of(argv) == 3:
                assert asked.wait(5), "the bad page was not read ahead"
            return good(argv, **kwargs)

        return runner

    with pytest.raises(error, match=message):
        _conflict_numbers(with_bad(2))
    assert _conflict_numbers(with_bad(4)) == [rows[150]["number"]]


@pytest.fixture
def _reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int | None]]:
    """A pool that does a read only when its answer is wanted: what was started before which answer is then fixed."""
    log: list[tuple[str, int | None]] = []

    class Pool:
        def __init__(self, _workers):
            pass

        def submit(self, run, call):
            page = _page_of(call.args[0])
            log.append(("start", page))

            def result():
                log.append(("answer", page))
                return run(call)

            return SimpleNamespace(result=result)

        def shutdown(self, **_kwargs):
            pass

    monkeypatch.setattr(pub, "ThreadPoolExecutor", Pool)
    return log


@pytest.mark.usefixtures("_frozen_now")
def test_duplicate_check_refuses_past_the_page_maximum_without_reading_further(monkeypatch, _reads) -> None:
    """Defect class: reading ahead asks for pages past the maximum, or the maximum no longer refuses."""
    monkeypatch.setattr(pub, "_MAX_CLOSED_PR_PAGES", 6)
    runner, _ = _make_runner(closed_prs=_closed_pages(8))
    with pytest.raises(gate.PublishBlocked, match=r"PR_DUPLICATE_UNVERIFIABLE.*exceeded 6 pages"):
        _conflict_numbers(runner)
    assert [page for what, page in _reads if what == "start" and page] == [1, 2, 3, 4, 5, 6]


@pytest.mark.usefixtures("_frozen_now")
@pytest.mark.parametrize("last_look", ["answers", "fails"])
def test_duplicate_check_finds_a_row_that_moves_between_two_pages(last_look) -> None:
    """Defect class: a PR pushed from page 2 to page 3 after page 3 was read is on no page, and its double opens."""
    rows = _closed_pages(4)
    double = rows[199] = _abandoned(rows[199])
    page_three_read, moved = threading.Event(), threading.Event()

    def runner(argv, **kwargs):
        page = _page_of(argv)
        if page == 2 and not moved.is_set():
            assert page_three_read.wait(5), "page 3 was not read together with page 2"
            rows.insert(0, {**rows.pop(350), "updated_at": _iso(_NOW)})  # An older PR is touched: it comes first.
            moved.set()
        if last_look == "fails" and "per_page=10&" in argv[4] and moved.is_set():
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
        result = _make_runner(closed_prs=rows)[0](argv, **kwargs)
        if page == 3:
            page_three_read.set()
        return result

    assert _conflict_numbers(runner) == [double["number"]]


@pytest.mark.usefixtures("_frozen_now")
def test_duplicate_check_starts_later_pages_after_the_first_look_and_four_at_a_time(_reads) -> None:
    """Defect class: a page is served before the first look, so no look shows a move since; or too many are under way."""
    runner, _ = _make_runner(closed_prs=_closed_pages(9))
    assert _conflict_numbers(runner) == []
    first_look = _reads.index(("answer", None), _reads.index(("answer", None)) + 1)  # After that of the open PRs.
    assert [page for what, page in _reads[:first_look] if what == "start"] == [None, None, 1]
    assert _reads[-1] == ("answer", None), "nobody looked again after the last page"
    under_way = [
        sum(1 if what == "start" else -1 for what, page in _reads[: end + 1] if page) for end in range(len(_reads))
    ]
    assert max(under_way) == 4


@pytest.mark.usefixtures("_frozen_now")
def test_duplicate_check_reads_again_when_page_one_differs_from_the_first_look() -> None:
    """Defect class: a PR updated between page 1 and the first look is on no page, and its double opens."""
    rows = _closed_pages(4)
    rows[350] = _abandoned(rows[350])
    page_one_read, moved = threading.Event(), threading.Event()

    def runner(argv, **kwargs):
        if "per_page=10&" in argv[4] and not moved.is_set():
            assert page_one_read.wait(5), "page 1 waited for the first look"
            rows.insert(0, {**rows.pop(350), "updated_at": _iso(_NOW)})
            moved.set()
        result = _make_runner(closed_prs=rows)[0](argv, **kwargs)
        if _page_of(argv) == 1:
            page_one_read.set()
        return result

    assert _conflict_numbers(runner) == [9000 - 350]
