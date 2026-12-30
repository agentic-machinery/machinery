"""Disposable v2 task records, Fleet authority and T3 v0.1.18 projections."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.common.safe_open import UnsafeEntryError
from lu_machinery.fleet_comms import t3_worker_feed as feed
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.opsec.needles import ENV_NEEDLES_FILE
from lu_machinery.orchestration import dispatch_admission, fleet_repos
from tests.fleet_comms.test_seat_wait import _write_task
from tests.fleet_comms.test_seat_wait import isolated_env as isolated_env

pytestmark = pytest.mark.usefixtures("placeholder_seats_registered")


class Server:
    """Apply each MCP effect to disk before reporting its outcome."""

    project = "trial"
    launch = feed.Local.launch

    def __init__(self, db):
        self.db = db
        self.launches = {}
        self.fault = None
        self.calls = []
        db.executescript("""
            CREATE TABLE orchestration_v2_projection_threads(
                thread_id PRIMARY KEY, project_id, provider_instance_id, deleted_at, payload_json);
            CREATE TABLE orchestration_v2_projection_runs(
                thread_id, run_id, status, provider_instance_id, payload_json, ordinal INTEGER PRIMARY KEY);
            CREATE TABLE orchestration_v2_projection_messages(
                thread_id, run_id, role, message_id, payload_json);
        """)

    def thread(self, tid):
        return json.loads(self.db.execute(
            "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id=?", (tid,)
        ).fetchone()[0])

    def save(self, item):
        self.db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES(?,?,?,NULL,?)",
                        (item["id"], self.project, "acpRegistry_worker", json.dumps(item)))
        self.db.commit()

    def create(self, title):
        tid = "mcp:launch:" + uuid.uuid4().hex * 2
        self.save(dict(id=tid, title=title, creationSource="mcp", archivedAt=None, settledAt=None))
        return tid

    def call(self, operation, **args):
        self.calls.append((operation, args))
        if self.fault == "offline":
            raise ConnectionRefusedError
        if operation in ("launch", "list"):
            key = args["clientRequestId"]
            if operation == "list":
                # T3 lists either active or archived threads, never both.
                found = [item for item in [self.launches.get(key)]
                         if item and bool(self.thread(item["threadId"])["archivedAt"]) == args.get("archived", False)]
                return {"threads": found, "total": len(found)}
            assert "message" not in args and "generateTitle" not in args
            if key not in self.launches:
                self.launches[key] = dict(threadId=self.create(args["title"]), projectId=args["projectId"],
                                          providerInstanceId=args["modelSelection"]["instanceId"], creationSource="mcp")
            if self.fault == "lost":
                raise ConnectionResetError
            return dict(threadId=self.fault or self.launches[key]["threadId"], runId=None,
                        projectId=args["projectId"], modelSelection=args["modelSelection"])
        item = self.thread(args["threadId"])
        action = args["action"]
        if action == "rename":
            item["title"] = args["title"]
        else:
            field = {"pin": "pinnedAt", "settle": "settledAt", "archive": "archivedAt"}[action.removeprefix("un")]
            item[field] = None if action.startswith("un") else datetime.now(UTC).isoformat()
        self.save(item)
        if self.fault == f"lost {action}":
            raise ConnectionResetError
        return dict(sequence=len(self.calls), threadId=item["id"], title=item["title"])

    def composer(self, tid, message, text, source="web"):
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status='completed' WHERE status='running'")
        self.db.execute("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?,NULL)",
                        (tid, message, "running", "acpRegistry_worker", json.dumps({"userMessageId": message})))
        payload = dict(id=message, text=text, creationSource=source, createdBy="user")
        self.db.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?)",
                        (tid, message, "user", message, json.dumps(payload)))
        self.db.commit()


@pytest.fixture
def trial(isolated_env, tmp_path, monkeypatch):
    root, tasks, _ = isolated_env
    # Never read the private lists of the server that runs the test.
    monkeypatch.setenv(ENV_NEEDLES_FILE, "")
    monkeypatch.setattr(feed.prepublish, "private_tooling", lambda: tmp_path / "rules")
    service = feed.Feed(tmp_path / "feed.json", tmp_path / "t3.sqlite", tasks, root, dict(recent_hours=2, max_failed=20, max_done=30))
    with closing(sqlite3.connect(service.database)) as db:
        yield service, Server(db)


def change(path, **values):
    path.write_text(json.dumps({**json.loads(path.read_text()), **values}))


def start(service, server, name="build", order=None, **fields):
    path = _write_task(service.tasks, name)
    change(path, started_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(), **{"app_shows": "text", **fields})
    if order is not None:
        change(path, prompt_sha256=hashlib.sha256(order.encode()).hexdigest())
        path.with_suffix(".prompt").write_text(order)
    path.with_suffix(".json.lock").touch()
    assert service.tick(server)
    row, = [r for r in service.load()["rows"].values() if r["task"] == name]
    return path, row["thread"]


def test_recover_lost_launch_and_refuse_foreign_receipt(trial):
    service, server = trial
    foreign = server.create("unrelated")
    _write_task(service.tasks, "build")
    for server.fault in ("offline", "lost", foreign):
        assert not service.tick(server)
        assert not any(row.get("thread") for row in service.load()["rows"].values())
    server.fault = None
    assert service.tick(server)
    assert service.tick(server, off=True)
    assert len(server.launches) == 1
    assert all(call.get("threadId") != foreign for _, call in server.calls)
    assert not server.thread(foreign)["settledAt"]


def test_damaged_and_unknown_states_wait_without_blocking_neighbors(trial):
    service, server = trial
    path, tid = start(service, server)
    other, second = start(service, server, "review")
    change(other, status="crashed", finished_at=datetime.now(UTC).isoformat())
    for bad in ('{"status":"done"', '{"status":"done"}'):
        path.write_text(bad)
        assert service.tick(server)
        assert server.thread(tid)["title"].startswith("waits")
        assert server.thread(second)["title"].startswith("failed")
    _write_task(service.tasks, "build", status="future")
    assert service.tick(server)
    assert server.thread(tid)["title"].startswith("waits")
    change(path, status="running")
    assert service.tick(server)
    assert server.thread(tid)["title"] == "Private project: build"


def test_question_pins_then_disable_settles_without_touching_records(trial):
    service, server = trial
    path, tid = start(service, server)
    before = path.read_bytes()
    with AuthorityService(root=service.root) as mail:
        mail.publish_message(sender="build", recipients=["driver"], kind="question", body="private")
    assert service.tick(server)
    assert server.thread(tid)["pinnedAt"] and server.thread(tid)["title"].startswith("asks")
    assert service.tick(server, off=True)
    assert not server.thread(tid)["pinnedAt"] and server.thread(tid)["settledAt"]
    assert service.answer(tid) == "this worker has ended"
    assert path.read_bytes() == before
    assert service.tick(server)
    assert not server.thread(tid)["settledAt"] and len(server.launches) == 1


def test_settlement_uses_final_time_and_post_failure_visit(trial):
    service, server = trial
    now = datetime.now(UTC)
    for name, status, delay in [("build", "done", 600), ("review", "failed", 7200)]:
        path, tid = start(service, server, name)
        server.save(dict(server.thread(tid), lastVisitedAt=now.isoformat()))
        change(path, status=status, finished_at=(now - timedelta(seconds=delay - 60)).isoformat(),
               settling_at=now.isoformat())
        assert service.tick(server)
        assert not server.thread(tid)["settledAt"]
        if name == "review":
            server.save(dict(server.thread(tid), opens={"openedAt": int((now.timestamp() + 10) * 1000)}))
        else:
            change(path, finished_at=(now - timedelta(seconds=delay)).isoformat())
        assert service.tick(server)
        assert server.thread(tid)["settledAt"]


def ended(service, name, status, minutes, **fields):
    """A finished run, without a look by the feed."""
    path = _write_task(service.tasks, name, status=status)
    now = datetime.now(UTC)
    change(path, started_at=(now - timedelta(hours=9)).isoformat(),
           finished_at=(now - timedelta(minutes=minutes)).isoformat(), **fields)
    return path


def listed(service, server):
    return {row["task"] for row in service.load()["rows"].values()
            if "thread" in row and not server.thread(row["thread"])["archivedAt"]}


def test_mixed_list_shows_everything_live_and_only_recent_results(trial):
    service, server = trial
    live = {f"live-{index}" for index in range(60)}
    for name in live:
        change(_write_task(service.tasks, name), started_at="2026-01-01T00:00:00+00:00")
    for index in range(22):
        ended(service, f"failed-{index}", ("failed", "timeout", "crashed")[index % 3], index + 1)
    for index in range(32):
        ended(service, f"done-{index}", "done", index + 1)
    for name, status, minutes in [("stopped", "cancelled", 1), ("late-failed", "failed", 121), ("late-done", "done", 121)]:
        ended(service, name, status, minutes)
    for _ in range(2):
        assert service.tick(server)
    expected = live | {f"failed-{index}" for index in range(20)} | {f"done-{index}" for index in range(30)}
    assert listed(service, server) == expected
    assert len(server.launches) == len(expected)


def test_rows_that_fall_out_are_archived_once_and_stay_out(trial):
    service, server = trial
    service = dataclasses.replace(service, limits={**service.limits, "max_failed": 1})
    foreign = server.create("runs · build")
    threads = {}
    for name in ("first", "second", "stopped", "aging"):
        _, threads[name] = start(service, server, name)
    now = datetime.now(UTC)
    for name, status, minutes in [("first", "failed", 30), ("stopped", "cancelled", 1), ("aging", "done", 121)]:
        change(service.tasks / f"{name}.json", status=status, finished_at=(now - timedelta(minutes=minutes)).isoformat())
    assert service.tick(server)
    assert listed(service, server) == {"first", "second"}
    change(service.tasks / "second.json", status="failed", finished_at=now.isoformat())
    assert service.tick(server)
    ended(service, "older", "failed", 40)
    assert service.tick(server)
    assert listed(service, server) == {"second"}
    # The second task runs again and its failure leaves. The first one must neither return nor hold the free place.
    change(service.tasks / "second.json", status="running", finished_at=None, run_nonce="b" * 32, started_at=now.isoformat())
    for _ in range(3):
        assert service.tick(server)
    assert listed(service, server) == {"second", "older"} and server.thread(threads["second"])["archivedAt"]
    archived = [args["threadId"] for _, args in server.calls if args.get("action") == "archive"]
    assert sorted(archived) == sorted(threads.values())
    assert not [args for _, args in server.calls if args.get("action") == "unarchive"]
    assert not server.thread(foreign)["archivedAt"] and len(server.launches) == 6


@pytest.mark.parametrize("fault", ["offline", "lost"])
@pytest.mark.parametrize("hours", [2, 0])
def test_unanswered_launch_of_a_cancelled_run_leaves_no_open_thread(trial, fault, hours):
    service, server = trial
    path = _write_task(service.tasks, "build")
    server.fault = fault
    assert not service.tick(server)
    (_, request), = [call for call in server.calls if call[0] == "launch"]
    change(path, status="cancelled", finished_at=datetime.now(UTC).isoformat())
    service = dataclasses.replace(service, limits={**service.limits, "recent_hours": hours})
    assert not service.tick(server) and len(service.load()["rows"]) == 1
    server.fault = None
    for _ in range(3):
        assert service.tick(server)
    server.call("launch", **request)  # the first request arrives at last
    assert service.tick(server)
    launched, = server.launches.values()
    assert server.thread(launched["threadId"])["archivedAt"]


def test_off_is_complete_only_after_an_unanswered_launch_is_settled(trial):
    service, server = trial
    _write_task(service.tasks, "build")
    server.fault = "offline"
    assert not service.tick(server)
    assert not service.tick(server, off=True)
    server.fault = None
    assert service.tick(server, off=True)
    launched, = server.launches.values()
    assert server.thread(launched["threadId"])["settledAt"]


@pytest.mark.parametrize("cause", ["lost reply", "wider window"])
def test_archived_failure_does_not_hold_a_place(trial, cause):
    service, server = trial
    service = dataclasses.replace(service, limits={**service.limits, "max_failed": 1})
    now = datetime.now(UTC)
    path, first = start(service, server, "first")
    change(path, status="failed", finished_at=(now - timedelta(minutes=70)).isoformat())
    ended(service, "older", "failed", 80)
    assert service.tick(server)
    assert listed(service, server) == {"first"}
    if cause == "lost reply":
        newer = ended(service, "newer", "failed", 1)
        server.fault = "lost archive"
        assert not service.tick(server) and server.thread(first)["archivedAt"]
        server.fault = None
        change(newer, status="running", finished_at=None, run_nonce="b" * 32, started_at=now.isoformat())
    else:
        narrow = dataclasses.replace(service, limits={**service.limits, "recent_hours": 1})
        for _ in range(3):
            assert narrow.tick(server)
        assert server.thread(first)["archivedAt"] and service.load()["rows"] == {}
    for _ in range(3):
        assert service.tick(server)
    assert listed(service, server) == ({"newer", "older"} if cause == "lost reply" else {"older"})
    assert server.thread(first)["archivedAt"]


def test_upgrade_recognises_a_cancelled_run_in_the_task_archive(trial):
    service, server = trial
    path, tid = start(service, server, "build")
    change(path, status="failed", finished_at=datetime.now(UTC).isoformat())
    assert service.tick(server)  # what the earlier feed stored for a cancelled run
    change(path, status="cancelled")
    (service.tasks / "archive").mkdir()
    path.rename(service.tasks / "archive" / path.name)
    assert service.tick(server)
    assert server.thread(tid)["archivedAt"]


NO_PROCESS = dict.fromkeys(("pid", "process_start", "provider_pgid"))


def older_map(service):
    """The map as the feed wrote it before it knew whether a run began."""
    data = service.load()
    for row in data["rows"].values():
        del row["began"]
    service.state.write_text(json.dumps(data))


@pytest.mark.parametrize(("status", "fields"), [
    ("failed", {"never_started_reason": "admission_capacity"}),
    ("failed", {"never_started_reason": "a reason of tomorrow"}),
    ("rate_limited", {}),  # an older record, before the dispatcher noted the reason
    ("crashed", {"returncode_reason": "dispatch_died_after_admission"}),
])
def test_a_start_that_was_refused_is_no_failed_run(trial, status, fields):
    """Defect class: the list calls a start failed that the dispatcher refused, so nothing ever ran."""
    service, server = trial
    ended(service, "refused", status, 1, **NO_PROCESS, **fields)
    # A map from before this rule already shows one.
    path, tid = start(service, server, "older")
    change(path, status=status, finished_at=datetime.now(UTC).isoformat())
    assert service.tick(server) and server.thread(tid)["title"].startswith("failed")
    change(path, **NO_PROCESS, **fields)
    older_map(service)
    for _ in range(2):
        assert service.tick(server)
    assert listed(service, server) == set() and len(server.launches) == 1
    assert server.thread(tid)["archivedAt"]


@pytest.mark.parametrize("retry", ["spawning", "failed"])
def test_a_refused_start_of_an_older_map_leaves_also_after_a_retry(trial, retry):
    """Defect class: the dispatcher moved the refused record aside for a retry, and its old row stays as a failure."""
    service, server = trial
    now = datetime.now(UTC).isoformat()
    path, refused = start(service, server)
    change(path, status="failed", finished_at=now)
    assert service.tick(server) and listed(service, server) == {"build"}
    older_map(service)
    change(path, status=retry, run_nonce="b" * 32, started_at=now, finished_at=now if retry == "failed" else None,
           **{**NO_PROCESS, "pid": 7 if retry == "failed" else None})
    for _ in range(2):
        assert service.tick(server)
    assert server.thread(refused)["archivedAt"]
    assert listed(service, server) == ({"build"} if retry == "failed" else set())


@pytest.mark.parametrize("fault", [None, "offline"])
def test_a_start_that_waits_in_an_older_map_is_not_listed_until_it_begins(trial, fault):
    """Defect class: after an upgrade the list shows a start that still waits for its place, or loses it for good."""
    service, server = trial
    path = _write_task(service.tasks, "build", status="spawning")
    server.fault = fault
    assert service.tick(server) is (fault is None) and len(service.load()["rows"]) == 1
    server.fault = None
    older_map(service)
    change(path, **NO_PROCESS)
    for _ in range(3):
        assert service.tick(server)
    assert listed(service, server) == set()
    assert not [args for _, args in server.calls if args.get("action") == "unarchive"]
    change(path, status="running", pid=7)
    assert service.tick(server)
    assert listed(service, server) == {"build"} and len(server.launches) == 1


@pytest.mark.parametrize("trace", [
    {"pid": 7},  # its place could not be set up
    {"pid": None, "launch_mode": "scope"},
    {"pid": None, "provider_started_at": "2026-12-17T12:00:00+00:00", "never_started_reason": "boundary_refusal"},
    {},  # the record does not have the field
])
def test_a_run_that_began_and_failed_stays_failed(trial, trace):
    """Defect class: a run that broke early, or whose record says nothing about a process, vanishes from the list."""
    service, server = trial
    ended(service, "broke", "failed", 1, **trace)
    assert service.tick(server)
    assert listed(service, server) == {"broke"}


def test_a_start_that_was_put_off_appears_when_it_begins(trial):
    """Defect class: a start that waits for a place stands in the list, or a run that began later never does."""
    service, server = trial
    path = _write_task(service.tasks, "build", status="spawning")
    change(path, **NO_PROCESS)
    assert service.tick(server) and not server.launches
    change(path, status="running", pid=7)
    assert service.tick(server)
    assert listed(service, server) == {"build"}


def test_failure_after_a_good_run_of_the_same_task_is_shown(trial):
    service, server = trial
    path, first = start(service, server, "build")
    now = datetime.now(UTC)
    change(path, status="done", finished_at=now.isoformat())
    assert service.tick(server)
    change(path, status="failed", run_nonce="b" * 32, started_at=now.isoformat(), finished_at=now.isoformat())
    assert service.tick(server)
    states = {row["state"]: row["thread"] for row in service.load()["rows"].values()}
    assert states["done"] == first and not server.thread(states["failed"])["archivedAt"]


@pytest.fixture
def full_store(trial, monkeypatch, request):
    """Settled records from yesterday, thousands or few, and which records a pass opens."""
    service, server = trial
    template = json.loads(_write_task(service.tasks, "old0", status="done").read_text())
    template["finished_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    for number in range(getattr(request, "param", 3000)):
        name = f"old{number}"
        (service.tasks / f"{name}.json").write_text(json.dumps({**template, "task_id": name}))
        aged(service.tasks / f"{name}.json")
    opened = []
    read = feed.read_cached_task_record
    monkeypatch.setattr(feed, "read_cached_task_record", lambda path, **kw: opened.append(path.stem) or read(path, **kw))
    return service, server, opened


def aged(path, hours=24):
    then = datetime.now(UTC).timestamp() - hours * 3600
    os.utime(path, (then, then))


def index(service):
    """What the dispatcher does at every start of a worker."""
    return [record["task_id"] for _, record in dispatch_admission.iter_active_records(service.tasks)]


def test_a_pass_opens_no_settled_record_and_misses_no_worker(full_store):
    """Defect class: each pass reads the whole store (30,585 records and 860 MB on the main server), or a cheaper
    one loses a worker that wrote nothing for hours, or never settles one that ended while the feed was off."""
    service, server, opened = full_store
    for name in ("ended", "archived"):
        _write_task(service.tasks, name)
    silent = _write_task(service.tasks, "silent")
    aged(silent, hours=9)
    assert set(index(service)) == {"ended", "archived", "silent"}
    assert service.tick(server)
    assert {row["task"]: row["state"] for row in service.load()["rows"].values()} == dict.fromkeys(
        ("ended", "archived", "silent"), "runs")
    assert set(opened) == {"ended", "archived", "silent"}

    # The feed was off for five hours. Both ended soon after that, and the index has them by now.
    for name in ("ended", "archived"):
        path = service.tasks / f"{name}.json"
        change(path, status="done", finished_at=(datetime.now(UTC) - timedelta(hours=5)).isoformat())
        aged(path, hours=5)
    (service.tasks / "archive").mkdir()
    (service.tasks / "archived.json").rename(service.tasks / "archive" / "archived.json")
    assert index(service) == ["silent"]
    opened.clear()
    assert service.tick(server)
    assert {row["task"]: row["state"] for row in service.load()["rows"].values()} == {
        "ended": "done", "archived": "done", "silent": "runs"}
    assert set(opened) == {"ended", "archived", "silent"}


@pytest.mark.parametrize("full_store", [3000, dispatch_admission._TERMINAL_CACHE_MIN_FILES], indirect=True)
def test_without_the_index_a_pass_keeps_its_rows_and_reads_no_store(full_store):
    """Defect class: a missing or old index, or one of archived records alone, makes a pass read every record, or its
    rows look ended."""
    service, server, opened = full_store
    _write_task(service.tasks, "known")
    index(service)
    assert service.tick(server)
    cache = dispatch_admission._terminal_cache_path(service.tasks)
    kept = cache.read_bytes()
    before = service.load()
    _write_task(service.tasks, "new")
    archived_only = kept.replace(b"\nold", b"\narchive/old")
    assert archived_only.count(b"\narchive/old") >= dispatch_admission._TERMINAL_CACHE_MIN_FILES
    for damage in (cache.unlink, lambda: cache.write_text("something else\n"), lambda: cache.write_bytes(archived_only)):
        damage()
        opened.clear()
        assert not service.tick(server)
        assert service.load() == before and opened == ["known"]
    cache.write_bytes(kept)
    assert service.tick(server)
    assert {row["task"] for row in service.load()["rows"].values()} == {"known", "new"}


def test_a_store_that_cannot_be_listed_changes_nothing(trial, monkeypatch):
    """Defect class: a failed listing passes for an empty store, so every running worker seems to wait and a new one
    is missing without a word."""
    service, server = trial
    _write_task(service.tasks, "known")
    assert service.tick(server)
    before = service.load()
    _write_task(service.tasks, "new")
    listing = os.scandir

    def refused(path="."):
        if path == service.tasks:
            raise PermissionError(path)
        return listing(path)

    with monkeypatch.context() as lost:
        lost.setattr(os, "scandir", refused)
        with pytest.raises(PermissionError):
            service.tick(server)
        assert service.load() == before
    assert service.tick(server)
    assert {row["task"]: row["state"] for row in service.load()["rows"].values()} == {"known": "runs", "new": "runs"}


def test_run_replaced_by_an_unlisted_one_does_not_stay_live(trial):
    service, server = trial
    path, tid = start(service, server, "build")
    change(path, status="cancelled", run_nonce="b" * 32, finished_at=datetime.now(UTC).isoformat())
    assert service.tick(server)
    assert server.thread(tid)["title"].startswith("failed") and len(server.launches) == 1


def test_ended_rows_are_forgotten_after_the_window(trial):
    service, server = trial
    path, _ = start(service, server, "build")
    change(path, status="cancelled", finished_at=datetime.now(UTC).isoformat())
    for _ in range(2):
        assert service.tick(server)
    assert len(service.load()["rows"]) == 1
    assert dataclasses.replace(service, limits={**service.limits, "recent_hours": 0}).tick(server)
    assert service.load()["rows"] == {} and len(server.launches) == 1


def test_notification_and_log_keep_secrets_local(trial):
    service, server = trial
    secret = "ghp_" + "Z" * 36
    path, tid = start(service, server, "test-person-" + secret, repo="machinery")
    assert secret not in str(server.calls) and "person" not in str(server.calls)
    logs = service.tasks / "logs"
    logs.mkdir()
    log = logs / f"{path.stem}.stdout.log"
    log.write_text("old\n" * 20000 + f"key {secret}\nAPI_KEY=planted\nready\n")
    server.composer(tid, "query", "state")
    reply = service.answer(tid)
    assert "test-person-" in reply and "State running\n" in reply
    assert "ready" in reply and secret not in reply and "planted" not in reply and reply.count("old") <= 9
    log.unlink()
    assert "test-person-" in service.answer(tid)
    log.symlink_to(path)
    with pytest.raises(UnsafeEntryError):
        service.answer(tid)


@pytest.mark.parametrize("fields", [
    {"repo": "hramatka"},
    {"repo": "not-registered"},
    {"repo": "machinery", "app_shows": None},  # as in a record from before the field
    {"repo": "machinery", "app_shows": "state", "data_class": "public-code"},
    {"repo": "machinery", "data_class": "private-input"},
])
def test_state_of_a_run_without_text_keeps_log_and_task_number_here(trial, fields):
    service, server = trial
    path, tid = start(service, server, "planted-person", **fields)
    logs = service.tasks / "logs"
    logs.mkdir()
    (logs / f"{path.stem}.stdout.log").write_text("planted private line\n")
    server.composer(tid, "query", "state")
    assert service.answer(tid) == "State running"


def test_state_keeps_the_log_here_while_the_registry_is_unreadable(trial, monkeypatch):
    service, server = trial
    path, tid = start(service, server, "planted-person", repo="machinery")
    logs = service.tasks / "logs"
    logs.mkdir()
    (logs / f"{path.stem}.stdout.log").write_text("planted line\n")
    server.composer(tid, "query", "state")
    assert "planted line" in service.answer(tid)

    def unreadable():
        raise OSError("planted")

    monkeypatch.setattr(fleet_repos, "load_fleet_repos", unreadable)
    assert service.answer(tid) == "State running"


def test_lost_reply_redelivers_neither_message_and_reused_task_is_fenced(trial):
    service, server = trial
    path, tid = start(service, server)
    server.composer(tid, "one", "check queue")
    assert service.answer(tid) == "delivered"
    assert service.answer(tid) == "delivered"
    server.composer(tid, "two", "next", "mobile")
    assert service.answer(tid) == "delivered"
    with AuthorityService(root=service.root) as mail:
        letters = mail.claim_deliveries("build", "build", lease_seconds=60, max_attempts=3)
        assert len(letters) == 2
        for letter in letters:
            body = mail.read_delivery_body(letter.delivery.delivery_id, worker_id="build", fence_token=letter.fence_token)
            assert "owner's app, not verified" in body and "No owner approval" in body
            mail.acknowledge_delivery(letter.delivery.delivery_id, worker_id="build", fence_token=letter.fence_token)
        assert mail.claim_next_delivery("build", "build") is None
    change(path, run_nonce="b" * 32)
    server.composer(tid, "three", "wrong worker")
    assert service.answer(tid) == "this worker has ended"
    with closing(open_readonly(service.root / "comms.sqlite3")) as db:
        rows = db.execute("""SELECT sender, d.recipient, body_inline FROM comms_messages
                             JOIN authority_deliveries d USING(message_id)""").fetchall()
    assert len(rows) == 2
    assert {body.splitlines()[-1] for _, _, body in rows} == {"check queue", "next"}
    assert all(sender == "owner's app, not verified" and recipient == "build" for sender, recipient, _ in rows)


def test_composer_retry_of_failed_turn_reuses_first_delivery(trial):
    service, server = trial
    _, tid = start(service, server)
    for message in ("first", "retry", "retry-again"):
        server.composer(tid, message, "same")
        assert service.answer(tid) == "delivered"
        server.db.execute("UPDATE orchestration_v2_projection_runs SET status='failed' WHERE run_id=?", (message,))
    with closing(open_readonly(service.root / "comms.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM authority_deliveries").fetchone()[0] == 1


def titles(server):
    return [args["title"] for operation, args in server.calls if "title" in args]


@pytest.mark.parametrize(("order", "fields", "title"), [
    ("Card: x\n\n# Retry `check` for mail ##\n\n# Later", {}, "Machinery: Retry check for mail"),
    ("```sh\n# comment\n```\n# Alarms", {"repo": "kube-dojo"}, "KubeDojo: Alarms"),
    ("# Alarms", {"data_class": "public-code"}, "Machinery: Alarms"),
    ("# " + "Repair the slow search index " * 9, {}, "Machinery: Repair the slow search index…"),
    ("no heading\n#hashtag\n## Second level", {}, "Machinery: review"),
    ("# Alarms", {"repo": "infra-private"}, "Infra private: Alarms"),
    ("# Planted secret plan", {"app_shows": None}, "Private project: review"),
    ("# Planted secret plan", {"app_shows": "state"}, "Private project: review"),
    ("# Planted secret plan", {"repo": "hramatka"}, "Private project: review"),
    ("# Planted secret plan", {"repo": "never-registered"}, "Private project: review"),
    ("# Planted secret plan", {"repo": None}, "Private project: review"),
    ("# Planted secret plan", {"data_class": "private-input"}, "Private project: review"),
    ("# Planted secret plan", {"options": {"data_class": "private-code"}}, "Private project: review"),
])
def test_only_an_order_with_text_names_its_work(trial, order, fields, title):
    service, server = trial
    start(service, server, "review-1", order, **{"repo": "machinery", **fields})
    assert titles(server) == [title]


@pytest.mark.parametrize("planted", [
    "Zoryana", "zoryana's", "someone@example.org", "someone\uff20example", "https://example.org", "example.org",
    "/srv/data", "~", "C:\\data", "1234567", "+43 660 123 45 67", "10.0.0.7", "hramatka", "ghp_" + "Z" * 36,
])
def test_heading_with_a_private_detail_never_leaves(trial, monkeypatch, tmp_path, planted):
    service, server = trial
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"schema_version": 1, "run_users": ["zoryana"]}))
    monkeypatch.setenv(ENV_NEEDLES_FILE, str(names))
    # The detail stands past the cut, so shortening first would hide it from the check.
    start(service, server, "review-1", f"# Repair the slow search index for the team {planted} today", repo="machinery")
    assert titles(server) == ["Machinery: review"]


def test_a_private_projects_heading_meets_the_rules_for_public_text(trial, monkeypatch, tmp_path):
    """Defect class: the publication check skips a private project's own slug, so its title leaves unchecked."""
    service, server = trial
    (tmp_path / "rules").mkdir()
    asked = []
    monkeypatch.setattr(feed.prepublish, "check_texts", lambda slug, texts, *, environment: asked.append(slug))
    start(service, server, "review-1", "# Alarms", repo="infra-private")
    public = {slug for repo in fleet_repos.load_fleet_repos().values() if repo.authorized_visibility == "public" for slug in repo.slugs}
    assert asked and set(asked) <= public


