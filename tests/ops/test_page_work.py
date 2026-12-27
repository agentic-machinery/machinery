"""The pages in work: a stand-in GitHub, site build and starter around real page history and the real publication check."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.api import page_history as history
from lu_machinery.api import page_life as life
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.ops import page_proof as proof
from lu_machinery.ops import page_runner as runner
from lu_machinery.ops import page_work as work
from lu_machinery.orchestration.process_identity import CommandResult
from lu_machinery.review import record_cf_verdict

PAGE, PUBLIC = "life/example", "bio/example"
IDS = [f"{n:08x}" for n in range(1, 7)]
PLAN, TUTOR = "a" * 64, "b" * 64
ORDER = "# Compare every sentence with its source\n\nAnswer every number.\n\n## The page: {page}\n\n"
HARNESS = {"agy": "gemini", "codex": "gpt", "claude": "claude"}
MODELS = {"gpt": "gpt-6.2-sol", "gemini": "gemini-4-neon-high", "claude": "claude-opus-5-6"}


def posted(verdict, family, head="1" * 40, author=("claude-opus-5-6",)):
    """A review as the recorder writes it to GitHub."""
    model = {"openai": MODELS["gpt"], "google": MODELS["gemini"], "anthropic": MODELS["claude"]}[family]
    body = record_cf_verdict.build_comment(
        sha=head, task_id=f"else-{family}", started="2026-12-26T12:00:00.000001+00:00", verdict=verdict, model=model, family=family,
        reply=f"VERDICT: {verdict}", review_profile="ukrainian", sources_mcp_call_count=3, author_models=author)
    return {"body": body, "user": {"login": "owner"}, "author_association": "OWNER", "html_url": f"https://github.com/x/y/pull/7#issuecomment-{len(family)}",
            "created_at": "2026-12-26T13:00:00Z", "updated_at": "2026-12-26T13:00:00Z"}


class Site:
    def __init__(self, root, monkeypatch):
        self.ctx = fixture_context(root)
        self.batch = self.ctx.roots.batch_state_dir
        self.tasks = self.batch / "tasks"
        self.tasks.mkdir(parents=True, exist_ok=True)
        (self.batch / "cto").mkdir(exist_ok=True)
        self.tutor = root / "tutor.md"
        self.tutor.write_text("private words")
        self.pulls = {}
        self.texts = {}
        self.built, self.starts, self.outcomes, self.args = [], [], {}, {}
        self.asked, self.comments, self.said, self.committed, self.born = [], [], [], {}, {}
        self.without = set()  # Heads on which the commit of the records is missing.
        self.clock = datetime.now(UTC) - timedelta(hours=1)
        self.checks = [{"id": 1, "status": "completed", "conclusion": "success"}]
        self.proved, self.standing = [], []  # What GitHub holds without our own reviews.
        monkeypatch.setattr(work.closeout_cli, "load_pull_request_comments", lambda *_: (self.standing, "owner"))
        self.rows, self.questions, self.recorded, self.label, self.settled = [], [], "recorded", None, []
        monkeypatch.setattr(work.Work, "settle", lambda _, name, _nonce: self.settled.append(self.part(name)))
        monkeypatch.setattr(proof, "target", lambda _get, _head, pages, _pr: self.proved.append(pages) or self.rows or [proof.Step(p, proof.HIDDEN, 0, "") for p in pages])
        monkeypatch.setattr(work, "run_command", self.command)
        self.diff = {"status": "ahead", "files": [{"filename": "site/src/data/bio/entries/example/entry.json"}]}
        monkeypatch.setattr(work, "prepare", self.prepare)
        monkeypatch.setattr(work, "make_records", self.make_records)
        monkeypatch.setattr(work, "_PAUSE_S", 0.01)
        monkeypatch.setattr(work.Work, "launch", lambda _, *args: self.launch(*args))
        monkeypatch.setattr(work.Work, "publish", lambda _, args: self.comments.append(Path(args[args.index("--body-file") + 1]).read_text()))
        self.list("bio/example")
        self.push()

    def command(self, args, **_kwargs):
        """The only program that a run starts in these tests is the one that sends a question."""
        assert args[3:7] == ["lu_machinery.fleet_comms", "channel", "publish", "cto"] and args[args.index("--recipient") + 1] == "claude-cto"
        self.questions.append(args[7])
        return CommandResult(0, "", "")

    def list(self, *pages):
        (self.batch / work.LIST).write_text(json.dumps({"pages": pages}))

    def push(self, number=7, head="1", *, slug="example", files=("entry.json",), agents=("agy/first-writer",), fork=False, base="main",
             ref="codex/branch-7", **text):
        """A new head. ``text`` says what its orders look like."""
        self.pulls[number] = {"head": head * 40, "files": [
            f if isinstance(f, dict) or "/" in f else f"site/src/data/bio/entries/{slug}/{f}" for f in files], "agents": agents, "fork": fork, "base": base, "ref": ref}
        for harness, name in (agent.split("/") for agent in agents if "/" in agent):
            if harness in HARNESS and not (self.tasks / f"{name}.json").exists():
                self.write(name, status="done", run_nonce="n", model={"agy": "gemini-4-hydrogen-medium"}.get(harness, MODELS[HARNESS[harness]]))
        self.texts[head * 40] = {"parts": {"1": ["one"], "2": ["two"]}, "ids": IDS, "open": IDS, "whole": [], "writers": [], **text}

    def get(self, endpoint):
        self.asked.append(endpoint)
        name = endpoint.split("?")[0]
        if name == "pulls":
            return [{"number": n, "base": {"ref": p["base"]},
                     "head": {"sha": p["head"], "ref": p["ref"], "repo": {"full_name": "someone/fork" if p["fork"] else proof.SITE}}}
                    for n, p in self.pulls.items()]
        if name.startswith("compare/"):
            return self.diff
        if name.startswith("commits/"):
            return {"check_runs": self.checks}
        if name.startswith("contents/"):
            blob = self.committed.get(name.removeprefix("contents/"))
            return {"sha": blob} if blob and endpoint.split("ref=")[1] not in self.without else None
        if name.startswith("issues/"):
            return [{"body": body.replace("\n", "\r\n"), "html_url": f"https://github.com/{proof.SITE}/pull/7#issuecomment-{n}",
                     "created_at": self.born.setdefault(n, (self.clock + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")), "author_association": "OWNER"} for n, body in enumerate(self.comments, 1)]
        pull = self.pulls[int(name.split("/")[1])]
        if name.endswith("/files"):
            return [f if isinstance(f, dict) else {"filename": f, "status": "modified"} for f in pull["files"]]
        if name.endswith("/commits"):
            return [{"sha": f"{n:040}", "parents": [{}] * (1 + ("merge" in a)), "committer": {"login": "web-flow" if a in ("merge", "unsigned-merge") else "somebody"},
                     "commit": {"message": f"Change\n\nX-Agent: {a}\n" if "/" in a else "Change", "verification": {"verified": a in ("merge", "signed-merge")}}}
                    for n, a in enumerate(pull["agents"])]
        return {"head": {"sha": pull["head"]}, "changed_files": len(pull["files"]), "commits": len(pull["agents"]), **pull.get("now", {})}

    def prepare(self, root, page, number, head, tutor, out):
        self.built.append(head[0])
        text = self.texts[head]
        if "fault" in text:
            raise text["fault"]
        out.mkdir(parents=True)
        order = ORDER.format(page=page) + "".join(f"- [{i}] Sentence {i}\n\n" for i in text["ids"])
        (out / "sentences.md").write_text(order)
        parts = []
        for part, units in {**text["parts"], "all": ["whole"]}.items():
            (out / f"brief-{part}.md").write_text(
                f"Task-ID: page-p{part}\nX-Agent: agy/page-p{part}\n" + json.dumps(self.answer(head)) + "\n")
            parts.append({"part": part, "units": units, "task_id": f"page-p{part}", "brief": f"brief-{part}.md", "inputs": ["tutor.md"]})
        (out / "tutor.md").write_bytes(tutor.read_bytes())
        (out / "page.txt").write_text("# Example\nThe words of the page.\n")
        (out / "packet.json").write_text(json.dumps({
            "head": head, "agents": text.get("by") or next(p for p in self.pulls.values() if p["head"] == head)["agents"],
            "fingerprint": self.answer(head)["fingerprint"], "plan_sha256": PLAN, "tutor_sha256": TUTOR, "parts": parts,
            "sentences": text["ids"], "open": text["open"], "whole": text["whole"],
            "lacking": text.get("lacking", 0 if len(text["whole"]) > 1 else 2), "writers": text["writers"], "wrote": ["gemini-4-hydrogen"]}))

    def make_records(self, root, page, number, head, tutor, out, said):
        self.said.append(said)
        out.mkdir(parents=True)
        path = f"plans/teacher-reads/{page}.json"
        (out / "teacher.json").write_text(json.dumps(said))
        (out / "files.json").write_text(json.dumps({"teacher.json": {"path": path, "blob": self.blob(out / "teacher.json")}}))

    @staticmethod
    def blob(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def answer(self, head):
        print_ = self.texts[head].get("fingerprint", hashlib.sha256(head.encode()).hexdigest())
        return {"fingerprint": print_, "plan_sha256": PLAN, "tutor_sha256": TUTOR, "must": []}

    def launch(self, task_id, args):
        outcome = self.outcomes.get(self.part(task_id), "started")
        if outcome != "started":
            return outcome
        self.starts.append(task_id)
        self.args[task_id] = args
        prompt = Path(args[args.index("--brief") + 1]).read_bytes()
        (self.tasks / f"{task_id}.prompt").write_bytes(prompt)
        about = {"page": args[args.index("--page") + 1]} if "--page" in args else {"pr": int(args[args.index("--pr") + 1]), "page": self.label}
        self.write(task_id, status="running", **about, repo="public", pid=os.getpid(),
                   model=MODELS[args[args.index("--family") + 1]], prompt_sha256=hashlib.sha256(prompt).hexdigest(),
                   started_at=self.clock.isoformat(), run_nonce=hashlib.md5(task_id.encode(), usedforsecurity=False).hexdigest())
        return "started"

    def write(self, task_id, **fields):
        path = self.tasks / f"{task_id}.json"
        old = json.loads(path.read_text()) if path.exists() else {"task_id": task_id}
        path.write_text(json.dumps({**old, **fields}))

    @staticmethod
    def part(task_id):
        """The part of the page and the number of the try, as the task ID ends."""
        return task_id.split("-", 4)[4]

    def finish(self, *parts, status="done", reply=None):
        """The named runs, or all, end with a complete answer in the right form, a minute after those before them."""
        self.clock += timedelta(minutes=1)
        for task_id in self.starts:
            record = json.loads((self.tasks / f"{task_id}.json").read_text())
            if record["status"] != "running" or (parts and self.part(task_id) not in parts):
                continue
            prompt = (self.tasks / f"{task_id}.prompt").read_text()
            ids = proof.ORDER_SENTENCE.findall(prompt)
            given = reply
            if reply is None and self.part(task_id).startswith("final"):
                given = self.verdict(prompt)
            if reply is None and self.part(task_id).startswith("review"):
                given = 'VERDICT: APPROVE\n```json\n{"summary": "True", "sources": "none"}\n```\n'
                self.write(task_id, verdict_record={"state": self.recorded})
                if self.recorded == "recorded" and status == "done":
                    args = self.args[task_id]
                    self.standing.append(posted("APPROVED", {"gpt": "openai", "gemini": "google", "claude": "anthropic"}[self.part(task_id).split("-")[1]],
                                                args[args.index("--pinned-head") + 1], author=self.wrote()))
            if self.part(task_id).startswith("records") and status == "done":
                place = self.args[task_id][self.args[task_id].index("--path") + 1]
                self.committed[place] = self.blob(self.tasks / f"{task_id}.inputs/teacher.json")
            text = given if given is not None else "\n".join(json.dumps({"id": i, "verdict": "ok"}) for i in ids) or prompt.splitlines()[-1]
            (self.tasks / f"{task_id}.result").write_text(text)
            self.write(task_id, status=status, finished_at=self.clock.isoformat(), duration_s=5, worktree_disposition="removed",
                       result_sha256=hashlib.sha256(text.encode()).hexdigest())

    @staticmethod
    def verdict(prompt, word="APPROVED"):
        lines = prompt.splitlines()
        first = lines.index("Step: final_read")
        return "\n".join([*lines[first:first + 3], f"VERDICT: {word}", "", "F1 The date in line two is wrong."]) + "\n"

    def run(self):
        client = work.Work(self.ctx, self.get, tutor=self.tutor, root=self.batch)
        client.run()
        return client.faults

    def wrote(self):
        """The models with a commit on the open pull requests, as the recorder names them in its comment."""
        return sorted({json.loads((self.tasks / f"{a.split('/')[1]}.json").read_text())["model"] for p in self.pulls.values() for a in p["agents"] if "/" in a})

    def entry(self, page=PAGE, number=7):
        return next(r for r in history.read(self.batch, page)["runner"] if r["request_id"] == f"pr-{number}")

    def parts(self, *, final=False):
        """The readings and repairs that were started, the last reading only on request."""
        return sorted(p for p in map(self.part, self.starts) if p.startswith("final") == final and not p.startswith(("records", "review")))

    def complete(self):
        """Every start ends well until nothing more begins."""
        for _ in range(6):
            self.run()
            self.finish()
        self.run()


@pytest.fixture
def site(tmp_path, monkeypatch):
    return Site(tmp_path, monkeypatch)


ALL = ["1-1", "2-1", "all-1", "claude-1", "gpt-1"]


def test_every_ready_reading_of_a_text_starts_in_one_run_and_only_once(site):
    """Defect class: independent steps that wait for each other, or start again while they run or after they ended."""
    assert site.run() == []
    assert site.parts() == ALL and site.entry()["state"] == "running"
    site.run()
    site.finish()
    site.complete()
    assert site.parts() == ALL and site.built == ["1"]
    assert (site.entry()["state"], site.entry()["reason"]) == ("done", work.FINISHED)
    assert sum(a["duration_s"] for a in site.entry()["attempts"]) == 40


def test_publication_check_finds_the_runs_that_were_started_here(site):
    """Defect class: a finished reading that cannot be proven, because its order or its page label has another form."""
    site.run()
    site.finish()
    runs = proof.Runs(site.batch, PUBLIC)
    compared = list(runs.comparisons({datetime.now(UTC).date()}))
    assert sorted(c.model for c in compared) == ["claude-opus-5-6", "gpt-6-2-sol"]
    assert all(c.asked == IDS and c.answered == set(IDS) for c in compared)
    answer = site.answer("1" * 40)
    for task_id in site.starts:
        if site.part(task_id) in {"1-1", "2-1", "all-1"}:
            row = runs.find("teacher_read", task_id, model="gemini-4-neon-high", fp=answer["fingerprint"], answer=json.dumps(answer).encode())
            assert row.code == 0, row


def test_after_a_repair_only_the_changed_parts_are_read_again_and_never_a_third_time(site):
    """Defect class: a page that is read again and again without anybody deciding it."""
    site.run()
    site.finish()
    site.push(head="2", parts={"1": ["one"], "2": ["two changed"]}, ids=[*IDS[:5], "0000000a"], open=[*IDS[:5], "0000000a"])
    site.run()
    assert site.parts() == sorted([*ALL, "2-2", "changed-1"])
    changed = next(t for t in site.starts if site.part(t) == "changed-1")
    assert proof.ORDER_SENTENCE.findall((site.tasks / f"{changed}.prompt").read_text()) == ["0000000a"]
    site.finish()
    site.push(head="3", parts={"1": ["one"], "2": ["two changed twice"]}, open=[])
    site.run()
    entry = site.entry()
    assert len(site.starts) == 7 and entry["state"] == "stopped" and "2 already ran 2 times" in entry["reason"]
    site.list({"page": "bio/example", "runs": 3})
    site.run()
    assert "2-3" in site.parts() and site.entry()["state"] == "running"


def test_record_of_the_answers_does_not_ask_for_a_new_reading(site):
    """Defect class: the commit that records the readings makes them all old."""
    site.complete()
    site.push(head="2", parts={"1": ["never built"]})
    site.diff["files"] = [{"filename": "plans/teacher-reads/bio/example.json"}, {"filename": "site/src/data/source-checks/bio/example.json"}]
    site.complete()
    assert site.built == ["1"] and site.parts() == ALL and site.entry()["state"] == "done"
    assert reviews(site) == ["review-gpt-1", "review-gpt-2"], "the approval belongs to one exact commit"


def test_picture_without_a_changed_word_is_read_again(site):
    """Defect class: a last reading of another page version, which the publication check refuses."""
    site.run()
    site.finish()
    site.push(head="2")
    site.run()
    assert site.parts() == sorted([*ALL, "1-2", "2-2"])


def test_checker_who_stopped_early_gets_the_rest_of_its_own_order(site):
    """Defect class: half a comparison counted as a whole one, or a whole one repeated for the missing half."""
    site.run()
    site.finish("gpt-1", reply="\n".join(json.dumps({"id": i, "verdict": "ok"}) for i in IDS[:4]))
    site.run()
    rest = next(t for t in site.starts if site.part(t) == "gpt-2")
    assert proof.ORDER_SENTENCE.findall((site.tasks / f"{rest}.prompt").read_text()) == IDS[4:]


@pytest.mark.parametrize("part, reply", [("1-1", "Fine page."), ("1-1", '{"fingerprint": "other", "must": []}'),
                                         ("1-1", json.dumps({"fingerprint": hashlib.sha256(b"1" * 40).hexdigest(), "plan_sha256": PLAN,
                                                             "tutor_sha256": TUTOR, "must": [{"issue": "No quote"}]})),
                                         ("1-1", "\n" + json.dumps({"fingerprint": hashlib.sha256(b"1" * 40).hexdigest(), "plan_sha256": PLAN,
                                                                    "tutor_sha256": TUTOR, "must": []})), ("gpt-1", "All good.")])
def test_answer_in_a_wrong_form_stops_the_page_and_is_not_paid_for_again(site, part, reply):
    """Defect class: a fault of form repaired by a new reading."""
    site.run()
    site.finish(part, reply=reply)
    site.finish()
    site.run()
    assert site.parts() == ALL and site.entry()["state"] == "stopped" and "tool needs a repair" in site.entry()["reason"]


def found(site, *, settle="repaired", why="Note 4", points_left=0):
    """Every reading ends. The teacher and one comparison found something, and the repair gives this answer."""
    site.run()
    site.finish("1-1", reply=json.dumps({**site.answer("1" * 40), "must": [{"place": "One", "issue": "Too hard", "quote": "a word"}]}))
    site.finish("gpt-1", reply="\n".join(json.dumps({"id": i, "verdict": "wrong" if i == IDS[1] else "ok", "why": "Other year"}) for i in IDS))
    site.finish()
    site.run()
    start, = [t for t in site.starts if site.part(t) == "repair-1"]
    brief = (site.tasks / f"{start}.prompt").read_text()
    points = [json.loads(line) for line in brief.split("## Points")[1].splitlines() if line]
    site.finish("repair-1", reply="\n".join(json.dumps({"point": p["point"], "status": settle, "proof": why})
                                             for p in points[points_left:]))
    return brief, points


def test_what_the_readers_found_goes_to_one_repair_and_only_the_changed_parts_are_read_again(site):
    """Defect class: points that wait for a person, or a repair that makes the whole page be read again."""
    _, points = found(site)
    assert [p["issue"] for p in points] == ["Too hard", "Other year"] and "Sentence " + IDS[1] in points[1]["sentences"][0]
    args = site.args[site.starts[-1]]
    assert "site/src/data/bio/entries/example" in args and args[args.index("--branch") + 1] == "codex/branch-7"
    changed = [*IDS[:1], "f" * 8, *IDS[2:]]
    site.push(head="2", parts={"1": ["one again"], "2": ["two"]}, ids=changed, open=["f" * 8])
    site.run()
    assert site.parts() == sorted([*ALL, "repair-1", "1-2", "changed-1"])
    site.complete()
    assert site.entry()["reason"] == work.FINISHED and site.parts().count("repair-2") == 0


def test_last_reading_waits_for_all_others_and_its_approval_satisfies_the_publication_check(site):
    """Defect class: a last reading that nobody can prove, because its comment differs from its answer or stands there twice."""
    site.run()
    site.finish("1-1")
    site.run()
    assert not site.parts(final=True)
    site.complete()
    site.complete()
    assert site.parts(final=True) == ["final-1"] and len(site.comments) == 1
    args = next(site.args[t] for t in site.starts if site.part(t) == "final-1")
    assert "--review" in args and args[args.index("--pinned-head") + 1] == "1" * 40
    site.asked.clear()
    site.run()
    assert len(site.asked) == 1, "a finished page costs one call"
    last = next(a for a in site.entry()["attempts"] if a["step"] == "final_read")
    comment = {**site.get("issues/7/comments")[0], "html_url": last["comment"], "created_at": life._isoformat_z()}
    record = {"fingerprint": last["fingerprint"], "verdicts": {"final_read": last["comment"]}, "reviewer": MODELS["gpt"],
              "writer": MODELS["gemini"], "editor": MODELS["gemini"], "step_timestamps": {"final_read": comment["created_at"]}}
    step = proof.review(PUBLIC, "final_read", record, proof.Runs(site.batch, PUBLIC), lambda _: comment)
    assert step.code == 0, step


def test_approval_that_was_posted_before_a_restart_is_not_posted_again(site):
    """Defect class: the same verdict twice, because the program ended between the comment and its own record."""
    site.run()
    site.finish()
    site.run()
    site.finish()
    final, = [t for t in site.starts if site.part(t) == "final-1"]
    site.comments.append((site.tasks / f"{final}.result").read_text())
    site.run()
    assert len(site.comments) == 1 and next(a for a in site.entry()["attempts"] if a["task_id"] == final)["comment"].endswith("-1")


def test_comment_that_does_not_appear_is_sent_once_in_a_run_and_looked_for_again(site, monkeypatch):
    """Defect class: a row of equal comments while GitHub is slow to show the first."""
    sent = []
    monkeypatch.setattr(work.Work, "publish", lambda _, args: sent.append(args))
    site.run()
    site.finish()
    site.run()
    site.finish()
    assert site.run() and len(sent) == 1 and site.entry()["state"] != "done"


@pytest.mark.parametrize("writers, reader", [(["codex/one"], "claude"), (["codex/one", "claude/two"], "gemini")])
def test_last_reader_comes_from_a_company_that_wrote_nothing(site, writers, reader):
    """Defect class: a page approved by the company that wrote it."""
    site.push(agents=writers, whole=["gpt", "claude"], open=[])
    site.run()
    site.finish()
    site.run()
    assert json.loads((site.tasks / f"{site.starts[-1]}.json").read_text())["model"] == MODELS[reader]


def test_page_that_every_company_wrote_waits_for_a_decision_about_its_last_reader(site):
    """Defect class: a writer of the page as its last reader, because nobody else is left."""
    site.push(agents=["codex/one", "claude/two", "agy/three"], whole=["gpt", "claude"], open=[])
    site.run()
    site.finish()
    site.run()
    assert not site.parts(final=True) and "nobody may read it last" in site.entry()["reason"]


def test_objection_of_the_last_reader_goes_to_a_repair_and_the_new_text_is_read_last_again(site):
    """Defect class: a page that waits for a person, or becomes public, although the last reader found a fault."""
    site.run()
    site.finish()
    site.run()
    final, = [t for t in site.starts if site.part(t) == "final-1"]
    site.finish(reply=site.verdict((site.tasks / f"{final}.prompt").read_text(), "CHANGES_REQUESTED"))
    site.run()
    repair = site.starts[-1]
    assert site.part(repair) == "repair-1" and "date in line two" in (site.tasks / f"{repair}.prompt").read_text()
    site.finish(reply=json.dumps({"point": f"{final}#1", "status": "repaired", "proof": "Note 4"}))
    site.push(head="2", parts={"1": ["one again"], "2": ["two"]}, open=[])
    site.complete()
    assert site.parts(final=True) == ["final-1", "final-2"] and site.entry()["reason"] == work.FINISHED and len(site.comments) == 1


def test_objection_that_the_repair_declines_needs_a_decision(site):
    """Defect class: the last reader's word overruled by the company that wrote the page."""
    site.run()
    site.finish()
    site.run()
    final, = [t for t in site.starts if site.part(t) == "final-1"]
    site.finish(reply=site.verdict((site.tasks / f"{final}.prompt").read_text(), "CHANGES_REQUESTED"))
    site.run()
    site.finish(reply=json.dumps({"point": f"{final}#1", "status": "declined", "proof": "Note 4"}))
    site.run()
    assert "objects" in site.entry()["reason"] and site.entry()["state"] == "stopped" and not site.comments


