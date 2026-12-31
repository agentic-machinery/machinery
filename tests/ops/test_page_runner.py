"""Timer tests use a private Fleet authority, real history files and a stand-in starter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from lu_machinery.api import page_history as history
from lu_machinery.api import page_life as life
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.ops import page_runner as runner
from lu_machinery.orchestration import dispatch_admission as admission

PAGE = "life/example"
TEXT = "site/src/data/bio/entries/example/entry.json"
RECEIPT = "site/src/data/source-checks/bio/example.json"
TUTOR = b"private tutor sample"
WORKFLOW = "a" * 64
LAUNCH = runner.Runner.launch
LANDED = runner.Runner._landed
SOURCE = "two independent checkers from different companies, then the repair editor"


def sample(slug="example"):
    steps = []
    for key, role, needs, invalidates in (
        ("language_check", "second-writer", [], ["source_check", "teacher_read"]),
        ("source_check", SOURCE, ["language_check"], ["language_check", "teacher_read"]),
        ("teacher_read", "teacher-reader", ["source_check"], ["final_read"]),
        ("final_read", "reviewer", ["teacher_read"], ["publish"]),
        ("publish", "publisher", ["final_read"], ["live_check"]),
        ("live_check", "coordinator", ["publish"], []),
    ):
        steps.append({
            "id": key, "status": "done" if len(steps) < 3 else "next", "needs": needs,
            "requestable": len(steps) < 3, "invalidates": invalidates, "needs_decision": key == "publish",
            "proof": {"kind": key, "sha256": "b" * 64, "commit": "f" * 40} if len(steps) < 3 else None,
            "planned": {"who": role, "prompt": {"sha256": sha256(TUTOR).hexdigest(),
                                                "private": key == "teacher_read"}},
            "output": RECEIPT.replace("example", slug),
        })
    text = TEXT.replace("example", slug)
    return {
        "kind": "life", "slug": slug, "steps": steps, "workflow_sha256": WORKFLOW,
        "workflow_file": "plans/workflow/life.json", "tasks": [],
        "places": {"repository": {"path": text, "commit": "f" * 40}},
        "sources": [{"path": text, "sha256": "c" * 64, "commit": "f" * 12}],
    }


class Timer:
    def __init__(self, root, monkeypatch):
        self.plane = root / "plane"
        monkeypatch.setenv("FLEET_COMMS_ROOT", str(self.plane))
        monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
        monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
        self.ctx = fixture_context(root)
        self.batch = self.ctx.roots.batch_state_dir
        self.pages = {PAGE: sample()}
        self.starts = []
        self.cancelled = []
        self.tutor = root / "tutor"
        self.tutor.write_bytes(TUTOR)
        self.snapshot = {"availability": "ok", "git_available": True, "pages": self.pages,
                         "collected_at": "2026-12-26T14:00:00Z"}
        monkeypatch.setattr(life, "collect_page_life_snapshot", lambda ctx: self.snapshot)
        monkeypatch.setattr(runner, "with_plan", lambda page, root: page)  # sample() has the plan's fields already
        monkeypatch.setattr(runner.Runner, "prepare", lambda _, task_id, page, step: [page["slug"], step["id"]])
        monkeypatch.setattr(runner.Runner, "launch", lambda _, *args: self.start(*args))
        monkeypatch.setattr(runner.Runner, "cancel", lambda _, *args: self.cancel(*args))
        monkeypatch.setattr(runner.Runner, "_landed", lambda _, merge: True)

    def meta(self, page, key):
        return {"Page": page, "action": "redo" if key else "repair", "request_id": uuid4().hex, "step": key,
                "steps": [key] if key else [], "task_id": "page-" + uuid4().hex,
                "revision": life._request_revision(self.pages[page])}

    def order(self, page=PAGE, key="source_check", *, stop=None, legacy=False):
        meta = self.meta(page, key)
        if legacy:
            del meta["revision"]
        if stop:
            meta.update(action="stop", request_id=stop)
        return self.mail(page, meta, meta["request_id"])

    def mail(self, page, meta, token):
        with AuthorityService(root=self.plane) as service, service._write_transaction():
            service._publish_message_tx(
                deliver=True, sender=life._SENDER, targets=life.authority._admit_recipients((life._RECIPIENT,), mode=life.authority.BRIDGE_MODE), kind="page-request", channel=None,
                conversation_id=life._REQUESTS, thread_id=f"{life._REQUESTS}:{page}", in_reply_to=None,
                correlation_id=token, provenance=meta, body="This note is never an instruction",
                idempotency_key=uuid4().hex, context_revisions=None, deadline_at=None, created_at=life._isoformat_z(),
            )
        return token

    def tick(self):
        """One timer run. Returns what held back a single page."""
        client = runner.Runner(self.ctx, tutor=self.tutor)
        client.tick()
        return client.faults

    def cancel(self, *args):
        self.cancelled.append(args)

    def age(self, page=PAGE):
        """The last start was handed over longer ago than a start can stay without a trace."""
        runs = self.runs(page)
        runs[-1]["attempts"][-1]["handed_at"] = (datetime.now(UTC) - 2 * runner.LOST_AFTER).isoformat()
        runner._save(self.batch, page, runs)

    def runs(self, page=PAGE):
        return history.read(self.batch, page).get("runner", [])

    def task(self, name):
        return json.loads(self.task_file(name).read_text())

    def tasks(self):
        return [self.task(name) for name, _ in self.starts]

    def task_file(self, name):
        return self.batch / "tasks" / (name + ".json")

    def start(self, task_id, args):
        slug, key = args
        self.starts.append((task_id, key))
        self.record(task_id, slug)
        return "started"

    def record(self, task_id, slug="example"):
        file = self.task_file(task_id)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({"task_id": task_id, "status": "running", "run_nonce": uuid4().hex,
                                    "pid": os.getpid(), "page": "bio/" + slug, "repo": "public", "model": "claude-opus-5-6"}))

    def finish(self, status="done", *, prove=True, **fields):
        task_id, key = self.starts[-1]
        file = self.task_file(task_id)
        task = json.loads(file.read_text())
        task.update(status=status, finished_at="2026-12-26T13:59:00Z", duration_s=8, delivery_merge_sha="e" * 40, worktree_disposition="removed",
                    head_sha="d" * 40, allowance={"pool": "example", "start": {"remaining_pct": 50, "at": f"2026-12-26T{len(self.starts):02}:00:00Z"},
                                                "finish": {"remaining_pct": 49, "at": f"2026-12-26T{len(self.starts):02}:08:00Z"}})
        task.update(fields)
        file.write_text(json.dumps(task))
        if prove:
            step = next(s for s in self.pages[task["page"].replace("bio/", "life/")]["steps"] if s["id"] == key)
            step["status"] = "done"
            step["proof"] = ({"kind": "github_verdict", "task_id": task_id, "verdict": "APPROVED",
                              "reviewed_sha": task["head_sha"]} if key == "final_read" else {
                "kind": key, "sha256": sha256(task_id.encode()).hexdigest(), "commit": task["delivery_merge_sha"],
                "required_checkers": 2, "completed_checkers": ["claude-opus-5-6", "gpt-6.2-sol"],
            })


@pytest.fixture
def timer(tmp_path, monkeypatch):
    return Timer(tmp_path, monkeypatch)


def test_backward_checks_run_once_and_publication_never_starts(timer):
    timer.order()
    timer.tick()
    for expected in ["source_check", "language_check", "teacher_read", "final_read"]:
        assert timer.starts[-1][1] == expected
        timer.finish()
        timer.tick()
    timer.tick()
    run, = timer.runs()
    assert len(timer.starts) == 4 and run["state"] == "stopped" and run["steps"][0] == "publish"
    assert runner.estimate([key for _, key in timer.starts], [run]) == {"seconds": 32, "weekly_points": {"example": 4}}
    assert runner.estimate(["publish"], [run]) == {"seconds": None, "weekly_points": None}


def meter(start, finish, *, pool="example", begin="10:00", end="10:10"):
    return {"pool": pool, "start": {"remaining_pct": start, "at": f"2026-12-26T{begin}:00Z"},
            "finish": {"remaining_pct": finish, "at": f"2026-12-26T{end}:00Z"}}


def part(name, seconds, allowance, step="teacher_read"):
    return {"step": step, "part": name, "state": "done", "duration_s": seconds, "allowance": allowance}


def test_parts_that_ran_together_count_their_time_and_allowance_once():
    """Defect class: a meter that several parts share is counted once for each of them, or only the last part is."""
    run = {"attempts": [part("1", 600, meter(50, 47)), part("2", 420, meter(49, 48, begin="10:01", end="10:08")),
                        part("4", 420, meter(50, 47, begin="10:01", end="10:10")), part("3", 60, meter(90, 89, pool="other"))]}
    assert runner.estimate(["teacher_read"], [run]) == {"seconds": 600, "weekly_points": {"example": 3, "other": 1}}


@pytest.mark.parametrize("later", [(40, 38), (95, 93)], ids=["others worked in between", "reset in between"])
def test_what_others_used_between_two_parts_does_not_count(later):
    """Defect class: a part that was read again after a repair, hours later, and everything in between counts for the page."""
    run = {"attempts": [part("1", 600, meter(50, 47)), part("2", 420, meter(*later, begin="15:00", end="15:10"))]}
    assert runner.estimate(["teacher_read"], [run]) == {"seconds": 600, "weekly_points": {"example": 5}}


@pytest.mark.parametrize("second", [
    meter(95, 40, begin="10:05", end="10:30"), meter(46, 47, begin="10:20", end="10:30"), {}, None,
    {"pool": "example", "start": {"remaining_pct": 47}, "finish": "unknown"},
    {"pool": "example", "start": {"remaining_pct": 47}, "finish": {"remaining_pct": 46}},
], ids=["reset between the parts", "reset in the part", "no meter", "null", "no last reading", "no time of the reading"])
def test_one_part_without_a_usable_meter_makes_the_allowance_unknown(second):
    """Defect class: a missing or impossible figure that counts as zero, or breaks the whole preview off."""
    run = {"attempts": [part("1", 600, meter(50, 47)), part("2", 420, second)]}
    assert runner.estimate(["teacher_read"], [run]) == {"seconds": 600, "weekly_points": None}


def test_one_part_without_a_time_makes_the_time_unknown():
    """Defect class: a duration that is only that of the parts which have one."""
    run = {"attempts": [part("1", 600, meter(50, 47)), part("2", None, meter(47, 46, begin="10:10", end="10:20"))]}
    assert runner.estimate(["teacher_read"], [run]) == {"seconds": None, "weekly_points": {"example": 4}}


@pytest.mark.parametrize("state, seconds, points", [("done", 220, 5), ("running", 930, 11), ("stopped", 930, 11)])
def test_only_the_last_complete_run_of_a_step_is_counted(state, seconds, points):
    """Defect class: a run with a part that still runs or failed hides the last whole one, so parts and pools are missing."""
    before = {"attempts": [part("1", 600, meter(50, 40)), part("2", 900, meter(50, 40)), part(None, 30, meter(40, 39, begin="11:00", end="11:10"), "final_read")]}
    latest = {"attempts": [part("1", 100, meter(30, 29)), {**part("2", 190, meter(29, 26, begin="10:10", end="10:20")), "state": state}]}
    assert runner.estimate(["teacher_read", "final_read"], [before, latest]) == {"seconds": seconds, "weekly_points": {"example": points}}
    latest["attempts"] += [part("2", 190, meter(29, 26, begin="10:10", end="10:20")), {**part("2", 1, None), "state": "stopped"}]
    assert runner.estimate(["teacher_read"], [before, latest])["seconds"] == (380 if state == "done" else 190)


def test_two_orders_of_one_part_that_both_ended_well_both_count():
    """Defect class: the first order of a checker who stopped early vanishes from the price of the step."""
    run = {"attempts": [part("gpt", 600, meter(50, 47), "source_check"), part("claude", 700, meter(80, 79, pool="other"), "source_check"),
                        part("gpt", 300, meter(47, 45, begin="10:20", end="10:30"), "source_check")]}
    assert runner.estimate(["source_check"], [run]) == {"seconds": 900, "weekly_points": {"example": 5, "other": 1}}


def test_steps_that_ran_at_the_same_time_share_their_meter():
    """Defect class: the same fall of one meter counts for two steps."""
    run = {"attempts": [part("1", 600, meter(50, 47)), part("gpt", 600, meter(50, 47), "source_check")]}
    assert runner.estimate(["teacher_read", "source_check"], [run]) == {"seconds": 1200, "weekly_points": {"example": 3}}


def test_a_repaired_pull_request_counts_only_after_its_new_head_is_proven():
    """Defect class: approval of an older head lets an unchecked reading replace the last proven estimate."""
    earlier = {"attempts": [part("1", 600, meter(50, 47))]}
    run = {"pr": 7, "head": "a" * 40, "attempts": [part("1", 120, meter(40, 39))]}
    unknown = {"seconds": None, "weekly_points": None}
    assert runner.estimate(["teacher_read"], [run]) == unknown
    run["ready"] = run["head"]
    run["head"] = "b" * 40
    assert runner.estimate(["teacher_read"], [run]) == unknown
    assert runner.estimate(["teacher_read"], [earlier, run]) == {"seconds": 600, "weekly_points": {"example": 3}}
    run["ready"] = run["head"]
    assert runner.estimate(["teacher_read"], [earlier, run]) == {"seconds": 120, "weekly_points": {"example": 1}}


@pytest.mark.parametrize("proof", [{"ready": "a" * 40}, {"head": None, "ready": None}, {"head": "bad", "ready": "bad"}])
def test_a_pull_request_without_a_valid_head_has_no_estimate(proof):
    """Defect class: missing or damaged commit fields pass as a completed reading."""
    run = {"pr": 7, **proof, "attempts": [part("1", 600, meter(50, 47))]}
    assert runner.estimate(["teacher_read"], [run]) == {"seconds": None, "weekly_points": None}


@pytest.mark.parametrize("broken, reason", [({"prompt": None}, "The planned prompt is unavailable"),
                                            ({"who": "nobody"}, "No independent worker is configured for this role")])
def test_the_preview_stops_where_no_order_can_be_written(timer, broken, reason):
    """Defect class: steps promised after one that the program refuses to start."""
    page = timer.pages[PAGE]
    page["steps"][1]["planned"] = {**page["steps"][1]["planned"], **broken}
    told = runner.preview(page, timer.batch, [])["redo"]["source_check"]
    assert (told["steps"], told["stops_at"], told["reason"]) == ([], "source_check", reason)


def test_the_preview_names_the_steps_that_really_start_and_where_the_run_stops(timer):
    """Defect class: the page promises steps that the run never starts, or hides where it stops."""
    page = timer.pages[PAGE]
    timer.order()
    timer.tick()
    while timer.runs()[-1]["state"] != "stopped":
        timer.finish()
        timer.tick()
    page["steps"][0]["requestable"] = False
    told = runner.preview(page, timer.batch, timer.runs())
    assert told["redo"]["source_check"] == {
        "steps": [key for _, key in timer.starts], "stops_at": "publish", "reason": timer.runs()[-1]["reason"],
        "may_repeat": ["source_check"], "private": ["teacher_read"], "seconds": 32, "weekly_points": {"example": 4}}
    assert page["steps"][0]["id"] not in told["redo"]
    assert told["repair"]["stops_at"] == timer.runs()[-1]["steps"][0]


def test_the_preview_of_a_step_whose_earlier_step_lacks_proof_promises_nothing(timer):
    """Defect class: steps and their price shown for a button after which the run stops at once."""
    page = timer.pages[PAGE]
    page["steps"][0].update(status="outdated", proof=None)
    told = runner.preview(page, timer.batch, [])["redo"]["source_check"]
    timer.order()
    timer.tick()
    assert not timer.starts and (told["steps"], told["stops_at"], told["reason"]) == ([], "source_check", timer.runs()[-1]["reason"])
    page["steps"][0]["requestable"] = True
    assert runner.preview(page, timer.batch, [])["redo"]["language_check"]["steps"][:2] == ["language_check", "source_check"]


def test_two_presses_and_crash_after_admission_do_not_duplicate_a_task(timer, monkeypatch):
    timer.order()
    timer.order()
    original = timer.start

    def crash(*args):
        original(*args)
        raise SystemExit  # the timer is ended right after the dispatcher took the task

    monkeypatch.setattr(timer, "start", crash)
    with pytest.raises(SystemExit):
        timer.tick()
    monkeypatch.setattr(timer, "start", original)
    history.add(timer.batch, PAGE, {"tasks": [{"task_id": "unrelated", "run_nonce": "a"}]})
    timer.tick()
    first, duplicate = timer.runs()
    assert len(timer.starts) == 1 and first["attempts"][0]["nonce"] and duplicate["state"] == "stopped"
    assert history.read(timer.batch, PAGE)["tasks"][0]["task_id"] == "unrelated"


def test_old_mail_is_not_a_new_order_and_pace_holds_spend_no_try(timer, monkeypatch):
    timer.order(legacy=True)
    timer.tick()
    assert not timer.starts
    timer.order()
    with monkeypatch.context() as m:
        m.setattr(timer, "start", lambda *args: "hold")
        timer.tick()
        assert timer.runs()[0]["attempts"] == []
    timer.tick()
    assert len(timer.starts) == 1 and timer.runs()[0]["attempts"][0]["try"] == 1


@pytest.mark.parametrize("status", ["failed", "done"])
def test_failed_or_proofless_attempt_stops_after_second_try(timer, status):
    timer.order()
    timer.tick()
    timer.finish(status, prove=False)
    timer.tick()
    timer.finish(status, prove=False)
    timer.tick()
    timer.tick()
    run, = timer.runs()
    assert [key for _, key in timer.starts] == ["source_check", "source_check"]
    assert timer.starts[0][0] != timer.starts[1][0] and run["state"] == "stopped" and run["reason"]
    assert [a["reason"] for a in run["attempts"]] == [{"done": "No fresh proof", "failed": "Task failed"}[status]] * 2


def test_unrelated_edit_blocks_advance_even_with_fresh_proof(timer):
    timer.order()
    timer.tick()
    timer.finish()
    timer.pages[PAGE]["sources"][0]["sha256"] = "1" * 64
    timer.tick()
    assert len(timer.starts) == 1 and timer.runs()[0]["state"] == "stopped"


def test_stop_cancels_the_exact_run_and_blocks_following_work(timer):
    token = timer.order()
    timer.tick()
    task = json.loads(timer.task_file(timer.starts[0][0]).read_text())
    timer.order(stop=token)
    timer.tick()
    assert timer.cancelled == [(task["task_id"], task["run_nonce"])]
    timer.finish()
    timer.tick()
    assert timer.runs()[0]["state"] == "stopped" and len(timer.starts) == 1


def test_third_page_cannot_enter_while_two_tasks_are_running(timer):
    for slug in ["first", "second", "third"]:
        name = "life/" + slug
        timer.pages[name] = sample(slug)
        timer.order(name)
    timer.tick()
    timer.tick()
    assert len(timer.starts) == 2 and not timer.runs("life/third")[0]["attempts"]


def test_repair_stops_on_unproved_dependency_and_before_decisions(timer):
    page = timer.pages[PAGE]
    page["steps"][0].update(status="next", proof=None)
    page["steps"][1].update(status="not yet", proof=None)
    timer.order(key=None)
    timer.tick()
    assert timer.starts[0][1] == "language_check"
    timer.finish()
    page["steps"][1]["needs_decision"] = True
    timer.tick()
    assert len(timer.starts) == 1 and timer.runs()[0]["state"] == "stopped"
    page["steps"][0].update(status="missing", proof=None)
    page["steps"][1].update(needs_decision=False, status="next")
    timer.order()
    timer.tick()
    assert len(timer.starts) == 1 and timer.runs()[1]["state"] == "stopped"


def test_replaced_task_nonce_and_stale_preview_cannot_run_again(timer):
    timer.order()
    timer.pages[PAGE]["steps"][3]["status"] = "outdated"
    timer.tick()
    assert not timer.starts
    timer.order()
    timer.tick()
    timer.tick()
    timer.finish()
    file = timer.task_file(timer.starts[0][0])
    file.write_text(json.dumps({**json.loads(file.read_text()), "run_nonce": "a-different-run"}))
    timer.tick()
    assert len(timer.starts) == 1 and timer.runs()[1]["state"] == "stopped"


def test_one_checker_family_cannot_prove_a_two_company_comparison(timer):
    timer.order()
    timer.tick()
    timer.finish()
    timer.pages[PAGE]["steps"][1]["proof"]["completed_checkers"] = ["gpt-6.2-sol", "gpt-6.3-astra"]
    timer.tick()
    assert [key for _, key in timer.starts] == ["source_check", "source_check"]


def _starter(batch, text):
    file = batch / "cto" / "start-task.py"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    return file


def test_starter_never_inherits_a_pace_override_or_writes_outside_the_page(tmp_path, monkeypatch):
    """Defect class: a page request that passes the pace of the accounts or gets a path of another page."""
    ctx = fixture_context(tmp_path)
    starter = _starter(ctx.roots.batch_state_dir,
                       "import sys\nfrom pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\n"
                       "print('HOLD: no account')\nsys.exit(3)\n")
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    client = runner.Runner(ctx)
    page = sample()
    step = page["steps"][1]
    args = client.prepare("page-first", page, step)
    assert not starter.with_suffix(".ran").exists()
    assert client.launch("page-first", args) == "hold" and starter.with_suffix(".ran").exists()
    assert "--order" not in args and args[args.index("--page") + 1] == "bio/example"
    assert {args[i + 1] for i, flag in enumerate(args) if flag == "--path"} == {RECEIPT, TEXT}
    step["output"] = "site/src/data/source-checks/bio/another.json"
    assert isinstance(client.prepare("page-second", page, step), str)


def test_private_tutor_is_pinned_and_never_part_of_a_brief(tmp_path, monkeypatch):
    """Defect class: a changed or leaked private reading input."""
    ctx = fixture_context(tmp_path)
    tutor = tmp_path / "input"
    tutor.write_bytes(b"old")
    client = runner.Runner(ctx, tutor=tutor)
    page = sample()
    step = page["steps"][2]
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    assert isinstance(client.prepare("page-read", page, step), str)
    tutor.write_bytes(TUTOR)
    args = client.prepare("page-read", page, step)
    assert args[args.index("--family") + 1] == "gemini" and "--private" in args
    assert args[args.index("--input") + 1] == str(tutor)
    assert args[args.index("--page") + 1] == "bio/example"  # the publication check accepts no other name
    with open(args[args.index("--brief") + 1], "rb") as brief:
        assert TUTOR not in brief.read()


@pytest.mark.parametrize("change", [{"proof": {"kind": "file", "path": "plans/bio-drafts/{slug}/draft.md", "actor": "owner"}},
                                    {"redo": {"role": ["writer"], "invalidates": []}},
                                    {"needs_decision": True}])
def test_plan_that_asks_for_a_decision_or_names_no_known_role_starts_nothing(tmp_path, change):
    """Defect class: an owner step or an unreadable role treated as an ordinary worker's step."""
    page = real_page(tmp_path, **change)
    assert page["steps"][0]["needs_decision"] is True


