"""Advance page-history requests once, from durable evidence (#2805).

Only the coordinator runs the timer. Monitor supplies a revision-bound order,
never a command. An order cannot publish a page, grant an exception or approve it.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from lu_machinery.api import page_history as history
from lu_machinery.api import page_life as life
from lu_machinery.api.monitor_context import MonitorContext, production_context
from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import project_interpreter
from lu_machinery.dispatcher import queue, worker
from lu_machinery.fleet_comms.artifacts import ArtifactStore
from lu_machinery.orchestration import task_record_store as records
from lu_machinery.orchestration.dead_worker_state import worker_liveness
from lu_machinery.orchestration.dispatch_admission import is_admission_hold_record, is_unspawned_terminal_record
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from lu_machinery.orchestration.process_identity import CommandResult, run_command
from lu_machinery.review.second_seat import IdentityError, concrete_family
from lu_machinery.telemetry import emit

type Row = dict[str, Any]
MAX_PAGES = 2  # not-a-parameter: #2805 AC-03
MAX_TRIES = 2  # not-a-parameter: #2805 AC-03
_BOUNDARY = {"owner_read", "publish", "published", "live_check"}
_REPORTS = {"final_read", "ukrainian_check"}  # These change no file.
_FINISHED = ("done", "stopped")
_GONE = {"expired", "failed", "dead_lettered"}
# The starter is ended after one refresh. A start that has no record and no place in the queue after two never happened.
LOST_AFTER = timedelta(seconds=2 * life.REFRESH_SECONDS)
# What the dispatcher could not settle at the end of a run, its hourly cleanup has tried again by then.
SETTLE_WAIT = timedelta(hours=2)  # not-a-parameter: a full round of the hourly cleanup, whenever the run ended
_DIGEST = re.compile("[0-9a-f]{64}")
_COMMIT = re.compile("[0-9a-f]{40}")
_TOKEN = re.compile("[0-9a-f]{32}")


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def revision(page: Mapping[str, Any]) -> str:
    """Bind the click to what was previewed, excluding changing clocks and task lists."""
    return _digest([
        page["kind"], page["slug"], page["workflow_sha256"], page["places"]["repository"],
        [(source["path"], source.get("exists"), source.get("sha256")) for source in page["sources"]],
        [(s["id"], s["status"], s["requestable"], s.get("proof"), s["planned"].get("prompt"),
          s["needs"], s["invalidates"], s["needs_decision"], s["planned"]["who"], s["output"])
         for s in page["steps"]],
    ])


def with_plan(page: Mapping[str, Any], root: Path) -> Row:
    """The page with what its workflow file says about each step. The collector serves only part of it."""
    workflows, _, _ = life.load_workflows(root)
    flow = next((w for w in workflows if w["kind"] == page["kind"]), None)
    if flow is None or flow["workflow_sha256"] != page["workflow_sha256"]:
        raise ValueError("The plan changed while it was read")
    kind, slug = page["kind"], page["slug"]
    unit = life._a1_units(root).get(slug) if any(s["uses_unit"] for s in flow["steps"]) else None
    specs = {s["id"]: s for s in flow["steps"]}
    steps = []
    for step in page["steps"]:
        spec = specs[step["id"]]
        proof, error = spec["proof"], spec["step_error"]
        if spec["uses_unit"]:
            if unit:
                proof, _ = life._unit_paths(proof, [], unit)
            else:
                error = "a1_unit_unknown"
        role = spec["planned_who"]
        steps.append({
            **step,
            "invalidates": (spec["redo"] or {}).get("invalidates", []),
            "output": life._expand_template(proof.get("path") or "", kind=kind, slug=slug),
            "needs_decision": bool(
                error or spec["needs_decision"] or proof.get("actor") == "owner"
                or proof["kind"] in {"owner_read", "live_check"} or role not in _FAMILIES or step["id"] in _BOUNDARY
            ),
        })
    return {**page, "steps": steps}


def plan(page: Mapping[str, Any], step: str | None) -> list[str]:
    """The preview is also the work list. Follow each invalidation edge only once.

    A source repair can invalidate the preceding dictionary check. Run the
    requested step first, then revisit that check before the next reading.
    """
    steps = {s["id"]: s for s in page["steps"]}
    selected = {step} if step else {key for key, s in steps.items() if s["status"] != "done"}
    todo = list(selected)
    while todo:
        key = todo.pop()
        if key in _BOUNDARY or key not in steps:
            continue
        for other in steps[key]["invalidates"]:
            if other in steps and other not in selected:
                selected.add(other)
                todo.append(other)
    ordered = [key for key in steps if key in selected and key != step]
    return ([step] if step else []) + ordered


def _halt(steps: Mapping[str, Row], key: str, proven: set[str]) -> str | None:
    """Why a run does not start this step, or None when it does."""
    step = steps[key]
    if key in _BOUNDARY or step["needs_decision"] or step["status"] in {"unknown", "accepted_without_step"}:
        return f"Waiting for a decision at {key}"
    return None if proven.issuperset(step["needs"]) else f"An earlier step lacks proof for {key}"


def preview(page: Mapping[str, Any], root: Path, runs: Sequence[Row]) -> Row:
    """What each button starts, where and why it stops, and what the same steps took before.

    A step that cannot be repeated has no entry. ``may_repeat`` names the steps that a later one can open again, their second
    run is not in the figures. ``private`` names the steps that also need the private text of the runner's server, which only
    the runner can see. ValueError says that the plan changed while it was read.
    """
    page = with_plan(page, root)
    steps = {s["id"]: s for s in page["steps"]}

    def told(step: str | None) -> Row:
        work: list[str] = []
        again: set[str] = set()
        todo, proven = plan(page, step), {key for key, s in steps.items() if _proof(s)}
        stop = reason = None
        for number, key in enumerate(todo):
            if reason := _halt(steps, key, proven) or _unready(page, steps[key]):
                stop = key
                break
            work.append(key)
            proven.add(key)
            again.update((steps.keys() & steps[key]["invalidates"]) - _BOUNDARY - {*todo[number + 1:]})
        return {"steps": work, "stops_at": stop, "reason": reason, "may_repeat": [key for key in steps if key in again],
                "private": [key for key in work if steps[key]["planned"]["prompt"].get("private")], **estimate(work, runs)}

    return {"repair": told(None), "redo": {key: told(key) for key, s in steps.items() if s["requestable"]}}


def _unready(page: Row, step: Row) -> str | None:
    """Why no worker can get this step as the workflow file describes it."""
    key = step["id"]
    if (step["planned"]["who"] not in _FAMILIES or not life.valid_step_id(key) or not life.valid_slug(page["slug"])
            or page["kind"] not in _KINDS or key in _BOUNDARY or step["needs_decision"]):
        return "No independent worker is configured for this role"
    prompt = step["planned"]["prompt"]
    if not prompt or not _DIGEST.fullmatch(prompt.get("sha256") or ""):
        return "The planned prompt is unavailable"
    if prompt.get("private") and step["planned"]["who"] != "teacher-reader":
        return "The private reading input is unavailable or changed"
    return None if key in _REPORTS or _outputs(page, step) else "No page-specific output was found in the plan"


def _spent(parts: Sequence[Row]) -> dict[str, float] | None:
    """Allowance by pool. Parts that ran at the same time share a meter, so each fall counts once.

    What others used between two parts does not count. A reset while a part ran makes the answer unknown.
    """
    readings: dict[str, list[list[tuple[str, float]]]] = {}
    for part in parts:
        meter = part.get("allowance")
        if not isinstance(meter, dict) or not meter.get("pool"):
            return None
        ends = []
        for end in (meter.get("start"), meter.get("finish")):
            if not isinstance(end, dict) or not isinstance(end.get("remaining_pct"), (int, float)):
                return None  # The record says "unknown" for a reading that it does not have.
            ends.append((str(end.get("at") or ""), end["remaining_pct"]))
        readings.setdefault(meter["pool"], []).append(ends)
    spent: dict[str, float] = {}
    for pool, pairs in readings.items():
        if len(pairs) > 1 and not all(at for pair in pairs for at, _ in pair):
            return None
        together: list[list[tuple[str, float]]] = []
        for pair in sorted(pairs, key=lambda pair: pair[0][0]):
            if together and pair[0][0] <= max(at for at, _ in together[-1]):
                together[-1] += pair
            else:
                together.append([*pair])
        for seen in together:
            # Two readings of one second have no order, so the higher one counts as the first.
            left = [value for _, value in sorted(seen, key=lambda reading: (reading[0], -reading[1]))]
            if not 0 <= left[-1] <= left[0] <= 100 or left != sorted(left, reverse=True):
                return None
            spent[pool] = spent.get(pool, 0) + left[0] - left[-1]
    return spent


def estimate(steps: Sequence[str], runs: Sequence[Row]) -> Row:
    """The last run of each step in which every part ended with a proof. A reset or a missing meter is not a zero.

    The parts of one step start together, so the longest of them is the time of the step. Orders of one part follow each other.
    """
    last: dict[str, list[list[Row]]] = {}
    for run in runs:
        if "pr" in run:
            head = run.get("head")
            if not isinstance(head, str) or not _COMMIT.fullmatch(head) or run.get("ready") != head:
                continue  # A repair can leave the previous head's approval in place.
        begun: dict[str, dict[str | None, list[Row]]] = {}
        for attempt in run["attempts"]:
            done = begun.setdefault(attempt["step"], {}).setdefault(attempt.get("part"), [])
            if attempt.get("state") == "done":
                done.append(attempt)
        last |= {step: [*parts.values()] for step, parts in begun.items() if all(parts.values())}
    proved = [last.get(key, []) for key in steps]
    times: list[list[list[Any]]] = [[[row.get("duration_s") for row in part] for part in parts] for parts in proved]
    known = all(proved) and all(isinstance(t, (int, float)) and t >= 0 for parts in times for part in parts for t in part)
    spent = _spent([row for parts in proved for part in parts for row in part]) if all(proved) else None
    return {"seconds": sum(max(sum(part) for part in parts) for parts in times) if known else None,
            "weekly_points": None if spent is None else {pool: round(points, 3) for pool, points in spent.items()}}


def _proof(step: Row) -> str | None:
    evidence = step.get("proof") or {}
    if step["status"] != "done":
        return None
    if evidence.get("kind") == "github_verdict":
        if evidence.get("verdict") == "APPROVED" and _COMMIT.fullmatch(evidence.get("reviewed_sha") or ""):
            return _digest(evidence)
        return None
    value = evidence.get("sha256")
    return value if value and _DIGEST.fullmatch(value) else None


def _own_review(proof: Row, task: Row, review: Row | None) -> bool:
    """The verdict comes from this run, or from the reviewer that this run started, on the head that was reviewed."""
    if not review or review["task_id"] != proof["task_id"] or review["status"] != "done":
        return False
    mine = review["run_nonce"] == task["run_nonce"] or (
        review.get("parent_task_id") == task["task_id"] and review.get("parent_run_nonce") == task["run_nonce"])
    return bool(mine and proof["reviewed_sha"] == (review.get("pinned_head") or review.get("head_sha")))


def _proven(step: Row, attempt: Row, task: Row, review: Row | None = None) -> bool:
    """A previous proof or a different task's result cannot settle this attempt."""
    key = _proof(step)
    if not key or key == attempt["before"]:
        return False
    proof = step["proof"]
    if proof["kind"] == "github_verdict":
        return _own_review(proof, task, review)
    if proof["kind"] == "source_check":
        try:
            checkers = {concrete_family(m, what="checker") for m in proof["completed_checkers"]}
        except IdentityError:  # The receipt stays as it is, so waiting would not help.
            return False
        if len(checkers) < max(2, proof["required_checkers"]):
            return False
    if not _COMMIT.fullmatch(proof.get("commit") or ""):
        return False
    if task.get("delivery_merge_sha"):
        return bool(proof["commit"] == task["delivery_merge_sha"])
    return proof.get("pr_number") in history.task_prs(task)