@pytest.mark.parametrize("change", [("VERDICT: APPROVED", "VERDICT: APPROVED\nVERDICT: APPROVED"), ("APPROVED", "FINE"), ("Step: final_read", ""),
                                    ("VERDICT: ", "**VERDICT:** "), ("wrong.\n", "wrong.\n\n"), ("Step:", "\nStep:"), ("\n\n", "\r\n\r\n"),
                                    ("F1 ", "Authored by: gpt-6.3-astra\n")])
def test_last_answer_in_a_wrong_form_is_neither_posted_nor_read_again(site, change):
    """Defect class: a comment that the publication check refuses, or a reading paid for twice for its form."""
    site.run()
    site.finish()
    site.run()
    final, = [t for t in site.starts if site.part(t) == "final-1"]
    site.finish(reply=site.verdict((site.tasks / f"{final}.prompt").read_text()).replace(*change))
    site.run()
    assert not site.comments and site.parts(final=True) == ["final-1"] and "tool needs a repair" in site.entry()["reason"]


def settled_page(site):
    """A page whose readers found something in its first version, until its records are made."""
    found(site)
    site.push(head="2", parts={"1": ["one again"], "2": ["two"]}, ids=[*IDS[:1], "f" * 8, *IDS[2:]], open=["f" * 8])
    for _ in range(4):
        site.run()
        site.finish()
    site.run()
    return site.said[-1]