def test_changed_text_reopens_a_previous_check_before_the_next_reading(timer):
    timer.order()
    timer.tick()
    timer.finish()
    timer.tick()
    timer.finish()
    timer.pages[PAGE]["steps"][1]["status"] = "outdated"
    timer.tick()
    assert [key for _, key in timer.starts] == ["source_check", "language_check", "source_check"]


def test_withdrawal_during_launch_preparation_never_reaches_the_starter(timer, monkeypatch):
    token = timer.order()
    save = runner._save

    def withdraw(batch, page, runs):
        save(batch, page, runs)
        if runs[0]["state"] == "running":
            timer.order(stop=token)

    monkeypatch.setattr(runner, "_save", withdraw)
    timer.tick()
    timer.tick()
    assert not timer.starts and timer.runs()[0]["state"] == "stopped"


def test_opened_pr_does_not_override_a_different_delivery_commit(timer):
    timer.order()
    timer.tick()
    timer.finish()
    file = timer.task_file(timer.starts[0][0])
    task = json.loads(file.read_text())
    file.write_text(json.dumps({**task, "prs": [45]}))
    timer.pages[PAGE]["steps"][1]["proof"].update(commit="a" * 40, pr_number=45)
    timer.tick()
    assert [key for _, key in timer.starts] == ["source_check", "source_check"]