def test_a_run_that_closes_loses_its_words(trial):
    """Defect class: a private input arrives during the run, and the words of the order stay in the list."""
    service, server = trial
    path, tid = start(service, server, "review-1", "# Alarms", repo="machinery")
    assert server.thread(tid)["title"] == "Machinery: Alarms"
    change(path, app_shows="state")
    for _ in range(2):
        assert service.tick(server)
    assert titles(server) == ["Machinery: Alarms", "Private project: review"]


LOST = pytest.mark.parametrize("fault", [None, "lost unarchive", "lost rename", "lost archive"])


@LOST
@pytest.mark.parametrize("by_owner", [False, True])
@pytest.mark.parametrize("status", ["cancelled", "done"])
def test_a_run_that_closes_and_ends_between_two_passes_loses_its_words(trial, status, by_owner, fault):
    """Defect class: the words stay in the app's archive, or a row that the owner archived comes back to the list."""
    service, server = trial
    # A title that ends like the neutral one still holds words of the order.
    path, tid = start(service, server, "review-1", "# Private project: review", repo="machinery")
    assert server.thread(tid)["title"] == "Machinery: Private project: review"
    change(path, app_shows="state", status=status, finished_at=datetime.now(UTC).isoformat())
    if by_owner:
        server.save(dict(server.thread(tid), archivedAt=datetime.now(UTC).isoformat()))
    server.fault = fault
    service.tick(server)
    server.fault = None
    for _ in range(3):
        assert service.tick(server)
    thread = server.thread(tid)
    assert thread["title"] in ("Private project: review", f"{status} · Private project: review")
    assert bool(thread["archivedAt"]) == (by_owner or status == "cancelled")


