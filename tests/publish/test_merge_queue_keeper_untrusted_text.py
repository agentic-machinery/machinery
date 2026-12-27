"""Untrusted CI text never escapes into public merge-queue keeper comments or markers, nor into
its CTO inbox reports (#10600).

Workflow job and check names, failed-test identifiers and GitHub error text are
controlled by whoever can push a workflow. These tests drive the real
``keeper.run`` through the real ``GitHub.comment`` method and the typed publisher; only read observations and the final ``gh``
transport are injected, and assertions inspect the exact bytes that would be
published.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.orchestration import merge_queue_keeper as keeper
from lu_machinery.publish import github as publisher
from lu_machinery.publish import recovery
from lu_machinery.review.record_cf_verdict import build_comment
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.opsec_fixtures import CATALOG

HEAD = "a" * 40
RUN_URL = "https://github.com/unit/public/actions/runs/321"
REPRODUCER = "Analyze (@review-probe/maintainers [click](https://example.invalid/probe))"
# Everything a marker value may contain; ``<``, ``>``, ``@``, ``!`` and newlines never qualify.
MARKER_LINE = re.compile(r"<!-- mq-keeper head=[0-9a-f]{40} reason=[A-Za-z0-9 _.,;:=+/()-]{1,200} -->\Z")
CODE_SPAN = re.compile(r"`[^`\n]*`")
LOOKALIKE_AT = ("@", "＠", "﹫")


class Transport:
    """Final ``gh`` runner: records published text, answers log reads, refuses anything else."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.log = ""
        self.is_in_merge_queue = False
        self.fork = False
        self.reviews = [approval()]
        self.filename = "scripts/example.py"

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        verb = argv[1:3]
        if verb == ["pr", "comment"]:
            body = Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8")
            title = next((arg.partition("=")[2] for arg in argv if arg.startswith("--title=")), "")
            self.sent.append((" ".join(verb), title, body))
            return subprocess.CompletedProcess(argv, 0, "https://github.com/unit/public/issues/1\n", "")
        if verb == ["run", "view"]:
            return subprocess.CompletedProcess(argv, 0, self.log, "")
        # Recovery-free admission now reaches the existing merge preflight.
        if verb == ["pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "number": 42, "isDraft": False, "headRefOid": HEAD, "mergeStateStatus": "CLEAN",
                "isCrossRepository": self.fork, "baseRefName": "main",
                "statusCheckRollup": [{"__typename": "CheckRun", "name": "CI Gate", "workflowName": "CI",
                                       "status": "COMPLETED", "conclusion": "SUCCESS"}],
            }), "")
        if verb == ["pr", "checks"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}]), "")
        if verb == ["api", "--method"] and "graphql" in argv:
            payload = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
            if payload["query"].startswith("mutation"):
                assert "enqueuePullRequest" in payload["query"]
                self.sent.append(("enqueue", json.dumps(payload), ""))
                self.is_in_merge_queue = True
                return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {
                    "enqueuePullRequest": {"mergeQueueEntry": {"position": 1}}
                }}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"repository": {"pullRequest": {
                "id": "PR_node", "headRefOid": HEAD, "isMergeQueueEnabled": True, "isInMergeQueue": self.is_in_merge_queue,
                "isCrossRepository": self.fork,
                "title": "Change", "labels": {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}},
                "viewerMergeHeadlineText": "A change", "viewerMergeBodyText": "A change",
            }}}}), "")
        if argv[1:4] == ["api", "--method", "GET"]:
            # pr-merge reads the recorded review seats (#12020): the approval, the PR's files
            # (#12181), fleet identity.
            if "/issues/42/comments" in argv[4]:
                seats: object = [self.reviews]
            elif "/pulls/42/files" in argv[4]:
                seats = [[{"filename": self.filename, "status": "modified"}]]
            else:
                seats = {"login": "driver"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(seats), "")
        if verb == ["pr", "merge"]:
            body = Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.sent.append(("pr merge", json.dumps(argv), body))
            self.is_in_merge_queue = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected gh operation: {verb}")

    def comments(self, *, ejection: bool = False) -> list[str]:
        """Published PR comments: the reason comments, or with ``ejection`` the one queue-exit alert.

        Every PR that left the queue also gets the alert, which carries only the PR number and run IDs.
        """
        return [
            body for verb, _, body in self.sent
            if verb == "pr comment" and any(f"reason={reason} -->" in body for reason in ("ejected", keeper.EXIT_UNKNOWN)) is ejection
        ]