def test_lost_start_is_found_late_or_repeated_once_under_the_same_id(timer, monkeypatch):
    """Defect class: a start without a record that holds the page for ever, or that runs twice."""
    timer.order()
    with monkeypatch.context() as m:
        m.setattr(timer, "start", lambda *args: "started")  # the starter was ended before the dispatcher
        timer.tick()
        first = timer.runs()[0]["attempts"][0]["task_id"]
        timer.tick()
        assert timer.runs()[0]["state"] == "running"  # too early to call it lost
        timer.age()
        timer.tick()
        assert timer.runs()[0]["state"] == "waiting" and not timer.runs()[0]["attempts"]
    timer.record(first)  # it was only late
    timer.tick()
    run, = timer.runs()
    assert not timer.starts and run["state"] == "running" and run["attempts"][0]["task_id"] == first


def test_start_that_never_leaves_a_record_stops_after_two_tries(timer, monkeypatch):
    """Defect class: an endless loop of starts that nobody sees."""
    tries = []
    timer.order()
    monkeypatch.setattr(timer, "start", lambda task, args: tries.append(task) or "started")
    for _ in range(3):
        timer.tick()
        if timer.runs()[0]["state"] == "running":
            timer.age()
        timer.tick()
    assert len(tries) == 2 and len(set(tries)) == 1 and timer.runs()[0]["state"] == "stopped"