def _receipt(meta: object, page: str, delivery: object) -> tuple[str, Row | None]:
    """The request ID with the order, or without one for a Stop, a report or an older receipt."""
    if not isinstance(meta, dict):
        raise ValueError("The receipt is not an object")
    texts = ("Page", "action", "request_id", "task_id")
    if any(not isinstance(meta.get(key), str) for key in texts):
        raise ValueError("The receipt lacks a field")
    token = meta["request_id"]
    if meta["Page"] != page or not _TOKEN.fullmatch(token):
        raise ValueError("The receipt names another page or request")
    if meta["action"] not in {"redo", "repair"} or "revision" not in meta:
        return token, None  # Older receipts stay with the coordinator.
    step = meta.get("step")
    if ((meta["action"] == "redo") != (step is not None) or (step is not None and not life.valid_step_id(step))
            or not re.fullmatch("page-[a-f0-9]{32}", meta["task_id"]) or not isinstance(delivery, str)
            or not isinstance(meta["revision"], str) or not _DIGEST.fullmatch(meta["revision"])):
        raise ValueError("The order is incomplete")
    return token, {key: meta.get(key) for key in (*texts, "step", "revision")} | {"delivery": delivery}


def _orders(ctx: MonitorContext) -> tuple[list[Row], set[str]]:
    """Typed Fleet receipts and the pages with an unreadable one, without taking anyone's mail.

    An unreadable receipt may be a Stop, so nothing new starts on its page. Other pages go on.
    """
    orders, unreadable, stopped = [], set(), set()
    with ArtifactStore.open_readonly(root=life._request_root(ctx)) as store:
        rows = store.connection.execute(
            """SELECT meta.thread_id, meta.provenance_json, d.state
               FROM authority_message_metadata meta JOIN comms_messages m USING (message_id)
               LEFT JOIN authority_deliveries d USING (message_id)
               WHERE m.conversation_id = ? AND m.sender = ? AND m.recipient = ? AND m.kind = ?
               ORDER BY m.created_at, m.rowid""",
            (life._REQUESTS, life._SENDER, life._RECIPIENT, "page-request"),
        )
        for thread, raw, delivery in rows:
            page = str(thread).removeprefix(f"{life._REQUESTS}:")
            if not life.parse_page_ref(page) or page.strip() != page:
                continue
            try:
                meta = json_depth.loads(raw, max_depth=life._MAX_JSON_DEPTH)
                token, order = _receipt(meta, page, delivery)
            except (ValueError, TypeError, RecursionError):
                unreadable.add(page)
                continue
            if order:
                orders.append(order)
            elif meta["action"] == "stop":
                stopped.add((page, token))
    for order in orders:
        order["stop"] = (order["Page"], order["request_id"]) in stopped or order["delivery"] in _GONE
    return orders, unreadable