def test_records_hold_every_answer_in_the_form_that_the_publication_check_accepts(site):
    """Defect class: records that lose, reorder or change what a reader said, so that no run proves the page."""
    said = settled_page(site)
    teacher = said["teacher"]
    record = {"page": PUBLIC, "fingerprint": teacher["fingerprint"], "before_fingerprint": teacher["before"][0], "model": "gemini-4-neon",
              "plan_sha256": PLAN, "tutor_sha256": TUTOR, "response": teacher["answers"], "must": teacher["must"], "must_count": 1,
              "response_sha256": hashlib.sha256(teacher["answers"].encode()).hexdigest(), "step_timestamps": teacher["times"],
              "verdicts": {"final_read": teacher["comment"]}, **{k: teacher[k] for k in ("writer", "editor", "reviewer")}}
    runs = proof.Runs(site.batch, PUBLIC)
    steps = [*proof.readings(PUBLIC, record, runs, {"teacher_read": {}, "teacher_reread": {}}),
             proof.review(PUBLIC, "final_read", record, runs, lambda _: site.get("issues/7/comments")[0])]
    assert len(steps) == 6 and not any(step.code for step in steps), steps
    assert teacher["must"][0]["status"] == "repaired" and teacher["must"][0]["proof"] == "Note 4"
    assert [(c["checker"], len(c["answer"].splitlines())) for c in said["comparisons"]] == [
        ("gpt-6.2-sol", len(IDS)), ("claude-opus-5-6", len(IDS)), ("gpt-6.2-sol", 1)]
    assert [[(f["kind"], f["why"], f["proof"]) for f in c["faults"]] for c in said["comparisons"]] == [[("wrong", "Other year", "Note 4")], [], []]
    times = teacher["times"]
    assert times["teacher_read"] < times["teacher_repairs"] < times["teacher_reread"] < times["final_read"] and times["source_check"] == times["teacher_reread"]
    assert said["comparisons"][0]["head"] == "1" * 40 and said["comparisons"][2]["head"] == "2" * 40


def test_every_fault_keeps_the_reason_of_its_own_repair(site):
    """Defect class: two faults with the same words of the checker, and both get the reason of the last one."""
    site.run()
    rows = [{"id": IDS[0], "verdict": "ok"}, {"id": f"{IDS[1]}, {IDS[2]}, ", "verdict": "wrong", "why": "Wrong date"},
            {"id": "deadbeef", "verdict": "wrong", "why": "No such number"},
            {"id": IDS[3], "verdict": "wrong", "why": "Wrong date"}, {"id": IDS[2], "verdict": "wrong", "why": "Wrong date"},
            {"id": " ".join(IDS[4:]), "verdict": "ok"}]
    site.finish("gpt-1", reply="\n".join(map(json.dumps, rows)))
    site.finish()
    site.run()
    points = [json.loads(line) for line in (site.tasks / f"{site.starts[-1]}.prompt").read_text().split("## Points")[1].splitlines() if line]
    site.finish("repair-1", reply="\n".join(json.dumps({"point": p["point"], "status": "declined", "proof": f"Note {n}"})
                                             for n, p in enumerate(points, 1)))
    site.complete()
    compared = site.said[0]["comparisons"][0]
    assert [f["proof"] for f in compared["faults"]] == ["Note 1", "Note 1 / Note 4", "Note 3"] and {f["kind"] for f in compared["faults"]} == {"wrong"}
    assert "deadbeef" not in compared["answer"]


def test_a_later_repair_does_not_make_the_checker_an_author_of_what_it_read(site):
    """Defect class: a comparison refused as a check of one's own text, because its company repaired the page afterwards."""
    found(site)
    site.write("page-fix", status="done", run_nonce="n", model="claude-opus-5-6")
    site.push(head="2", agents=("agy/first-writer", "claude/page-fix"), parts={"1": ["one again"], "2": ["two"]},
              ids=[*IDS[:1], "f" * 8, *IDS[2:]], open=["f" * 8])
    site.complete()
    said, = site.said
    assert {c["checker"]: "claude-opus-5-6" in c["wrote"] for c in said["comparisons"] if c["head"] == "1" * 40} == {
        "gpt-6.2-sol": False, "claude-opus-5-6": False}
    assert "claude-opus-5-6" in said["comparisons"][-1]["wrote"] and said["teacher"]["editor"] == "claude-opus-5-6"


def test_page_of_unknown_authors_starts_nothing_before_somebody_names_them(site):
    """Defect class: a reader, a repairer or a last reader chosen as if nobody had written the page."""
    site.push(agents=[], files=["plans/teacher-reads/bio/example.json"])
    site.run()
    assert not site.starts and "Name the writers" in site.entry()["reason"] and site.entry()["state"] == "stopped"
    site.list({"page": "bio/example", "writers": ["gpt-6.2-sol"]})
    site.run()
    assert "gpt-1" not in site.parts() and site.starts


