"""Opt-in T3 Code v0.1.18 worker list and one-turn, model-free ACP provider."""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import stat
import sys
import textwrap
import threading
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any, BinaryIO

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.task_store_paths import read_cached_task_record, tasks_dir
from lu_machinery.config_layer.loader import packaged_config_path, read_runtime_yaml
from lu_machinery.dispatcher import shown
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.opsec import prepublish
from lu_machinery.opsec.needles import load_needles
from lu_machinery.orchestration.fleet_repos import default_config_path, load_fleet_repos, monitor_declarations
from lu_machinery.orchestration.task_family.storage import atomic_write_json
from lu_machinery.secret_redactor import redact_text

_PROVIDER = {"instanceId": "acpRegistry_worker", "model": "watch"}
_PROTOCOL = "2026-07-28"
_LOOPBACK = "127.0.0.1"  # not-a-parameter: bearer credentials must never leave IPv4 loopback
_T3_DEPTH = 64  # not-a-parameter: parser bound for nested MCP, ACP and T3 projection objects
_RECORD_BYTES = 4 << 20  # not-a-parameter: bound memory for a single task record or order
_READS = 2000  # not-a-parameter: about eight times what two busy hours need, and 60 MB of records
_FAILURES = {"failed", "timeout", "rate_limited", "cancelled", "crashed", "no_deliverable", "blocked"}
_WORDS = {
    "api", "audit", "build", "check", "ci", "cleanup", "code", "docs", "feed", "fix", "git", "index", "lint",
    "mail", "merge", "monitor", "plan", "proof", "queue", "release", "repair", "review", "run", "scan", "search",
    "setup", "sync", "test", "tests", "tools", "update", "verify", "worker",
}
_TITLE = 40  # not-a-parameter: what one line of the phone list shows
# Address, path, link or domain, more than six digits (also grouped as in a phone number), IPv4 address.
_PERSONAL = re.compile(r"[@/\\~]|[\w-]\.[^\W\d_]{2}|\d(?:[ .()-]{0,2}\d){6}|\d(?:\.\d+){3}")
_MARKS = ("", *(f"{word} · " for word in ("asks", "waits", "failed", "done", "cancelled", "refused")))
_ENDED = "this worker has ended"
_UNAVAILABLE = (OSError, ValueError, TypeError, LookupError, AttributeError, OverflowError, RuntimeError, HTTPException, sqlite3.Error)
Row = dict[str, Any]


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def worker(path: Path) -> Row | None:
    if path.is_symlink() or ".." in path.stem or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", path.stem):
        return None
    # This process lives for weeks, so it keeps no record.
    record = read_cached_task_record(path, tasks_dir=path.parent, max_bytes=_RECORD_BYTES, retain=False)
    if (not record or record.get("schema_version") != 2 or record.get("task_id") != path.stem
            or record.get("mode") not in ("read-only", "workspace-write") or "orchestrator" in record
            or not re.fullmatch("[a-f0-9]{32}", record.get("run_nonce", ""))):
        return None
    return record


def began(record: Row) -> bool:
    """Whether the run had a process. The dispatcher also records starts that it refused or put off.

    Only the traces of a process count, never the reason of an end, so a new reason cannot pass for a failed run. A
    record without the field for the process says nothing about it, and a failure must not vanish in doubt.
    """
    from lu_machinery.orchestration.dispatch_admission import NEVER_STARTED_LAUNCH_FIELDS

    traces = *NEVER_STARTED_LAUNCH_FIELDS, "provider_started_at", "first_output_at", "last_output_at"
    return "pid" not in record or any(record.get(name) is not None for name in traces)


def neutral(tid: str, project: str = "Private project") -> str:
    words = [w for w in re.findall("[a-z]+", tid.lower()) if w in _WORDS][:3]
    return f"{project}: {' '.join(words) or 'worker'}"


