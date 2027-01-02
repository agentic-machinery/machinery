"""The permanent history of a content page: what was done to it outlives telemetry and messages (#2805)."""

from __future__ import annotations

import json
import logging
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery import regular_prompts
from lu_machinery.api import page_history, page_life
from lu_machinery.api.monitor_context import MonitorContext, fixture_context
from lu_machinery.api.snapshot_collector import _project_task
from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import store
from lu_machinery.fleet_comms import authority
from lu_machinery.fleet_comms.artifacts import ArtifactStore, ArtifactStoreError
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.telemetry import emit
from tests.api.test_page_life import _populate_sample_repo, _write_json

PAGE = "bio/oleksa-dovbush"
NOW = datetime(2026, 12, 25, 11, 0, 0, tzinfo=UTC)


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MonitorContext:
    """A content repository with the page, and empty task, telemetry and message stores."""
    _populate_sample_repo(tmp_path / "content")
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    context = fixture_context(tmp_path)
    monkeypatch.setenv("LU_TASKS_DIR", str(context.roots.resolved_tasks_dir))
    context.roots.resolved_tasks_dir.mkdir(parents=True, exist_ok=True)
    return context


@pytest.fixture
def seats(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store accepts the seats and task ids this file writes to."""
    monkeypatch.setattr(authority, "_load_roster",
                        lambda: (frozenset({"codex", "claude-cto", "write-dovbush", "hidden"}), True))


def _record(task_id: str, **fields: Any) -> dict[str, Any]:
    return {"task_id": task_id, "run_nonce": "d" * 32, "status": "done", "agent": "agy", "model": "gemini-4-neon-high",
            "repo": "public", "finished_at": "2026-12-25T10:00:00Z", **fields}


def _telemetry(ctx: MonitorContext, *events: dict[str, Any]) -> None:
    public = ctx.roots.batch_state_dir / "telemetry" / "events" / "public"
    public.mkdir(parents=True, exist_ok=True)
    (public / "2026-12-25.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def _page(ctx: MonitorContext, tmp_path: Path) -> dict[str, Any]:
    """The page as the call shows it after one refresh of the collector."""
    snapshot = page_life.collect_page_life_snapshot(ctx, repo_root=tmp_path / "content", now=datetime.now(UTC))
    detail = page_life.project_detail_response(snapshot, kind="bio", slug="oleksa-dovbush")
    assert detail is not None
    return detail["page"]


def _send(tmp_path: Path, body: str, *, sender: str = "claude-cto", recipient: str = "codex", **fields: Any) -> str:
    with AuthorityService(root=tmp_path / "plane") as service:
        return service.publish_message(sender=sender, body=body, recipients=(recipient,),
                                       idempotency_key=body[:40], **fields).message_id


def test_a_page_keeps_tasks_reviews_and_orders_after_telemetry_and_messages_are_deleted(
    ctx: MonitorContext, tmp_path: Path, seats: None,
) -> None:
    """Defect class: a task, an earlier run of the same task or why it failed, a review or an order disappears from its page once
    telemetry, the task record and the messages are past their retention."""
    writer = _record("write-dovbush", page=PAGE)
    review = _record("review-dovbush", pr=14558)
    _telemetry(
        ctx,
        emit.settlement_event({**writer, "run_nonce": "e" * 32, "status": "timeout", "kill_reason": "hard_timeout"}, now=NOW),
        emit.settlement_event(writer, now=NOW),
        emit.settlement_event(review, now=NOW),
        emit.review_round_event(review, pr=14558, reviewed_sha="c" * 40, review_round=1, verdict="APPROVED", now=NOW),
    )
    _write_json(ctx.roots.resolved_tasks_dir / "write-dovbush.json", writer)
    orders = {
        _send(tmp_path, "Write the page", recipient="write-dovbush"),
        _send(tmp_path, f"Decision: {PAGE} goes first"),
        _send(tmp_path, "Labelled", provenance={"Source": "cto", "Agent": "claude-cto", "Page": PAGE}),
    }
    _send(tmp_path, "Another page, bio/oleksa-dovbush-two, waits")

    def seen() -> tuple[set[tuple[str, str, str | None]], list[str], set[str], str]:
        page = _page(ctx, tmp_path)
        verdicts = [row["verdict"] for pull in page["pull_requests"] for row in pull["verdicts"]]
        return ({(task["task_id"], task["run_nonce"], task.get("cause")) for task in page["tasks"]}, verdicts,
                {message["message_id"] for message in page["history"]["messages"]}, page["history"]["state"])

    expected = ({("write-dovbush", "d" * 32, None), ("write-dovbush", "e" * 32, "process_deadline_timeout"), ("review-dovbush", "d" * 32, None)},
                ["APPROVED"], orders, "ok")
    assert seen() == expected
    written = (ctx.roots.batch_state_dir / "page-history/bio/oleksa-dovbush.json").read_bytes()
    assert seen() == expected
    assert (ctx.roots.batch_state_dir / "page-history/bio/oleksa-dovbush.json").read_bytes() == written

    shutil.rmtree(ctx.roots.batch_state_dir / "telemetry")
    shutil.rmtree(ctx.roots.resolved_tasks_dir)
    shutil.rmtree(tmp_path / "plane")
    assert seen() == expected


def test_a_page_no_workflow_lists_yet_keeps_its_tasks_and_reviews(ctx: MonitorContext, tmp_path: Path) -> None:
    """Defect class: work on a page that is not planned yet, or whose kind has no workflow, is never recorded, so it
    is gone when the page appears after the retention of telemetry."""
    review = _record("review-kyiv", page="hist/kyiv")
    _telemetry(ctx, emit.settlement_event(_record("write-kyiv", page="hist/kyiv"), now=NOW),
               emit.settlement_event(review, now=NOW),
               emit.review_round_event(review, pr=5, reviewed_sha="c" * 40, review_round=1, verdict="APPROVED", now=NOW))
    _page(ctx, tmp_path)
    kept = page_history.read(ctx.roots.batch_state_dir, "hist/kyiv")
    assert [row["task_id"] for row in kept["tasks"]] == ["review-kyiv", "write-kyiv"]
    assert [(row["task_id"], row["verdict"], row["reviewer_family"]) for row in kept["verdicts"]] == [
        ("review-kyiv", "APPROVED", "google")]


def test_two_writers_at_once_lose_nothing_and_an_event_stands_once(tmp_path: Path) -> None:
    """Defect class: a writer replaces the file with a copy it read before another writer added its row, or the same
    event recorded by both stands there twice."""
    writers, each = 8, 5
    start = threading.Barrier(writers)

    def write(number: int) -> None:
        start.wait(timeout=20)
        for index in range(each):
            rows = [_record(f"task-{number}-{index}"), _record("shared", status="failed" if index % 2 else "done")]
            page_history.add(tmp_path, PAGE, {"tasks": [page_history.task_row(row, match_kind="page_label")
                                                        for row in rows]}, wait_s=20)

    with ThreadPoolExecutor(writers) as pool:
        for written in [pool.submit(write, number) for number in range(writers)]:
            written.result(timeout=60)
    names = [row["task_id"] for row in page_history.read(tmp_path, PAGE)["tasks"]]
    assert sorted(names) == sorted(["shared", *(f"task-{n}-{i}" for n in range(writers) for i in range(each))])


def test_a_later_version_completes_a_row_and_never_makes_a_private_one_public(tmp_path: Path) -> None:
    """Defect class: a second source of the same event erases what the first one knew, or brings back the details of
    a task that turned out to be private."""
    def add(**fields: Any) -> dict[str, Any]:
        private = fields.pop("private", False)
        row = page_history.task_row(_record("t", **fields), match_kind="page_label", private=private)
        return page_history.add(tmp_path, PAGE, {"tasks": [row]})["tasks"][0]

    add(result_sha256="a" * 64)
    completed = add(pr=7, finished_at="2026-12-25T10:05:00Z")
    assert (completed["result_sha256"], completed["pr"]) == ("a" * 64, 7)
    assert add(private=True).keys() & {"agent", "model", "pr", "result_sha256"} == set()
    assert add(pr=7, finished_at="2026-12-25T10:09:00Z").keys() & {"agent", "model", "pr", "result_sha256"} == set()


def _kept(ctx: MonitorContext) -> dict[str, Any]:
    return page_history.read(ctx.roots.batch_state_dir, PAGE)


def test_an_archived_review_keeps_its_profile_while_its_verdict_is_still_in_telemetry(
    ctx: MonitorContext, tmp_path: Path,
) -> None:
    """Defect class: the review's task record is archived before its verdict leaves telemetry, and the poorer verdict
    erases the profile from the page's record or is judged without it, so a proved step falls back."""
    review = _record("review-dovbush", pr=14558, review_profile="ukrainian")
    _telemetry(ctx, emit.settlement_event(review, now=NOW), emit.review_round_event(
        review, pr=14558, reviewed_sha="c" * 40, review_round=1, verdict="APPROVED", now=NOW))
    record = ctx.roots.resolved_tasks_dir / "review-dovbush.json"
    _write_json(record, review)

    def profiles() -> tuple[list[str], list[str]]:
        page = _page(ctx, tmp_path)
        return ([row.get("review_profile") for pull in page["pull_requests"] for row in pull["verdicts"]],
                [row.get("review_profile") for row in _kept(ctx)["verdicts"]])

    assert profiles() == (["ukrainian"], ["ukrainian"])
    record.unlink()
    assert profiles() == (["ukrainian"], ["ukrainian"])


def test_a_second_run_of_a_task_takes_nothing_from_the_first(ctx: MonitorContext, tmp_path: Path) -> None:
    """Defect class: a run whose settlement is not in telemetry is recorded for good with the agent, the cost and the
    pull requests of an earlier run of the same task, or that failed run is named as the author of the page."""
    path = "plans/bio-drafts/oleksa-dovbush/draft.md"
    first = _record("write-dovbush", run_nonce="e" * 32, page=PAGE, status="failed", agent="claude",
                    model="claude-opus-5-6", pr=11, duration_s=70)
    _telemetry(ctx, {**emit.settlement_event(first, now=NOW), "vendor_cost_usd": 3.5})
    _page(ctx, tmp_path)
    _write_json(ctx.roots.resolved_tasks_dir / "write-dovbush.json", _record(
        "write-dovbush", page=PAGE, owned_paths=[path], mode="workspace-write", finished_at="2026-12-25T10:30:00Z"))
    page = _page(ctx, tmp_path)
    runs = {row["run_nonce"]: row for row in _kept(ctx)["tasks"]}
    assert runs["e" * 32]["vendor_cost_usd"] == 3.5 and len(runs) == 2
    second = runs["d" * 32]
    assert second["agent"] == "agy" and not {"vendor_cost_usd", "prs", "duration_s"} & second.keys()
    assert [step["who"] for step in page["steps"] if path in str(step.get("proof"))] == [["gemini-4-neon-high"]]


def test_a_failed_attempt_on_the_same_files_is_no_author(ctx: MonitorContext, tmp_path: Path) -> None:
    """Defect class: the model of an attempt that failed is shown beside the one that wrote the page."""
    path = "plans/bio-drafts/oleksa-dovbush/draft.md"
    for nonce, fields in (("e" * 32, {"status": "failed", "agent": "codex", "model": "gpt-6.2-sol"}), ("d" * 32, {})):
        _write_json(ctx.roots.resolved_tasks_dir / "write-dovbush.json", _record(
            "write-dovbush", run_nonce=nonce, page=PAGE, owned_paths=[path], mode="workspace-write", **fields))
        page = _page(ctx, tmp_path)
    assert len(page["tasks"]) == 2
    assert [step["who"] for step in page["steps"] if path in str(step.get("proof"))] == [["gemini-4-neon-high"]]


def test_a_later_write_of_a_settled_task_keeps_its_pull_requests_and_granted_paths(
    ctx: MonitorContext, tmp_path: Path,
) -> None:
    """Defect class: the dispatcher and the collector read different parts of one task record, so each write drops
    what the other found: the pull requests the task opened and the paths granted to it later."""
    slug = emit.load_fleet_repos()["public"].github
    settled = _record("write-dovbush", page=PAGE, pr=5, opened_prs=[f"{slug}#7"], owned_paths=["plans/a.md"],
                      owned_path_grants=[{"owned_paths": ["plans/b.md"]}])
    path = store.record_path("write-dovbush")

    def lists() -> tuple[list[int], list[str]]:
        [row] = _kept(ctx)["tasks"]
        return row["prs"], row["owned_paths"]

    store.replace({**settled, "status": "running", "finished_at": None}, path)
    store.replace(settled, path)
    assert lists() == ([5, 7], ["plans/a.md", "plans/b.md"])
    _page(ctx, tmp_path)
    store.replace({**settled, "opened_prs": None, "owned_path_grants": None, "worktree_disposition": "removed"}, path)
    assert lists() == ([5, 7], ["plans/a.md", "plans/b.md"])


def test_a_damaged_record_is_shown_as_a_fault_and_never_overwritten(ctx: MonitorContext, tmp_path: Path) -> None:
    """Defect class: a record that cannot be read is replaced by a new one, so the page's past is lost silently."""
    path = ctx.roots.batch_state_dir / "page-history/bio/oleksa-dovbush.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"schema_version": "page-history.v1", "tasks": [', encoding="utf-8")
    damaged = path.read_bytes()
    _telemetry(ctx, emit.settlement_event(_record("write-dovbush", page=PAGE), now=NOW))
    page = _page(ctx, tmp_path)
    assert (page["history"]["state"], page["history"]["reason"]) == ("fault", "record_damaged")
    assert [task["task_id"] for task in page["tasks"]] == ["write-dovbush"]
    assert path.read_bytes() == damaged


def test_a_settled_task_stands_in_its_pages_record_and_a_failed_write_never_unsettles_it(
    ctx: MonitorContext, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Defect class: a task is missing until the next refresh, or a full or read-only disk under the page's record
    makes a finished task fail or leaves no trace in its log and on the page."""
    def settle(task_id: str) -> str:
        path = store.record_path(task_id)
        store.replace({**_record(task_id, page=PAGE), "status": "running", "finished_at": None}, path)
        store.replace(_record(task_id, page=PAGE), path)
        return store.read(task_id)["status"]

    assert settle("first") == "done"
    assert [row["task_id"] for row in page_history.read(ctx.roots.batch_state_dir, PAGE)["tasks"]] == ["first"]

    shutil.rmtree(ctx.roots.batch_state_dir / "page-history")
    (ctx.roots.batch_state_dir / "page-history").write_text("not a directory", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert settle("second") == "done"
    assert "page history not written for a settled task" in caplog.text
    history = _page(ctx, tmp_path)["history"]
    assert history["state"] == "fault" and history["reason"]


def test_a_record_and_its_calls_hold_no_secret_server_path_tutor_text_or_private_work(
    ctx: MonitorContext, tmp_path: Path, seats: None,
) -> None:
    """Defect class: a secret, a path of a server, a private tutor text or what a private task does is kept for good
    in the record, or the calls name the private task."""
    home, token = "/".join(["", "home", "someone", "work"]), "ghp_" + "a1B2" * 9
    _write_json(ctx.roots.resolved_tasks_dir / "open.json", _record(
        "open", page=PAGE, owned_paths=[home, "../up", "plans/bio-drafts"], options={"prompt_file": f"{home}/brief.md"}))
    _write_json(ctx.roots.resolved_tasks_dir / "hidden.json", _record(
        "hidden", page=PAGE, ticket_source_private=True, owned_paths=["plans/hidden-work"], pr=99))
    _send(tmp_path, f"{PAGE}: see {home}/notes.txt with {token}")
    _send(tmp_path, f"{PAGE}: PRIVATE_TUTOR_PROMPT speak slowly")
    _send(tmp_path, "Order for the hidden task", recipient="hidden")
    page = _page(ctx, tmp_path)
    kept = (ctx.roots.batch_state_dir / "page-history/bio/oleksa-dovbush.json").read_text(encoding="utf-8")
    for secret in (home, token, "speak slowly", "hidden-work", "Order for the hidden task", "../up"):
        assert secret not in kept
    assert "plans/bio-drafts" in kept and "brief.md" in kept
    assert "hidden" not in json.dumps(page["history"])
    assert page["history"]["private_tasks"][0]["status"] == "done"
    assert sorted(str(message.get("text_withheld")) for message in page["history"]["messages"]) == [
        "None", "private_task", "private_tutor_text"]


def test_group_published_between_queries_cannot_lose_its_private_recipient(
    ctx: MonitorContext, tmp_path: Path, seats: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent group publish lets the sender alone authorize a private message."""
    root = tmp_path / "plane"
    _write_json(ctx.roots.resolved_tasks_dir / "hidden.json", _record("hidden", ticket_source_private=True))
    with AuthorityService(root=root) as service, monkeypatch.context() as patch:
        reader = ArtifactStore.open_readonly(root)
        patch.setattr(ArtifactStore, "open_readonly", lambda root: reader)
        queries = 0

        def publish_on_second_read(sql: str) -> None:
            nonlocal queries
            if "FROM comms_messages" in sql:
                queries += 1
                if queries == 2:
                    service.publish_message(sender="claude-cto", body=f"Confidential order about {PAGE}",
                                            recipients=("codex", "hidden"))

        reader.connection.set_trace_callback(publish_on_second_read)
        assert not _page(ctx, tmp_path)["history"]["messages"]
    assert not page_history.read(ctx.roots.batch_state_dir, PAGE)["fleet_messages"]
    message, = _page(ctx, tmp_path)["history"]["messages"]
    assert message["text_withheld"] == "private_task" and not message.get("text")


def test_undecided_recipient_skips_the_message_before_reading_its_body(
    ctx: MonitorContext, tmp_path: Path, seats: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown recipient in a group causes private text to be read as public."""
    with AuthorityService(root=tmp_path / "plane") as service:
        service.publish_message(sender="claude-cto", body=f"Read {PAGE}", recipients=("codex", "hidden"))

    def forbidden(*args: object) -> bytes:
        pytest.fail("read an undecided message body")

    monkeypatch.setattr(ArtifactStore, "read_bytes", forbidden)
    assert not page_history.message_rows(
        tmp_path / "plane", since=datetime.now(UTC) - timedelta(days=1), pages={PAGE}, pages_of_task={}, known={},
        is_private=lambda name: None if name == "hidden" else False,
    )


@pytest.mark.parametrize("race", ["created_after_scan", "replaced_before_open"])
def test_unreadable_party_waits_one_round_without_losing_public_text(
    ctx: MonitorContext, tmp_path: Path, seats: None, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    """A missing inventory version permanently withholds a public message or delays unrelated orders."""
    root = ctx.roots.resolved_tasks_dir
    index = CollectorTaskIndex(root, _project_task)
    batch = CollectorTaskBatch(index)
    path = root / "writer.json"
    task = _record("writer", status="running")
    if race == "replaced_before_open":
        _write_json(path, task)
        read = index._read_version

        def replace_before_open(fd, candidate, info):
            if candidate == path:
                replacement = tmp_path / "replacement"
                _write_json(replacement, task)
                replacement.replace(path)
            return read(fd, candidate, info)

        monkeypatch.setattr(index, "_read_version", replace_before_open)
    with batch.use():
        inventory = batch.directories()[root]
        if race == "created_after_scan":
            _write_json(path, task)
        else:
            assert path in inventory.failures
            monkeypatch.setattr(index, "_read_version", read)
        body = f"Read {PAGE} again"
        _send(tmp_path, body, sender="writer")
        other = f"Check {PAGE} tomorrow"
        _send(tmp_path, other)
        first = _page(ctx, tmp_path)["history"]["messages"]
        kept = page_history.read(ctx.roots.batch_state_dir, PAGE)["fleet_messages"]
    with CollectorTaskBatch(index).use():
        second = _page(ctx, tmp_path)["history"]["messages"]
    assert {m.get("text") for m in second} == {body, other}
    assert [m.get("text") for m in first] == [other]
    assert [m.get("text") for m in kept] == [other]
    assert {m.get("text") for m in page_history.read(ctx.roots.batch_state_dir, PAGE)["fleet_messages"]} == {body, other}


@pytest.mark.parametrize("change", ["private", "deleted", "damaged", "unknown_repo"])
def test_stale_public_task_never_authorizes_message_text(
    ctx: MonitorContext, tmp_path: Path, seats: None, change: str,
) -> None:
    """A public version from before a task changed or disappeared exposes a new message, even for one refresh."""
    root = ctx.roots.resolved_tasks_dir
    index = CollectorTaskIndex(root, _project_task)
    path = root / "writer.json"
    task = _record("writer", status="running")
    _write_json(path, task)
    body = f"Confidential order about {PAGE}"
    batch = CollectorTaskBatch(index)
    with batch.use():
        batch.directories()
        _send(tmp_path, body, recipient="writer")
        if change == "deleted":
            path.unlink()
        elif change == "damaged":
            path.write_text("{", encoding="utf-8")
        elif change == "private":
            _write_json(path, {**task, "ticket_source_private": True})
        else:
            _write_json(path, {**task, "repo": "unregistered"})
        first = _page(ctx, tmp_path)["history"]["messages"]
        assert body not in json.dumps(first)
        assert body not in json.dumps(page_history.read(ctx.roots.batch_state_dir, PAGE))
    with CollectorTaskBatch(index).use():
        assert body not in json.dumps(_page(ctx, tmp_path)["history"]["messages"])
    assert body not in json.dumps(_page(ctx, tmp_path)["history"]["messages"])
    assert body not in json.dumps(page_history.read(ctx.roots.batch_state_dir, PAGE))


def _unreadable(*_: object) -> bytes:
    raise ArtifactStoreError("test")


def test_a_prompt_run_keeps_its_allowance_and_start_but_never_a_message_text(
    ctx: MonitorContext, tmp_path: Path, seats: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: an open security hole that a run reports to its coordinator is stored for good, or what a run
    used and started from is gone when its task record is archived (#3729)."""
    page, reading = "prompt/security-hunt", {"remaining_pct": 50.0, "at": "2026-12-25T09:00:00Z"}
    path = store.record_path("codex")
    for status in ("running", "done"):
        store.replace({**_record("codex", repo="machinery", page=page), "status": status, "worktree_start_sha": "ab" * 20,
                       "allowance": {"pool": "claude:b", "start": reading, "finish": "unknown"}}, path)
        # The first message comes while the run is going, and it names a page of its own.
        _send(tmp_path, f"{status}: the door of {PAGE} is open", sender="claude-cto", recipient="codex")
        messages = _page(ctx, tmp_path)["history"]["messages"]
    record = page_history.read(ctx.roots.batch_state_dir, page)
    assert record["tasks"][0]["start_sha"] == "ab" * 20
    assert record["tasks"][0]["allowance"] == {"pool": "claude:b", "start": reading}
    assert [message["text_withheld"] for message in [*record["fleet_messages"], *messages]] == ["prompt_run"] * 4
    # Nobody of the prompt has a part in this one, and only its end names a prompt.
    store.replace({**_record("other", repo="machinery"), "status": "running"}, store.record_path("other"))
    _send(tmp_path, f"The door of {PAGE} is open {'and ' * 3000} see prompt/walk", sender="claude-cto", recipient="other")
    messages = _page(ctx, tmp_path)["history"]["messages"]
    assert len(messages) == 3 and "door" not in json.dumps([record, messages])
    # A body that cannot be read is asked for again for a day; its first words alone are never kept.
    _send(tmp_path, f"A door of {PAGE} is open {'and ' * 3000} see prompt/walk", sender="claude-cto", recipient="other")
    with monkeypatch.context() as broken:
        broken.setattr(ArtifactStore, "read_bytes", _unreadable)
        assert len(_page(ctx, tmp_path)["history"]["messages"]) == 3
        broken.setattr(page_history, "_BODY_RETRY", timedelta(0))
        assert "not_checked" in {one["text_withheld"] for one in _page(ctx, tmp_path)["history"]["messages"]}
    assert "door" not in json.dumps(_page(ctx, tmp_path)["history"])


def test_an_unreadable_message_store_is_said_and_keeps_the_rest(ctx: MonitorContext, tmp_path: Path) -> None:
    """Defect class: a page looks as if it had no orders although the message store could not be read, or the
    refresh fails and every page goes stale."""
    (tmp_path / "plane").write_text("not a store", encoding="utf-8")
    _telemetry(ctx, emit.settlement_event(_record("write-dovbush", page=PAGE), now=NOW))
    history = _page(ctx, tmp_path)["history"]
    assert (history["state"], history["tasks_total"]) == ("ok", 1)
    assert history["messages_reason"] == "messages_unreadable"


def test_the_recipients_of_new_messages_are_found_from_the_messages(tmp_path: Path, seats: None) -> None:
    """Defect class: the refresh starts with every delivery ever stored and looks up the message of each one, so it
    reads the whole store for a few new messages; or a message to several recipients loses their order."""
    now = datetime.now(UTC)
    with AuthorityService(root=tmp_path / "plane") as service:
        for age in (timedelta(days=60), timedelta(days=1), timedelta(days=1)):
            service.publish_message(sender="claude-cto", body=f"{PAGE} waits",
                                    recipients=("write-dovbush", "codex", "hidden"),
                                    created_at=f"{now - age:%Y-%m-%dT%H:%M:%SZ}")
        plan = [row[3] for row in service._conn.execute(
            "EXPLAIN QUERY PLAN " + page_history._RECIPIENTS, ("",))]
    found = page_history.message_rows(tmp_path / "plane", since=now - timedelta(days=30), pages={PAGE},
                                      pages_of_task={}, known={}, is_private=lambda _: False)
    assert [row["recipients"] for row in found[PAGE]] == [["codex", "hidden", "write-dovbush"]] * 2
    assert plan[0].startswith("SCAN m") and plan[1].startswith("SEARCH d ") and "(message_id=?)" in plan[1], plan


def test_the_backup_keeps_the_place_of_the_records() -> None:
    """Defect class: the records are moved, and the nightly backup leaves the only copy of a page's past out."""
    kept = {row["path"] for row in load_config_data("backup-allowlist.json")["keep"]}
    assert {f"batch_state/{page_history.DIR_NAME}", f"batch_state/{regular_prompts.DIR_NAME}"} <= kept


def test_unchanged_message_is_scanned_once_and_rechecked_after_change(
    ctx: MonitorContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every refresh scans unchanged messages again, or a stale scan lets changed text through."""
    monkeypatch.setattr(page_life, "_SCANNED", {})
    text = "One message for both pages"
    for page in [PAGE, "bio/early-person"]:
        page_history.add(ctx.roots.batch_state_dir, page, {"fleet_messages": [{"message_id": "both", "text": text}]})
    scan = page_life.opsec_scan.scan_text
    seen = []

    def observe(value: str, **kwargs: Any) -> Any:
        if value == text:
            seen.append(value)
        return scan(value, **kwargs)

    monkeypatch.setattr(page_life.opsec_scan, "scan_text", observe)
    assert _page(ctx, tmp_path)["history"]["messages"][0]["text"] == text
    assert _page(ctx, tmp_path)["history"]["messages"][0]["text"] == text
    assert seen == [text]
    page_history.add(ctx.roots.batch_state_dir, PAGE, {"fleet_messages": [
        {"message_id": "both", "text": "/".join(["", "home", "someone", "work"])},
    ]})
    assert _page(ctx, tmp_path)["history"]["messages"][0]["text_withheld"] == "server_details"
    assert seen == [text]


def test_comparisons_list_is_append_only_sanitized_and_reads_older_history_files(tmp_path: Path) -> None:
    """Defect class: an older history file without comparisons fails as damaged, a second comparison overwrites
    the first, or a server path or prompt text enters the permanent record."""
    legacy = {
        "schema_version": page_history.SCHEMA_VERSION,
        "page": PAGE,
        "kind": "bio",
        "slug": "oleksa-dovbush",
        "updated_at": "2026-12-25T10:00:00Z",
        "tasks": [],
        "verdicts": [],
        "fleet_messages": [],
    }
    path = tmp_path / "page-history/bio/oleksa-dovbush.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(legacy), encoding="utf-8")
    before = path.read_bytes()
    assert page_history.read(tmp_path, PAGE)["comparisons"] == []
    # Adding nothing new does not rewrite an older stored file.
    page_history.add(tmp_path, PAGE, {})
    assert path.read_bytes() == before

    def row(cid: str, **extra: Any) -> dict[str, Any]:
        return page_history.comparison_row({
            "comparison_id": cid,
            "recorded_at": "2026-12-26T10:00:00Z",
            "writer_run": "writer-1",
            "writer_model": "gpt-6.3-astra",
            "writer_started_at": "2026-12-26T09:00:00Z",
            "writer_finished_at": "2026-12-26T09:10:00Z",
            "prompt_sha256": "a" * 64,
            "prompt_words": {"cyrillic": 50, "latin": 2},
            "prompt_language": "uk",
            "new_sha256": "b" * 64,
            "old_sha256": "c" * 64,
            "winner": "new",
            **extra,
        })

    first = row("1" * 64)
    page_history.add(tmp_path, PAGE, {"comparisons": [first]})
    # Same comparison_id with later timestamp or altered winner must NEVER overwrite the recorded row.
    page_history.add(tmp_path, PAGE, {"comparisons": [row("1" * 64, recorded_at="2026-12-27T10:00:00Z", winner="old")]})
    # Different comparison_id becomes a second row without removing the first.
    second = row("2" * 64, writer_run="writer-2", recorded_at="2026-12-27T10:00:00Z")
    page_history.add(tmp_path, PAGE, {"comparisons": [second]})
    kept = page_history.read(tmp_path, PAGE)["comparisons"]
    assert [(r["comparison_id"], r["winner"], r["recorded_at"]) for r in kept] == [
        ("1" * 64, "new", "2026-12-26T10:00:00Z"),
        ("2" * 64, "new", "2026-12-27T10:00:00Z"),
    ]
    # Sanitizer drops any server path or free prompt text.
    dirty = page_history.comparison_row({
        "comparison_id": "3" * 64,
        "writer_run": "/home/secret/writer",
        "prompt_text": "SECRET PROMPT WORDS",
        "prompt_sha256": "not-a-sha",
    })
    assert "writer_run" not in dirty and "prompt_text" not in dirty and "prompt_sha256" not in dirty

    # Damaged comparisons field still fails closed as record_damaged.
    path.write_text(json.dumps({**legacy, "comparisons": "bad"}), encoding="utf-8")
    with pytest.raises(page_history.HistoryError, match="record_damaged"):
        page_history.read(tmp_path, PAGE)