@LOST
@pytest.mark.parametrize("change_to", ["older map", "closed later"])
def test_an_archived_row_loses_the_words_that_it_may_no_longer_show(trial, change_to, fault):
    """Defect class: the feed is done with an archived row, so its title keeps the words for good."""
    service, server = trial
    path, tid = start(service, server, "review-1", "# Alarms", repo="machinery")
    change(path, status="done", finished_at=datetime.now(UTC).isoformat())
    assert service.tick(server)
    server.save(dict(server.thread(tid), archivedAt=datetime.now(UTC).isoformat()))
    assert service.tick(server)
    data = service.load()
    [row] = data["rows"].values()
    assert row["gone"] and server.thread(tid)["title"] == "done · Machinery: Alarms"
    change(path, app_shows=None if change_to == "older map" else "state")
    if change_to == "older map":
        del row["shows"]
        service.state.write_text(json.dumps(data))
    server.fault = fault
    service.tick(server)
    server.fault = None
    for _ in range(2):
        assert service.tick(server)
    [row] = service.load()["rows"].values()
    thread = server.thread(tid)
    assert thread["archivedAt"] and thread["title"] == "done · Private project: review" and row["gone"]
    server.calls.clear()
    assert service.tick(server) and not server.calls


def test_a_refused_heading_neither_leaves_nor_holds_back_its_neighbours(trial, monkeypatch, tmp_path):
    """Defect class: headings are checked together, and the refusal of one frees or blanks another."""
    service, server = trial
    (tmp_path / "rules").mkdir()

    def check_texts(slug, texts, *, environment):
        for word in ("Amber", "Birch"):  # the real check also names one kind of private word at a time
            if hits := frozenset(index for index, text in enumerate(texts) if word in text):
                refusal = feed.prepublish.PublishBlocked("refused")
                refusal.indices = hits
                raise refusal

    monkeypatch.setattr(feed.prepublish, "check_texts", check_texts)
    for name, word in (("audit-1", "Amber"), ("build-1", "Birch"), ("mail-1", "Queue"), ("review-1", "Amber")):
        path = _write_task(service.tasks, name)
        order = f"# {word} repair"
        change(path, repo="machinery", app_shows="text", prompt_sha256=hashlib.sha256(order.encode()).hexdigest())
        path.with_suffix(".prompt").write_text(order)
    assert service.tick(server)
    assert sorted(titles(server)) == ["Machinery: Queue repair", "Machinery: audit", "Machinery: build", "Machinery: review"]