@cache
def registry() -> tuple[dict[str, tuple[str, str]], tuple[str, ...]]:
    """Projects with text as key to shown name and slug, and every name of the private ones. Restart after a change.

    The slug chooses the publication rules for a title. A private project's own slug would switch them off.
    """
    declared = monitor_declarations(default_config_path())
    repos = load_fleet_repos()
    named, private = {}, []
    for key, repo in repos.items():
        public = repo.authorized_visibility == "public"
        if shown.at_start({"repo": key}) == shown.TEXT:
            block = declared.get(key)
            name = block.get("name") if isinstance(block, dict) else None
            named[key] = (str(name or key.replace("-", " ").capitalize()), (repo if public else repos["machinery"]).github)
        if not public:
            private += [key, repo.local_name, *(slug.split("/")[1] for slug in repo.slugs)]
    return named, tuple(private)


def heading(record: Row, tasks: Path) -> str:
    """The first top-level heading of the recorded order, outside code blocks."""
    try:
        # The dispatcher writes the record before the order, and the archive takes only the record.
        with open_beside(tasks, record["task_id"] + ".prompt") as stream:
            raw = stream.read(_RECORD_BYTES)
        if hashlib.sha256(raw).hexdigest() != record["prompt_sha256"]:
            raise LookupError("not the recorded order")
    except (FileNotFoundError, LookupError):
        if record.get("finished_at"):
            return ""
        raise
    code = False
    for line in raw.decode(errors="replace").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            code = not code
        elif not code and line.startswith("# "):
            text = re.sub(r"[`*]| #+ *$", "", prepublish.normalize_for_scan(line[2:]))
            return " ".join(text.split())
    return ""


def sendable(texts: set[str], slug: str, private: tuple[str, ...]) -> set[str]:
    """The headings that may leave the host whole. Unreadable private lists raise."""
    names = "|".join(map(re.escape, (*private, *load_needles().run_users)))
    clean = [text for text in texts if text.isprintable() and not _PERSONAL.search(text) and redact_text(text) == text
             and not (names and re.search(rf"(?<![^\W_])(?:{names})(?![^\W_])", text, re.IGNORECASE))]
    try:
        prepublish.private_tooling().stat()
    except FileNotFoundError:
        return set(clean)  # this server has no private rules
    while clean:  # a refusal can name only the first kind of private word that it met, so ask about the rest again
        try:
            prepublish.check_texts(slug, clean, environment={})
            break
        except prepublish.PublishBlocked as refusal:
            if not refusal.indices:
                raise  # the rules could not be read
            clean = [text for index, text in enumerate(clean) if index not in refusal.indices]
    return set(clean)


def label(new: list[tuple[Row, Row]], tasks: Path) -> None:
    """Give each row the title of its record, without the state, and say whether it is final.

    ``shown.answer`` decides for a title as for a log. Titles leave the host, so doubt stays neutral, and a heading is
    also checked word by word. One check for a project's headings loads the private rules once.
    """
    asked: dict[tuple[str, str], list[tuple[Row, str]]] = {}
    for row, record in new:
        row.update(name=neutral(record["task_id"]), plain=False, shows=shown.answer(record))
        try:
            if row["shows"] == shown.TEXT:
                named = registry()[0][record["repo"]]
                row["name"] = neutral(record["task_id"], named[0])
                if text := heading(record, tasks):
                    asked.setdefault(named, []).append((row, text))
                    continue
            row["plain"] = True
        except _UNAVAILABLE:
            continue
    for (project, slug), headings in asked.items():
        try:
            allowed = sendable({text for _, text in headings}, slug, registry()[1])
        except _UNAVAILABLE:
            continue
        for row, text in headings:
            row["plain"] = True
            if text in allowed:
                row["name"] = textwrap.shorten(f"{project}: {text}", _TITLE, placeholder="…", break_on_hyphens=False)


def questions(root: Path) -> dict[str, float]:
    with closing(open_readonly(root / "comms.sqlite3")) as db:
        return {name: seconds(stamp) for name, stamp in db.execute("""
            SELECT m.sender, MAX(m.created_at) FROM comms_messages m
            JOIN authority_deliveries d USING (message_id)
            WHERE m.kind='question' AND d.state IN ('queued','running')
            AND (d.deadline_at IS NULL OR julianday(d.deadline_at)>julianday('now'))
            GROUP BY m.sender""")}


