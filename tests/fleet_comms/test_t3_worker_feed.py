"""Disposable v2 task records, Fleet authority and T3 v0.1.18 projections."""

from __future__ import annotations

import hashlib
import json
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
                return {"threads": [self.launches[key]], "total": 1}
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
    service = feed.Feed(tmp_path / "feed.json", tmp_path / "t3.sqlite", tasks, root)
    with closing(sqlite3.connect(service.database)) as db:
        yield service, Server(db)


def change(path, **values):
    path.write_text(json.dumps({**json.loads(path.read_text()), **values}))


def start(service, server, name="build", order=None, **fields):
    path = _write_task(service.tasks, name)
    change(path, started_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(), **fields)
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


def test_a_run_with_its_own_conversation_is_not_shown_a_second_time(trial):
    """Defect class: a worker that ``dispatcher.t3_backend`` shows also gets, or keeps, a row of this view."""
    service, server = trial
    # The flag reaches the record some seconds after the start, so a row can exist already.
    path, thread = start(service, server)
    change(path, t3_conversation=True)
    other, _ = start(service, server, "deploy")
    late = _write_task(service.tasks, "review")
    change(late, started_at=json.loads(other.read_text())["started_at"], t3_conversation=True)
    for _ in range(2):  # a row is forgotten once its archive was seen
        assert service.tick(server)
    assert server.thread(thread)["archivedAt"]
    assert [row["task"] for row in service.load()["rows"].values()] == ["deploy"]
    assert len(server.launches) == 2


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
    for name, status, delay in [("build", "done", 600), ("audit", "timeout", 86400), ("review", "failed", 86400)]:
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


def test_archive_only_oldest_owned_row_beyond_two_pages(trial):
    service, server = trial
    foreign = server.create("runs · build")
    now = datetime.now(UTC)
    for index in range(200):
        path = _write_task(service.tasks, f"build-{index}")
        change(path, started_at=(now - timedelta(seconds=201 - index)).isoformat())
    assert service.tick(server)
    oldest = min(service.load()["rows"].values(), key=lambda row: row["started"])["thread"]
    change(_write_task(service.tasks, "build-new"), started_at=now.isoformat())
    assert service.tick(server)
    assert service.tick(server)
    assert server.thread(oldest)["archivedAt"] and not server.thread(foreign)["archivedAt"]
    assert len(service.load()["rows"]) == 200 and len(server.launches) == 201


def test_notification_and_log_keep_secrets_local(trial):
    service, server = trial
    secret = "ghp_" + "Z" * 36
    path, tid = start(service, server, "test-person-" + secret)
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
    ("# Planted secret plan", {"repo": "hramatka"}, "Private project: review"),
    ("# Planted secret plan", {"repo": "never-registered"}, "Private project: review"),
    ("# Planted secret plan", {"repo": None}, "Private project: review"),
    ("# Planted secret plan", {"data_class": "private-input"}, "Private project: review"),
    ("# Planted secret plan", {"options": {"data_class": "private-code"}}, "Private project: review"),
])
def test_only_a_public_order_names_its_work(trial, order, fields, title):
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


def test_older_rows_are_renamed_once_and_never_launched_again(trial):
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
        del row["plain"]
        row["name"] = "build a60901 · machinery"
        server.save(dict(server.thread(row["thread"]), title=row["state"] + " · " + row["name"]))
    service.state.write_text(json.dumps(data))
    server.calls.clear()
    for _ in range(3):
        assert service.tick(server)
    assert sorted(titles(server)) == ["Machinery: Alarms", "done · Machinery: Queue", "done · Private project: audit"]
    assert {row["thread"] for row in service.load()["rows"].values()} == {tid, second, third}
    assert len(server.launches) == 3 and path.exists()
