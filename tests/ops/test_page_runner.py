"""Timer tests use a private Fleet authority, real history files and a stand-in starter."""

from __future__ import annotations

import json
from hashlib import sha256
from uuid import uuid4

import pytest

from lu_machinery.api import page_history as history
from lu_machinery.api import page_life as life
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.ops import page_runner as runner

PAGE = "life/example"
TEXT = "site/src/data/bio/entries/example/entry.json"
RECEIPT = "site/src/data/source-checks/bio/example.json"
TUTOR = b"private tutor sample"
WORKFLOW = "a" * 64
REAL_LAUNCH = runner.Runner.launch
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
        monkeypatch.setattr(runner.Runner, "launch", lambda _, *args: self.start(*args))
        monkeypatch.setattr(runner.Runner, "cancel", lambda _, *args: self.cancelled.append(args))

    def order(self, page=PAGE, key="source_check", *, stop=None, legacy=False):
        token = stop or uuid4().hex
        meta = {"Page": page, "action": "stop" if stop else "redo" if key else "repair",
                "request_id": token, "step": key, "steps": [key] if key else [], "task_id": "page-" + uuid4().hex}
        if not legacy:
            meta["runner_revision"] = runner.revision(self.pages[page])
        with AuthorityService(root=self.plane) as service, service._write_transaction():
            service._publish_message_tx(
                deliver=True, sender=life._SENDER, targets=life.authority._admit_recipients((life._RECIPIENT,), mode=life.authority.BRIDGE_MODE), kind="page-request", channel=None,
                conversation_id=life._REQUESTS, thread_id=f"{life._REQUESTS}:{page}", in_reply_to=None,
                correlation_id=token, provenance=meta, body="This note is never an instruction",
                idempotency_key=uuid4().hex, context_revisions=None, deadline_at=None, created_at=life._isoformat_z(),
            )
        return token

    def tick(self):
        runner.Runner(self.ctx, tutor=self.tutor).tick()

    def runs(self, page=PAGE):
        return history.read(self.batch, page).get("runner", [])

    def task_file(self, name):
        return self.batch / "tasks" / (name + ".json")

    def start(self, task_id, page, step):
        self.starts.append((task_id, step["id"]))
        file = self.task_file(task_id)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({"task_id": task_id, "status": "running", "run_nonce": uuid4().hex,
                                    "page": "life/" + page["slug"], "repo": "public", "model": "claude-opus-5-6"}))
        return "started"

    def finish(self, status="done", *, prove=True):
        task_id, key = self.starts[-1]
        file = self.task_file(task_id)
        task = json.loads(file.read_text())
        task.update(status=status, finished_at="2026-12-26T13:59:00Z", duration_s=8, delivery_merge_sha="e" * 40,
                    head_sha="d" * 40, allowance={"pool": "example", "start": {"remaining_pct": 50},
                                                "finish": {"remaining_pct": 49}})
        file.write_text(json.dumps(task))
        if prove:
            step = next(s for s in self.pages[task["page"]]["steps"] if s["id"] == key)
            step["status"] = "done"
            step["proof"] = ({"kind": "github_verdict", "task_id": task_id, "verdict": "APPROVE",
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


def test_two_presses_and_crash_after_admission_do_not_duplicate_a_task(timer, monkeypatch):
    timer.order()
    timer.order()
    original = timer.start

    def crash(*args):
        original(*args)
        raise InterruptedError

    monkeypatch.setattr(timer, "start", crash)
    with pytest.raises(InterruptedError):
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
    timer.pages[PAGE]["sources"][0]["sha256"] = "9" * 64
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


def test_starter_never_inherits_a_pace_override_or_writes_outside_the_page(tmp_path, monkeypatch):
    import sys

    ctx = fixture_context(tmp_path)
    batch = ctx.roots.batch_state_dir
    starter = batch / "cto" / "start-task.py"
    starter.parent.mkdir(parents=True, exist_ok=True)
    starter.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "Path(__file__).with_suffix('.json').write_text(json.dumps(sys.argv[1:]))\n"
        "print('HOLD: no account')\nsys.exit(3)\n"
    )
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    client = runner.Runner(ctx)
    page = sample()
    step = page["steps"][1]
    assert client.launch("page-first", page, step) == "hold"
    args = json.loads(starter.with_suffix(".json").read_text())
    assert "--order" not in args and args[args.index("--page") + 1] == PAGE
    assert {args[i + 1] for i, flag in enumerate(args) if flag == "--path"} == {RECEIPT, TEXT}
    step["output"] = "site/src/data/source-checks/bio/another.json"
    assert client.launch("page-second", page, step) != "hold"
    assert json.loads(starter.with_suffix(".json").read_text()) == args


def test_private_tutor_is_pinned_and_never_part_of_a_brief(tmp_path, monkeypatch):
    import sys

    ctx = fixture_context(tmp_path)
    tutor = tmp_path / "input"
    tutor.write_bytes(b"old")
    client = runner.Runner(ctx, tutor=tutor)
    page = sample()
    step = page["steps"][2]
    starter = ctx.roots.batch_state_dir / "cto" / "start-task.py"
    starter.parent.mkdir(parents=True, exist_ok=True)
    starter.write_text(
        "import sys\nfrom pathlib import Path\n"
        "assert sys.argv[sys.argv.index('--family')+1]=='gemini' and '--private' in sys.argv\n"
        "assert Path(sys.argv[sys.argv.index('--input')+1]).read_bytes()==b'private tutor sample'\n"
        "assert b'private tutor sample' not in Path(sys.argv[sys.argv.index('--brief')+1]).read_bytes()\n"
    )
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    assert client.launch("page-read", page, step) != "started"
    tutor.write_bytes(TUTOR)
    assert client.launch("page-read", page, step) == "started"


def test_owner_override_cannot_make_a_decision_automatic():
    fields = runner.step_fields({"id": "quality", "planned_who": "writer", "needs_decision": False,
                                 "proof": {"kind": "github_verdict", "actor": "owner"}}, "life", "example")
    assert fields["needs_decision"] is True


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


def test_starter_timeout_preserves_the_claim_without_resending(timer, monkeypatch):
    import sys

    monkeypatch.setenv("LU_PYTHON", sys.executable)
    starter = timer.batch / "cto" / "start-task.py"
    starter.parent.mkdir(parents=True, exist_ok=True)
    starter.write_text("raise SystemExit(124)")
    monkeypatch.setattr(runner.Runner, "launch", REAL_LAUNCH)
    timer.order()
    with pytest.raises(RuntimeError, match="timed out"):
        timer.tick()
    timer.tick()
    run, = timer.runs()
    assert run["state"] == "running" and len(run["attempts"]) == 1


def test_malformed_role_does_not_authorize_an_automatic_step():
    fields = runner.step_fields({"id": "write", "planned_who": ["writer"], "proof": {"kind": "file"}},
                                "a1", "lesson-01")
    assert fields["needs_decision"] is True


def test_unreadable_saved_state_does_not_reopen_the_page_slot(timer):
    token = timer.order()
    timer.tick()
    runner._save(timer.batch, PAGE, [{"request_id": token, "state": ["running"], "attempts": []}])
    with pytest.raises(history.HistoryError):
        timer.tick()
    assert len(timer.starts) == 1
