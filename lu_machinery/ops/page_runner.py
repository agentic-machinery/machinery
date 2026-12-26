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
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from lu_machinery.api import page_history as history
from lu_machinery.api import page_life as life
from lu_machinery.api.monitor_context import MonitorContext, production_context
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import project_interpreter
from lu_machinery.fleet_comms.artifacts import ArtifactStore
from lu_machinery.orchestration import task_record_store as records
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from lu_machinery.orchestration.process_identity import run_command
from lu_machinery.review.second_seat import concrete_family
from lu_machinery.telemetry import emit

type Row = dict[str, Any]
MAX_PAGES = 2  # not-a-parameter: #2805 AC-03
MAX_TRIES = 2  # not-a-parameter: #2805 AC-03
_BOUNDARY = {"owner_read", "publish", "published", "live_check"}
_FINISHED = ("done", "stopped")
_DIGEST = re.compile("[0-9a-f]{64}")
_COMMIT = re.compile("[0-9a-f]{40}")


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


def step_fields(step: Row, kind: str, slug: str) -> Row:
    """Keep the plan used by preview and execution on the evaluated step."""
    spec = step["proof"]
    output = life._expand_template(spec.get("path"), kind=kind, slug=slug)
    role = step.get("planned_who")
    return {
        "invalidates": (step.get("redo") or {}).get("invalidates", []),
        "output": output,
        "needs_decision": bool(
            step.get("step_error") or step.get("needs_decision") or spec.get("actor") == "owner"
            or spec["kind"] in {"owner_read", "live_check"} or not isinstance(role, str) or role not in _FAMILIES
            or step["id"] in _BOUNDARY
        ),
    }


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


def estimate(steps: Sequence[str], runs: Sequence[Row]) -> Row:
    """Last proved run per step. A reset or a missing meter is not a zero."""
    last = {a["step"]: a for run in runs for a in run["attempts"] if a.get("state") == "done"}
    seconds: float | None = 0
    points: dict[str, float] | None = {}
    for key in steps:
        item = last.get(key, {})
        duration = item.get("duration_s")
        if seconds is not None and isinstance(duration, (int, float)) and duration >= 0:
            seconds += duration
        else:
            seconds = None
        meter = item.get("allowance") or {}
        pool = meter.get("pool")
        start = meter.get("start", {}).get("remaining_pct")
        end = meter.get("finish", {}).get("remaining_pct")
        if (points is not None and pool and isinstance(start, (int, float)) and isinstance(end, (int, float))
                and 0 <= end <= start <= 100):
            points[pool] = round(points.get(pool, 0) + start - end, 3)
        else:
            points = None
    return {"seconds": seconds, "weekly_points": points}


def _proof(step: Row) -> str | None:
    evidence = step.get("proof") or {}
    if step["status"] != "done":
        return None
    if evidence.get("kind") == "github_verdict":
        if evidence.get("verdict") == "APPROVE" and _COMMIT.fullmatch(evidence.get("reviewed_sha") or ""):
            return _digest(evidence)
        return None
    value = evidence.get("sha256")
    return value if value and _DIGEST.fullmatch(value) else None


def _proven(step: Row, attempt: Row, task: Row) -> bool:
    """A previous proof or a different task's result cannot settle this attempt."""
    key = _proof(step)
    if not key or key == attempt["before"]:
        return False
    proof = step["proof"]
    if proof["kind"] == "github_verdict":
        return bool(proof["task_id"] == task["task_id"] and proof["reviewed_sha"] == task.get("head_sha"))
    if proof["kind"] == "source_check":
        checkers = {concrete_family(m, what="checker") for m in proof["completed_checkers"]}
        if len(checkers) < max(2, proof["required_checkers"]):
            return False
    if not _COMMIT.fullmatch(proof.get("commit") or ""):
        return False
    if task.get("delivery_merge_sha"):
        return bool(proof["commit"] == task["delivery_merge_sha"])
    return proof.get("pr_number") in history.task_prs(task)