def test_text_that_mostly_changed_is_read_whole_again_by_two(site):
    """Defect class: records that the site refuses, because it no longer counts the readings of an older text."""
    site.run()
    site.finish()
    new = [*IDS[:2], *(f"{n:08x}" for n in range(20, 24))]
    site.push(head="2", parts={"1": ["other"], "2": ["two"]}, ids=new, open=new[2:])
    site.run()
    again = {site.part(t): proof.ORDER_SENTENCE.findall((site.tasks / f"{t}.prompt").read_text()) for t in site.starts if "2222222" in t}
    assert again["gpt-2"] == again["claude-2"] == new and "changed-1" not in again
    site.list({"page": "bio/example", "runs": 3})
    site.finish("gpt-2", reply="\n".join(json.dumps({"id": i, "verdict": "ok"}) for i in new[1:]))
    site.run()  # What it said about the old text does not complete its reading of the new one.
    assert site.part(site.starts[-1]) == "gpt-3"
    assert proof.ORDER_SENTENCE.findall((site.tasks / f"{site.starts[-1]}.prompt").read_text()) == new[:1]


def test_two_readings_of_different_texts_do_not_count_together(site):
    """Defect class: one company read the old text and one the new one, and the site takes neither pair for two."""
    site.run()
    site.finish("claude-1", status="failed")
    site.finish()
    site.push(head="2", parts={"1": ["other"], "2": ["two"]}, ids=[*IDS[:5], "f" * 8], open=["f" * 8])
    site.run()
    assert {"gpt-2", "claude-2"} <= set(site.parts())
    site.list({"page": "bio/example", "runs": 3})
    site.finish("gpt-2", status="failed")
    site.finish()
    site.run()
    assert "gpt-3" in site.parts()


def test_reader_who_stopped_early_gets_one_order_when_the_text_must_be_read_whole_again(site):
    """Defect class: the rest of the old order and the new order under one task ID, so one overwrites the other."""
    site.run()
    site.finish("gpt-1", reply="\n".join(json.dumps({"id": i, "verdict": "ok"}) for i in IDS[:4]))
    site.finish("claude-1", status="failed")
    site.finish()
    new = [*IDS[:5], "f" * 8]
    site.push(head="2", parts={"1": ["other"], "2": ["two"]}, ids=new, open=["f" * 8])
    site.run()
    second, = [t for t in site.starts if site.part(t) == "gpt-2"]
    assert proof.ORDER_SENTENCE.findall((site.tasks / f"{second}.prompt").read_text()) == new and "claude-2" in site.parts()
    site.complete()  # The site takes the unfinished reading of the old text only after two whole ones.
    assert [len(c["answer"].splitlines()) for c in site.said[0]["comparisons"]] == [6, 6, 4]


@pytest.mark.parametrize("lacking, whole, started", [(0, [], []), (1, [], ["gpt-1"]), (2, ["gpt"], ["claude-1"])])
def test_only_the_whole_readings_that_the_site_still_lacks_are_ordered(site, lacking, whole, started):
    """Defect class: a page read whole once more, although the site has all the readings that it wants."""
    site.push(head="2", lacking=lacking, whole=whole, open=[])
    site.run()
    assert [p for p in site.parts() if p[0] in "gc"] == started


@pytest.mark.parametrize("extra", [
    {"about_plan": ["See PRIVATE_TUTOR_PROMPT, line 4"]}, {"could": [{"issue": "Be PATIENT, and never tell a PUPIL the answer too soon!"}]},
    {"about_plan": [{"Be PATIENT, and never tell": "a\n- pupil\tthe answer\r\ntoo soon."}]},
    {"about_plan": [{"Be PATIENT, and never tell": "a pupil the answer too soon.", "other": "words"}]},
    {"about_plan": [{"place": "Be PATIENT, and never tell", "issue": "a pupil the answer too soon."}]},
    '"about_plan": ["See PRIVATE_TUTOR_PROMPT"], "about_plan": []', '"could": "Be PATIENT, and never tell a pupil the answer too soon.", "could": []',
], ids=["marker", "passage", "passage in several lines", "passage from a key into its value", "passage over two fields", "marker in a key that comes twice", "passage in a key that comes twice"])
def test_private_words_in_a_reading_stop_the_page_before_anything_is_made_of_it(site, extra):
    """Defect class: a passage of the private text that a reader repeats and the program then commits to a public branch."""
    site.tutor.write_text("Rule one.\nBe patient and\nnever tell a pupil the answer too soon. Rule three.")
    site.run()
    reply = json.dumps({**site.answer("1" * 40), "must": [{"place": "One", "issue": "Too hard", "quote": "a word"}], **(extra if isinstance(extra, dict) else {})})
    if isinstance(extra, str):  # A decoder keeps only the last of two equal keys, and the record holds both.
        reply = f"{reply[:-1]}, {extra}}}"
    site.finish("1-1", reply=reply.replace("PRIVATE", "PRIV\\u0041TE").replace("PATIENT", "P\\u0061tient"))
    site.finish()
    begun = len(site.starts)
    site.run()
    assert len(site.starts) == begun and not site.said and site.entry()["state"] == "stopped"
    assert "holds words of the private text" in site.entry()["reason"] and "patient" not in json.dumps(site.entry()).lower()


@pytest.mark.parametrize("writer, family, way", [("codex/one", "gpt", ["--effort", "medium"]), ("agy/one", "gemini", ["--mechanical"])])
def test_records_are_committed_once_by_a_company_that_wrote_the_page(site, writer, family, way):
    """Defect class: a commit by the last reader's company, which may then no longer review the pull request, or by a model
    that may not touch Ukrainian text."""
    site.push(agents=[writer], whole=["gemini", "claude"], open=[])
    site.complete()
    task, = [t for t in site.starts if site.part(t).startswith("records")]
    args = site.args[task]
    assert args[args.index("--family") + 1:][:1 + len(way)] == [family, *way] and "--ukrainian" not in args
    assert site.entry()["reason"] == work.FINISHED and len(site.said) == 1
    assert "private words" not in (site.tasks / f"{task}.prompt").read_text()


def test_commit_that_differs_from_the_records_stops_the_page(site):
    """Defect class: a record that the committing model corrected on its way."""
    for _ in range(3):
        site.run()
        site.finish()
    assert site.committed
    site.committed = dict.fromkeys(site.committed, "other")
    site.run()
    assert "as it was made" in site.entry()["reason"] and site.entry()["state"] == "stopped"


def test_refusal_is_counted_also_when_github_cannot_be_read_afterwards(site, monkeypatch):
    """Defect class: a build that is tried a third time, because the run that saw the second refusal could not save it."""
    calls = []

    def refuse(*_args):
        calls.append(1)
        raise work.BuildError("node source-check.mjs ended with 1", "")

    monkeypatch.setattr(work, "make_records", refuse)
    for _ in range(2):
        site.run()
        site.finish()
    get, seen = site.get, []

    def lost(endpoint):
        if len(calls) > len(seen) and endpoint.startswith("pulls?"):
            raise OSError("no network")
        return get(endpoint)

    site.get = lost
    for _ in range(3):  # Each run makes one try at most, and then it cannot read the pull requests any more.
        seen[:] = calls
        with contextlib.suppress(OSError):
            site.run()
    assert len(calls) == 2 and site.entry()["state"] == "stopped" and "could not be made" in site.entry()["reason"]


def test_comparison_goes_into_the_records_only_once(site):
    """Defect class: the same comparison recorded twice, for which the publication check then looks for a second run."""
    site.complete()
    site.push(head="2", parts={"1": ["one again"], "2": ["two"]}, ids=[*IDS[:-1], "f" * 8], open=["f" * 8], whole=["gpt", "claude"])
    site.complete()
    assert [len(said["comparisons"]) for said in site.said] == [2, 1] and site.entry()["reason"] == work.FINISHED


def test_records_that_the_site_refuses_are_made_twice_and_then_need_a_decision(site, monkeypatch):
    """Defect class: a refused record that is made again every minute, or readings paid again for its form."""
    calls = []

    def refuse(*_args):
        calls.append(1)
        raise work.BuildError("python teacher_read ended with 1", "MUST #1 has no change")

    monkeypatch.setattr(work, "make_records", refuse)
    site.complete()
    site.run()
    assert len(calls) == 2 and "records could not be made" in site.entry()["reason"] and site.entry()["state"] == "stopped"
    assert "MUST #1" in (site.batch / "page-history/packets/life-example/last-failure.log").read_text() and site.parts() == ALL


def test_record_gets_the_day_of_the_reading_and_the_reason_of_every_open_fault(tmp_path, monkeypatch):
    """Defect class: a comparison that no run proves because of its day, or a declined point that stays open for ever."""
    tree = tmp_path / "work/tree"
    sources, teachers = (tree / path.format(PUBLIC) for path in (work.SOURCES, work.TEACHERS))
    for file in (sources, teachers):
        file.parent.mkdir(parents=True)
    old = {"checker": "a", "date": "2026-12-01", "faults": [{"why": "Old", "settled": "corrected"}]}
    sources.write_text(json.dumps({"checks": [old]}))
    (tree / work.RECORDS[2]).write_text("{}")
    calls = []

    def run(args, cwd, env):
        args = [str(a) for a in args]
        calls.append((args, env))
        if "--checker" in args:
            checks = json.loads(sources.read_text())["checks"]
            sources.write_text(json.dumps({"checks": [*checks, {"checker": args[args.index("--checker") + 1], "date": "today", "faults": [
                {"kind": "wrong", "why": "Same words", "settled": "corrected"}, {"kind": "wrong", "why": "Same words"}]}]}))
        if "source-check.mjs" in args[1]:
            return verdict
        if "teacher_read" in args[2]:
            teachers.write_text("{}")
        return "blob\n"

    @contextmanager
    def built(*_args):
        yield tree, tmp_path / "dist", {"HOME": "bare"}

    monkeypatch.setattr(work, "_run", run)
    monkeypatch.setattr(work, "built", built)
    verdict, faults = f"{PUBLIC}: may be public\n", [{"kind": "wrong", "why": "Same words", "proof": f"Note {n}"} for n in (3, 4)]
    said = {"comparisons": [{"answer": "{}", "checker": name, "head": "1" * 40, "wrote": ["x"], "day": f"2026-12-2{n}", "faults": faults}
                            for n, name in enumerate("bc")],
            "teacher": {"fingerprint": "f", "answers": "{}\n", "must": [], "could": 0, "before": [], "texts": [], "about_plan": ["--- the plan lacks a date"], "comment": "url",
                        "times": {"teacher_read": "t"}, "writer": "w", "editor": "e", "reviewer": "r"}}
    work.make_records(tmp_path, PUBLIC, 7, "2" * 40, tmp_path / "tutor.md", tmp_path / "packets/records-x", said)
    assert [c["date"] for c in json.loads(sources.read_text())["checks"]] == ["2026-12-01", "2026-12-20", "2026-12-21"]
    keep = next(args for args, _ in calls if "--keep" in args)
    assert sorted(keep[n + 1] for n, arg in enumerate(keep) if arg == "--keep") == ["2.2=Note 4", "3.2=Note 4"]
    files = json.loads((tmp_path / "packets/records-x/files.json").read_text())
    assert sorted(f["path"] for f in files.values()) == sorted(path.format(PUBLIC) for path in (work.SOURCES, work.TEACHERS))
    assert not any("GH_TOKEN" in env for _, env in calls)
    assert any("--about-plan=--- the plan lacks a date" in args for args, _ in calls)  # Apart, the tool would take it for an option.
    verdict = f"{PUBLIC}: two models from different companies must read the whole of the same text of this page\n"
    with pytest.raises(work.BuildError) as refused:
        work.make_records(tmp_path, PUBLIC, 7, "2" * 40, tmp_path / "tutor.md", tmp_path / "packets/records-y", said)
    assert "two models" in refused.value.said and not (tmp_path / "packets/records-y").exists()
    verdict = f"{PUBLIC}: may be public\n"
    del faults[0]
    with pytest.raises(work.BuildError, match="other faults"):
        work.make_records(tmp_path, PUBLIC, 7, "2" * 40, tmp_path / "tutor.md", tmp_path / "packets/records-z", said)


