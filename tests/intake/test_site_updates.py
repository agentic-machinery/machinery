"""News that changes a site's pages becomes one tracked issue in that site's repository (#3098)."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lu_machinery.intake import kubedojo, persist, runner, site_updates
from lu_machinery.intake.models import CollectorResult, IntakeItem
from lu_machinery.orchestration import task_lifecycle
from lu_machinery.orchestration.postmerge_criteria import item_assignment

NOW = datetime(2026, 12, 23, 5, 30, tzinfo=UTC)
FAQ = "https://www.cncf.io/training/kubestronaut/kubestronaut-faq/"
KD = "kube-dojo/kube-dojo.github.io"
LU = "learn-ukrainian/learn-ukrainian.github.io"


def _item(key: str, title: str, *, urgency: str = "daily", collector: str = "kubedojo", **extra: Any) -> IntakeItem:
    fields: dict[str, Any] = {
        "link": f"https://example.org/{key.replace(':', '/')}",
        "summary": title,
        "published_at": datetime(2026, 12, 16, tzinfo=UTC),
        "projects": ("kube-dojo",),
    }
    return IntakeItem(
        event_key=key, title=title, source=key.rpartition(":")[0], topic="kubedojo", urgency=urgency,
        collector=collector, **(fields | extra),
    )


# The texts are the ones that the live sources served on 2026-12-23.
RELEASE = _item("kubedojo:kubernetes:1.38.0", "KubeDojo watch: kubernetes 1.38.0 (kubernetes/kubernetes)", urgency="urgent")
BLOG = _item("kubedojo:kubernetes-blog:7e43", "Kubernetes v1.38: The Lotus of the Heart")
LATER_BLOG = _item("kubedojo:kubernetes-blog:e669", "Kubernetes v1.38: kubectl user preferences (kuberc) are now stable")
CKNE = _item(
    "kubedojo:kubestronaut:5744",
    "The Kubestronaut requirements include KCNA, KCSA, CKA, CKAD and CKS until February 14, 2027. "
    "Starting February 15, 2027, CKNE will be added to the Kubestronaut eligibility requirement.",
    urgency="urgent", link=FAQ, published_at=None,
)
GOLDEN = _item(
    "kubedojo:golden-kubestronaut:0288",
    "NOTE: Starting February 15, 2027, the Certified Kubernetes Network Engineer (CKNE) certification will be "
    "required to earn Golden Kubestronaut status.",
    urgency="urgent", published_at=None,
)
MERGE_COMMIT = _item(
    "kubedojo:cncf-curriculum:commit-148122feec",
    "KubeDojo watch: cncf-curriculum 148122feec (Merge pull request #123 from spurin/add-competencies-remaining-exams)",
    urgency="urgent",
    summary="List exam competencies in the remaining READMEs and add CKNE and CNPE",
)
PATCH = _item("kubedojo:etcd:3.7.5", "KubeDojo watch: etcd 3.7.5 (etcd-io/etcd)")
SECURITY = _item("secnews:thn:CVE-2026-1", "Kubernetes 1.38 flaw is exploited", collector="secnews")


class FakeGitHub:
    """Issues in memory, behind the calls that the module makes."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.fail_link = False
        self.index_lags = False
        self.after_read: Callable[[], None] | None = None

    def run(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        reply: Any
        if "search/issues" in argv:
            query = next(arg for arg in argv if arg.startswith("q="))
            repo = query.split("repo:")[1].split()[0]
            # GitHub's search is loose, so it returns every issue of the repository here.
            found = [] if self.index_lags else [issue for issue in self.issues if issue["repo"] == repo]
            reply = {"incomplete_results": False, "items": found}
        else:
            repo = next(arg for arg in argv if arg.startswith("repos/")).removeprefix("repos/").removesuffix("/issues")
            reply = [issue for issue in self.issues if issue["repo"] == repo][-1:]
        text = json.dumps(reply)
        if "search/issues" not in argv and self.after_read:
            hook, self.after_read = self.after_read, None
            hook()
        return subprocess.CompletedProcess(argv, 0, text, "")

    def read(self, _operation: str, *, repo: str, number: int, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps({"node_id": f"{repo}#{number}"}), "")

    def publish(self, verb: str, **fields: Any) -> subprocess.CompletedProcess[str]:
        if verb == "issue-link" and self.fail_link:
            raise RuntimeError("link failed")
        self.writes.append((verb, fields))
        out = ""
        if verb == "issue-create":
            number = len(self.issues) + 1
            out = f"https://github.com/{fields['repo']}/issues/{number}\n"
            self.issues.append({
                "number": number, "state": "open", "repo": fields["repo"], "body": fields["body"],
                "author_association": "MEMBER",
                "html_url": out.strip(), "parent_issue_url": "epic" if "parent" in fields else None,
            })
        elif verb == "issue-edit":
            self.issues[fields["number"] - 1]["body"] = fields["body"]
        elif verb == "issue-link":
            self.issues[int(fields["child_id"].rpartition("#")[2]) - 1]["parent_issue_url"] = fields["parent_id"]
        return subprocess.CompletedProcess([], 0, out, "")

    def verbs(self) -> list[str]:
        return [verb for verb, _ in self.writes]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setenv(persist.INTAKE_STATE_DIR_ENV, str(tmp_path / "state"))
    monkeypatch.setattr(site_updates, "github_client", SimpleNamespace(run=fake.run))
    monkeypatch.setattr(site_updates, "publisher", SimpleNamespace(publish=fake.publish, read=fake.read))
    return fake


@pytest.fixture
def checkouts(tmp_path: Path) -> dict[str, Path]:
    pages = {
        "kube-dojo/docs/pins/kubernetes.yaml": 'supported_minors: ["v1.37", "v1.36"]',
        "kube-dojo/docs/pins/etcd.yaml": 'expected_major_minor: "3.6"',
        "kube-dojo/src/content/docs/k8s/index.md": "The Kubestronaut path has five exams.",
        "kube-dojo/src/content/docs/uk/k8s/index.md": "Kubestronaut",
        "kube-dojo/src/content/docs/k8s/cka/module-1.1.md": "Create a Kubernetes 1.37 cluster.",
        "kube-dojo/src/content/docs/k8s/etcd.md": "Back up etcd.",
        "kube-dojo/src/content/docs/linux/bash.md": "Image 1.37 GB",
        "learn-ukrainian/site/src/content/docs/b2/b2-final-exam.mdx": "НМТ",
    }
    for name, text in pages.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return {"kube-dojo": tmp_path / "kube-dojo", "public": tmp_path / "learn-ukrainian"}


def _run(items: list[IntakeItem], checkouts: dict[str, Path], **extra: Any) -> tuple[dict[str, Any], list[Any]]:
    sent: list[Any] = []
    report = site_updates.file_site_updates(
        items, checkouts=checkouts, now=NOW,
        notify=lambda body, key, *, recipient: sent.append((recipient, key, body)), **extra,
    )
    return report, sent


def test_replay_files_one_issue_per_change_and_nothing_for_other_news(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: a release or exam change gets no card, or several, or unrelated news gets one (AC-04)."""
    report, sent = _run([RELEASE, BLOG, CKNE, GOLDEN, PATCH, SECURITY], checkouts)

    assert report["errors"] == [] and report["undecided"] == []
    created = [fields for verb, fields in github.writes if verb == "issue-create"]
    assert [(row["repo"], row["title"], row["milestone"]) for row in created] == [
        (KD, "Kubernetes 1.38: check and update the affected pages", "KubeDojo lane"),
        (KD, "Kubestronaut requirements: check and update the affected pages", "KubeDojo lane"),
    ]
    release, exam = (row["body"] for row in created)
    assert RELEASE.link in release and BLOG.link in release and "2026-12-16" in release
    listed = [line for line in release.splitlines() if line.startswith("- `")]
    assert listed == ["- `docs/pins/kubernetes.yaml`", "- `src/content/docs/k8s/cka/module-1.1.md`"]
    assert "due:" not in release
    assert FAQ in exam and GOLDEN.link in exam
    assert "- `src/content/docs/k8s/index.md`\n- `src/content/docs/uk/k8s/index.md`\n" in exam

    # The due date is on a criterion, in the form that the closeout tool reads.
    due = [item_assignment(row["text"])[1] for row in task_lifecycle.parse_issue_acceptance_criteria(exam)]
    assert due == [None, "2027-02-14"]

    # Both are linked under the stream epic, and the coordinator of that stream hears about each.
    epic = site_updates.issue_stream_audit.load_registry()["kube-dojo"][-1]
    assert [issue["parent_issue_url"] for issue in github.issues] == [f"{LU}#{epic}"] * 2
    assert [(recipient, key) for recipient, key, _ in sent] == [
        ("claude-kube-dojo", "site-update-kube-dojo-1"), ("claude-kube-dojo", "site-update-kube-dojo-2"),
    ]


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", None, ["OWNER"]])
@pytest.mark.parametrize("state", ["open", "closed"])
def test_only_trusted_site_cards_count_for_replay(
    github: FakeGitHub, checkouts: dict[str, Path], association: object, state: str,
) -> None:
    """Defect class: inconsistent author trust checks across open and closed site cards on replay."""
    _run([BLOG], checkouts)
    original = github.issues[0]
    original["state"] = state
    if association is None:
        del original["author_association"]
    else:
        original["author_association"] = association
    github.writes.clear()
    report, sent = _run([BLOG], checkouts)
    assert github.verbs() == ["issue-create", "issue-link"]
    assert report["issues"][0]["url"] == github.issues[1]["html_url"]
    assert sent[0][1] == "site-update-kube-dojo-2"


def test_second_run_writes_nothing_and_later_news_updates_the_open_issue(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: every daily run, or every further article, files the same change again."""
    _, first = _run([RELEASE, BLOG], checkouts)
    github.writes.clear()
    _, second = _run([RELEASE, BLOG], checkouts)
    assert github.writes == []
    assert second == first  # an identical message is delivered once

    # The coordinator's own text in the body survives the update.
    github.issues[0]["body"] += "\nCoordinator note\n"
    report, _ = _run([RELEASE, BLOG, LATER_BLOG], checkouts)
    assert github.verbs() == ["issue-edit"]
    assert report["issues"][0]["event_keys"] == [LATER_BLOG.event_key]
    body = github.issues[0]["body"]
    assert body.index(BLOG.link) < body.index(LATER_BLOG.link) < body.index("## Affected pages")
    assert "Coordinator note" in body
    github.writes.clear()
    _run([RELEASE, BLOG, LATER_BLOG], checkouts)
    assert github.writes == []


def test_closed_issue_is_opened_again_only_by_a_release(github: FakeGitHub, checkouts: dict[str, Path]) -> None:
    """Defect class: an article about a finished release files a new card, or the release itself files none."""
    _run([BLOG], checkouts)
    github.issues[0]["state"] = "closed"
    github.writes.clear()
    report, sent = _run([BLOG, LATER_BLOG], checkouts)
    assert (github.writes, sent, report["issues"][0]["action"]) == ([], [], "unchanged")
    _run([BLOG, LATER_BLOG, RELEASE], checkouts)
    assert github.verbs() == ["issue-create", "issue-link"]
    assert RELEASE.link in github.issues[1]["body"] and BLOG.link not in github.issues[1]["body"]


def test_failed_link_is_reported_and_repaired_by_the_next_run(github: FakeGitHub, checkouts: dict[str, Path]) -> None:
    """Defect class: an issue stays outside its stream epic, or its failure stops the other changes."""
    github.fail_link = True
    report, sent = _run([RELEASE, CKNE], checkouts)
    assert report["errors"] == ["site_updates:kubernetes-1.38:RuntimeError", "site_updates:kubestronaut:RuntimeError"]
    assert sent == [] and len(github.issues) == 2
    github.fail_link = False
    github.writes.clear()
    report, sent = _run([RELEASE, CKNE], checkouts)
    assert report["errors"] == [] and github.verbs() == ["issue-link", "issue-link"]
    assert len(sent) == 2


def test_immediate_second_run_finds_the_issue_before_the_search_index_does(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: a rerun right after a failure files the same issue twice."""
    github.index_lags = True
    _run([RELEASE], checkouts)
    _run([RELEASE], checkouts)
    assert github.verbs().count("issue-create") == 1


def test_overlapping_run_waits_and_files_no_second_issue(github: FakeGitHub, checkouts: dict[str, Path]) -> None:
    """Defect class: a manual run beside the timer reads before the timer writes, and both file the release."""
    second = threading.Thread(target=_run, args=([RELEASE], checkouts))

    def overlap() -> None:
        second.start()
        second.join(timeout=0.5)  # without the lock, the second run finishes here and files its own issue

    github.after_read = overlap
    _run([RELEASE], checkouts)
    second.join(timeout=30)
    assert not second.is_alive()
    assert github.verbs().count("issue-create") == 1


def test_reused_issue_gets_a_due_date_once_and_keeps_its_own_text(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: a card that a person filed gets the sources of an exam change without a date (AC-03)."""
    own = (
        "## Acceptance criteria\n- [x] **AC-01** — research\n- [ ] **AC-04** — first part live before 2027-02-15.\n"
        "\nUpdate key: `site-update:kubestronaut`\n"
    )
    github.issues.append({
        "number": 1, "state": "open", "repo": KD, "body": own, "html_url": "https://github.com/x/1",
        "parent_issue_url": "epic", "author_association": "COLLABORATOR",
    })

    def dues() -> dict[str, str | None]:
        rows = task_lifecycle.parse_issue_acceptance_criteria(github.issues[0]["body"])
        return {row["id"]: item_assignment(row["text"])[1] for row in rows}

    report, _ = _run([CKNE, GOLDEN], checkouts)
    assert report["issues"][0]["due"] == "2027-02-14"
    assert github.issues[0]["body"].startswith(own)
    assert dues() == {"AC-01": None, "AC-04": None, "AC-02": "2027-02-14"}
    _run([CKNE, GOLDEN], checkouts)
    assert github.verbs() == ["issue-edit"]

    # A second change with its own later date is not hidden by the first date.
    later = replace(CKNE, event_key="kubedojo:kubestronaut:9", summary="", title="Kubestronaut requires X from June 1, 2027")
    _run([CKNE, GOLDEN, later], checkouts)
    assert dues()["AC-03"] == "2027-06-01"


def test_dry_run_and_missing_checkout_write_nothing(github: FakeGitHub, checkouts: dict[str, Path]) -> None:
    """Defect class: a preview publishes, or an issue is filed with no idea of the affected pages."""
    report, sent = _run([RELEASE, MERGE_COMMIT], checkouts, dry_run=True)
    assert report["issues"][0]["action"] == "created" and "## Outcome" in report["issues"][0]["body"]
    assert report["undecided"] == [MERGE_COMMIT.event_key]
    assert (github.writes, sent) == ([], [])
    report, sent = _run([RELEASE], {})
    assert report["errors"] == ["site_updates:kubernetes-1.38:FileNotFoundError"]
    assert (github.writes, sent) == ([], [])


def test_undecided_item_reaches_the_coordinator_and_files_nothing(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: an item that the rules cannot decide is dropped in silence."""
    report, sent = _run([MERGE_COMMIT], checkouts)
    assert report["undecided"] == [MERGE_COMMIT.event_key] and github.writes == []
    [(recipient, key, body)] = sent
    assert recipient == "claude-kube-dojo" and MERGE_COMMIT.event_key in key and MERGE_COMMIT.link in body


def test_feed_text_cannot_leave_its_code_span_or_autolink(github: FakeGitHub, checkouts: dict[str, Path]) -> None:
    """Defect class: a feed title notifies a GitHub user, or a feed link puts its own markup in a public issue."""
    link = "https://kubernetes.io/x>![t](https://evil.example/p)<!--"
    _run([replace(RELEASE, title="1.38 `@octocat` fixes #1", link=link)], checkouts)
    assert (
        "`1.38 '@octocat' fixes #1` <https://kubernetes.io/x%3E![t](https://evil.example/p)%3C!--> <!-- intake:"
        in github.issues[0]["body"]
    )


def test_new_certification_that_no_page_names_starts_from_the_hub(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: a new certification files a card with no page, or claims that a page names it."""
    news = _item("kubedojo:cncf-announcements:1", "Introducing the Certified Example Engineer (CXEE)")
    _run([news], checkouts)
    assert "No page names the subject yet. Start from this page:\n\n- `src/content/docs/k8s/index.md`\n" in (
        github.issues[0]["body"]
    )


def test_learn_ukrainian_exam_news_goes_to_its_own_repository(
    github: FakeGitHub, checkouts: dict[str, Path],
) -> None:
    """Defect class: news for one site is filed in the other site's repository."""
    news = _item("feed:exam:1", "НМТ: new rules from 1 March 2027", collector="secnews")
    report, sent = _run([news], checkouts)
    [(verb, fields)] = github.writes  # the publisher links it under the epic in the same call
    epic = site_updates.issue_stream_audit.load_registry()["practice"][-1]
    assert (verb, fields["repo"], fields["parent"]) == ("issue-create", LU, epic)
    assert "- `site/src/content/docs/b2/b2-final-exam.mdx`" in fields["body"]
    assert report["issues"][0]["due"] == "2027-03-01"
    assert sent[0][0] == "claude-practice"


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_item("kubedojo:etcd:3.8.0", "KubeDojo watch: etcd 3.8.0"), "etcd-3.8"),
        (_item("kubedojo:helm:4.4.0", "KubeDojo watch: helm 4.4.0"), None),  # not pinned by the site
        (_item("kubedojo:kubernetes:1.37.4", "KubeDojo watch: kubernetes 1.37.4"), None),
        (_item("kubedojo:lf-training:1", "Updated CKA and CKS exams move to Kubernetes v1.38"), "exam-cka-cks"),
        (_item("kubedojo:cncf-announcements:1", "Introducing the Certified Example Engineer (CXEE)"), "exam-CXEE"),
        (_item("kubedojo:cncf-announcements:2", "CKNE is required for Kubestronaut"), "kubestronaut"),
        (_item("kubedojo:lf-training:2", "Ten tips for a new CKA candidate"), "undecided"),
        (_item("kubedojo:kubernetes-blog:1", "Prometheus annotations are deprecated"), "prometheus-deprecation"),
        (
            _item("kubedojo:kubernetes-blog:2", "Scheduling the removal of the kube-proxy IPVS backend"),
            "undecided",
        ),
        (
            _item("kubedojo:cncf-curriculum:commit-1", "x", summary="Update the CKA curriculum to v1.38"),
            "exam-cka",
        ),
        (_item("usn:USN-1", "OpenJDK NMT memory tracking flaw", collector="secnews"), None),
        # The programme pages keep a notice after its date.
        (_item("kubedojo:kubestronaut:1", "Starting February 15, 2026, CKNE is required for Kubestronaut."), None),
    ],
)
def test_rules_match_source_keywords_and_versions(item: IntakeItem, expected: str | None) -> None:
    """Defect class: a rule files noise, or misses an exam, a pinned tool or a deprecation (AC-01)."""
    matched = site_updates.match_item(item, pinned=frozenset({"etcd", "kubernetes"}), today=date(2026, 12, 23))
    if expected is None:
        assert matched is None
        return
    assert matched is not None and matched[0] is site_updates.KUBEDOJO
    subject = matched[1]
    assert (subject.key if subject else "undecided") == expected.lower()


def test_collector_keeps_a_tool_retirement_headline() -> None:
    """Defect class: the feed filter drops a retired tool, so no later step can see it."""
    title = "Ingress NGINX Retirement: What You Need to Know"
    assert kubedojo._announcement_topic("kubernetes-blog", title, "", ("kubernetes",)) == "kubernetes"


def test_run_command_files_site_updates_and_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: the scheduled command never calls the step, or hides its failure behind exit 0."""
    seen: list[Any] = []

    def failing(items: list[IntakeItem], *, checkouts: dict[str, Path], **options: Any) -> dict[str, Any]:
        seen.append(([item.event_key for item in items], checkouts["kube-dojo"], options["dry_run"], options["state_dir"]))
        return {"issues": [], "undecided": [], "errors": ["site_updates:kubernetes-1.38:RuntimeError"]}

    monkeypatch.setattr(runner, "file_site_updates", failing)
    monkeypatch.setattr(
        runner, "collect_kubedojo", lambda **_kw: CollectorResult(collector="kubedojo", status="ok", items=(RELEASE,)),
    )
    # The item is already stored. The step still sees it, so a failed write is repaired later.
    monkeypatch.setattr(runner, "fetch_existing_event_keys", lambda **_kw: {RELEASE.event_key})
    monkeypatch.setattr(runner, "persist_items", lambda *_a, **_kw: {"created": 0, "updated": 1, "errors": []})
    code = runner.main([
        "run", "--collectors", "kubedojo", "--no-llm", "--json",
        "--kubedojo-repo", str(tmp_path), "--state-dir", str(tmp_path / "state"),
    ])
    assert seen == [([RELEASE.event_key], tmp_path, False, tmp_path / "state")]
    assert code == 1
    assert json.loads(capsys.readouterr().out)["errors"] == ["site_updates:kubernetes-1.38:RuntimeError"]