def test_queued_start_keeps_its_slot_and_can_be_withdrawn(timer, monkeypatch):
    """Defect class: a start that waits in the dispatcher's queue taken for a lost one and started again."""
    token = timer.order()
    monkeypatch.setattr(timer, "start", lambda *args: "started")
    timer.tick()
    timer.age()
    name = timer.runs()[0]["attempts"][0]["task_id"]
    monkeypatch.setattr(runner.queue, "rows", lambda tasks: [ticket(name)])
    timer.tick()
    assert timer.runs()[0]["state"] == "running"
    timer.order(stop=token)
    timer.tick()
    assert timer.cancelled == [(name, "n")] and timer.runs()[0]["state"] == "running"


def ticket(name, alive=True):
    return {"task_id": name, "status": "queued", "run_nonce": "n", "waiter_alive": alive}


def test_start_that_leaves_the_queue_between_two_looks_is_not_lost(timer, monkeypatch):
    """Defect class: a page released while its task runs, since the start moved from the queue to its record in between."""
    token = timer.order()
    monkeypatch.setattr(timer, "start", lambda *args: "started")
    timer.tick()
    timer.age()
    name = timer.runs()[0]["attempts"][0]["task_id"]
    monkeypatch.setattr(runner.queue, "rows", lambda tasks: timer.record(name) or [])
    timer.order(stop=token)
    timer.tick()
    assert timer.cancelled == [(name, timer.task(name)["run_nonce"])] and timer.runs()[0]["state"] == "running"