def listed(tasks: Path, since: float) -> tuple[set[str], list[str] | None]:
    """The names of all records, and of those that may run or were written since then. A failed listing raises.

    The store holds tens of thousands of settled records. The dispatcher keeps an index of them for its own count
    of live workers. An unchanged record in that index is settled, any other one has to be read, however old it is.
    Without the index nobody knows which records from before that time those are, and the second answer is None. A
    small store never gets an index: the dispatcher reads it whole, and so does this.
    """
    from lu_machinery.orchestration import dispatch_admission, task_record_store

    settled = dispatch_admission._load_terminal_cache(dispatch_admission._terminal_cache_path(tasks))
    names, unsettled, indexed, unknown = set(), [], False, False
    # The dispatcher's own listing calls a folder empty that it cannot read.
    with os.scandir(tasks) as entries:
        for entry in entries:
            if not entry.name.endswith(".json") or entry.name.endswith(task_record_store._DISPATCHER_SIDECAR_SUFFIXES):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:  # just archived
                continue
            names.add(entry.name)
            current = settled.get(entry.name, ())[:5] == (
                info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
            indexed |= current
            if stat.S_ISREG(info.st_mode) and (info.st_mtime >= since or not current):
                unsettled.append(entry.name)
                unknown |= info.st_mtime < since
    # An index can also hold archived records alone, and then it says nothing about these.
    missing = unknown and not indexed and len(names) >= dispatch_admission._TERMINAL_CACHE_MIN_FILES
    return names, None if missing else unsettled


def scan(tasks: Path, rows: Row, pending: dict[str, float], now: float, recent: float) -> bool:
    """Update the rows from their records and add new workers. False if new ones could not be looked for."""
    active = {}
    untitled: list[tuple[Row, Row]] = []
    names, unsettled = listed(tasks, now - recent)
    # Too many mean that the index is old. Reading them all once took 860 MB, so wait for the next index.
    complete = unsettled is not None and len(unsettled) <= _READS
    paths = {Path(name).stem: tasks / name for name in unsettled or ()} if complete else {}
    for row in rows.values():
        if "shows" not in row:  # titled before the dispatcher said what may be shown
            row.update(name=neutral(row["task"]), plain=False)
            row.pop("gone", None)  # its archived thread may still hold the words
        # An older map calls a cancelled run or a refused start failed. Its record may be in the archive by now.
        if not row["finished"] or not row.get("plain") or (row["state"] == "failed" and not row.get("gone")):
            name = row["task"] + ".json"
            paths.setdefault(row["task"], (tasks if name in names else tasks / "archive") / name)
    for path in paths.values():
        if path.parent != tasks and path.parent.is_symlink():
            continue
        try:
            task = worker(path)
            if task is None:
                continue
            tid, nonce, status = task["task_id"], task["run_nonce"], task["status"]
            key, started = digest(tid, nonce), seconds(task["started_at"])
            finished, state = None, "waits"
            active[tid] = key
            ran = began(task)
            if key not in rows and not ran:
                continue
            if status in _FAILURES | {"done"} and task.get("finished_at"):
                finished = seconds(task["finished_at"])
                if key not in rows and (status == "cancelled" or now - finished >= recent):
                    continue
                state = status if status in ("done", "cancelled") else "failed"
            elif status == "running" and not task.get("settling_at"):
                state = "asks" if pending.get(tid, 0) >= int(started) else "runs"
            row = rows.setdefault(key, dict(task=tid, nonce=nonce, started=started))
            shows = shown.answer(task)
            if row.get("shows", shows) != shows:
                row["plain"] = False
                row.pop("gone", None)  # its archived thread may still hold the words
            if not row.get("plain"):
                untitled.append((row, task))
            row.update(state=state, finished=finished, began=ran)
            if state == "failed":
                row.setdefault("failed_since", now)
        except _UNAVAILABLE:
            continue
    label(untitled, tasks)
    for key, row in rows.items():
        if key != active.get(row["task"]) and not row["finished"]:
            if row["task"] in active:
                row.update(state="failed", finished=now)
            else:
                row["state"] = "waits"
    return complete


@dataclass(frozen=True)
class Local:
    port: int
    token: Path
    project: str
    interval: float

    def call(self, operation: str, **args: Any) -> Row:
        name = "t3_thread_" + operation
        meta = {"io.modelcontextprotocol/protocolVersion": _PROTOCOL,
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {"name": "worker-feed", "version": "1"}}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": args, "_meta": meta}}
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Mcp-Protocol-Version": _PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": name,
                   "Authorization": "Bearer " + self.token.read_text().strip()}
        with closing(HTTPConnection(_LOOPBACK, self.port, timeout=self.interval)) as conn:
            conn.request("POST", "/mcp", json.dumps(request), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("T3 unavailable")
            envelope = json_depth.loads(response.read(1 << 20), max_depth=_T3_DEPTH)
        result = envelope["result"]
        if not isinstance(result, dict) or envelope["id"] != 1 or result.get("isError") or not isinstance(result.get("structuredContent"), dict):
            raise RuntimeError("T3 refused request")
        return dict(result["structuredContent"])

    def launch(self, key: str, title: str) -> str:
        """The one thread of this key. T3 answers a repeated request with the same thread, also an archived one."""
        target = dict(projectId=self.project, clientRequestId=key)
        receipt = self.call("launch", **target, title=title, modelSelection=_PROVIDER)
        # A foreign receipt must never become a capability to rename or archive.
        item, = self.call("list", **target)["threads"] or self.call("list", **target, archived=True)["threads"]
        thread = item["threadId"]
        if (receipt["runId"] is not None or receipt["modelSelection"] != _PROVIDER
                or receipt["projectId"] != self.project or receipt["threadId"] != thread):
            raise ValueError("wrong launch")
        if (item["providerInstanceId"] != _PROVIDER["instanceId"] or item["creationSource"] != "mcp"
                or item["projectId"] != self.project or not re.fullmatch("mcp:launch:[a-f0-9]{64}", thread)):
            raise ValueError("wrong launch")
        return str(thread)


@dataclass(frozen=True)
class Feed:
    state: Path
    database: Path
    tasks: Path
    root: Path
    limits: Row  # recent_hours, max_failed and max_done of the configuration, empty for acp

    def recent(self) -> float:
        return float(self.limits["recent_hours"] * 3600)

    def shown(self, rows: Row, now: float) -> set[str]:
        """What runs or waits, and what has just finished. A later live or good run hides the failures before it.

        An older map also holds starts that were refused or wait for a place. Their rows do not say that they began.
        """
        rows = {key: row for key, row in rows.items() if row.get("began") or row["state"] in ("runs", "asks", "done")}
        live = {key for key, row in rows.items() if not row["finished"]}
        ended = sorted((key for key, row in rows.items() if row["finished"] and now - row["finished"] < self.recent()
                        and not row.get("gone")), key=lambda key: rows[key]["finished"], reverse=True)
        better: dict[str, float] = {}
        for row in rows.values():
            if not row["finished"] or row["state"] == "done":
                better[row["task"]] = max(row["started"], better.get(row["task"], 0))
        failed = [key for key in ended if rows[key]["state"] == "failed"
                  and rows[key]["started"] >= better.get(rows[key]["task"], 0)]
        done = [key for key in ended if rows[key]["state"] == "done"]
        return live | set(failed[:self.limits["max_failed"]]) | set(done[:self.limits["max_done"]])

    def load(self) -> Row:
        return dict(json_depth.loads(self.state.read_bytes(), max_depth=3))  # not-a-parameter: map, rows, flat row

    def tick(self, client: Local, *, off: bool = False) -> bool:
        try:
            data = self.load()
        except FileNotFoundError:
            data = dict(project=client.project, rows={}, salt=uuid.uuid4().hex)
        if client.project != data["project"]:
            raise ValueError("wrong project")
        saved = copy.deepcopy(data)

        def save() -> None:
            nonlocal saved
            if data != saved:
                atomic_write_json(self.state, data)
                saved = copy.deepcopy(data)

        rows = data["rows"]
        now = time.time()
        ok = True
        data["enabled"] = not off
        if not off:
            try:
                pending = questions(self.root)
            except _UNAVAILABLE:
                ok = False
                pending = {r["task"]: r["started"] for r in rows.values() if r["state"] == "asks"}
            ok &= scan(self.tasks, rows, pending, now, self.recent())
        keep = self.shown(rows, now)
        for key in list(rows.keys() - keep):
            if key not in saved["rows"]:
                del rows[key]
        # Write intent before MCP. A lost launch reply replays under the same client and key.
        save()
        with closing(open_readonly(self.database)) as db:
            for key, row in list(rows.items()):
                if row.get("gone"):
                    if now - row["finished"] >= self.recent():
                        del rows[key]
                    continue
                try:
                    title = ("" if row["state"] == "runs" else row["state"] + " · ") + row["name"]
                    if "thread" not in row:
                        # An earlier request can still be on its way, so also a row that has to go needs its thread.
                        row["thread"] = client.launch(digest(data["salt"], key), title)
                        save()
                    if self.sync(db, client, row, title, now, off, key not in keep):
                        row["gone"] = True  # remember it while its record could bring it back
                except _UNAVAILABLE:
                    ok = False
        save()
        return ok

    @staticmethod
    def sync(db: sqlite3.Connection, client: Local, row: Row, title: str, now: float, off: bool, archive: bool) -> bool:
        thread = row["thread"]
        # The list tool omits visits. Read only our own projections, including settled rows.
        raw, = db.execute("""SELECT payload_json FROM orchestration_v2_projection_threads
            WHERE thread_id=? AND project_id=? AND provider_instance_id=? AND deleted_at IS NULL""",
                          (thread, client.project, _PROVIDER["instanceId"])).fetchone()
        item = json_depth.loads(raw, max_depth=_T3_DEPTH)
        if item["id"] != thread or item["creationSource"] != "mcp":
            raise ValueError("wrong thread")
        # A run can close and end between two passes. Its words leave the app before the thread leaves the list.
        stale = not off and item["title"] not in {mark + row["name"] for mark in _MARKS}
        if item["archivedAt"]:
            if off or ((archive or row["finished"]) and not stale):
                return bool(row["finished"])  # also after a lost reply, or it would hold a place unseen
            if row["finished"]:
                row["away"] = True  # only its words have to go, so it returns to the archive
            client.call("organize", threadId=thread, action="unarchive")
        if stale or (not off and not archive and item["title"] != title):
            changed = client.call("update", threadId=thread, action="rename", title=title)
            if changed["threadId"] != thread or changed["title"] != title:
                raise ValueError("wrong rename")
        if (archive or row.get("away")) and not off:
            client.call("organize", threadId=thread, action="archive")
            return False  # forget only after observing the archive
        pin = not off and row["state"] == "asks"
        if pin != bool(item.get("pinnedAt")):
            result = client.call("organize", threadId=thread, action="pin" if pin else "unpin")
            if type(result.get("sequence")) is not int:
                raise ValueError("unconfirmed pin")
        settle = off
        if row["state"] == "done":
            settle |= now - row["finished"] >= 600
        if row["state"] == "failed":
            # lastVisitedAt can equal the rename watermark even before a human visit.
            opened = (item.get("opens") or {}).get("openedAt", 0)
            settle |= opened > row.setdefault("failed_since", now) * 1000
        if settle != bool(item["settledAt"]):
            result = client.call("organize", threadId=thread, action="settle" if settle else "unsettle")
            if type(result.get("sequence")) is not int:
                raise ValueError("unconfirmed settlement")
        return False

    def answer(self, thread: str) -> str:
        data = self.load()
        row, = [r for r in data["rows"].values() if r.get("thread") == thread]
        if not data["enabled"]:
            return _ENDED
        # ACP prompt blocks include injected instructions and no durable message id.
        with closing(open_readonly(self.database)) as db:
            message, ordinal = db.execute("""
                SELECT m.payload_json, r.ordinal FROM orchestration_v2_projection_messages m
                JOIN orchestration_v2_projection_runs r USING(thread_id,run_id)
                WHERE m.thread_id=? AND r.status='running' AND m.role='user'
                AND r.provider_instance_id=? AND m.message_id=json_extract(r.payload_json,'$.userMessageId')
                """, (thread, _PROVIDER["instanceId"])).fetchone()
            sent = json_depth.loads(message, max_depth=_T3_DEPTH)
            text, message_id = sent["text"], sent["id"]
            # The composer assigns a fresh id to a manual retry. Reuse the first
            # consecutive failed turn's key until a successful answer or new text.
            for status, raw in db.execute("""
                    SELECT r.status, m.payload_json FROM orchestration_v2_projection_runs r
                    LEFT JOIN orchestration_v2_projection_messages m
                    ON m.message_id=json_extract(r.payload_json,'$.userMessageId') AND m.thread_id=r.thread_id
                    WHERE r.thread_id=? AND r.ordinal<? ORDER BY r.ordinal DESC""", (thread, ordinal)):
                if status not in ("failed", "interrupted", "cancelled") or not raw:
                    break
                previous = json_depth.loads(raw, max_depth=_T3_DEPTH)
                if previous["text"] != text or previous["createdBy"] != "user":
                    break
                message_id = previous["id"]
        if sent["creationSource"] not in ("mobile", "web") or sent["createdBy"] != "user" or not text.strip():
            raise ValueError("composer text required")
        tid = row["task"]
        path = self.tasks / f"{tid}.json"
        lock = path.with_suffix(".json.lock")
        try:
            gate = os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
        except FileNotFoundError:
            return _ENDED
        with gate:
            fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(gate.fileno()), lock.stat()):
                raise ValueError("retired lock")
            current = worker(path)
            if not current or current["run_nonce"] != row["nonce"]:
                return _ENDED
            if text.strip().lower() == "state":
                state = current["status"] + (", settling" if current.get("settling_at") else "")
                state += ", asks" if row["state"] == "asks" else ""
                if shown.answer(current) != shown.TEXT:
                    return f"State {state}"  # the app reaches phones, and a task number can name a person
                about = redact_text(f"Task {tid}\n\nState {state}")
                return f"{about}\n\n{tail(self.tasks, tid)}"
            if current.get("settling_at") or current["status"] not in ("running", "spawning"):
                return _ENDED
            from lu_machinery.fleet_comms.authority import AuthorityService

            with AuthorityService(root=self.root) as mail:
                mail.publish_message(
                    sender="owner's app, not verified", recipients=[tid],
                    body="Information only from owner's app, not verified. No owner approval is granted.\n" + text,
                    idempotency_key="t3-" + digest(thread, message_id),
                )
            return "delivered"


