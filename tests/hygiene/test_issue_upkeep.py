"""Daily issue-upkeep report (#2205): duplicate evidence, already-fixed evidence, fail-closed coverage."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from lu_machinery.ci import check_issue_task_quality as checker
from lu_machinery.hygiene import issue_upkeep as upkeep
from lu_machinery.orchestration import fleet_repos

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
FUTURE_WALL_CLOCK = datetime(2027, 6, 1, 0, 0, tzinfo=UTC)


class _FutureDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FUTURE_WALL_CLOCK.astimezone(tz) if tz is not None else FUTURE_WALL_CLOCK.replace(tzinfo=None)


TEMPLATE = [
    "Both auditor reports retained privately and hash-bound; coverage reported against the frozen list.",
    "Frozen file list (git ls-files globs, private IaC paths) with its SHA-256 recorded on the parent.",
    "Each confirmed finding filed as an owner-lane issue with a DoR and DoD and linked here.",
    "Brief template critiqued for domain fit and adversarial scope and bound to its hash.",
]


def issue(repository, number, title, body="", created="2026-11-01T00:00:00Z"):
    return {"repository": repository, "number": number, "title": title, "body": body, "created_at": created}


def test_duplicates_need_stated_title_or_near_copied_body_evidence_and_never_pair_boilerplate_or_siblings():
    """Defect class: duplicate false positives (shared boilerplate, template siblings, negated statements)
    and false negatives (stated duplicates, near-identical titles across repositories, copied bodies)."""
    copied = "\n".join([
        "The dispatcher forgets the worktree path after its own process crashes mid-launch.",
        "Settlement then cannot reap the worktree and the branch stays on the remote forever.",
        "Acceptance: a crashed launch leaves a task record that still names its worktree path.",
    ])
    boiler = "Owner stabilization order: smallest change that delivers the outcome, reuse existing code."
    rows = upkeep.find_duplicates(
        [
            issue("o/a", 10, "Verdict recorder refuses Ukrainian approvals", created="2026-11-01T00:00:00Z"),
            issue("o/b", 20, "Verdict recorder refuses Ukrainian approvals.", created="2026-11-02T00:00:00Z"),
            issue("o/a", 11, "Queue keeper drops ejected PRs", "Duplicate of #12, same failing job."),
            issue("o/a", 12, "Merge keeper loses ejected entries", "This is not a duplicate of #11."),
            issue("o/a", 13, "Security audit slice 2: review tooling", "\n".join([*TEMPLATE, "Scope: review tooling and the merge publisher.", "Owner lane: review tooling and its recorder."])),
            issue("o/a", 14, "Security audit slice 4: host code", "\n".join([*TEMPLATE, "Scope: host-touching code and timers under units.", "Owner lane: host code, launchers and timers."])),
            issue("o/a", 15, "Tmp sweep misses stale sockets", f"{boiler}\nThe sweep keeps unix sockets older than a week in /tmp."),
            issue("o/a", 16, "Retention leaves pytest dirs", f"{boiler}\nPytest run directories stay after their owner exited."),
            issue("o/a", 17, "Branch sweep skips forks", f"{boiler}\nFork branches never get a disposition from the sweep."),
            issue("o/a", 18, "Dispatch loses worktree path", copied),
            issue("o/c", 19, "Dispatcher forgets its worktree", f"Seen again today.\n{copied}"),
        ],
        title_ratio=upkeep.DEFAULT_TITLE_RATIO,
        body_overlap=upkeep.DEFAULT_BODY_OVERLAP,
    )
    pairs = {(r["issue"]["repository"], r["issue"]["number"], r["duplicate_of"]["number"]): r for r in rows}
    assert set(pairs) == {("o/b", 20, 10), ("o/a", 11, 12), ("o/c", 19, 18)}
    assert [e["kind"] for e in pairs[("o/b", 20, 10)]["evidence"]] == ["title"]
    assert pairs[("o/b", 20, 10)]["evidence"][0]["text"][1] == "Verdict recorder refuses Ukrainian approvals."
    assert pairs[("o/a", 11, 12)]["evidence"] == [{"kind": "stated", "text": "Duplicate of #12"}]
    body = pairs[("o/c", 19, 18)]["evidence"]
    assert [e["kind"] for e in body] == ["body"] and body[0]["overlap"] == 1.0 and len(body[0]["text"]) == 3


def _node(number, *, updated="2026-12-05T00:00:00Z", events=(), more=None, parent=None):
    return {
        "number": number, "title": f"Issue {number}", "body": "", "createdAt": "2026-10-01T00:00:00Z",
        "updatedAt": updated, "assignees": {"nodes": []}, "parent": parent,
        "timelineItems": {"pageInfo": {"hasNextPage": more is not None, "endCursor": more}, "nodes": list(events)},
    }


def _ref(number, *, merged, closes=False, merged_at="2026-11-20T00:00:00Z", repository="o/a"):
    return {"willCloseTarget": closes, "source": {
        "__typename": "PullRequest", "number": number, "title": f"PR {number}", "merged": merged,
        "mergedAt": merged_at if merged else None, "mergeCommit": {"oid": f"{number:040d}"} if merged else None,
        "repository": {"nameWithOwner": repository}}}


def _fleet(monkeypatch, tmp_path, pages, audits):
    """Three fleet repositories behind the GitHub transport: ``o/a`` (default, own stream roots), ``o/b`` and ``o/c``."""
    catalog = {
        "a": fleet_repos.FleetRepo(key="a", github="o/a", local_name="a", role="public-monorepo", default=True),
        "b": fleet_repos.FleetRepo(key="b", github="o/b", local_name="b", role="sibling"),
        "c": fleet_repos.FleetRepo(key="c", github="o/c", local_name="c", role="sibling"),
    }
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *a, **k: catalog)
    monkeypatch.setattr(fleet_repos, "default_repo_key", lambda _repos: "a")
    monkeypatch.setattr(
        fleet_repos, "resolve_active_fleet_repo",
        lambda key, **_kwargs: SimpleNamespace(active_github=catalog[key].github, repo=catalog[key]),
    )
    monkeypatch.setattr(upkeep, "_registry_roots", lambda slug: {"lane": [1]} if slug == "o/a" else None)
    monkeypatch.setattr(checker, "live_audit", lambda slug, registry, root=None: audits(slug))
    monkeypatch.setattr(upkeep, "state_root", lambda root=None: tmp_path)
    monkeypatch.setattr(upkeep, "product_root", lambda root=None: tmp_path)
    # Pin ambient wall clock far past 2026-12-19 so any test leaking datetime.now(UTC) fails immediately.
    monkeypatch.setattr(upkeep, "datetime", _FutureDatetime)
    calls = []

    def run(args, **_kwargs):
        assert args[:3] == ["gh", "api", "graphql"]
        fields = dict(a.split("=", 1) for a in args[4:] if "=" in a)
        calls.append(fields)
        slug = f"{fields['owner']}/{fields['name']}"
        answer = pages(slug, fields)
        if isinstance(answer, SimpleNamespace):  # a transport result the case builds itself
            return answer
        if answer is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": answer}), stderr="")

    monkeypatch.setattr(upkeep.github_client, "run", run)
    return calls


def _listing(nodes):
    return {"repository": {"issues": {
        "totalCount": len(nodes), "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}


def test_already_fixed_classifies_closing_merged_and_unmerged_references_across_timeline_pages(monkeypatch, tmp_path):
    """Defect class: already-fixed evidence misclassified (an unmerged PR counted, a closing PR not ranked
    first, a merge on a later timeline page missed) or a registered stream root reported as fixed."""
    audit = {"repository": "o/a", "membership_complete": True, "incomplete_nodes": [], "orphans": [],
             "multi_homed": [], "effective_membership": {"2": {"unique_stream": True}, "3": {"unique_stream": True},
                                                         "4": {"unique_stream": True}, "5": {"unique_stream": True}}}
    nodes = [
        _node(1, events=[_ref(90, merged=True)]),  # the stream root itself
        _node(2, events=[_ref(91, merged=True), _ref(92, merged=True, closes=True)]),
        _node(3, updated="2026-11-25T00:00:00Z", events=[_ref(93, merged=False, closes=True)], more="c1"),
        _node(4, events=[_ref(95, merged=False, closes=True)]),
        _node(5, updated="2026-11-10T00:00:00Z", events=[_ref(96, merged=True, repository="o/b")]),
    ]

    def pages(slug, fields):
        if slug in ("o/b", "o/c"):
            return _listing([])
        if "number" in fields:  # the second timeline page of issue 3
            assert (fields["number"], fields["timeline"]) == ("3", "c1")
            return {"repository": {"issue": {"timelineItems": {
                "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [_ref(94, merged=True)]}}}}
        return _listing(nodes)

    calls = _fleet(monkeypatch, tmp_path, pages, lambda slug: audit)
    report = upkeep.build_report(now=NOW)
    assert report["coverage"] == "complete"
    fixed = {row["number"]: row for row in report["already_fixed"]}
    assert list(fixed) == [2, 5, 3]  # closing first, then untouched since the merge
    assert fixed[2]["evidence"] == "closing_reference"
    assert [p["number"] for p in fixed[2]["pull_requests"]] == [92, 91]
    assert fixed[2]["pull_requests"][0]["merge_commit"] == f"{92:040d}"
    assert fixed[3]["evidence"] == "merged_reference" and [p["number"] for p in fixed[3]["pull_requests"]] == [94]
    assert fixed[3]["updated_after_last_merge"] is True
    assert fixed[5]["pull_requests"][0]["repository"] == "o/b" and fixed[5]["updated_after_last_merge"] is False
    assert {c.get("timeline") for c in calls if "number" in c} == {"c1"}
    assert all("mutation" not in c["query"] for c in calls)  # read-only


def test_failed_reads_mark_coverage_incomplete_and_never_list_unread_issues_as_ownerless_or_stale(monkeypatch, tmp_path, capsys):
    """Defect class: fail-open coverage, where a failed issue read or membership audit reports a repository
    clean, or lists every issue as having no stream epic, and the run still exits 0; and wall-clock
    determinism, where ``main()`` leaks ambient ``datetime.now(UTC)`` instead of honoring an explicit ``now``."""
    old = "2026-10-01T00:00:00Z"
    complete = {"repository": "o/a", "membership_complete": True, "incomplete_nodes": [], "orphans": [],
                "multi_homed": [], "effective_membership": {"2": {"unique_stream": True}}}
    refused = SimpleNamespace(returncode=75, stdout="", stderr="", github_result=upkeep.github_client.Result(
        status=403, error="github_rate_limited", reason="budget"))

    def pages(slug, fields):
        if slug == "o/a":
            return _listing([_node(2)])
        if slug == "o/b":  # 7 hangs under an o/c issue; 8 has no parent
            return _listing([_node(7, updated=old, parent={"number": 40, "repository": {"nameWithOwner": "o/c"}}),
                             _node(8, updated=old)])
        return refused  # o/c: the shared budget refuses the read (a result, not an exception)

    _fleet(monkeypatch, tmp_path, pages, lambda slug: complete)
    assert upkeep.main([], now=NOW) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["report"] == "issue-upkeep-2026-12-06.json"
    assert summary["coverage"] == "incomplete"
    assert summary["incomplete"] == {"b": ["membership_audit_incomplete"], "c": ["rate_limited"]}
    report = upkeep.read_latest(tmp_path / "batch_state" / "reports", now=NOW)
    assert report["status"] == "ok" and report["repositories"]["c"]["open_total"] is None
    assert report["generated_at"] == "2026-12-06T12:00:00Z"
    assert report["age_s"] == 0 and report["report_outdated"] is False
    assert report["no_stream_epic"] == []  # o/b chains run through o/c, which was never read
    assert [row["number"] for row in report["stale"]] == [7, 8]  # o/b was read; its staleness is evidence

    # Once every repository reads but the rooted audit is incomplete, still no membership rows anywhere.
    incomplete = {**complete, "membership_complete": False, "incomplete_nodes": [1], "effective_membership": {}}
    monkeypatch.setattr(checker, "live_audit", lambda slug, registry, root=None: incomplete)
    monkeypatch.setattr(upkeep.github_client, "run", lambda args, **k: SimpleNamespace(
        returncode=0, stdout=json.dumps({"data": _listing([_node(2)])}), stderr=""))
    report = upkeep.build_report(now=NOW)
    assert {key: entry["incomplete_codes"] for key, entry in report["repositories"].items()} == {
        "a": ["membership_audit_incomplete"], "b": ["membership_audit_incomplete"], "c": ["membership_audit_incomplete"]}
    assert report["no_stream_epic"] == []