def test_queued_starts_whose_waiting_process_died_do_not_keep_both_slots(timer, monkeypatch):
    """Defect class: after a restart two dead places in the queue hold every other page back for ever."""
    line = {}
    monkeypatch.setattr(timer, "start", lambda task, args: line.update({task: ticket(task)}) or "started")
    monkeypatch.setattr(runner.queue, "rows", lambda tasks: list(line.values()))
    timer.pages["life/second"] = sample("second")
    timer.order()
    timer.order("life/second")
    timer.tick()
    first = list(line)
    for name in first:
        line[name] = ticket(name, alive=False)

    def settle(_, name, nonce):  # what the dispatcher writes for a start that never ran: no page
        timer.task_file(name).parent.mkdir(exist_ok=True)
        timer.task_file(name).write_text(json.dumps({"task_id": name, "run_nonce": nonce, "status": "failed", "pid": None,
                                                     "finished_at": "2026-12-26T13:59:00Z"}))
        del line[name]

    monkeypatch.setattr(runner.Runner, "settle", settle)
    timer.tick()
    assert len(line) == 2 and not set(line) & set(first)  # each page uses its second try
    assert timer.runs()[0]["attempts"][0]["state"] == "stopped" and timer.runs()[0]["state"] == "running"


def test_dead_place_in_the_queue_that_cannot_be_settled_keeps_its_slot(timer, monkeypatch):
    """Defect class: a second start while the dispatcher has not confirmed the end of the first."""
    timer.order()
    monkeypatch.setattr(timer, "start", lambda *args: "started")
    timer.tick()
    timer.age()
    name = timer.runs()[0]["attempts"][0]["task_id"]
    monkeypatch.setattr(runner.queue, "rows", lambda tasks: [ticket(name, alive=False)])
    asked = []
    monkeypatch.setattr(runner, "run_command", lambda args, **_: asked.append(args[3:]) or runner.CommandResult(1, "", ""))
    assert timer.tick() == [f"{PAGE}: RuntimeError"]
    assert ["lu_machinery.dispatch", "status", name, "--run-nonce", "n"] in asked
    assert timer.runs()[0]["state"] == "running" and len(timer.runs()[0]["attempts"]) == 1


def test_step_that_a_later_repair_reopens_never_gets_a_third_try(timer):
    """Defect class: a limit that counts failures only, so a reopened step runs a third time."""
    timer.order(key="language_check")
    timer.tick()
    timer.finish("failed", prove=False)
    timer.tick()
    timer.finish()
    timer.tick()
    assert [key for _, key in timer.starts] == ["language_check", "language_check", "source_check"]
    timer.finish()
    timer.pages[PAGE]["steps"][0]["status"] = "outdated"
    timer.tick()
    run, = timer.runs()
    assert len(timer.starts) == 3 and run["state"] == "stopped" and "language_check" in run["reason"]


def test_merged_step_waits_for_the_checkout_instead_of_running_again(timer, monkeypatch):
    """Defect class: a step that landed judged by a checkout without its merge, and paid for a second time."""
    timer.order()
    timer.tick()
    timer.finish()
    proof = timer.pages[PAGE]["steps"][1].pop("proof")
    with monkeypatch.context() as m:
        m.setattr(runner.Runner, "_landed", lambda _, merge: False)
        timer.tick()
        assert len(timer.starts) == 1 and timer.runs()[0]["state"] == "running"
    timer.pages[PAGE]["steps"][1]["proof"] = proof
    timer.tick()
    assert timer.runs()[0]["attempts"][0]["state"] == "done"