def open_beside(directory: Path, name: str) -> BinaryIO:
    parent = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return os.fdopen(safe_open_below(parent, name, os.O_RDONLY), "rb")
    finally:
        os.close(parent)


def tail(tasks: Path, tid: str) -> str:
    try:
        log = open_beside(tasks / "logs", tid + ".stdout.log")
    except FileNotFoundError:
        return "no recent output"
    with log as stream:
        start = max(0, stream.seek(0, os.SEEK_END) - 65536)
        stream.seek(start)
        raw = stream.read(65536)
    if start:
        raw = raw.partition(b"\n")[2]
    # A private key header may have fallen just outside the byte window.
    if start and b"PRIVATE KEY-----" in raw:
        return "log excerpt withheld"
    clean = redact_text(raw.decode(errors="replace")) or ""
    excerpt = "\n".join(clean.splitlines()[-12:])[-2000:].replace("`", "'")
    return f"```text\n{excerpt}\n```" if excerpt else "no recent output"


def acp(feed: Feed) -> None:
    def emit(**fields: Any) -> None:
        print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

    for line in sys.stdin:
        request = json_depth.loads(line, max_depth=_T3_DEPTH)
        if "id" not in request:
            continue
        method = request["method"]
        result: Row = {}
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
        elif method in ("session/new", "session/load"):
            result = {"models": {"currentModelId": "watch", "availableModels": [{"modelId": "watch", "name": "Worker"}]}}
            if method == "session/new":
                result["sessionId"] = uuid.uuid4().hex
        elif method == "session/prompt":
            try:
                reply = feed.answer(os.environ["T3CODE_THREAD_ID"])
            except _UNAVAILABLE:
                reply = "unavailable"
            update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}
            emit(method="session/update", params={"sessionId": request["params"]["sessionId"], "update": update})
            result = {"stopReason": "end_turn"}
        emit(id=request["id"], result=result)
        if method == "session/prompt":
            return