def _orders(ctx: MonitorContext) -> list[Row]:
    """Read typed Fleet receipts, including withdrawals, without taking anyone's mail."""
    orders = []
    with ArtifactStore.open_readonly(root=life._request_root(ctx)) as store:
        rows = store.connection.execute(
            """SELECT m.created_at, meta.thread_id, meta.provenance_json, d.state
               FROM authority_message_metadata meta JOIN comms_messages m USING (message_id)
               LEFT JOIN authority_deliveries d USING (message_id)
               WHERE m.conversation_id = ? AND m.sender = ? AND m.recipient = ? AND m.kind = ?
               ORDER BY m.created_at, m.rowid""",
            (life._REQUESTS, life._SENDER, life._RECIPIENT, "page-request"),
        )
        stopped = set()
        for created, thread, raw, delivery in rows:
            meta = json_depth.loads(raw, max_depth=life._MAX_JSON_DEPTH)
            page, token = meta["Page"], meta["request_id"]
            if thread != f"{life._REQUESTS}:{page}" or page.strip() != page or not life.parse_page_ref(page):
                raise ValueError("Invalid page address")
            if meta["action"] == "stop":
                stopped.add((page, token))
            elif meta["action"] in {"redo", "repair"} and "runner_revision" in meta:
                if (not re.fullmatch("[a-f0-9]{32}", token) or not re.fullmatch("page-[a-f0-9]{32}", meta["task_id"])
                        or not _DIGEST.fullmatch(meta["runner_revision"])):
                    raise ValueError("Invalid order")
                if (meta["action"] == "redo") != (meta["step"] is not None) or delivery is None:
                    raise ValueError("Incomplete page request")
                orders.append(dict(meta, created_at=created, delivery=delivery))
    for order in orders:
        order["stop"] = (order["Page"], order["request_id"]) in stopped
    return orders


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

    def tick(self) -> None:
        root = self.batch / history.DIR_NAME
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            self._tick()
        finally:
            os.close(fd)

    def _tick(self) -> None:
        orders = _orders(self.ctx)
        pages = {o["Page"] for o in orders}
        logs = {key: page_runs(self.batch, key) for key in pages}
        known = {run["request_id"]: run for runs in logs.values() for run in runs}
        active = {key for key, runs in logs.items() if any(r["state"] == "running" for r in runs)}
        pending = [o for o in orders if known.get(o["request_id"], {}).get("state") not in _FINISHED]
        if not pending:
            return

        # Settle stops even if it is impossible to collect proofs.
        for order in pending:
            page, token = order["Page"], order["request_id"]
            runs = logs[page]
            if token not in known:
                run: Row = {"request_id": token, "state": "waiting", "attempts": [], "steps": [],
                            "revision": order["runner_revision"], "reason": "Waiting for a page slot"}
                if any(r["state"] not in _FINISHED for r in runs):
                    _stop(run, "Already ordered for this page version")
                runs.append(run)
                known[token] = run
                _save(self.batch, page, runs)
            run = known[token]
            if order["stop"] or order["delivery"] in {"expired", "failed", "dead_lettered"}:
                self._withdraw(page, run)
                _save(self.batch, page, runs)

        snapshot = life.collect_page_life_snapshot(self.ctx)
        if snapshot.get("availability") != "ok" or not snapshot.get("git_available"):
            raise ValueError("Current page evidence unavailable")
        visited: set[str] = set()
        for order in pending:
            page, token = order["Page"], order["request_id"]
            run = known[token]
            if (run["state"] in _FINISHED or page in visited or order["stop"]
                    or order["delivery"] in {"expired", "failed", "dead_lettered"}):
                continue
            if page not in active and len(active) >= MAX_PAGES:
                continue
            visited.add(page)
            active.add(page)
            try:
                self._advance(order, run, logs[page], snapshot)
            except (KeyError, TypeError, ValueError) as exc:
                _stop(run, f"Cannot verify the order or its evidence ({type(exc).__name__})")
            _save(self.batch, page, logs[page])

    def _withdraw(self, page: str, run: Row) -> None:
        if run["state"] == "running":
            attempt = run["attempts"][-1]
            task = self._identify(page, attempt)
            if task is None:
                run["reason"] = "Stop requested, waiting for the launch record"
                return
            if task["status"] not in emit._terminal_statuses():
                if not attempt.get("cancel_requested") and task["status"] in life._ACTIVE_TASK_STATUSES:
                    self.cancel(task["task_id"], task["run_nonce"])
                    attempt["cancel_requested"] = True
                run["reason"] = "Stop requested, waiting for the task to finish"
                return
        _stop(run, "Request withdrawn")

    def _identify(self, page: str, attempt: Row) -> Row | None:
        task = _task(self.batch, attempt["task_id"])
        if task is not None and (task.get("page") != page or task.get("repo") != "public"
                                 or attempt.setdefault("nonce", task["run_nonce"]) != task["run_nonce"]):
            raise ValueError("Wrong task, page or run")
        return task

    def _advance(self, order: Row, run: Row, runs: list[Row], snapshot: Row) -> None:
        name = order["Page"]
        page = snapshot["pages"].get(name)
        if (not page or f"{page['kind']}/{page['slug']}" != name
                or page.get("workflow_sha256") != run.setdefault("workflow", page["workflow_sha256"])):
            _stop(run, "The page disappeared or the plan changed")
            return
        steps = {s["id"]: s for s in page["steps"]}
        current = revision(page)
        if run["state"] == "running":
            attempt = run["attempts"][-1]
            task = self._identify(name, attempt)
            if task is None or task["status"] not in emit._terminal_statuses():
                run["reason"] = "Waiting for launch confirmation" if task is None else "Task in progress"
                return
            finished = life._parse_utc_ts(task.get("finished_at"))
            collected = life._parse_utc_ts(snapshot["collected_at"])
            if not finished or not collected or collected < finished:
                run["reason"] = "Waiting for a fresh proof check"
                return
            if _changed_elsewhere(page, attempt, task):
                _stop(run, "The page changed outside this task")
                return
            step = steps[attempt["step"]]
            result = history.task_row(task, match_kind="page_label")
            attempt.update({k: result[k] for k in ("duration_s", "allowance", "finished_at") if k in result})
            if task["status"] == "done" and _proven(step, attempt, task):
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
                if attempt["try"] >= MAX_TRIES:
                    _stop(run, f"{why} after two tries at {step['id']}")
                    return
            run.update(state="waiting", revision=current)
        elif current != run["revision"]:
            _stop(run, "The page or its inputs changed after the preview")
            return
        elif not run["steps"]:
            selected = order["step"] if order["action"] == "redo" else None
            if selected is not None and not steps[selected]["requestable"]:
                _stop(run, "This step cannot be repeated")
                return
            run["steps"] = plan(page, selected)

        if not run["steps"]:
            run.update(state="done", reason="Every requested step has proof")
            return
        key = run["steps"][0]
        step = steps[key]
        if key in _BOUNDARY or step["needs_decision"] or step["status"] in {"unknown", "accepted_without_step"}:
            _stop(run, f"Waiting for a decision at {key}")
            return
        if any(not _proof(steps[dep]) for dep in step["needs"]):
            _stop(run, f"An earlier step lacks proof for {key}")
            return
        if (page.get("next_action") or {}).get("in_progress") or any(
            t["status"] in life._ACTIVE_TASK_STATUSES for t in page["tasks"]
        ):
            run["reason"] = "Another task is working on this page"
            return
        number = 1 + sum(a["step"] == key for a in run["attempts"])
        task_id = order["task_id"] if not run["attempts"] else f"{order['task_id']}-{key}-{number}"
        if number > MAX_TRIES or _task(self.batch, task_id) is not None:
            _stop(run, "This task was already started")
            return
        attempt = {"step": key, "try": number, "task_id": task_id, "before": _proof(step),
                   "state": "running", "inputs": _inputs(page)}
        run["attempts"].append(attempt)
        run.update(state="running", reason="Starting the task")
        _save(self.batch, name, runs)  # a crash from here on must reconcile, never launch twice
        latest = next(o for o in _orders(self.ctx) if o["request_id"] == order["request_id"])
        if latest["stop"] or latest["delivery"] in {"expired", "failed", "dead_lettered"}:
            attempt["state"] = "stopped"
            _stop(run, "Request withdrawn")
            return
        outcome = self.launch(task_id, page, step)
        if outcome == "hold":
            run["attempts"].pop()
            run.update(state="waiting", reason="Waiting for account pace or capacity")
        elif outcome != "started":
            attempt["state"] = "stopped"
            _stop(run, outcome)

    def cancel(self, task_id: str, nonce: str) -> None:
        result = run_command(
            [str(project_interpreter()), "-I", "-m", "lu_machinery.dispatch", "cancel", task_id, "--run-nonce", nonce],
            cwd=self.batch,
        )
        if result.returncode:
            raise RuntimeError("The dispatcher could not confirm cancellation")

    def launch(self, task_id: str, page: Row, step: Row) -> str:
        """Only fixed coordinator arguments and checked-in workflow data enter the starter."""
        starter = self.batch / "cto" / "start-task.py"
        key, kind, slug = step["id"], page["kind"], page["slug"]
        role = step["planned"]["who"]
        family = _FAMILIES.get(role)
        if (not family or not life.valid_step_id(key) or not life.valid_slug(slug) or kind not in _KINDS
                or key in _BOUNDARY or step["needs_decision"]):
            return "No independent worker is configured for this role"
        prompt = step["planned"]["prompt"]
        if not prompt or not _DIGEST.fullmatch(prompt.get("sha256") or ""):
            return "The planned prompt is unavailable"
        label = f"{kind}/{slug}"
        public = f"{_KINDS[kind]}/{slug}"
        args = [str(project_interpreter()), "-I", str(starter), "--task", task_id, "--repo", "public",
                "--family", family, "--ukrainian"]
        extra = ["--page", label]
        if prompt.get("private"):
            if role != "teacher-reader" or not self.tutor or sha256(self.tutor.read_bytes()).hexdigest() != prompt["sha256"]:
                return "The private reading input is unavailable or changed"
            args.append("--private")
            extra.extend(["--input", str(self.tutor)])
        paths = _outputs(page, step)
        review = key in {"final_read", "ukrainian_check"}
        if review:
            args.append("--review")
        elif not paths:
            return "No page-specific output was found in the plan"
        for path in paths:
            args.extend(["--path", path])
        # Do not pass --order. A page request is not a pace override.
        source = prompt.get("path") or "the private tutor input"
        brief = (
            f"Card: {load_fleet_repos()['machinery'].github}#2805\nDelivery: {'report only' if review else 'full-send'}\n"
            f"Task-ID: {task_id}\nX-Agent: AGENT/{task_id}\nPage: {label}\n\n"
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
        # A launch may not hold admission across another page-history refresh.
        result = run_command([*args, "--brief", str(directory / filename), "--", *extra],
                             cwd=self.batch, timeout_s=int(life.REFRESH_SECONDS))
        if result.returncode == 124:
            raise RuntimeError("Launch timed out, awaiting reconciliation")
        if result.returncode == 3 and result.stdout.startswith("HOLD:"):
            return "hold"
        if result.returncode and _task(self.batch, task_id) is None:
            return "The starter did not confirm dispatch"
        return "started"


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
    if key in {"final_read", "ukrainian_check"}:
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
        Runner(production_context(), tutor=args.tutor).tick()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.exit(1, f"Could not advance page requests ({type(exc).__name__}).\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