def test_landed_asks_the_checkout_that_the_evidence_was_collected_from(tmp_path):
    """Defect class: a merge that is only fetched, or not even that, taken for collected evidence."""
    real_page(tmp_path)
    old = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "docs/order.md").write_text("Write more.")
    new = commit(tmp_path, "More (#71)")
    client = runner.Runner(fixture_context(tmp_path))
    client.head = old
    assert client._landed(old) and not client._landed(new) and not client._landed("e" * 40)


def test_press_after_a_stop_waits_for_the_old_task_and_then_runs(timer):
    """Defect class: an order that was withdrawn, or one for another step, makes a fresh press count as a double."""
    first = timer.order()
    timer.tick()
    timer.order(stop=first)
    timer.order()
    timer.order(key="teacher_read")
    timer.tick()
    assert [run["state"] for run in timer.runs()] == ["running", "waiting", "waiting"] and len(timer.starts) == 1
    timer.finish("cancelled", prove=False)
    timer.tick()
    assert [run["state"] for run in timer.runs()] == ["stopped", "running", "waiting"] and len(timer.starts) == 2


def test_checker_name_without_a_company_is_no_proof(timer):
    """Defect class: a fault in a landed receipt taken for a read error that is tried again for ever."""
    timer.order()
    timer.tick()
    timer.finish()
    timer.pages[PAGE]["steps"][1]["proof"]["completed_checkers"] = ["sol", "gpt-6.2-sol"]
    timer.tick()
    assert timer.runs()[0]["attempts"][0]["state"] == "stopped" and len(timer.starts) == 2


@pytest.mark.parametrize("line, record", [
    ([{"waiter_alive": False}], {"status": "spawning", "pid": None}),  # died after the dispatcher wrote its hold
    ([], {"status": "spawning", "pid": None}),
    ([], {"status": "running"}),
])
def test_run_whose_process_is_gone_is_settled_wherever_it_stopped(timer, monkeypatch, line, record):
    """Defect class: a record left by an interrupted start holds a page slot for ever."""
    settled = []
    timer.order()
    timer.tick()
    name = timer.starts[0][0]
    task = {**timer.task(name), **record}
    timer.task_file(name).write_text(json.dumps(task))
    monkeypatch.setattr(runner.queue, "rows", lambda tasks: [{**ticket(name), "run_nonce": task["run_nonce"], **t} for t in line])
    monkeypatch.setattr(runner.Runner, "settle", lambda _, *args: settled.append(args))
    monkeypatch.setattr(runner, "worker_liveness", lambda task: False)
    timer.age()
    timer.tick()
    assert (name, task["run_nonce"]) in settled and timer.runs()[0]["state"] == "running"


@pytest.mark.parametrize("seen_first", [True, False])
@pytest.mark.parametrize("why", ["queue", "hold", "setup"])
def test_start_that_ended_before_it_ran_uses_the_second_try(timer, monkeypatch, why, seen_first):
    """Defect class: our own start taken for another run, since a start that never ran names no page."""
    timer.order()
    timer.tick()
    name = timer.starts[0][0]
    start = {"schema_version": 2, "task_id": name, "run_nonce": "n", "status": "spawning", "pid": None,
             "admission_hold": {"run_nonce": "n"}}
    # The dispatcher's own rule ends the hold and takes its mark away, so the ended record no longer shows it.
    ended = admission.moved_aside_run(start)
    if why == "queue":
        ended.update(status="cancelled", admission_queue={"tries": 1}, returncode_reason=None)
    if why == "setup":
        ended.update(status="failed", never_started_reason="setup_failed", requested_task_id=name)
    assert ended and "admission_hold" not in ended
    timer.task_file(name).write_text(json.dumps(start if seen_first else ended))
    monkeypatch.setattr(runner.Runner, "settle", lambda *_: timer.task_file(name).write_text(json.dumps(ended)))
    timer.age()
    timer.tick()
    assert len(timer.starts) == 2 and timer.runs()[0]["state"] == "running"


@pytest.mark.parametrize("later", [{"delivery_merge_sha": "e" * 40, "worktree_disposition": "removed"},
                                   {"verdict_record": {"state": "recorded"}},
                                   {"status": "done", "delivery_merge_sha": "e" * 40, "merged_delivery_lookup": "merged",
                                    "worktree_disposition_reason": "merged"},
                                   {"worktree_disposition": "removed", "worktree_disposition_reason": "merged"},
                                   {"delivery_merge_sha": "e" * 40, "worktree_disposition": "retained",
                                    "worktree_disposition_reason": "dirty"}])
def test_finished_task_is_judged_after_the_dispatcher_settled_it(timer, monkeypatch, later):
    """Defect class: a step repeated in the seconds between "done" and the record of its merge or verdict."""
    timer.order()
    timer.tick()
    timer.finish(finished_at=life._isoformat_z())
    file = timer.task_file(timer.starts[0][0])
    whole = {**json.loads(file.read_text()), **later}
    early = {k: v for k, v in whole.items() if k not in later}
    if "verdict_record" in later:
        early["verdict_record"] = {"state": "pending"}
    if "status" in later:  # GitHub refused the question whether the change was merged. The dispatcher asks again later.
        early.update(status="no_deliverable", worktree_disposition="retained", worktree_disposition_reason="clean",
                     merged_delivery_lookup="error:rate_limited")
    if later.get("worktree_disposition_reason") == "merged":  # The dispatcher's clean-up looks at this tree again.
        early = {"worktree_disposition": "retained", "worktree_disposition_reason": "unpublished", **early}
        early.pop("delivery_merge_sha", None)
        whole["delivery_merge_sha"] = "e" * 40
    file.write_text(json.dumps(early))
    timer.tick()
    assert len(timer.starts) == 1
    # The task is settled while the evidence is being collected, so this collection may still lack the proof.
    page = timer.pages[PAGE]["steps"][1]
    proof = page.pop("proof")

    def collect(ctx):
        file.write_text(json.dumps(whole))
        return timer.snapshot

    with monkeypatch.context() as m:
        m.setattr(life, "collect_page_life_snapshot", collect)
        timer.tick()
    assert len(timer.starts) == 1
    page["proof"] = proof
    timer.tick()
    assert timer.runs()[0]["attempts"][0]["state"] == "done"