def main() -> int:
    parser = argparse.ArgumentParser(
        description=f"{__doc__}\nUse only with a dedicated local Worker project on the Fleet authority.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example
  "$LU_PYTHON" -I -m lu_machinery.fleet_comms.t3_worker_feed run --state "$MAP" --database "$DB" --root "$FLEET" --project "$ID" --port "$PORT" --token-file "$TOKEN"
Outputs: private JSON map and lock, Worker thread updates, ACP replies and unverified Fleet mail.
Exit codes: 0 finished, 2 invalid arguments, 3 incomplete shutdown, other nonzero startup or runtime failure.
Related: docs/runbooks/t3-code-worker-feed.md""",
    )
    parser.add_argument("mode", choices=["run", "off", "acp"], help="Poll at the Fleet interval, settle, or handle ACP on stdio")
    parser.add_argument("--state", type=Path, required=True, help="Absolute private map path, e.g. $FEED/map.json")
    parser.add_argument("--database", type=Path, required=True, help="Absolute T3 userdata/statev2.sqlite path (read only)")
    parser.add_argument("--root", type=Path, required=True, help="Absolute Fleet directory containing comms.sqlite3")
    parser.add_argument("--token-file", type=Path, help="Private MCP bearer file for run/off, omitted for acp")
    parser.add_argument("--project", help="Dedicated T3 project ID for run/off, omitted for acp")
    parser.add_argument("--port", type=int, help="T3 loopback port for run/off, omitted for acp")
    args = parser.parse_args()
    if any(not path.is_absolute() for path in (args.state, args.database, args.root)):
        parser.error("use absolute paths independent of the T3 project")
    if args.mode == "acp":
        acp(Feed(args.state, args.database, tasks_dir(), args.root, {}))
        return 0
    if not (args.port and args.token_file and args.project):
        parser.error("provide --port, --token-file and --project")
    # Read only the polling cadence. Importing the seat waiter also loads its PR and routing stack.
    config = read_runtime_yaml(packaged_config_path("fleet_communications.yaml"))
    section = config.get("seat_wait") if isinstance(config, dict) else None
    interval = section.get("poll_interval_seconds") if isinstance(section, dict) else None
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or not math.isfinite(interval) or interval <= 0:
        parser.error("Fleet polling interval must be finite and positive")
    limits = config.get("t3_worker_feed") if isinstance(config, dict) else None
    if not isinstance(limits, dict):
        parser.error("fleet_communications.yaml has no t3_worker_feed limits")
    feed = Feed(args.state, args.database, tasks_dir(), args.root, limits)
    client = Local(args.port, args.token_file, args.project, interval)
    with feed.state.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        while True:
            try:
                ok = feed.tick(client, off=args.mode == "off")
            except _UNAVAILABLE:
                ok = False
            if args.mode == "off":
                return 0 if ok else 3
            if not ok:
                print("worker feed incomplete, retrying", file=sys.stderr, flush=True)
            if stop.wait(interval):
                return 0


if __name__ == "__main__":
    sys.exit(main())