def test_unreadable_private_lists_keep_the_heading_back(trial, monkeypatch, tmp_path):
    service, server = trial
    (tmp_path / "rules").mkdir()
    start(service, server, "review-1", "# Alarms", repo="machinery")
    assert titles(server) == ["Machinery: review"]
    (tmp_path / "rules").rmdir()
    assert service.tick(server)
    assert titles(server) == ["Machinery: review", "Machinery: Alarms"]
    names = tmp_path / "names.json"
    names.write_text("{")
    monkeypatch.setenv(ENV_NEEDLES_FILE, str(names))
    _, tid = start(service, server, "audit-1", "# Queue", repo="machinery")
    assert server.thread(tid)["title"] == "Machinery: audit"
    names.write_text('{"schema_version": 1}')
    assert service.tick(server)
    assert server.thread(tid)["title"] == "Machinery: Queue"


def test_only_the_recorded_order_gives_the_title(trial):
    service, server = trial
    path, tid = start(service, server, "audit-1", repo="machinery")
    order = path.with_suffix(".prompt")
    change(path, prompt_sha256=hashlib.sha256(b"# Queue repair").hexdigest())
    for partial in (None, "# Que"):
        if partial:
            order.write_text(partial)
        assert service.tick(server)
        assert server.thread(tid)["title"] == "Machinery: audit"
    order.write_text("# Queue repair")
    assert service.tick(server)
    assert server.thread(tid)["title"] == "Machinery: Queue repair"
    # A finished run whose order is gone settles on the neutral title instead of looking for it for ever.
    start(service, server, "mail-1", repo="machinery", status="done", finished_at=datetime.now(UTC).isoformat())
    assert all(row["plain"] for row in service.load()["rows"].values())