def reviews(site):
    return [site.part(t) for t in site.starts if site.part(t).startswith("review")]


@pytest.mark.parametrize("agents, families", [(["codex/one"], ["gemini"]), (["agy/one"], ["gpt"]), (["claude/one"], ["gemini", "gpt"]),
                                              (["agy/pack", "codex/one"], ["claude"])])
def test_hidden_page_is_approved_by_as_many_other_companies_as_the_queue_wants(site, agents, families):
    """Defect class: a pull request that the merge queue never takes, or whose author approves it."""
    site.push(agents=agents, whole=["gpt", "claude"], open=[])
    site.complete()
    assert reviews(site) == [f"review-{family}-1" for family in families]
    args = site.args[site.starts[-1]]
    assert args[args.index("--pinned-head") + 1] == "1" * 40 and args[args.index("--review-profile") + 1] == "ukrainian" and "--page" not in args
    assert site.entry()["state"] == "done" and not site.questions
    del site.pulls[7]
    site.run()
    assert site.entry()["state"] == "done"


@pytest.mark.parametrize("agents, asked", [(["agy/neon-pack", "codex/one"], ["review-claude-1"]), (["agy/neon-pack", "claude/two", "codex/one"], [])])
def test_everybody_with_a_commit_on_the_branch_is_out_as_its_approver(site, agents, asked):
    """Defect class: an approval by a company that collected the sources, or a page stopped because the teacher collected them."""
    site.write("neon-pack", status="done", run_nonce="n", model="gemini-4-neon-high")
    site.push(agents=agents, by=["codex/one"], whole=["gemini", "claude"], open=[])
    site.complete()
    assert reviews(site) == asked and (bool(asked) or "nobody may approve" in site.entry()["reason"])


def test_page_that_would_become_public_stops_before_its_approval_with_one_question(site):
    """Defect class: a page made public by the merge queue before the coordinator allowed it, or a question every minute."""
    site.rows = [proof.Step(PUBLIC, "teacher_read", 0, "run"), proof.Step(PUBLIC, "ukrainian_review", 1, "no final approval")]
    site.complete()
    site.run()
    assert not reviews(site) and site.entry()["state"] == "stopped" and "become public" in site.entry()["reason"]
    assert len(site.questions) == 1 and site.questions[0].startswith("bio/example, pull request #7: ")


