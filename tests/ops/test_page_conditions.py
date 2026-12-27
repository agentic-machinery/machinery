"""Exercise the enqueue boundary with synthetic GitHub and finished dispatcher runs."""

import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.ops import page_conditions
from lu_machinery.ops import page_proof as proof
from lu_machinery.orchestration.merge_queue_keeper import KeeperError
from lu_machinery.publish import github as publisher
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.ops.test_page_proof import HEAD, LIFE, PAGE, RECORD, SOUND
from tests.ops.test_page_proof import site as page_site
from tests.publish.test_pr_merge_squash_scan import enqueue_transport
from tests.test_ci_recovery import recover
from tests.test_ci_recovery import setup as recovery_setup

site = page_site
setup = recovery_setup


@pytest.mark.parametrize("case", [
    "wrong PR", "wrong record", "green", "hidden", "unrelated", "unreadable", "moved", "truncated",
    "live check only", "thread", "receipt only", "partial GraphQL", "renamed record", "unreadable switch",
])
def test_bad_page_never_reaches_queue_and_unrelated_work_still_lands(
    case, site, synthetic_opsec, monkeypatch, capsys,
):
    """A green CI rollup cannot replace either live teacher conditions or exact-head publication proof."""
    root, record, api = site
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)
    monkeypatch.setattr(publisher.gate, "catalog", lambda: {"public": {"github": proof.SITE, "default": True}})
    path = {"hidden": LIFE, "unreadable switch": LIFE, "unrelated": "README.md", "receipt only": SOUND}.get(case, RECORD)
    if case == "live check only":
        path = f"plans/teacher-reads/live-checks/{PAGE}.json"
        api[f"contents/{path}?ref={HEAD}"] = {"content": "e30="}
    files = [{"filename": path, "status": "modified"}]
    if case == "renamed record":
        files = [{"filename": "other.json", "previous_filename": RECORD, "status": "renamed"}]
    comments, login = proof.closeout_cli.load_pull_request_comments(root, proof.SITE, 42)
    if case == "live check only":
        comments = []
    monkeypatch.setattr(publisher, "_refuse_incomplete_seats", lambda *_: (files, comments, login))
    api["pulls/42"].update(changed_files=2 if case == "truncated" else 1, title="Page", body="Refs #3", comments=len(comments))
    if case == "moved":
        api["pulls/42"]["head"]["sha"] = "0" * 40
    if case == "unreadable":
        api["pulls/42"] = None
    if case == "wrong PR":
        for step, n in [("ukrainian_check", 4), ("final_read", 8)]:
            link = record["verdicts"][step].replace("/42#", "/41#")
            record["verdicts"][step] = api[f"issues/comments/{n}"]["html_url"] = link
    if case in {"wrong record", "receipt only", "renamed record"}:
        record["task"] = "first"  # two answers, just one task
    for name in (RECORD, SOUND, "plans/workflow/a1.json", LIFE):
        raw = json.dumps(record).encode() if name == RECORD else (
            b'{"published":false}' if name == LIFE else (root / name).read_bytes())
        api[f"contents/{name}?ref={HEAD}"] = {"content": base64.b64encode(raw).decode()}

    calls, writes = [], []
    history = root / f"page-history/{PAGE}.json"
    original = history.read_bytes()

    def get(endpoint):
        calls.append(endpoint)
        if case == "unreadable switch" and LIFE in endpoint:
            raise OSError("private")
        return api.get(endpoint)

    monkeypatch.setattr(proof, "github", lambda *_: get)
    transport = enqueue_transport(writes, head=HEAD, number=42)

    def send(args, **kwargs):
        if args[-2:] != ["--input", "-"]:
            return transport(args, **kwargs)
        payload = json.loads(kwargs["input"])
        key = "reviewThreads" if "reviewThreads" in payload["query"] else "reviews"
        calls.append(key)
        nodes = [{"id": "T", "isResolved": False, "path": RECORD}] if key == "reviewThreads" and case == "thread" else []
        pull = {"headRefOid": HEAD, key: {"nodes": nodes, "totalCount": len(nodes), "pageInfo": {"hasNextPage": False}}}
        result = {"data": {"repository": {"pullRequest": pull}}}
        if case == "partial GraphQL":
            result["errors"] = [{"message": "private transport error"}]
        return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

    # The product package is separate from machinery. Model only its two function interfaces.
    def teacher(pr, records):
        assert pr["number"] == 42 and pr["headRefOid"] == HEAD and pr["body"] == "Refs #3"
        assert pr["comments"] == comments and pr["reviews"] == []
        assert pr["files"] == [{"path": path}]

        def tickets(data, *, root):
            path = root / Path("plans/teacher-reads") / f"{PAGE}.json"
            if not path.is_file():
                return []
            verdicts = json.loads(path.read_text(encoding="utf-8"))["verdicts"]
            return [f"{PAGE}: {step} verdict must be on this PR or its page ticket" for step, url in verdicts.items()
                    if f"/{data['number']}#" not in url]

        product = SimpleNamespace(
            check_open_conditions=lambda pr_data: ["unresolved review thread"] if pr_data["reviewThreads"] else [],
            check_linked_tickets=tickets,
        )
        return page_conditions._site_faults(product, pr, records)

    # Patch the isolated product call, keeping the real conditions adapter, proof and publisher.
    monkeypatch.setattr("lu_machinery.ops.page_conditions.teacher_conditions", teacher)
    code = publisher.main(
        ["pr-merge", "--repo", proof.SITE, "--number", "42", "--match-head", HEAD, "--expect-queue", "true"],
        runner=send,
    )
    err = capsys.readouterr().err
    assert history.read_bytes() == original
    if case in {"green", "hidden", "unrelated", "live check only"}:
        assert code == 0 and len(writes) == 1 and writes[0]["variables"]["head"] == HEAD, err
        if case == "green":
            assert "reviewThreads" in calls and f"contents/{SOUND}?ref={HEAD}" in calls
        elif case == "live check only":
            assert "reviewThreads" in calls and f"contents/{RECORD}?ref={HEAD}" not in calls
        elif case == "hidden":
            assert "bio/person  hidden, not checked" in err and "reviewThreads" not in calls
        else:
            assert calls == ["pulls/42"]
    else:
        assert code == 2 and not writes, err
        if case == "wrong PR":
            assert len([line for line in err.splitlines() if PAGE in line and "page ticket" in line]) == 2
        elif case in {"wrong record", "receipt only", "renamed record"}:
            assert PAGE in err and "teacher_read" in err and "one task per answer" in err
        elif case == "thread":
            assert PAGE in err and "unresolved review thread" in err
        else:
            assert "unknown" in err and "private" not in err


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize("route", ["keeper", "run-rerun"])
def test_unreadable_pr_cannot_spend_recovery_or_bypass_gate_via_keeper(setup, route, monkeypatch):
    root, transport = setup
    monkeypatch.setattr(proof, "SITE", "unit/public")
    transport.removed = route == "run-rerun"
    transport.conclusion = "cancelled"
    transport.artifacts_response = {"total_count": 0, "artifacts": []}
    transport.proof.update(diagnosis="infrastructure", undermines_approval=False)
    transport.proof.pop("queue_group_diff")
    transport.jobs = [{"id": 456, "status": "completed", "conclusion": "cancelled",
                       "steps": [{"name": "checkout", "conclusion": "cancelled"}]}]
    with pytest.raises(KeeperError if route == "keeper" else publisher.gate.PublishBlocked, match="unknown"):
        recover(setup, route)
    assert not transport.writes
    assert publisher.recovery.first_attempt(
        publisher.recovery.ledger_path(root), "github.com/unit/public", 42, transport.head,
    ) is None