@pytest.mark.parametrize("missing", [("plain", "shows"), ("shows",)], ids=["first map", "map of 0.1.183"])
def test_older_rows_are_renamed_once_and_never_launched_again(trial, missing):
    service, server = trial
    path, tid = start(service, server, "build-1", "# Alarms", repo="machinery")
    ended, second = start(service, server, "review-1", "# Queue", repo="machinery")
    lost, third = start(service, server, "audit-1", "# Mail", repo="machinery")
    now = datetime.now(UTC).isoformat()
    for record in (ended, lost):
        change(record, status="done", finished_at=now)
    assert service.tick(server)
    archive = service.tasks / "archive"
    archive.mkdir()
    ended.rename(archive / ended.name)  # the archiver leaves the order behind
    lost.unlink()
    data = service.load()
    for row in data["rows"].values():
        for name in missing:
            del row[name]
        row["name"] = "build a60901 · machinery"
        server.save(dict(server.thread(row["thread"]), title=row["state"] + " · " + row["name"]))
    service.state.write_text(json.dumps(data))
    server.calls.clear()
    for _ in range(3):
        assert service.tick(server)
    assert sorted(titles(server)) == ["Machinery: Alarms", "done · Machinery: Queue", "done · Private project: audit"]
    assert {row["thread"] for row in service.load()["rows"].values()} == {tid, second, third}
    assert len(server.launches) == 3 and path.exists()