def test_page_that_the_publication_check_refuses_is_not_approved(site):
    """Defect class: an approval paid for a page whose records nobody can prove, or a third try that nobody allowed."""
    site.rows = [proof.Step(PUBLIC, "source_check", 1, "1 of 2 whole readings")]
    site.complete()
    assert not reviews(site) and "does not accept" in site.entry()["reason"] and "1 of 2 whole readings" in site.entry()["reason"]
    site.rows = []
    site.run()
    assert not reviews(site)
    entry = history.read(site.batch, PAGE)["runner"]
    entry[-1]["failed"]["at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    runner._save(site.batch, PAGE, entry)
    site.run()
    assert not reviews(site) and site.entry()["state"] == "stopped" and len(site.questions) == 1
    site.list({"page": PUBLIC, "runs": 3})  # The coordinator's answer.
    site.run()
    assert reviews(site) == ["review-gpt-1"]


def test_failed_checks_of_the_pull_request_ask_and_running_ones_do_not_hold_the_approval(site):
    """Defect class: a page that waits in silence for a queue that never takes it."""
    site.checks = [{"id": 2, "status": "completed", "conclusion": "failure"}, {"id": 1, "status": "completed", "conclusion": "success"}]
    site.complete()
    assert not reviews(site) and "ended with failure" in site.entry()["reason"]
    site.checks = [{"id": 3, "status": "in_progress", "conclusion": None}]
    site.run()
    assert reviews(site) == ["review-gpt-1"]


def test_objection_of_the_approver_goes_to_a_repair_and_a_declined_one_to_the_coordinator(site):
    """Defect class: a page that lands although its reviewer found an untrue record."""
    for _ in range(3):
        site.run()
        site.finish()
    site.run()
    site.finish(reply='VERDICT: REQUEST_CHANGES\n```json\n{"summary": "F1", "sources": "none"}\n```\n')
    site.run()
    repair = site.starts[-1]
    assert site.part(repair) == "repair-1" and "REQUEST_CHANGES" in (site.tasks / f"{repair}.prompt").read_text()
    site.finish(reply=json.dumps({"point": f"{site.starts[-2]}#1", "status": "declined", "proof": "Note 4"}))
    site.run()
    assert "does not approve" in site.entry()["reason"] and reviews(site) == ["review-gpt-1"]


@pytest.mark.parametrize("reply, error", [
    ("VERDICT: BLOCKED\n", None), ("VERDICT: REQUEST_CHANGES\n```json\n{}\n```\n", None), ("VERDICT: APPROVE\n", None),
    ('I read it.\nVERDICT: APPROVE\n```json\n{"summary": "True", "sources": "none"}\n```\n', None),
    ('VERDICT: APPROVE\n```json\n{"summary": "True", "sources": "none"\n```\n', None), ("It is fine.", "review_missing_verdict_line"),
    (None, "review_missing_verdict_line")])  # None: it ran on another server, which keeps no refused answer.
def test_review_in_another_form_stops_the_page(site, reply, error):
    """Defect class: a verdict that nobody gave, a repair without a finding, or a second review because the first had a fault of form."""
    for _ in range(3):
        site.run()
        site.finish()
    site.run()
    site.finish(reply=reply, status="failed" if error else "done")
    site.write(site.starts[-1], error=error)
    if reply is None:
        (site.tasks / f"{site.starts[-1]}.result").unlink()
    begun = len(site.starts)
    site.run()
    site.run()
    assert "holds no verdict" in site.entry()["reason"] and site.entry()["state"] == "stopped"
    assert len(site.starts) == begun and len(site.questions) == 1


@pytest.mark.parametrize("error", ["review_missing_verdict_line", "review_gate_error"])
def test_review_that_ended_without_an_answer_is_ordered_once_more(site, error):
    """Defect class: a run that broke off and is taken for an answer."""
    for _ in range(3):
        site.run()
        site.finish()
    site.run()
    site.finish(reply="", status="failed")
    site.write(site.starts[-1], error=error)
    if error == "review_gate_error":
        (site.tasks / f"{site.starts[-1]}.result").unlink()
    site.run()
    assert reviews(site) == ["review-gpt-1", "review-gpt-2"]


def test_objection_after_our_own_approval_is_not_called_finished(site):
    """Defect class: a page called finished that the merge queue refuses, because only our own reviews were counted."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    assert site.entry()["state"] == "done"
    site.standing.append(posted("CHANGES_REQUESTED", "google"))
    site.run()
    assert "A review on GitHub does not approve" in site.entry()["reason"] and site.entry()["state"] == "stopped"


def test_approval_that_the_merge_queue_does_not_count_asks(site):
    """Defect class: a page called finished on the word of our own records."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.standing[0]["updated_at"] = "2026-12-26T14:00:00Z"  # Somebody changed the comment, so it counts for nothing.
    site.run()
    assert "the merge queue does not take them" in site.entry()["reason"] and len(reviews(site)) == 1


def test_pull_request_with_two_pages_is_approved_once_when_both_are_ready(site):
    """Defect class: an approval of a pull request whose other page still changes, or one approval for each page."""
    site.push(files=("entry.json", "site/src/data/bio/entries/other/entry.json"))
    site.list("bio/example", "bio/other")
    site.label = "bio/other"  # The dispatcher takes the label of a review from the last commit of the branch.
    for _ in range(4):
        site.run()
        site.finish(*[site.part(t) for t in site.starts if f"-{hashlib.sha256(PAGE.encode()).hexdigest()[:4]}-" in t])
    assert not reviews(site) and "bio/other of the same pull request is not" in site.entry()["reason"]
    site.complete()
    site.complete()
    assert reviews(site) == ["review-gpt-1"] and site.entry()["state"] == "done"
    assert site.entry("life/other")["reason"] == "Ready. The last steps of the pull request stand at bio/example"


@pytest.mark.parametrize("words, asked, reason", [
    ({"openai": "APPROVED", "google": "APPROVED"}, [], work.FINISHED), ({}, ["review-gemini-1", "review-gpt-1"], work.FINISHED),
    ({"openai": "APPROVED"}, ["review-gemini-1"], work.FINISHED),
    ({"openai": "APPROVED", "google": "CHANGES_REQUESTED"}, [], "A review on GitHub does not approve this commit")])
def test_approval_that_somebody_else_ordered_is_not_paid_for_again(site, words, asked, reason):
    """Defect class: a second review of an approved commit, or one next to a standing objection."""
    site.standing = [posted(verdict, family) for family, verdict in words.items()]
    site.push(agents=["claude/one"], whole=["gemini", "claude"], open=[])
    site.complete()
    assert sorted(reviews(site)) == asked and site.entry()["reason"] == reason


def test_approval_that_a_person_recorded_later_frees_the_page(site):
    """Defect class: a page that stays stopped after its question was answered."""
    site.recorded = "refused"
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    assert site.entry()["state"] == "stopped"
    site.standing = [posted("APPROVED", family) for family in ("openai", "google")]
    site.run()
    assert site.entry()["state"] == "done" and len(reviews(site)) == 1


def test_approval_whose_process_died_is_settled_and_frees_the_page(site):
    """Defect class: a review without a page label that keeps one of the two places for ever."""
    site.push(whole=["gpt", "claude"], open=[])
    while not reviews(site):
        site.run()
        site.finish(*[p for p in map(site.part, site.starts) if not p.startswith("review")] or ["none"])
    gone = subprocess.Popen(["true"])
    gone.wait()
    site.write(site.starts[-1], pid=gone.pid)
    site.run()
    assert site.settled == ["review-gpt-1"] and site.entry()["attempts"][-1]["nonce"]


@pytest.mark.parametrize("state", ["refused", "pending", None])
def test_approval_that_is_not_on_github_is_no_approval(site, state):
    """Defect class: a page called finished whose pull request the merge queue never takes."""
    site.recorded = state
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    if state == "pending":  # The dispatcher tries again, and after two hours nobody does.
        assert site.entry()["state"] == "running" and not site.questions
        site.clock -= timedelta(hours=3)
        site.write(site.starts[-1], finished_at=site.clock.isoformat())
        site.run()
    assert reviews(site) == ["review-gpt-1"] and site.entry()["state"] == "stopped"
    assert "its approval is not on GitHub" in site.entry()["reason"] and len(site.questions) == 1


def test_the_same_question_about_a_newer_commit_is_asked_again(site):
    """Defect class: a page that stops in silence because an older commit stopped with the same words."""
    site.rows = [proof.Step(PUBLIC, "teacher_read", 0, "run")]
    for head in "12":
        site.push(head=head, whole=["gpt", "claude"], open=[])
        site.complete()
        site.run()
    assert len(site.questions) == 2 and site.questions[0] == site.questions[1]


@pytest.mark.parametrize("agents, asked", [(["codex/one", "nobody"], []), (["codex/one", "merge"], ["review-gemini-1"]),
                                           (["codex/one", "unsigned-merge"], []), (["codex/one", "signed-merge"], []),
                                           (["codex/one", "claude/merge"], ["review-gemini-1"]),
                                           (["agy/one", "codex/merge"], ["review-claude-1"])])
def test_commit_without_an_author_asks_and_a_merge_by_github_does_not(site, agents, asked):
    """Defect class: an approval ordered for a branch of which the merge queue does not know who wrote it, whatever the list says."""
    site.list({"page": "bio/example", "writers": ["gpt-6.2-sol"]})
    site.push(agents=agents, by=["codex/one"], whole=["gemini", "claude"], open=[])
    site.complete()
    assert reviews(site) == asked and (bool(asked) or "not known which model committed as unknown/0000000" in site.entry()["reason"])


def test_writer_of_the_older_text_does_not_lower_the_number_of_approvals(site):
    """Defect class: a page called finished while the merge queue still waits for a second approval."""
    site.list({"page": "bio/example", "writers": ["gpt-6.2-sol"]})
    site.push(agents=["claude/one"], by=["claude/one"], whole=["gemini", "claude"], open=[])
    site.complete()
    assert sorted(reviews(site)) == ["review-gemini-1", "review-gpt-1"]


def test_page_that_loses_a_file_to_this_one_is_proven_too(site):
    """Defect class: an approval of a pull request that changes a public page which nobody checked."""
    moved = {"filename": "site/src/data/bio/entries/example/a.webp", "previous_filename": "site/src/data/bio/entries/public/a.webp", "status": "renamed"}
    gone = {"filename": "site/src/data/bio/entries/third/b.webp", "status": "removed"}
    site.push(files=("entry.json", moved, gone), whole=["gpt", "claude"], open=[])
    site.complete()
    assert site.proved == [["bio/example", "bio/public", "bio/third"]] and site.entry()["state"] == "done"
    site.push(head="2", files=({**moved, "previous_filename": "site/src/pages/x.ts"},))
    site.run()
    assert "also changes site/src/pages/x.ts" in site.entry()["reason"]


def test_reviewer_who_could_not_judge_an_older_commit_does_not_stop_a_new_one(site):
    """Defect class: a page that waits for ever for an answer about a commit that is gone."""
    site.push(whole=["gpt", "claude"], open=[])
    while not reviews(site):
        site.run()
        site.finish(*[p for p in map(site.part, site.starts) if not p.startswith("review")] or ["none"])
    site.finish(reply="VERDICT: BLOCKED\n")
    site.run()
    assert "holds no verdict" in site.entry()["reason"]
    site.push(head="2", whole=["gpt", "claude"], open=[])
    site.complete()
    assert site.entry()["state"] == "done" and len(reviews(site)) == 2


def test_two_pull_requests_for_one_page_ask_again_when_one_of_them_changes(site):
    """Defect class: a question that is not sent, because it was asked in the same words about other commits."""
    site.push(8, "8", ref="codex/branch-8")
    site.run()
    site.run()
    assert len(site.questions) == 1
    site.push(8, "9", ref="codex/branch-8")
    site.run()
    assert len(site.questions) == 2


def test_question_that_could_not_be_sent_is_sent_by_the_next_run(site, monkeypatch):
    """Defect class: a page that waits for a decision of which nobody knows."""
    site.push(files=("entry.json", "scripts/x.py"))
    monkeypatch.setattr(work, "run_command", lambda *_args, **_kwargs: CommandResult(1, "", "no store"))
    assert site.run()
    monkeypatch.setattr(work, "run_command", site.command)
    site.run()
    site.run()
    assert len(site.questions) == 1


@pytest.mark.parametrize("writers, family", [(["codex/one"], "gpt"), (["claude/one"], "claude"), (["codex/one", "claude/two"], "claude"),
                                             (["agy/one"], "claude")])
def test_repair_goes_to_a_company_that_wrote_the_page_but_never_to_the_teacher(site, writers, family):
    """Defect class: a repair that turns a needed reader, or Gemini as the teacher, into an author of the text."""
    site.push(agents=writers, open=[], whole=["gpt", "claude"])
    site.run()
    site.finish("1-1", reply=json.dumps({**site.answer("1" * 40), "must": [{"place": "One", "issue": "Too hard", "quote": "a word"}]}))
    site.finish()
    site.run()
    assert json.loads((site.tasks / f"{site.starts[-1]}.json").read_text())["model"] == MODELS[family] and "repair-1" in site.parts()


def test_page_that_the_teacher_wrote_costs_no_reading_before_a_decision(site):
    """Defect class: every reading paid for, and then the site refuses the record, because the teacher is an author."""
    site.write("neon-writer", status="done", run_nonce="n", model="gemini-4-neon-high")
    site.push(agents=["agy/neon-writer"])
    site.run()
    assert not site.starts and "no teacher's reading by an author" in site.entry()["reason"]
    site.list({"page": "bio/example", "writers": ["gemini-4-hydrogen"]})
    site.run()
    assert site.starts


def test_readings_of_a_new_version_wait_until_those_of_the_old_one_have_ended(site):
    """Defect class: answers of two versions that overlap in time, which the publication check never accepts."""
    site.run()
    site.finish("1-1")
    site.push(head="2", parts={"1": ["one again"], "2": ["two"]})
    site.run()
    assert site.parts() == ALL and site.entry()["state"] == "running"
    site.finish()
    site.run()
    assert site.parts() == sorted([*ALL, "1-2"])


def test_declined_points_need_no_new_commit(site):
    """Defect class: a page that waits for a change although every point was answered with a source."""
    found(site, settle="declined")
    site.complete()
    assert site.entry()["reason"] == work.FINISHED


@pytest.mark.parametrize("answer, reason", [
    ({}, "no new commit"), ({"settle": "done"}, "does not settle every point"), ({"why": " "}, "does not settle every point"),
    ({"settle": "declined", "points_left": 1}, "does not settle every point"),
])
def test_repair_without_a_commit_or_a_clear_answer_stops_the_page(site, answer, reason):
    """Defect class: a point taken for settled although nothing changed or nobody answered it."""
    found(site, **answer)
    site.run()
    assert reason in site.entry()["reason"] and site.entry()["state"] == "stopped"


def test_branch_name_that_could_be_read_as_an_option_never_reaches_the_starter(site):
    """Defect class: a branch whose name changes the order of a repair or of the last reading."""
    site.push(ref="--force")
    site.run()
    assert not site.starts and "unusual name" in site.entry()["reason"]


def test_new_name_of_a_branch_is_used_without_a_new_commit(site):
    """Defect class: an order for a branch that does not exist, because its name was saved with the files."""
    site.run()
    saved = json.loads((site.batch / "page-history/pulls.json").read_text())
    (site.batch / "page-history/pulls.json").write_text(json.dumps([{k: v for k, v in row.items() if k != "ref"} for row in saved]))
    site.pulls[7]["ref"] = "codex/renamed"
    site.finish()
    site.run()
    args = site.args[site.starts[-1]]
    assert args[args.index("--branch") + 1] == "codex/renamed"


def test_last_reading_stands_on_the_commit_that_was_fetched(site):
    """Defect class: a last reading that cannot start, because a commit with records only was never fetched here."""
    site.run()
    site.finish()
    site.push(head="2")
    site.diff["files"] = [{"filename": "site/src/data/source-checks/bio/example.json"}]
    site.run()
    args = site.args[site.starts[-1]]
    assert site.parts(final=True) and args[args.index("--pinned-head") + 1] == "1" * 40 and site.built == ["1"]


def test_sentence_with_an_unknown_verdict_is_asked_again(site):
    """Defect class: a sentence taken for compared, because its number stands in an answer that says nothing."""
    site.run()
    site.finish("gpt-1", reply="\n".join(json.dumps({"id": i, "verdict": "ok" if i in IDS[:4] else "maybe"}) for i in IDS))
    site.run()
    rest = next(t for t in site.starts if site.part(t) == "gpt-2")
    assert proof.ORDER_SENTENCE.findall((site.tasks / f"{rest}.prompt").read_text()) == IDS[4:]


def test_two_pages_of_one_branch_are_repaired_one_after_the_other(site):
    """Defect class: two repairs that push to the same branch at the same time."""
    files = ("entry.json", "site/src/data/bio/entries/second/entry.json")
    site.list("bio/example", "bio/second")
    site.push(files=files)
    site.run()
    site.finish(reply=json.dumps({**site.answer("1" * 40), "must": [{"place": "One", "issue": "Too hard", "quote": "a word"}],
                                  "id": " ".join(IDS), "verdict": "ok"}))
    site.run()
    assert site.parts().count("repair-1") == 1 and "same branch" in site.entry("life/second")["reason"]


def test_records_of_two_pages_of_one_branch_are_committed_one_after_the_other(site):
    """Defect class: two commits from the same head, of which one is refused, or one that brings back an old shared list."""
    site.list("bio/example", "bio/second")
    site.push(files=("entry.json", "site/src/data/bio/entries/second/entry.json"))
    for _ in range(2):
        site.run()
        site.finish()
    site.without.add("1" * 40)
    for _ in range(2):  # Also when the first commit has ended and GitHub still shows the old head.
        site.run()
        assert [site.part(t) for t in site.starts].count("records-1") == 1
        assert "same branch" in site.entry("life/second")["reason"]
        site.finish()
    site.push(head="2", files=("entry.json", "site/src/data/bio/entries/second/entry.json"))
    site.diff["files"] = [{"filename": "plans/teacher-reads/bio/example.json"}]
    site.run()
    second = [t for t in site.starts if site.part(t) == "records-1"][1]
    folder, = (site.batch / "page-history/packets/life-second").glob(f"records-*-{'2' * 12}")
    assert "2" * 40 in (site.tasks / f"{second}.prompt").read_text() and folder.is_dir()


def test_failed_run_uses_the_second_try_and_then_asks(site):
    """Defect class: a reading that fails for ever, or once and then never again."""
    site.push(whole=["gpt", "claude"], open=[], parts={"1": ["one"]})
    for _ in range(3):
        site.run()
        site.finish(status="timeout")
    site.run()
    assert site.parts() == ["1-1", "1-2", "all-1", "all-2"]
    assert site.entry()["state"] == "stopped" and "Task timeout" in site.entry()["reason"]


@pytest.mark.parametrize("ended, started", [("now", []), ("2026-12-01T00:00:00Z", ["final-1"])])
def test_answer_counts_when_the_dispatcher_never_settles_the_folder(site, ended, started):
    """Defect class: a page that waits for ever for the clean-up of a reading whose answer is there."""
    site.run()
    site.finish()
    for task_id in site.starts:
        site.write(task_id, pid=1, finished_at=life._isoformat_z() if ended == "now" else ended, worktree_disposition=None)
    site.run()
    assert site.parts(final=True) == started and site.parts() == ALL


def test_full_accounts_spend_no_try_and_start_nothing_twice(site):
    """Defect class: a start that the pace held back counted as a run."""
    site.outcomes = {"gpt-1": "hold"}
    site.run()
    assert site.parts() == [p for p in ALL if p != "gpt-1"]
    site.outcomes = {}
    site.run()
    assert site.parts() == ALL


def test_nothing_is_read_while_somebody_still_writes(site):
    """Defect class: readings of a text that changes under the reader."""
    site.push(agents=["claude/repair-editor"])
    site.write("repair-editor", status="running", run_nonce="n", pid=os.getpid(), page=PUBLIC, repo="public")
    site.run()
    assert not site.starts and "repair-editor" in site.entry()["reason"] and site.entry()["state"] == "waiting"
    site.write("repair-editor", status="done")
    site.run()
    assert len(site.starts) == 5


def test_nobody_compares_a_page_that_they_wrote(site):
    """Defect class: the writer's own company counted as an independent checker."""
    site.push(agents=["codex/writer"], writers=["claude"])
    site.run()
    assert not site.starts and "second company" in site.entry()["reason"]
    site.push(head="2", agents=["codex/writer"])
    site.run()
    assert [p for p in site.parts() if p[0] in "gc"] == ["claude-1", "gemini-1"]


@pytest.mark.parametrize("push, reason", [
    ({"files": ("entry.json", "scripts/build.py")}, "scripts/build.py"),
    ({"files": ("entry.json", "site/src/data/bio/people.mjs")}, "people.mjs"),
])
def test_branch_with_other_changes_than_page_data_is_never_built(site, push, reason):
    """Defect class: code of a branch that nobody has reviewed runs beside the coordinator's state."""
    site.push(**push)
    site.run()
    assert not site.built and reason in site.entry()["reason"] and site.entry()["state"] == "stopped"


def test_new_pictures_and_sounds_of_the_page_do_not_stop_it(site):
    """Defect class: a page held back for its own portrait as if it were a program."""
    site.push(files=("entry.json", "portrait.webp", "site/public/audio/bio/example/one.mp3"))
    site.run()
    assert site.parts() == ALL


@pytest.mark.parametrize("change", [{"base": "codex/scripts"}, {"now": {"head": {"sha": "9" * 40}}}])
def test_files_that_do_not_belong_to_this_commit_and_main_prove_nothing(site, change):
    """Defect class: a program of a branch runs, because the file list came from another base or a later commit."""
    site.push(**{k: v for k, v in change.items() if k == "base"})
    site.pulls[7].update(change)
    site.run()
    assert not site.built


def test_list_of_files_that_github_cuts_off_stops_the_page(site):
    """Defect class: a program hidden behind the last file that GitHub lists."""
    site.pulls[7]["now"] = {"changed_files": 3001}
    site.run()
    assert not site.built and "more files" in site.entry()["reason"]


@pytest.mark.parametrize("agent", ["opencode/unknown-one", "agy/unknown-one", "cursor-agent/unknown-one", "unknown/1234567"])
def test_author_whose_company_is_not_known_is_never_passed_over(site, agent):
    """Defect class: a company that compares its own page, because the page's author was not recognised."""
    site.push(agents=[agent])
    (site.tasks / "unknown-one.json").unlink(missing_ok=True)
    site.run()
    assert not site.starts and "not known which model" in site.entry()["reason"]
    site.list({"page": "bio/example", "writers": ["gpt-6.2-sol"]})
    site.run()
    assert [p for p in site.parts() if p[0] in "gc"] == ["claude-1", "gemini-1"]


def test_company_is_read_from_the_model_and_not_from_the_program_that_ran_it(site):
    """Defect class: a page by GPT compared by GPT, because it was written through another program."""
    site.write("through-another", status="done", run_nonce="n", model="gemini-4-neon", resolved_model="gpt-6.2-sol")
    site.push(agents=["opencode/through-another"])
    site.run()
    assert [p for p in site.parts() if p[0] in "gc"] == ["claude-1", "gemini-1"]


def test_rest_of_a_comparison_comes_from_the_text_that_its_checker_had(site):
    """Defect class: a half comparison that can never become a whole one, because a sentence was repaired meanwhile."""
    site.run()
    site.finish("gpt-1", reply="\n".join(json.dumps({"id": i, "verdict": "ok"}) for i in IDS[:4]))
    site.finish()
    site.push(head="2", ids=[*IDS[:5], "f" * 8], open=["f" * 8])
    site.run()
    rest = next(t for t in site.starts if site.part(t) == "gpt-2")
    assert proof.ORDER_SENTENCE.findall((site.tasks / f"{rest}.prompt").read_text()) == IDS[4:]
    assert "changed-1" in site.parts()


def test_checker_whose_company_writes_meanwhile_does_not_finish_its_comparison(site):
    """Defect class: half a comparison that its own company completes after it changed the page."""
    site.run()
    site.finish("claude-1", reply="\n".join(json.dumps({"id": i, "verdict": "ok"}) for i in IDS[:4]))
    site.finish()
    site.push(head="2", agents=["agy/first-writer", "claude/repair-editor"], open=[])
    site.run()
    assert site.parts() == ALL and "No second company" in site.entry()["reason"]


def test_part_that_was_held_back_is_read_when_only_a_picture_changed(site):
    """Defect class: a page called finished although one part was never read again."""
    site.run()
    site.finish()
    site.push(head="2")
    site.outcomes = {"2-2": "hold"}
    site.run()
    assert "2-2" not in site.parts() and "1-2" in site.parts()
    site.outcomes = {}
    site.run()
    assert "2-2" in site.parts()


@pytest.mark.parametrize("change", ["closed", "unlisted"])
def test_page_that_leaves_while_its_orders_are_made_does_not_keep_the_program_busy(site, monkeypatch, change):
    """Defect class: a loop without a pause that asks GitHub for ever about a build nobody takes."""
    build = site.prepare

    def leave(*args):
        build(*args)
        site.pulls.clear() if change == "closed" else site.list()

    monkeypatch.setattr(work, "prepare", leave)
    seen = []
    monkeypatch.setattr(work.Work, "_pass", lambda self, pool, act=work.Work._pass: (seen.append(1), len(seen) < 50 or pytest.fail("endless"), act(self, pool)))
    site.run()
    assert not site.starts and len(seen) < 50


def test_readings_of_an_earlier_pull_request_still_end_and_free_the_place(site):
    """Defect class: a page place that is lost for ever when a second pull request takes over the page."""
    site.run()
    site.pulls.clear()
    site.push(8, head="2")
    site.run()
    assert site.parts() == ALL and site.entry(number=7)["state"] == "running"
    site.finish()
    site.run()
    assert site.entry(number=7)["state"] == "waiting" and len(site.starts) == 10


def test_lost_start_before_a_read_error_leaves_a_record_that_can_be_read(site, monkeypatch):
    """Defect class: a page and its place lost for ever, because the saved state says "running" without any run."""
    monkeypatch.setattr(site, "write", lambda *_, **__: None)
    site.run()
    history_file = site.batch / "page-history/life/example.json"
    doc = json.loads(history_file.read_text())
    for attempt in doc["runner"][0]["attempts"]:
        attempt["handed_at"] = "2026-12-01T00:00:00+00:00"
    history_file.write_text(json.dumps(doc))
    site.pulls[7]["head"] = "2" * 40

    def refused(endpoint, get=site.get):
        if endpoint.startswith("compare/"):
            raise OSError
        return get(endpoint)

    with monkeypatch.context() as m:
        m.setattr(site, "get", refused)
        assert site.run()
    assert site.entry()["attempts"] == []
    assert work.runner.page_runs(site.batch, PAGE)[0]["state"] == "waiting"
    site.push(head="2")
    site.run()
    assert len(site.starts) == 10, "one loss of five starts is one failure, so they are tried again"


def test_starts_that_leave_no_task_twice_need_a_decision(site, monkeypatch):
    """Defect class: a starter that is broken and is asked again every minute for ever."""
    monkeypatch.setattr(site, "write", lambda *_, **__: None)
    monkeypatch.setattr(work.runner.Runner, "_lost", lambda *_: True)
    for _ in range(4):
        site.run()
    assert len(site.starts) == 10 and "no task twice" in site.entry()["reason"]


def test_second_run_beside_the_first_does_nothing(site):
    """Defect class: two runs that build into one folder and delete each other's orders."""
    with work.runner.turn(site.batch / "page-history/packets") as mine:
        assert mine
        site.run()
        assert not site.asked and not site.built


def test_foreign_branch_is_never_looked_at(site):
    """Defect class: a stranger's pull request that names a listed page starts readings."""
    site.push(fork=True)
    site.run()
    assert not site.built and not history.read(site.batch, PAGE).get("runner")


def test_two_pull_requests_for_one_page_wait_for_a_decision(site):
    """Defect class: readings spread over two versions of a page."""
    site.push(number=8, head="2")
    site.run()
    assert not site.starts and "7, 8" in site.entry(number=8)["reason"]


def test_pages_of_orders_and_of_pull_requests_share_two_places(site):
    """Defect class: each program counts only its own pages, so four are worked on at once."""
    (site.batch / history.DIR_NAME).mkdir()
    runner._save(site.batch, "life/ordered", [{"request_id": "x", "state": "running", "attempts": [{}], "steps": []}])
    site.push(number=8, head="2", slug="second")
    site.list("bio/example", "bio/second")
    site.run()
    assert site.entry()["state"] == "running" and site.entry("life/second", 8)["reason"] == "Waiting for a page slot"
    assert site.built == ["1"]


def test_order_for_a_page_that_is_being_read_waits_and_does_not_end_the_reading(site, monkeypatch):
    """Defect class: a press on "Do it again" that marks running readings as replaced."""
    site.run()
    runs = history.read(site.batch, PAGE)["runner"]
    order = {"request_id": "f" * 32, "revision": "c" * 64, "action": "redo", "step": "source_check"}
    runner.Runner(site.ctx)._run(order, runs, set())
    assert [r["state"] for r in runs] == ["running", "waiting"]


def test_build_that_fails_is_tried_twice_and_another_page_goes_on(site):
    """Defect class: a page that cannot be built stops all pages, or is built every minute for ever."""
    site.push(fault=work.BuildError("node build-fixture.mjs ended with 1", "series.json"))
    site.push(number=8, head="2", slug="second")
    site.list("bio/example", "bio/second")
    assert site.run() == [f"{PAGE}: BuildError"]
    site.run()
    assert site.built.count("1") == 2 and site.entry()["state"] == "stopped" and "build-fixture.mjs" in site.entry()["reason"]
    assert site.entry("life/second", 8)["state"] == "running"


def test_failed_build_of_an_older_text_is_no_try_of_the_new_one(site, monkeypatch):
    """Defect class: a page that asks too early, because a fault of the text before it was counted."""
    build = site.prepare
    fault = work.BuildError("node build.mjs ended with 1", "")

    def moved(*args):
        if args[3][0] == "1":
            site.push(head="2", fault=fault)
        build(*args)

    monkeypatch.setattr(work, "prepare", moved)
    site.push(fault=fault)
    site.run()
    assert site.built == ["1", "2", "2"] and "could not be made" in site.entry()["reason"]


def test_branch_that_goes_back_to_an_earlier_commit_uses_its_orders_again(site):
    """Defect class: a page that can never go on, because the folder of its text is there already, or one that counts as
    finished although the commit of its records is gone."""
    site.complete()
    site.push(head="2")
    site.diff["files"] = [{"filename": "plans/teacher-reads/bio/example.json"}]
    site.complete()
    assert site.entry()["state"] == "done"
    site.push(head="1")
    site.without.add("1" * 40)
    assert site.run() == [] and site.built == ["1"] and site.parts() == ALL
    assert site.entry()["state"] == "stopped" and "not on the branch as it was made" in site.entry()["reason"]
    site.push(head="2")
    site.run()
    assert site.entry()["state"] == "done" and len(site.said) == 1


def test_records_are_compared_again_on_every_new_commit_but_the_shared_list_only_once(site, monkeypatch):
    """Defect class: a record that somebody changed later, or a page that stops because another page left the shared list."""
    make, shared = site.make_records, work.RECORDS[2]

    def both(*args):
        make(*args)
        files = json.loads((args[5] / "files.json").read_text())
        (args[5] / "files.json").write_text(json.dumps({**files, "list.json": {"path": shared, "blob": "first"}}))
        (args[5] / "list.json").write_text("{}")

    monkeypatch.setattr(work, "make_records", both)
    site.committed[shared] = "first"
    site.complete()
    assert site.entry()["state"] == "done"
    site.committed[shared] = "second"
    site.diff["files"] = [{"filename": shared}]
    site.push(head="2")
    site.complete()
    assert site.entry()["state"] == "done"
    site.committed = {shared: "second", work.TEACHERS.format(PUBLIC): "changed by hand"}
    site.push(head="3")
    site.run()
    assert site.entry()["state"] == "stopped" and work.TEACHERS.format(PUBLIC) in site.entry()["reason"]


def test_unlisted_page_starts_nothing_and_its_running_readings_are_still_settled(site):
    """Defect class: a page taken off the list keeps its place for ever."""
    site.run()
    site.list()
    site.finish()
    site.run()
    assert site.parts() == ALL and {a["state"] for a in site.entry()["attempts"]} == {"done"}
    assert site.entry()["state"] == "waiting" and site.entry()["reason"] == "No longer on the list"


def test_only_a_new_head_is_read_again_from_github(site):
    """Defect class: sixty open pull requests read file by file every minute."""
    site.run()
    site.asked.clear()
    site.run()
    assert [e.split("?")[0] for e in site.asked] == ["pulls"]


@pytest.mark.parametrize("pages", ["bio/example", {"page": "bio/example", "order": "yes"}, {"page": "a1/lesson-02"}, {"page": "bio/example", "publish": True},
                                   {"page": "bio/example", "writers": ["gpt"]}])
def test_list_that_is_not_understood_starts_nothing(site, pages):
    """Defect class: a typing fault in the list read as permission."""
    (site.batch / work.LIST).write_text(json.dumps({"pages": pages if isinstance(pages, str) else [pages]}))
    with pytest.raises((ValueError, TypeError)):
        site.run()
    assert not site.starts


def test_priority_needs_the_word_of_the_coordinator_and_the_private_text_stays_out_of_the_order(site):
    """Defect class: a page that passes the pace by itself, or the tutor's words in a public place."""
    seen = {}
    launch = site.launch
    site.launch = lambda task_id, args: seen.update({site.part(task_id): args}) or launch(task_id, args)
    site.run()
    assert not any("--order" in args for args in seen.values())
    assert "--private" in seen["1-1"] and "--private" not in seen["gpt-1"]
    assert not any("private words" in Path(args[args.index("--brief") + 1]).read_text() for args in seen.values())


def test_changed_paragraph_marks_its_own_part_only():
    """Defect class: a repair in one chapter asks for the whole page again, or for the wrong chapter."""
    text = "# Name\nLead\n## Part I. One\nfirst\n## Dates\n1700\n## Two\nsecond\n"
    names = [["One"], ["Two"]]
    old = work._spans(text, names)
    assert [a == b for a, b in zip(old, work._spans(text.replace("1700", "1701"), names), strict=True)] == [False, True]
    assert [a == b for a, b in zip(old, work._spans(text.replace("second", "2nd"), names), strict=True)] == [True, False]
    assert [a == b for a, b in zip(old, work._spans(text.replace("Lead", "Head"), names), strict=True)] == [False, True]
    lost = [["One"], ["Gone"]]
    assert work._spans(text, lost) != work._spans(text.replace("Lead", "Head"), lost)


def test_build_gets_no_token_and_leaves_a_folder_only_when_it_is_complete(tmp_path, monkeypatch):
    """Defect class: a branch's build that can read the coordinator's sign-in, or half an order taken for a whole one."""
    monkeypatch.setenv("GH_TOKEN", "secret")
    envs, out = [], tmp_path / "packets/bio-example" / ("1" * 40)
    broken = [True]

    def run(args, cwd, env):
        args = [str(a) for a in args]
        if args[0] in {"git", "tar"}:
            if args[0] == "tar":
                (Path(args[-1]) / "site").mkdir()
            return ""
        envs.append(env)
        if "prepare" in args:
            made = Path(args[args.index("--out-dir") + 1])
            made.mkdir(parents=True)
            (made / "page.txt").write_text("## One\nfirst\n")
            row = {"task_id": "page-p1", "brief": str(made / "brief-part-1.md"), "inputs": [str(made / "tutor.md")]}
            return "note\n" + json.dumps({"fingerprint": "f", "plan_sha256": PLAN, "tutor_sha256": TUTOR,
                                          "parts": [{**row, "index": 1, "headings": ["One"]}], "whole": row})
        if "order" in args:
            if broken[0]:
                raise work.BuildError("node source-check.mjs ended with 1", "")
            return ORDER.format(page=PUBLIC) + f"- [{IDS[0]}] Sentence\n"
        return "1\n" if "-e" in args else "built\n/tmp/dist\n"

    monkeypatch.setattr(work, "_run", run)
    with pytest.raises(work.BuildError):
        work.prepare(tmp_path, PUBLIC, 7, "1" * 40, tmp_path / "tutor.md", out)
    assert not out.exists()
    broken[0] = False
    work.prepare(tmp_path, PUBLIC, 7, "1" * 40, tmp_path / "tutor.md", out)
    packet = json.loads((out / "packet.json").read_text())
    assert [p["part"] for p in packet["parts"]] == ["1", "all"] and packet["open"] == [IDS[0]] and packet["lacking"] == 1
    assert envs and not any("secret" in env.values() or env["HOME"] == os.environ["HOME"] for env in envs)


def test_only_who_changed_the_text_of_this_page_is_its_writer(tmp_path):
    """Defect class: a page without readers, because who collected its sources or wrote another page counts as its writer."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=tmp_path, check=True, capture_output=True)

    def commit(path, message):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(message)
        git("add", ".")
        git("commit", "-m", message)

    entry = "site/src/data/bio/entries/example/entry.json"
    git("init", "-b", "main")
    commit(entry, "On main\n\nX-Agent: codex/before")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    commit("plans/bio-drafts/example-sources/sources.md", "Sources\n\nX-Agent: agy/sources")
    commit("site/src/data/bio/entries/other/entry.json", "Other\n\nX-Agent: codex/other")
    commit(entry, "Text\n\nX-Agent: claude-cto/first")
    assert work._writers(tmp_path, PUBLIC, "HEAD", os.environ) == ["claude-cto/first"]
    commit(entry, "Text without a name")
    assert [a.split("/")[0] for a in work._writers(tmp_path, PUBLIC, "HEAD", os.environ)] == ["claude-cto", "unknown"]


def test_command_that_fails_keeps_what_it_said(tmp_path):
    """Defect class: a failed build without a trace of its cause."""
    with pytest.raises(work.BuildError) as caught:
        work._run(["sh", "-c", "echo cause >&2; exit 3"], tmp_path, os.environ)
    assert "cause" in caught.value.said