def test_stopped_page_is_free_only_after_the_look_at_its_provider(timer):
    """Defect class: a merge taken for the end of the worker, so a second one starts beside a provider that still runs."""
    token = timer.order()
    timer.tick()
    timer.finish(finished_at=life._isoformat_z(), worktree_disposition=None, delivery_merge_sha="e" * 40)
    timer.order(stop=token)
    timer.order(key="teacher_read")
    timer.tick()
    assert timer.runs()[0]["state"] == "running" and len(timer.starts) == 1
    timer.finish(finished_at=life._isoformat_z(), worktree_disposition="retained",
                 worktree_disposition_reason="provider_processes_alive", delivery_merge_sha="e" * 40)
    timer.tick()
    assert timer.runs()[0]["state"] == "running" and len(timer.starts) == 1
    timer.finish(finished_at=life._isoformat_z(), worktree_disposition="removed",
                 worktree_disposition_reason="merged", delivery_merge_sha="e" * 40)
    timer.tick()
    assert [run["state"] for run in timer.runs()] == ["stopped", "running"] and len(timer.starts) == 2


def test_task_that_the_dispatcher_never_settles_ends_the_order_and_is_not_repeated(timer):
    """Defect class: an endless wait, or a step paid for twice because nobody knows whether it landed."""
    timer.order()
    timer.tick()
    timer.finish(worktree_disposition=None, delivery_merge_sha=None)
    timer.tick()
    assert timer.runs()[0]["state"] == "stopped" and len(timer.starts) == 1


@pytest.mark.parametrize("stop", [False, True])
def test_page_stays_taken_while_a_provider_outlives_its_ended_task(timer, stop):
    """Defect class: a second worker on a page whose first one still writes, since its record already says that it ended."""
    token = timer.order()
    timer.tick()
    timer.finish("crashed", prove=False, delivery_merge_sha=None, worktree_disposition="retained",
                 worktree_disposition_reason="provider_processes_alive")
    if stop:
        timer.order(stop=token)
    timer.tick()
    assert len(timer.starts) == 1 and timer.runs()[0]["state"] == "running"


@pytest.mark.parametrize("code, state", [(124, "running"), (2, "stopped"), (3, "waiting")])
def test_starter_exit_decides_whether_a_start_may_still_exist(timer, monkeypatch, code, state):
    """Defect class: a start that timed out repeated blindly, or a refused one waited for."""
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    starter = _starter(timer.batch, f"raise SystemExit({code})")
    monkeypatch.setattr(runner.Runner, "prepare", lambda *_: [sys.executable, "-I", str(starter)])
    monkeypatch.setattr(runner.Runner, "launch", LAUNCH)
    timer.order()
    timer.tick()
    run, = timer.runs()
    assert run["state"] == state and len(run["attempts"]) == (0 if code == 3 else 1)


def test_unreadable_saved_state_keeps_its_slot_and_other_pages_go_on(timer):
    """Defect class: a damaged record taken for a free page, or one that stops all pages."""
    token = timer.order()
    timer.tick()
    runner._save(timer.batch, PAGE, [{"request_id": token, "state": ["running"], "attempts": []}])
    for slug in ("second", "third"):
        timer.pages["life/" + slug] = sample(slug)
        timer.order("life/" + slug)
    assert timer.tick()
    assert [task["page"] for task in timer.tasks()] == ["bio/example", "bio/second"]


def test_failed_cancellation_holds_back_its_own_page_only(timer, monkeypatch):
    """Defect class: one task that cannot be stopped keeps every other page from starting or stopping."""
    other = "life/second"
    timer.pages[other] = sample("second")
    first, second = timer.order(), timer.order(other)
    timer.tick()
    names = [name for name, _ in timer.starts]

    def cancel(task_id, nonce):
        timer.cancelled.append(task_id)
        if task_id == names[0]:
            raise RuntimeError

    monkeypatch.setattr(timer, "cancel", cancel)
    timer.order(stop=first)
    timer.order(other, stop=second)
    assert timer.tick() == [f"{PAGE}: RuntimeError"]
    assert timer.runs()[0]["state"] == "running" and timer.cancelled == names
    timer.tick()
    assert timer.cancelled == [*names, names[0]]  # tried again, the other one was accepted


def test_stop_never_cancels_the_run_that_replaced_ours(timer):
    """Defect class: a Stop that ends another run under the same task ID, or frees its slot too early."""
    token = timer.order()
    timer.tick()
    timer.tick()
    name = timer.starts[0][0]
    timer.record(name)
    timer.order(stop=token)
    timer.tick()
    assert not timer.cancelled and timer.runs()[0]["state"] == "running"
    timer.finish("cancelled", prove=False)
    timer.tick()
    assert timer.runs()[0]["state"] == "stopped"


@pytest.mark.parametrize("other", [{"page": "bio/another"}, {"repo": "machinery"}])
def test_task_of_another_page_under_our_name_is_not_ours(timer, other):
    """Defect class: a task for something else taken for our step because it has the announced ID."""
    timer.order()
    timer.tick()
    file = timer.task_file(timer.starts[0][0])
    file.write_text(json.dumps({**json.loads(file.read_text()), **other}))
    timer.order(stop=timer.runs()[0]["request_id"])
    timer.tick()
    assert not timer.cancelled and "another run" in timer.runs()[0]["reason"]


def test_stale_order_does_not_swallow_the_press_for_the_new_version(timer):
    """Defect class: an order for an old page version that makes a fresh one count as a double press."""
    for slug in ("first", "second"):
        timer.pages["life/" + slug] = sample(slug)
        timer.order("life/" + slug)
    timer.order()
    timer.tick()
    assert timer.runs()[0]["state"] == "waiting"
    timer.pages[PAGE]["steps"][3]["status"] = "outdated"
    timer.order()
    timer.order()
    timer.tick()
    assert [run["state"] for run in timer.runs()] == ["stopped", "waiting", "stopped"]