def approval() -> dict[str, Any]:
    return {
        "body": build_comment(
            sha=HEAD,
            task_id="review",
            started="2026-09-23T12:00:00.000001+00:00",
            verdict="APPROVED",
            model="gpt-6.1-sol",
            family="openai",
            reply="VERDICT: APPROVED",
        ),
        "user": {"login": "driver"},
        "author_association": "MEMBER",
        "created_at": "2026-09-23T13:00:00Z",
        "updated_at": "2026-09-23T13:00:00Z",
    }


def check(name: str, status: str = "completed", conclusion: str | None = "success") -> dict[str, Any]:
    return {
        "name": name,
        "head_sha": HEAD,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-09-23T00:00:00Z",
    }


class Subject(keeper.GitHub):
    """The real client with read observations stubbed; every publication uses the real methods."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, "unit/public")
        self.row: dict[str, Any] = {
            "id": "PR_node_42",
            "number": 42,
            "title": "A change",
            "isDraft": False,
            "headRefOid": HEAD,
            "baseRefName": "main",
            "isInMergeQueue": False,
            "mergeStateStatus": "CLEAN",
            "autoMergeRequest": None,
            "labels": {"totalCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []},
        }
        self.comment_rows: list[dict[str, Any]] = [approval()]
        self.check_rows = [check("CI Gate"), check("Analyze (python)")]
        self.events: list[dict[str, Any]] = []
        self.run_rows: list[dict[str, Any]] = []
        self.job_rows: list[dict[str, Any]] = []

    def branch_names(self) -> set[str]:
        return {"main"}

    def snapshot(self, branches: set[str]) -> dict[str, Any]:
        return {"prs": [self.row], "queues": {"main": True}, "remaining": 3000, "cost": 10}

    def identity(self) -> str:
        return "driver"

    def comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.comment_rows)

    def pr_files(self, number: int) -> list[str]:
        return ["scripts/example.py"]

    def checks(self, head: str) -> list[dict[str, Any]]:
        return self.check_rows

    def current(self, number: int) -> dict[str, Any]:
        return {**self.row, "state": "OPEN", "labels": []}

    def timeline(self, number: int) -> list[dict[str, Any]]:
        return self.events

    def created_at(self, number: int) -> str:
        return "2026-09-01T00:00:00Z"

    def runs(self, since: str) -> list[dict[str, Any]]:
        return self.run_rows

    def jobs(self, run_id: int) -> list[dict[str, Any]]:
        return self.job_rows

    def comment(self, number: int, body: str) -> None:
        super().comment(number, body)
        self.comment_rows.append({"body": body, "user": {"login": "driver"}})


@pytest.fixture
def transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_opsec, publisher_transport) -> Transport:
    from lu_machinery.orchestration import fleet_repos

    monkeypatch.setenv("GH_REPO", "unit/public")
    # The publisher's merge guard reads the registry's verdict_recorder for unit/public (#12031).
    monkeypatch.setattr(publisher.gate, "catalog", lambda: CATALOG)
    real_catalog = fleet_repos.load_fleet_repos()
    fixture_catalog = {
        **real_catalog,
        "unit-public": fleet_repos.FleetRepo(
            key="unit-public",
            github="unit/public",
            local_name="unit-public",
            role="public-monorepo",
            default=False,
            admission_policy=fleet_repos.POLICY_REL,
        ),
    }
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *_a, **_kw: fixture_catalog)
    common = tmp_path / ".git"
    common.mkdir()
    monkeypatch.setattr(recovery, "ledger_path", lambda cwd: common / "ci-recovery.sqlite3")
    sender = Transport()
    monkeypatch.setattr(
        keeper,
        "request_run",
        lambda request, **kwargs: publisher.request_run(request, runner=sender, env={}, **kwargs),
    )
    return sender


def test_publisher_requires_recorded_review_for_fork(tmp_path: Path, transport: Transport) -> None:
    """Defect class: inconsistent fork review enforcement at publication."""
    transport.fork = True
    transport.reviews.clear()
    transport.filename = "CHANGELOG.md"
    with pytest.raises(publisher.gate.PublishBlocked, match="no non-author APPROVE"):
        publisher.publish(
            "pr-merge", repo="unit/public", number=42, match_head=HEAD, expect_queue="true",
            runner=transport, cwd=tmp_path, env={},
        )
    assert transport.sent == []


def ejected(subject: Subject, path: Path, jobs: list[str], **state: Any) -> None:
    """PR 42 was queued at ``HEAD`` on the last run and has since left the queue after a failed merge_group run."""
    subject.events = [
        {"event": "added_to_merge_queue", "created_at": "2026-09-23T00:00:00Z"},
        {"event": "removed_from_merge_queue", "created_at": "2026-09-23T00:00:01Z"},
    ]
    subject.run_rows = [
        {
            "id": 321,
            "event": "merge_group",
            "status": "completed",
            "conclusion": "failure",
            "created_at": "2026-09-23T00:00:02Z",
            "head_branch": "gh-readonly-queue/main/pr-42-deadbeef",
            "html_url": RUN_URL,
        }
    ]
    subject.job_rows = [{"id": 900 + index, "name": job, "conclusion": "failure"} for index, job in enumerate(jobs)]
    path.write_text(json.dumps({"queued": {"42": HEAD}, "drops": {}, "observed": "2026-09-23T00:00:00Z", **state}))


def drop_with_check(tmp_path: Path, name: str, status: str) -> tuple[Subject, Path]:
    """An ejected PR whose ``name`` check failed (``completed``) or is still running (``in_progress``)."""
    subject = Subject(tmp_path)
    conclusion = "failure" if status == "completed" else None
    subject.check_rows = [check("CI Gate", status, conclusion), check(name, status, conclusion)]
    path = tmp_path / "state.json"
    ejected(subject, path, [name])
    return subject, path


def assert_inert(body: str) -> str:
    """Assert the published body is one plain sentence plus one intact marker; return the sentence."""
    text, separator, marker = body.rpartition("\n\n")
    assert separator, body
    assert MARKER_LINE.fullmatch(marker), marker
    assert not any(token in text for token in ("<!--", "-->", "--!>", "<", ">")), text
    assert not any(char in body for char in LOOKALIKE_AT), body
    outside_spans = CODE_SPAN.sub("", text)
    assert "`" not in outside_spans and "```" not in text, text
    assert "](" not in text and "![" not in text and "[" not in outside_spans, text
    assert "://" not in text.replace(RUN_URL, ""), text
    assert not any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in text), ascii(text)
    assert len(body) < 2000
    return text


# --- the reviewer's reproducer: raw names in the CI-red and CI-pending reasons ---


@pytest.mark.parametrize("status,prefix", [("completed", "CI-red-"), ("in_progress", "CI-pending-")])
def test_reviewer_reproducer_publishes_no_mention_or_link_in_reason_or_marker(
    tmp_path: Path, transport: Transport, status: str, prefix: str
) -> None:
    subject, path = drop_with_check(tmp_path, REPRODUCER, status)
    lines, failed = keeper.run(subject, path, apply=True)
    assert not failed, lines
    [body] = transport.comments()
    text = assert_inert(body)
    reason = prefix + "CI Gate"
    assert f"was not queued because {keeper.display_text(reason, keeper.DISPLAY_REASON_LIMIT)}." in text
    assert "review-probe/maintainers" in text  # the job stays identifiable
    assert body.endswith(f"reason={keeper.marker_value(reason)} -->")
    # The admission reason names CI Gate; hostile merge-group jobs stay inert.
    assert f"reason={reason} " in lines[0]
    assert keeper._check_state(subject.check_rows, HEAD) == reason
    state = json.loads(path.read_text())
    assert f"42:{HEAD}" in state["ejections"]
    assert "drops" not in state


HOSTILE_NAMES = {
    "marker-terminator": "Analyze (x) --> <!-- x",
    "marker-bang-terminator": "Analyze (x --!> injected)",
    "spoofed-marker": f"Analyze (x)\n\n<!-- mq-keeper head={HEAD} reason=ready -->",
    "newline": "Analyze (python)\n\n# heading\n- [ ] task\r\n@octocat",
    "long": "Analyze (" + "x" * 20000 + "@octocat)",
    "bidi-control": "Analyze (‮evil⁦x⁩​‏\x1b[31m\x00\x85  )",
    "user-mention": "Analyze (@octocat)",
    "team-mention": "Analyze (@org/team-name)",
    "lookalike-at": "Analyze (＠octocat ﹫org/team)",
    "link": "Analyze ([click](https://example.invalid/x))",
    "image": "Analyze (![pixel](https://example.invalid/p.png))",
    "html": "Analyze (<img src=x onerror=alert(1)>)",
    "fence": "Analyze (```sh `x` ~~~)",
    "issue-reference": "Analyze (#123 owner/repo#4 GH-5)",
}


@pytest.mark.parametrize("status", ["completed", "in_progress"])
@pytest.mark.parametrize("label", sorted(HOSTILE_NAMES))
def test_hostile_check_name_cannot_escape_the_comment_or_its_marker(
    tmp_path: Path, transport: Transport, label: str, status: str
) -> None:
    subject, path = drop_with_check(tmp_path, HOSTILE_NAMES[label], status)
    lines, failed = keeper.run(subject, path, apply=True)
    assert not failed, lines
    [body] = transport.comments()
    assert_inert(body)
    assert body.count("\n") == 2


def test_hostile_reason_comment_is_posted_once_across_runs(tmp_path: Path, transport: Transport) -> None:
    subject, path = drop_with_check(tmp_path, REPRODUCER, "in_progress")
    keeper.run(subject, path, apply=True)
    keeper.run(subject, path, apply=True)
    assert len(transport.comments()) == 1


# --- legitimate names and fixed reasons publish exactly what they did before ---


@pytest.mark.parametrize("status,prefix", [("completed", "CI-red-"), ("in_progress", "CI-pending-")])
def test_plain_check_name_publishes_byte_identical_comment_and_marker(
    tmp_path: Path, transport: Transport, status: str, prefix: str
) -> None:
    subject, path = drop_with_check(tmp_path, "Analyze (python)", status)
    keeper.run(subject, path, apply=True)
    reason = f"{prefix}CI Gate"
    assert transport.comments() == [
        f"Merge queue keeper: #42 was not queued because {reason}. Failing merge_group: {RUN_URL}; "
        f"failing jobs: `Analyze (python)`.\n\n<!-- mq-keeper head={HEAD} reason={reason} -->"
    ]


def test_comment_posted_before_the_fix_still_deduplicates(tmp_path: Path, transport: Transport) -> None:
    subject, path = drop_with_check(tmp_path, "Analyze (python)", "completed")
    old = f"Merge queue keeper: #42 was not queued because CI-red-CI Gate.\n\n<!-- mq-keeper head={HEAD} reason=CI-red-CI Gate -->"
    subject.comment_rows.append({"body": old, "user": {"login": "driver"}})
    keeper.run(subject, path, apply=True)
    assert transport.comments() == []


@pytest.mark.parametrize(
    "value",
    [
        HEAD,
        "needs-CF",
        "third-drop",
        "queue-drop",
        "CF-changes_requested",
        "CI-red-CI Gate",
        "CI-pending-CI Gate",
        "requeue-denied",
        "RECOVERY_EVIDENCE_MISSING: run/job IDs, tested SHA, failure evidence and diff diagnosis required on PR",
        recovery.spent_reason({"action": "re-enqueue", "at": "2026-10-15T12:00:00.123456+00:00", "run_id": 7}),
    ],
)
def test_fixed_reasons_and_heads_are_marker_values_unchanged(value: str) -> None:
    assert keeper.marker_value(value) == value
    assert keeper.display_text(value, keeper.DISPLAY_REASON_LIMIT) == value


UNTRUSTED_MARKER_VALUES = {
    **HOSTILE_NAMES,
    "empty": "",
    "over-limit": "x" * 201,
    "non-ascii": "CI-red-Аналіз",
    "lone-gt": "a > b",
}


@pytest.mark.parametrize("label", sorted(UNTRUSTED_MARKER_VALUES))
def test_marker_value_of_untrusted_text_is_a_bounded_digest(label: str) -> None:
    raw = UNTRUSTED_MARKER_VALUES[label]
    value = keeper.marker_value(raw)
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
    assert value == f"sha256-{digest[:16]}"
    assert MARKER_LINE.fullmatch(keeper.MARKER.format(head=HEAD, reason=value))
    assert keeper.marker_value(raw + "!") != value


# --- every other untrusted path into a published comment ---


def test_github_error_text_in_failing_job_lookup_is_display_text(tmp_path: Path, transport: Transport) -> None:
    subject, path = drop_with_check(tmp_path, "Analyze (python)", "completed")
    error = "HTTP 502\n\n@octocat [x](https://example.invalid/x) --> <!-- x"

    def jobs(run_id: int) -> list[dict[str, Any]]:
        raise keeper.KeeperError(error)

    subject.jobs = jobs  # type: ignore[method-assign]
    keeper.run(subject, path, apply=True)
    [body] = transport.comments()
    text = assert_inert(body)
    assert f"failing job lookup failed: {keeper.display_text(error, keeper.DISPLAY_REASON_LIMIT)}." in text


def test_github_error_text_in_removal_diagnosis_is_display_text(tmp_path: Path, transport: Transport) -> None:
    subject, path = drop_with_check(tmp_path, "Analyze (python)", "completed")
    error = "timeline unavailable\n@org/team ![p](https://example.invalid/p.png)‮"

    def timeline(number: int) -> list[dict[str, Any]]:
        raise keeper.KeeperError(error)

    subject.timeline = timeline  # type: ignore[method-assign]
    keeper.run(subject, path, apply=True)
    [body] = transport.comments()
    text = assert_inert(body)
    assert f"Queue removal diagnosis lookup failed: {keeper.display_text(error, keeper.DISPLAY_REASON_LIMIT)}." in text


def test_owed_comment_read_back_from_state_is_sanitised(tmp_path: Path, transport: Transport) -> None:
    subject = Subject(tmp_path)
    subject.comment_rows = []  # never approved: only the owed note is published
    path = tmp_path / "state.json"
    owed = "needs-CF --> <!-- x\n@octocat [x](https://example.invalid/x)"
    path.write_text(json.dumps({"queued": {}, "drops": {}, "pending_comments": {f"42:{HEAD}": owed}}))
    lines, failed = keeper.run(subject, path, apply=True)
    assert not failed, lines
    [body] = transport.comments()
    assert_inert(body)
    assert "pending_comments" not in json.loads(path.read_text())


# --- a failing test: the public hold comment and the CTO inbox reports ---


def cto_reports(path: Path) -> list[str]:
    return [entry["body"] for entry in json.loads(path.read_text()).get("cto_outbox", [])]


@pytest.mark.parametrize("label", sorted(HOSTILE_NAMES))
def test_failing_test_hold_comment_and_cto_reports_stay_inert(tmp_path: Path, transport: Transport, label: str) -> None:
    job = HOSTILE_NAMES[label].replace("Analyze", "pytest", 1)
    test = "tests/a.py::test_x --> <!-- @octocat [l](https://example.invalid/l)\n```"
    subject = Subject(tmp_path)
    path = tmp_path / "state.json"
    ejected(subject, path, [job], failures=[{"job": job, "pr": 7, "at": "2999-01-01T00:00:00+00:00", "test": test}])
    subject.job_rows[0]["id"] = 456
    subject.failed_tests = lambda job_id: [test]
    lines, failed = keeper.run(subject, path, apply=True)
    assert not failed, lines
    assert "reason=ejected" in lines[0] and "#42 enqueued" not in lines
    assert [verb for verb, _payload, _body in transport.sent] == ["pr comment", "pr comment"]
    [hold_comment] = transport.comments(ejection=True)
    assert "was not queued because ejected." in assert_inert(hold_comment)
    [drop_comment] = transport.comments()
    assert_inert(drop_comment)
    reports = cto_reports(path)
    assert len(reports) == 2  # the head's ejection, and the test failing on PRs 7 and 42
    for body in reports:
        assert not any(token in body for token in ("<", ">", "](", "![", "```", "\n", "\r", *LOOKALIKE_AT)), body
        assert "://" not in body
        assert not any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in body)
        assert "`" not in CODE_SPAN.sub("", body)
        assert len(body) < 2000
    assert {item["job"] for item in json.loads(path.read_text())["failures"]} == {job}  # raw name kept
    keeper.run(subject, path, apply=True)
    assert [verb for verb, _payload, _body in transport.sent] == ["pr comment", "pr comment"]
    assert cto_reports(path) == reports


def test_plain_repeated_failure_is_a_cto_report_not_an_issue(tmp_path: Path, transport: Transport) -> None:
    subject = Subject(tmp_path)
    path = tmp_path / "state.json"
    ejected(subject, path, ["pytest (3)"], failures=[{"job": "pytest (3)", "pr": 7, "at": "2999-01-01T00:00:00+00:00"}])
    lines, failed = keeper.run(subject, path, apply=True)
    assert not failed, lines
    assert all(verb == "pr comment" for verb, _payload, _body in transport.sent)
    defect = [entry for entry in json.loads(path.read_text())["cto_outbox"] if entry["kind"] == "queue-test-defect"]
    assert [entry["body"] for entry in defect] == [
        "Merge queue keeper: `pytest (3)` failed merge_group runs of distinct PRs #7, #42 within 24 hours "
        "(run IDs: 321). Setup error: setup error not read. No failing test node was read for it: diagnose the job. "
        "A failing test node is fixed, never rerun (rules core P4); a failure with no failing test node is infrastructure."
    ]
    assert defect[0]["key"].startswith("merge-queue-keeper:test-defect:")


pytestmark = pytest.mark.usefixtures("configured_roots")


def test_armed_without_queue_entry_is_reported_unmet_not_ready(tmp_path: Path, transport: Transport) -> None:
    """C-5079: auto-merge armed on a PR GitHub holds (missing code-owner review) is never reported ready."""
    subject = Subject(tmp_path)
    subject.row["autoMergeRequest"] = {"enabledAt": "2026-11-10T00:00:00Z"}
    subject.row["mergeStateStatus"] = "BLOCKED"
    lines, failed = keeper.run(subject, tmp_path / "state.json", apply=True)
    assert not failed, lines
    assert f"reason={keeper.ARMED_UNMET} queued=False armed=True" in lines[0]
    assert "reason=ready" not in lines[0]
    assert "#42 armed: requirement unmet" in lines
    assert transport.sent == []