def page_runs(batch: Path, page: str) -> list[Row]:
    """Malformed history cannot be treated as a free slot or a fresh request."""
    runs = history.read(batch, page).get("runner", [])
    if not isinstance(runs, list) or not all(
        isinstance(run, dict) and isinstance(run.get("request_id"), str)
        and run.get("state") in ("waiting", "running", *_FINISHED)
        and isinstance(run.get("attempts"), list) and isinstance(run.get("steps"), list)
        and (run["state"] != "running" or run["attempts"])
        for run in runs
    ):
        raise history.HistoryError("runner_record_damaged")
    return runs


def working(batch: Path) -> set[str]:
    """The pages with a task of ours in progress, whether an order or a pull request asked for it."""
    pages = set()
    for path in (batch / history.DIR_NAME).glob("*/*.json"):
        page = f"{path.parent.name}/{path.stem}"
        try:
            if any(run["state"] == "running" for run in page_runs(batch, page)):
                pages.add(page)
        except history.HistoryError:
            continue  # Whoever works on that page reports it.
    return pages


@contextmanager
def turn(root: Path, *, wait: bool = False) -> Iterator[bool]:
    """Only one program at a time works under this folder. False when another one does."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _save(batch: Path, page: str, runs: list[Row]) -> None:
    root = batch / history.DIR_NAME
    with history.locked(root, history.LOCK_WAIT_S):
        doc = history.read(batch, page)  # preserve collector and settlement writes
        doc["runner"] = runs
        doc["updated_at"] = datetime.now(UTC).isoformat()
        data = json.dumps(doc, allow_nan=False, ensure_ascii=False).encode()
        if len(data) > history.MAX_RECORD_BYTES:
            raise history.HistoryError("record_too_large")
        kind, slug = page.split("/")
        directory = root / kind
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        history.replace_file(directory, slug + ".json", data)


def _task(batch: Path, name: str) -> Row | None:
    tasks = batch / "tasks"
    path = records.locate_task_record(tasks, name)
    if path is None:
        return None
    row = records.read_listed_task_record(path, tasks_dir=tasks)
    if not row or row.get("task_id") != name or not row.get("run_nonce"):
        raise ValueError("Task identity unavailable")
    return row


def _queued(batch: Path, name: str) -> Row | None:
    """A start that the dispatcher accepted but holds back has a place in its queue and no record yet."""
    return next((row for row in queue.rows(batch / "tasks") if row["task_id"] == name), None)


def _found(batch: Path, name: str) -> Row | None:
    """What the dispatcher holds under this ID. A start keeps its place in the queue until its record speaks for it, so the queue comes first."""
    return _queued(batch, name) or _task(batch, name)


def _over(task: Row) -> bool:
    return task["status"] in emit._terminal_statuses()


def _settled(task: Row) -> bool:
    """Whether the result is final. The dispatcher says "done" first, adds the merge and the verdict later, and sometimes has to look again."""
    if not _over(task) or _maybe_alive(task) or (task.get("verdict_record") or {}).get("state") == "pending":
        return False
    if task.get("pid") is None:
        return True
    if task.get("worktree_disposition") is None:  # Until then nobody has looked whether its provider really ended.
        return False
    if task.get("delivery_merge_sha"):
        return True
    return not worker._unsettled(task) and not str(task.get("merged_delivery_lookup") or "").startswith("error:")


def _maybe_alive(task: Row) -> bool:
    """The record can be final while the provider that it started still works on the page."""
    return worker._text(task.get("worktree_disposition_reason")) in worker.LIVENESS_REASONS


def _given_up(task: Row) -> bool:
    """Nobody will settle this task any more. Whether its step landed stays unknown, so it is never repeated."""
    finished = life._parse_utc_ts(task.get("finished_at"))
    return _over(task) and not _maybe_alive(task) and bool(finished and datetime.now(UTC) - finished > SETTLE_WAIT)


def _closed(task: Row) -> bool:
    return _settled(task) or _given_up(task)


def _public(page: str) -> str:
    """The name in task records and proofs, which is the public address: a life is ``bio/…`` there."""
    kind, slug = page.split("/")
    return f"{_KINDS.get(kind, kind)}/{slug}"


def _stop(run: Row, why: str) -> None:
    if run["attempts"] and run["attempts"][-1]["state"] == "running":
        run["attempts"][-1]["state"] = "stopped"
    run.update(state="stopped", reason=why)


def _inputs(page: Row) -> dict[str, str | None]:
    return {entry["path"]: entry.get("sha256") for entry in page["sources"]}


def _changed_elsewhere(page: Row, attempt: Row, task: Row) -> bool:
    old, new = attempt["inputs"], _inputs(page)
    for path in old.keys() | new.keys():
        if old.get(path) == new.get(path):
            continue
        commit = next((s.get("commit") for s in page["sources"] if s["path"] == path), None)
        merge = task.get("delivery_merge_sha")
        if not (commit and merge and _COMMIT.fullmatch(merge) and len(commit) >= 7
                and merge.startswith(commit) and path in history.task_paths(task)):
            return True
    return False


class Runner:
    """One timer tick per call. The same lock covers recovery and page admission."""

    def __init__(self, ctx: MonitorContext, *, tutor: Path | None = None) -> None:
        self.tutor = tutor
        self.ctx = ctx
        self.batch = ctx.roots.batch_state_dir
        self.faults: list[str] = []  # Each one held back one page only.
        self.head = ""  # The content commit that the collected evidence contains at least.

    def tick(self) -> None:
        with turn(self.batch / history.DIR_NAME) as mine:
            if mine:
                self._tick()

    def _fault(self, page: str, exc: Exception) -> None:
        if (line := f"{page}: {type(exc).__name__}") not in self.faults:
            self.faults.append(line)

    def _tick(self) -> None:
        orders, unreadable = _orders(self.ctx)
        self.faults += [f"{page}: unreadable request" for page in sorted(unreadable)]
        logs: dict[str, list[Row]] = {}
        damaged = set()
        for page in {o["Page"] for o in orders}:
            try:
                logs[page] = page_runs(self.batch, page)
            except history.HistoryError as exc:
                damaged.add(page)  # Its slot stays taken. A lost record is not a free page.
                self._fault(page, exc)
        pending = []
        withdrawn = {o["request_id"] for o in orders if o["stop"]}
        for order in orders:
            if order["Page"] not in logs:
                continue
            page, count = order["Page"], len(logs[order["Page"]])
            run = self._run(order, logs[page], withdrawn)
            if run["state"] not in _FINISHED:
                pending.append((order, run))
            if len(logs[page]) > count:
                self._each(page, run, logs)  # Shown as waiting or as a double, whatever happens next.
        for order, run in pending:
            if order["stop"]:  # Settle stops even if it is impossible to collect proofs.
                self._each(order["Page"], run, logs, self._withdraw, order["Page"], run)
        # A withdrawn run that is still ending keeps its page, also against a newer order.
        visited = {o["Page"] for o, r in pending if o["stop"] and r["state"] == "running"}
        # So does a page whose pull request is being read.
        visited |= {page for page, runs in logs.items() if any("pr" in r and r["state"] == "running" for r in runs)}
        active = damaged | working(self.batch)
        pending = [(o, r) for o, r in pending if not o["stop"] and o["Page"] not in unreadable]
        if not pending:
            return

        for order, run in pending:
            if run["state"] == "running":
                self._each(order["Page"], run, logs, self._watch, order["Page"], run)
        self.head = self._git("rev-parse", "HEAD").stdout.strip()
        snapshot = life.collect_page_life_snapshot(self.ctx)
        if snapshot.get("availability") != "ok" or not snapshot.get("git_available"):
            raise ValueError("Current page evidence unavailable")
        for order, run in pending:
            page = order["Page"]
            if run["state"] in _FINISHED or page in visited or (page not in active and len(active) >= MAX_PAGES):
                continue
            visited.add(page)
            active.add(page)
            self._each(page, run, logs, self._advance, order, run, logs[page], snapshot)

    def _each(self, page: str, run: Row, logs: dict[str, list[Row]],
              act: Callable[..., None] | None = None, *args: Any) -> None:
        """One page's failure is written on that page. It neither frees its slot nor stops the others."""
        try:
            try:
                if act:
                    act(*args)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as exc:
                self._fault(page, exc)
                if isinstance(exc, history.HistoryError):
                    return  # Nothing was saved, so the next tick decides again from the last state.
                if run["state"] == "running" or not isinstance(exc, (KeyError, TypeError, ValueError)):
                    run["reason"] = f"Cannot read or reach what this step needs ({type(exc).__name__}), trying again"
                else:
                    _stop(run, f"Cannot verify the order or its evidence ({type(exc).__name__})")
            _save(self.batch, page, logs[page])
        except (history.HistoryError, OSError) as exc:
            self._fault(page, exc)

    def _run(self, order: Row, runs: list[Row], withdrawn: set[str]) -> Row:
        """The saved run of this order. A second press of the same button for the same version is the same work."""
        token = order["request_id"]
        if known := next((r for r in runs if r["request_id"] == token), None):
            return known
        run: Row = {"request_id": token, "state": "waiting", "attempts": [], "steps": [],
                    "ordered": order["revision"], "action": order["action"], "step": order["step"],
                    "reason": "Waiting for a page slot"}
        for other in runs:
            if other["state"] in _FINISHED or other["request_id"] in withdrawn or "pr" in other:
                continue
            if other.get("ordered") == order["revision"]:
                if (other.get("action"), other.get("step")) == (order["action"], order["step"]):
                    _stop(run, "Already ordered for this page version")
            elif not other["attempts"]:
                _stop(other, "Replaced by an order for a newer page version")
        runs.append(run)
        return run

    def _withdraw(self, page: str, run: Row) -> None:
        if run["state"] == "running":
            attempt = run["attempts"][-1]
            task, own = self._identify(page, attempt)
            if task is None and not self._lost(attempt):
                run["reason"] = "Stop requested, waiting for the launch record"
                return
            if task and not _closed(task):
                if own and not _over(task) and not attempt.get("cancel_requested"):
                    run["reason"] = "Stop requested, the task could not be stopped yet"
                    self.cancel(task["task_id"], task["run_nonce"])
                    attempt["cancel_requested"] = True
                run["reason"] = ("Stop requested, waiting for the task to finish" if own
                                 else "Stop requested, another run holds this task")
                return
        _stop(run, "Request withdrawn")

    def _identify(self, page: str, attempt: Row) -> tuple[Row | None, bool]:
        """The task of this attempt and whether it is still the run that was started."""
        name = attempt["task_id"]
        task = _found(self.batch, name)
        if task is None:
            return None, False
        if "nonce" in attempt:
            own = attempt["nonce"] == task["run_nonce"]
        elif "pr" in attempt and task.get("pr") is not None:  # About a whole pull request. Its label is the page of the last commit, or none.
            own = task["pr"] == attempt["pr"] and task.get("repo") == "public"
        elif task.get("page") is None:  # A place in the queue, or a start that ended there, does not name the page.
            own = "waiter_alive" in task or is_admission_hold_record(task) or is_unspawned_terminal_record(task) or (
                task.get("pid") is None and "admission_queue" in task)
        else:
            own = task["page"] in {page, _public(page)} and task.get("repo") == "public"
        if own:
            attempt["nonce"] = task["run_nonce"]
            if self._interrupted(attempt, task):
                self.settle(name, task["run_nonce"])
                task = _found(self.batch, name) or task  # Whatever is not settled yet keeps its slot.
        return task, own

    def _interrupted(self, attempt: Row, task: Row) -> bool:
        """The process that would have to end this start or run is gone, after a restart for example."""
        if "waiter_alive" in task:
            return task["status"] == "queued" and not task["waiter_alive"]
        if _over(task):
            return False
        return self._lost(attempt) if task.get("pid") is None else worker_liveness(task) is False

    def _watch(self, page: str, run: Row) -> None:
        """Evidence counts only when its collection began after the dispatcher had settled the task."""
        attempt = run["attempts"][-1]
        task, own = self._identify(page, attempt)
        if task and own and _settled(task):
            attempt["settled"] = True

    def _lost(self, attempt: Row) -> bool:
        started = life._parse_utc_ts(attempt["handed_at"])
        return started is None or datetime.now(UTC) - started > LOST_AFTER

    def _advance(self, order: Row, run: Row, runs: list[Row], snapshot: Row) -> None:
        name = order["Page"]
        page = snapshot["pages"].get(name)
        if (not page or f"{page['kind']}/{page['slug']}" != name
                or page.get("workflow_sha256") != run.setdefault("workflow", page["workflow_sha256"])):
            if run["state"] == "running":
                task, _ = self._identify(name, run["attempts"][-1])
                if task and not _closed(task):
                    run["reason"] = "The page disappeared or the plan changed, waiting for the task to end"
                    return
            _stop(run, "The page disappeared or the plan changed")
            return
        page = with_plan(page, life._resolve_content_root(self.ctx))
        steps = {s["id"]: s for s in page["steps"]}
        current = revision(page)
        if run["state"] == "running":
            attempt = run["attempts"][-1]
            task, own = self._identify(name, attempt)
            if task is None:
                if not self._lost(attempt):
                    run["reason"] = "Waiting for launch confirmation"
                    return
                # The same ID is used again: should the lost start appear after all, the dispatcher refuses a second one.
                run["attempts"].pop()
                run["lost"] = run.get("lost", 0) + 1
                if run["lost"] >= MAX_TRIES:
                    _stop(run, "The starter left no task twice")
                else:
                    run.update(state="waiting", reason="The starter left no task, trying again")
                return
            if not _over(task):
                run["reason"] = ("Another run holds this task" if not own else
                                 "Waiting for account pace or capacity" if task["status"] == "queued" else "Task in progress")
                return
            if not own:
                _stop(run, "Another run took the place of this task")
                return
            if not attempt.get("settled"):
                run["reason"] = "Waiting for the dispatcher to settle the task"
                if _given_up(task):
                    _stop(run, "The dispatcher could not settle the task, so somebody has to look whether the step landed")
                return
            if task.get("delivery_merge_sha") and not self._landed(task["delivery_merge_sha"]):
                run["reason"] = "Waiting for the merged change to reach the checkout"
                return
            if _changed_elsewhere(page, attempt, task):
                _stop(run, "The page changed outside this task")
                return
            step = steps[attempt["step"]]
            result = history.task_row(task, match_kind="page_label")
            attempt.update({k: result[k] for k in ("started_at", "finished_at", "duration_s", "allowance") if k in result})
            verdict = (step.get("proof") or {}).get("kind") == "github_verdict" and step["proof"].get("task_id")
            review = _task(self.batch, verdict) if verdict else None
            if task["status"] == "done" and _proven(step, attempt, task, review):
                attempt["state"] = "done"
                run["steps"].pop(0)
                # A repair can invalidate checks we already visited. Only
                # revisit a backward edge if the current check really lapsed.
                repeat = [key for key, earlier in steps.items() if key in step["invalidates"]
                          and key not in run["steps"] and key not in _BOUNDARY and not _proof(earlier)]
                run["steps"][:0] = repeat
            else:
                attempt["state"] = "stopped"
                why = "No fresh proof" if task["status"] == "done" else f"Task {task['status']}"
                attempt["reason"] = why  # the reason of the run changes with the next try
                if attempt["try"] >= MAX_TRIES:
                    _stop(run, f"{why} after two tries at {step['id']}")
                    return
            run.update(state="waiting", revision=current, ordered=life._request_revision(page))
        elif current != run.get("revision", current) or (
                "revision" not in run and life._request_revision(page) != order["revision"]):
            _stop(run, "The page or its inputs changed after the preview")
            return
        elif not run["steps"]:
            selected = order["step"] if order["action"] == "redo" else None
            if selected is not None and not steps[selected]["requestable"]:
                _stop(run, "This step cannot be repeated")
                return
            run.update(steps=plan(page, selected), revision=current)

        if not run["steps"]:
            run.update(state="done", reason="Every requested step has proof")
            return
        key = run["steps"][0]
        step = steps[key]
        if reason := _halt(steps, key, {name for name, s in steps.items() if _proof(s)}):
            _stop(run, reason)
            return
        number = 1 + sum(a["step"] == key for a in run["attempts"])
        if number > MAX_TRIES:  # A later repair can reopen a step that was already done.
            _stop(run, f"The two tries at {key} are used up")
            return
        task_id = order["task_id"] if not run["attempts"] else f"{order['task_id']}-{key}-{number}"
        attempt = {"step": key, "try": number, "task_id": task_id, "before": _proof(step),
                   "state": "running", "inputs": _inputs(page), "handed_at": datetime.now(UTC).isoformat()}
        if self._identify(name, attempt)[0] is not None:
            if not run.get("lost"):
                _stop(run, "This task was already started")
                return
            run["attempts"].append(attempt)  # The start that seemed lost is there after all.
            run.update(state="running", reason="Task in progress")
            return
        if (page.get("next_action") or {}).get("in_progress") or any(
            t["status"] in life._ACTIVE_TASK_STATUSES for t in page["tasks"]
        ):
            run["reason"] = "Another task is working on this page"
            return
        args = self.prepare(task_id, page, step)
        if isinstance(args, str):
            _stop(run, args)
            return
        run["attempts"].append(attempt)
        run.update(state="running", reason="Starting the task")
        _save(self.batch, name, runs)  # From here on a start must be found or proven lost, never repeated blindly.
        latest, unreadable = _orders(self.ctx)
        if name in unreadable or not any(o["request_id"] == order["request_id"] and not o["stop"] for o in latest):
            run["attempts"].pop()
            run.update(state="waiting", reason="Stop requested before the start")
            return
        outcome = self.launch(task_id, args)
        if outcome == "hold":
            run["attempts"].pop()
            run.update(state="waiting", reason="Waiting for account pace or capacity")
        elif outcome != "started":
            attempt["state"] = "stopped"
            _stop(run, outcome)

    def _git(self, *args: str) -> CommandResult:
        return run_command(["git", *args], cwd=life._resolve_content_root(self.ctx), env=sanitized_git_env())

    def _landed(self, merge: str) -> bool:
        """Whether the evidence was collected from a checkout that has this commit already."""
        return bool(_COMMIT.fullmatch(merge) and _COMMIT.fullmatch(self.head)
                    and not self._git("merge-base", "--is-ancestor", merge, self.head).returncode)

    def cancel(self, task_id: str, nonce: str) -> None:
        self._dispatcher("cancel", task_id, nonce)

    def settle(self, task_id: str, nonce: str) -> None:
        """Asking for the status makes the dispatcher write the end of a start or run whose process is gone."""
        self._dispatcher("status", task_id, nonce)

    def _dispatcher(self, verb: str, task_id: str, nonce: str) -> None:
        result = run_command(
            [str(project_interpreter()), "-I", "-m", "lu_machinery.dispatch", verb, task_id, "--run-nonce", nonce],
            cwd=self.batch,
        )
        if result.returncode:
            raise RuntimeError(f"The dispatcher could not confirm {verb}")

    def prepare(self, task_id: str, page: Row, step: Row) -> list[str] | str:
        """The starter's arguments, or why there are none. Only checked-in workflow data enters them."""
        starter = self.batch / "cto" / "start-task.py"
        key, kind, slug = step["id"], page["kind"], page["slug"]
        if fault := _unready(page, step):
            return fault
        role, prompt = step["planned"]["who"], step["planned"]["prompt"]
        family = _FAMILIES[role]
        label = f"{kind}/{slug}"
        public = _public(label)
        args = [str(project_interpreter()), "-I", str(starter), "--task", task_id, "--repo", "public",
                "--family", family, "--ukrainian"]
        extra = ["--page", public]
        if prompt.get("private"):
            if not self.tutor or sha256(self.tutor.read_bytes()).hexdigest() != prompt["sha256"]:
                return "The private reading input is unavailable or changed"
            args.append("--private")
            extra.extend(["--input", str(self.tutor)])
        paths = _outputs(page, step)
        review = key in _REPORTS
        if review:
            args.append("--review")
        for path in paths:
            args.extend(["--path", path])
        # Do not pass --order. A page request is not a pace override.
        source = prompt.get("path") or "the private tutor input"
        brief = (
            f"Card: {load_fleet_repos()['machinery'].github}#2805\nDelivery: {'report only' if review else 'full-send'}\n"
            f"Task-ID: {task_id}\nX-Agent: AGENT/{task_id}\nPage: {public}\n\n"
            f"Perform only {key} as {role} for {public} under {page['workflow_file']} "
            f"(SHA-256 {page['workflow_sha256']}). Follow {source} (SHA-256 {prompt['sha256']}) "
            f"and docs/runbooks/new-page.md. Verify these inputs before work: {json.dumps(_inputs(page))}. "
            "Stop on any mismatch or decision. Keep the page hidden if hidden. No publication, owner actions, "
            "plan changes or exceptions. Never put private inputs in the result or repository. "
            "Follow the workflow's independence rules. For source_check commission both full comparisons "
            "from different companies and settle every point. For reviews run review-loop with the independent "
            "Ukrainian resolver on the exact candidate and record the verdict. Never approve your own work. "
            "For a change land only the assigned proof and permitted repairs with independent review and CI. "
            "Report the proof, exact commit and any unmet condition. No later steps.\n"
            f"Owned paths: {', '.join(paths) or 'none'}. Follow-up cap: 0.\n"
        )
        directory = self.batch / history.DIR_NAME / "briefs"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        filename = f"{task_id}.md"
        history.replace_file(directory, filename, brief.encode())
        return [*args, "--brief", str(directory / filename), "--", *extra]

    def launch(self, task_id: str, args: list[str]) -> str:
        # A launch may not hold admission across another page-history refresh.
        result = run_command(args, cwd=self.batch, timeout_s=int(life.REFRESH_SECONDS))
        if result.returncode in {0, 124}:  # After a timeout the next ticks look for the record.
            return "started"
        if _found(self.batch, task_id):
            return "started"
        return "hold" if result.returncode == 3 else f"The starter refused this task (exit {result.returncode})"