@pytest.mark.parametrize("damage", [
    lambda meta: {}, lambda meta: {**meta, "request_id": 7}, lambda meta: {**meta, "step": ["edit"]},
    lambda meta: {k: v for k, v in meta.items() if k != "step"}, lambda meta: {**meta, "revision": None},
    lambda meta: {**meta, "task_id": {}}, lambda meta: {k: v for k, v in meta.items() if k != "action"},
    lambda meta: {**meta, "Page": "life/another"},
])
def test_malformed_receipt_blocks_its_page_and_no_other(timer, damage):
    """Defect class: a receipt of a wrong shape that starts work, or ends the timer for all pages."""
    other = "life/second"
    timer.pages[other] = sample("second")
    timer.order()
    timer.mail(PAGE, damage(timer.meta(PAGE, "source_check")), uuid4().hex)
    timer.order(other)
    assert timer.tick() == [f"{PAGE}: unreadable request"]
    assert [task["page"] for task in timer.tasks()] == ["bio/second"]


@pytest.mark.parametrize("meta", [None, [], "text", 7])
def test_receipt_that_is_no_object_is_refused_by_type(meta):
    """Defect class: a traceback of another kind than the one that blocks the page."""
    with pytest.raises(ValueError, match="not an object"):
        runner._receipt(meta, PAGE, "queued")


def real_page(root, **change):
    """A page with a draft, a final reading and the publication, as the collector itself serves it."""
    draft = {"id": "draft", "title": "Draft", "required_for_publish": True, "needs": [], "inputs": [],
             "redo": {"role": "first-writer", "invalidates": ["final_read"]},
             "prompt": {"path": "docs/order.md", "name": "Order", "private": False},
             "proof": {"kind": "file", "path": "plans/bio-drafts/{slug}/draft.md"}, **change}
    flow = {
        "schema": "page-workflow.v1", "kind": "life", "title": "Lives", "url_template": "/bio/{slug}/",
        "pages": {"page_file": TEXT.replace("example", "{slug}"), "title_field": "title", "published_field": "published",
                  "discovery": [TEXT.replace("example", "{slug}")], "exclude_slugs": []},
        "steps": [draft, {
            "id": "final_read", "title": "Final reading", "required_for_publish": True, "needs": ["draft"], "inputs": [],
            "redo": {"role": "reviewer", "invalidates": ["publish"]},
            "prompt": {"path": "docs/order.md", "name": "Order", "private": False},
            "proof": {"kind": "github_verdict", "profile": "ukrainian"},
        }, {
            "id": "publish", "title": "Publish", "required_for_publish": True, "needs": ["final_read"], "inputs": [],
            "redo": {"role": "coordinator", "invalidates": []},
            "proof": {"kind": "json_field", "path": TEXT.replace("example", "{slug}"), "field": "published", "equals": True},
        }],
    }
    for name, text in {"plans/workflow/life.json": json.dumps(flow), "docs/order.md": "Write.",
                       TEXT: '{"title": "Example", "published": false}',
                       "plans/bio-drafts/example/draft.md": "First text."}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    git(root, "init", "-q")
    commit(root, "Start (#70)")
    return runner.with_plan(life.collect_page_life_snapshot(fixture_context(root))["pages"][PAGE], root)


def git(root, *args):
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=root, check=True,
                          capture_output=True, text=True, timeout=30).stdout.strip()


def commit(root, title):
    git(root, "add", "plans", "docs", "site")
    git(root, "commit", "-qm", title)
    return git(root, "rev-parse", "HEAD")


def test_real_collector_leads_from_the_draft_to_its_own_final_reading_and_no_further(tmp_path, monkeypatch):
    """Defect class: a runner that knows another form of proof than the collector writes, so a real verdict never counts."""
    collect, plan, prepare = life.collect_page_life_snapshot, runner.with_plan, runner.Runner.prepare
    real_page(tmp_path)
    timer = Timer(tmp_path, monkeypatch)
    monkeypatch.setattr(life, "collect_page_life_snapshot", collect)
    monkeypatch.setattr(runner, "with_plan", plan)
    monkeypatch.setattr(runner.Runner, "_landed", LANDED)
    monkeypatch.setattr(runner.Runner, "prepare", lambda *a: ["example", a[3]["id"]] if isinstance(prepare(*a), list) else prepare(*a))
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    timer.pages[PAGE] = collect(timer.ctx)["pages"][PAGE]
    timer.order(key="draft")
    timer.tick()
    assert [key for _, key in timer.starts] == ["draft"]

    (tmp_path / "plans/bio-drafts/example/draft.md").write_text("Second text.")
    (tmp_path / TEXT).write_text('{"title": "Example two", "published": false}')
    timer.finish(prove=False, finished_at=life._isoformat_z(), delivery_merge_sha=commit(tmp_path, "Rewrite (#77)"))
    timer.tick()
    assert [key for _, key in timer.starts] == ["draft", "final_read"]

    final = timer.task(timer.starts[-1][0])
    timer.finish(prove=False, finished_at=life._isoformat_z(), delivery_merge_sha=None)
    head = "c" * 40
    for name, parent in (("someone-else", "another-task"), ("page-reviewer", final["task_id"])):
        timer.task_file(name).write_text(json.dumps({
            "task_id": name, "run_nonce": name, "status": "done", "repo": "public", "pinned_head": head,
            "parent_task_id": parent, "parent_run_nonce": final["run_nonce"]}))
    verdict = {"pr": 77, "reviewed_sha": head, "review_round": 1, "verdict": "APPROVED", "model": "gemini-4-neon-high",
               "review_profile": "ukrainian", "ts": life._isoformat_z()}
    history.add(timer.batch, PAGE, {"verdicts": [history.verdict_row({**verdict, "task_id": "page-reviewer"})]})
    step = next(s for s in collect(timer.ctx)["pages"][PAGE]["steps"] if s["id"] == "final_read")
    assert step["status"] == "done", step
    foreign = {**step, "proof": {**step["proof"], "task_id": "someone-else"}}
    assert not runner._proven(foreign, {"before": None}, timer.task(final["task_id"]), timer.task("someone-else"))
    timer.tick()
    run, = timer.runs()
    assert [a["state"] for a in run["attempts"]] == ["done", "done"]
    assert run["state"] == "stopped" and run["steps"] == ["publish"]