def test_rate_limit_reaches_keeper_with_reset_time(monkeypatch):
    """Treating rate exhaustion as one PR failure would continue the keeper sweep."""
    def limited(_):
        raise publisher.github_client.GitHubRateLimited(9001)

    monkeypatch.setattr(proof, "github", lambda *_: limited)
    with pytest.raises(publisher.github_client.GitHubRateLimited) as error:
        page_conditions.check(42, HEAD, ([], [], "seat"), None, None, {})
    assert error.value.reset_at == 9001


def test_restored_page_with_removed_record_still_checks_review_threads(site, monkeypatch):
    """Decoding a deleted reading blocks rollback. Skipping conditions instead would hide open objections."""
    from tests.ops.test_page_proof import PERSON, restored_life

    _, _, api = site
    index, *_ = restored_life(api)
    record = f"plans/teacher-reads/{PERSON}.json"
    files = [{"filename": name, "status": "removed" if name == record else "modified"} for name in (LIFE, index, record)]
    api["pulls/42"].update(changed_files=len(files), title="Restore", body="Refs #3", comments=0)
    threads = []

    def conditions(pr, records):
        assert not records and {"path": record} in pr["files"]
        return ["unresolved"] if pr["reviewThreads"] else []

    monkeypatch.setattr(page_conditions, "teacher_conditions", conditions)
    monkeypatch.setattr(page_conditions, "_connection", lambda *args: threads if args[-2] == "reviewThreads" else [])
    args = (42, HEAD, (files, [], "seat"), None, None, {})
    assert page_conditions.check(*args) is None
    threads.append({"id": "T", "isResolved": False, "path": record})
    assert "unresolved" in page_conditions.check(*args)