_KINDS = {"life": "bio", "history": "hist", "a1": "a1"}
_FAMILIES = {
    "collector": "any", "course-planner": "any", "first-writer": "gpt", "writer": "gpt",
    "first writer and another model": "gpt", "second-writer": "claude", "editor": "claude",
    "sound-worker": "any", "page-worker": "claude", "teacher-reader": "gemini",
    "two independent checkers from different companies, then the repair editor": "claude",
    "ukrainian-reviewer": "gpt", "reviewer": "any",
}


def _outputs(page: Row, step: Row) -> list[str]:
    """Never turn an input, shared file, URL or unbounded directory into a write grant."""
    key, slug = step["id"], page["slug"]
    if key in _REPORTS:
        return []
    paths = [step["output"]]
    if key in {"edit", "source_check", "teacher_repairs"}:
        paths.append(page["places"]["repository"]["path"])
    if key == "sound":
        paths.append(f"site/public/audio/a1/{slug}")
    for path in paths:
        if (not path or life._safe_rel_path(path) != path or not path.startswith((
            "plans/bio-drafts/", "plans/history-drafts/", "plans/a1-course/lessons/",
            "plans/teacher-reads/", "site/src/data/", "site/public/audio/a1/",
        )) or not {slug, f"{slug}-sources", f"{slug}.json"}.intersection(path.split("/"))):
            return []
    return list(dict.fromkeys(paths))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Advance page requests once on the coordinator.\nUse on the timer, never to publish or approve.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example: .venv/bin/python -m lu_machinery.ops.page_runner --once
Outputs: page history, task briefs and dispatch or cancellation requests.
Exit codes: 0 after a tick or if busy, 1 for unavailable evidence, 2 for invalid arguments.
Related: docs/design/page-history.md, #2805.""",
    )
    parser.add_argument("--once", action="store_true", required=True, help="Process one tick and exit (required).")
    parser.add_argument("--tutor", type=Path, help="Approved private tutor input file for readings (default: unavailable).")
    args = parser.parse_args(argv)
    try:
        runner = Runner(production_context(), tutor=args.tutor)
        runner.tick()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.exit(1, f"Could not advance page requests ({type(exc).__name__}).\n")
    for fault in runner.faults:
        print(fault, file=sys.stderr)
    return 1 if runner.faults else 0


if __name__ == "__main__":
    raise SystemExit(main())
