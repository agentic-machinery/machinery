"""What follows after the merge: a stand-in GitHub, publisher and browser around the real program and its real page history."""

from __future__ import annotations

import base64
import contextlib
import json
import subprocess
import threading
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.api import page_history as history
from lu_machinery.ops import page_proof as proof
from lu_machinery.ops import page_public as public
from lu_machinery.ops import page_runner as runner
from lu_machinery.ops import page_work as work
from lu_machinery.orchestration.process_identity import CommandResult
from tests.ops.test_page_work import PAGE, PUBLIC, Site, reviews

LANDED, FINGERPRINT = "c" * 40, "sha256-v2-b64:" + "f" * 43
OLD, NEW, FORMER = "0" * 40, "1" * 64, "2" * 64


class Online(Site):
    """The site of ``test_page_work`` whose main and public pages exist too."""

    def __init__(self, root, monkeypatch):
        super().__init__(root, monkeypatch)
        self.main, self.merged = [OLD], {}
        self.deployed, self.published, self.ends, self.active = OLD, [], [], []
        self.faults, self.looked, self.refusal = [], [], None
        self.edition = {"version": "0.9", "change": "Ми виправили дату.", "sha256": NEW, "date": "2026-12-26"}
        self.kept, self.trees = [], {}
        self.rows = [proof.Step(PUBLIC, "teacher_read", 0, "run")]
        monkeypatch.setattr(public, "run_command", self.publisher)
        monkeypatch.setattr(work, "_run", self.git)
        monkeypatch.setattr(public, "look", self.look)
        monkeypatch.setattr(public.time, "sleep", lambda _: None)
        self.switch(True)

    def switch(self, on, *pages):
        path = self.batch / work.LIST
        history.replace_file(path.parent, path.name, json.dumps({"pages": pages or [PUBLIC], "publish": on}).encode())

    def get(self, endpoint):
        self.asked.append(endpoint)
        name = endpoint.split("?")[0]
        if name == "commits/main":
            return {"sha": self.main[-1]}
        if name.startswith("compare/") and (ends := name.removeprefix("compare/").split("...")) and set(ends) <= set(self.main):
            return {"status": "ahead" if self.main.index(ends[0]) <= self.main.index(ends[1]) else "behind", "files": []}
        if name == "deployments":
            return [{"id": 1, "sha": self.deployed}]
        if name.startswith("deployments/"):
            return [{"state": "success"}]
        if name.endswith("deploy-pages.yml/runs"):
            assert "event=workflow_dispatch" in endpoint
            ended = [{"id": n, "status": "completed", "conclusion": self.ends[n - 1], "head_sha": self.published[n - 1]}
                     for n in range(len(self.published), 0, -1)]
            rows = [*({"id": n, "status": "in_progress", "head_sha": self.main[-1]} for n in self.active), *ended]
            return {"workflow_runs": [] if self.unlisted else rows[:int(endpoint.split("per_page=")[1])]}
        if name.startswith("actions/runs/"):
            return self.known.get(int(name.split("/")[2]))
        if name.startswith("contents/") and (raw := self.trees.get(endpoint.split("ref=")[1], {}).get(name.removeprefix("contents/"))):
            return {"content": base64.b64encode(json.dumps(raw).encode()).decode()}
        if name.startswith("pulls/") and int(name.split("/")[1]) in self.merged:
            return self.merged[int(name.split("/")[1])]
        return super().get(endpoint)

    def publisher(self, args, **_kwargs):
        assert args[3:5] == ["lu_machinery.publish", "workflow-run"]
        self.tried += 1
        if self.refusal:
            return CommandResult(2, "", self.refusal)
        if self.lost is not None:
            return CommandResult(self.lost, "", "")  # GitHub took the order, or nobody knows, and no run appears.
        self.published.append(self.main[-1])
        self.ends.append("success" if len(self.ends) not in self.failing else "failure")
        if self.ends[-1] == "success":
            self.deployed = self.main[-1]
        return CommandResult(0, "", "")

    failing, lose, tried, lost, unlisted, known = (), False, 0, None, False, {}

    def git(self, args, cwd, _env):
        """The checkout that the publication reads the editions of main from."""
        assert args[0] == "git" and cwd == self.batch
        names = [name for name in self.trees.get(self.main[-1], {}) if name.endswith("/index.json")]
        return {"fetch": "", "ls-tree": "\n".join([*names, "site/page-versions/blobs/x"]),
                "show": json.dumps(self.trees[self.main[-1]][args[2].split(":")[1]]) if args[1] == "show" else ""}[args[1]]

    def launch(self, task_id, args):
        if self.lose and self.part(task_id).startswith(("live", "back")):
            self.starts.append(task_id)  # The starter ran into its time limit, and no task was written.
            return "started"
        return super().launch(task_id, args)

    def look(self, _root, page, commit, out):
        assert self.main.index(commit) <= self.main.index(self.deployed)
        self.looked.append(page)
        public._finish(out, "live.json", {"url": f"https://example.org/{page}/", "fingerprint": FINGERPRINT, "faults": self.faults,
                                          "at": (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")})

    def index(self, page=PUBLIC):
        tree = self.trees.setdefault(self.main[-1], {})
        tree[public.INDEX.format(page)] = {"selected": dict(self.edition), "kept": self.kept}
        tree["plans/workflow/life.json"] = {"steps": [
            {"proof": {"path": "plans/bio-drafts/{slug}/draft.md", "paths": ["plans/shared.md"]}}, {"proof": {"path": "site/src/data/bio/entries/{slug}/entry.json"}}, {"proof": {}}]}

    def merge(self, *numbers, sha=LANDED):
        self.main.append(sha)
        for number in numbers or (7,):
            pull = self.pulls.pop(number)
            self.merged[number] = {"merged": True, "merge_commit_sha": sha, "head": {"sha": pull["head"]}}
        self.index()

    def run(self):
        client = public.Publisher(self.ctx, self.get, tutor=self.tutor, root=self.batch)
        client.run()
        return client.faults

    def orders(self):
        return [t for t in self.starts if self.part(t).startswith(("live", "back"))]

    def order(self, number=0):
        return (self.tasks / f"{self.orders()[number]}.prompt").read_text()

    def record(self, **change):
        """The small task ends as it should: its records are on main."""
        live = json.loads(next(self.batch.glob("page-history/packets/*/live-*/live.json")).read_text())
        self.main.append("d" * 40)
        self.edition["version"] = change.get("version", "1.0")
        self.index()
        self.trees["d" * 40][public.CHECKED.format(PUBLIC)] = {
            key: value for key, value in {"page": PUBLIC, "url": live["url"], "fingerprint": live["fingerprint"], "checked_at": live["at"], **change}.items() if value}
        self.finish()


@pytest.fixture
def site(tmp_path, monkeypatch):
    return Online(tmp_path, monkeypatch)


def landed(site):
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.run()


def test_proven_page_becomes_public_is_looked_at_and_gets_its_number_without_a_hand(site):
    """Defect class: a finished page that waits for somebody between two of its last steps."""
    landed(site)
    assert reviews(site) == ["review-gpt-1"]
    assert site.published == [LANDED] and site.looked == [PUBLIC] and [site.part(t) for t in site.orders()] == ["live-1"]
    order = site.order()
    assert f"teacher_read record-live {PUBLIC} --url https://example.org/{PUBLIC}/" in order and FINGERPRINT in order
    assert f"page_versions --prepare {PUBLIC} correction 'Ми виправили дату.'" in order
    args = site.args[site.orders()[0]]
    assert "--main-data" in args and args[args.index("--path") + 1] == public.CHECKED.format(PUBLIC) and "Card: agentic-machinery/machinery#2805" in order
    site.run()
    assert len(site.orders()) == 1 and site.entry()["state"] == "running"
    site.record()
    site.run()
    entry = site.entry()
    assert site.published == [LANDED, "d" * 40] and entry["state"] == "done" and entry["reason"].startswith(work.ONLINE)
    assert 290 <= entry["public_after_s"] <= 300 and not site.questions
    site.asked.clear()
    site.run()
    assert not [a for a in site.asked if "deploy" in a or "actions" in a] and len(site.published) == 2


def test_nothing_becomes_public_while_the_coordinator_has_not_turned_it_on(site):
    """Defect class: a page that is published because a person merged it, or because the switch was only turned off."""
    site.switch(False)
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    assert not reviews(site) and "become public" in site.entry()["reason"]
    site.switch(True)
    site.complete()
    site.switch(False)
    site.merge()
    site.run()
    assert not site.published and not site.looked and not site.questions[1:]
    site.switch(True)
    site.active = [99]
    site.run()
    site.active = []
    site.switch(False)
    site.run()
    assert not site.published and "turned off" in site.entry()["reason"]
    site.switch(True)
    site.run()
    assert site.published == [LANDED]


def test_pull_request_that_was_closed_without_a_merge_ends_there(site):
    """Defect class: a publication for a text that never reached main."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.merged[7]["merged"] = False
    site.run()
    assert not site.published and site.entry()["reason"] == work.FINISHED


def test_text_that_the_publication_check_never_saw_is_not_published(site):
    """Defect class: a pull request that a person merged early, or a run that breaks off for all pages because of it."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    next(site.batch.glob("page-history/packets/*/proof-*/proof.json")).unlink()
    site.merge()
    assert site.run() == [] and not site.published and "before the publication check saw it" in site.entry()["reason"]


def test_draft_of_another_page_on_main_holds_the_publication(site):
    """Defect class: a new edition that waits for its number and goes out with the publication of another page."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.trees[LANDED][public.INDEX.format("bio/other")] = {"selected": {"version": "draft of 1.1"}}
    site.run()
    assert not site.tried and "a new edition of other on main has no number yet" in site.entry()["reason"]


def test_switch_that_is_turned_off_during_a_pass_holds_the_publication(site, monkeypatch):
    """Defect class: a publication on the word of a list that the coordinator has replaced meanwhile."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    monkeypatch.setattr(work, "_run", lambda args, *rest: site.switch(False) or site.git(args, *rest))
    site.run()
    assert not site.tried and not site.looked


def test_time_until_the_public_page_begins_with_the_last_approval(site):
    """Defect class: a wait for a reviewer that is counted as time for publishing."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    entry = history.read(site.batch, PAGE)["runner"]
    entry[-1]["ready_at"] = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    runner._save(site.batch, PAGE, entry)
    site.merge()
    site.run()
    site.record()
    site.run()
    assert 290 <= site.entry()["public_after_s"] <= 300


def test_hidden_page_ends_on_main(site):
    """Defect class: a publication, or a search for a page that nobody can open, because a hidden page was merged."""
    site.rows = []
    landed(site)
    assert (site.entry()["state"], site.entry()["reason"]) == ("done", work.HIDDEN) and not site.published and not site.looked


def test_pull_request_that_was_merged_with_another_commit_is_not_published(site):
    """Defect class: a text that nobody read goes public in the name of the one that was proven."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.pulls[7]["head"] = "9" * 40
    site.merge()
    site.run()
    assert not site.published and "another commit" in site.entry()["reason"] and len(site.questions) == 1


def test_pages_that_are_on_main_together_go_out_in_one_publication(site, monkeypatch):
    """Defect class: one publication for each page, one after the other."""
    site.switch(True, PUBLIC, "bio/second")
    site.push(whole=["gpt", "claude"], open=[])
    site.push(8, "8", slug="second", ref="codex/branch-8", whole=["gpt", "claude"], open=[])
    site.rows = [*site.rows, proof.Step("bio/second", "teacher_read", 0, "run")]
    site.complete()
    site.merge(7, 8)
    site.index("bio/second")
    publisher, get, both, asked = site.publisher, site.get, threading.Event(), []

    def seen(endpoint):
        asked.extend([endpoint] if endpoint.startswith("compare/") else [])
        if len(asked) == 2:
            both.set()
        return get(endpoint)

    def slow(*args, **kwargs):
        """The first publication still starts when the other page is looked at."""
        both.wait(5)
        return publisher(*args, **kwargs)

    site.get = seen
    monkeypatch.setattr(public, "run_command", slow)
    site.run()
    assert site.published == [LANDED] and sorted(site.looked) == [PUBLIC, "bio/second"]


def test_running_publication_is_waited_for_and_may_bring_the_page_along(site):
    """Defect class: a second publication next to one that already holds this page."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.active = [99]
    site.run()
    assert not site.published and site.entry()["reason"] == "A publication is running"
    site.active, site.deployed = [], LANDED
    site.run()
    assert not site.published and site.looked == [PUBLIC]


def test_text_on_its_way_to_the_public_arrives_before_a_newer_one_is_read(site):
    """Defect class: a page that is public without a look, because a new pull request took its place in the record."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.active = [99]
    site.push(9, "5", ref="codex/branch-9")
    site.run()
    begun = len(site.starts)
    assert "still on its way" in site.entry(number=9)["reason"] and site.entry()["reason"] == "A publication is running"
    site.active = []
    site.run()
    assert [site.part(t) for t in site.starts[begun:]] == ["live-1"] and site.looked == [PUBLIC]
    site.record()
    site.run()
    assert site.entry()["reason"].startswith(work.ONLINE) and len(site.starts) > begun + 1
    assert site.entry(number=9)["state"] == "running" and not site.questions


def test_older_text_that_needs_a_decision_does_not_hold_the_newer_one(site):
    """Defect class: a fault that the newer pull request would repair, and which stops that one."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.active, site.failing = [99], range(9)
    site.push(9, "5", ref="codex/branch-9")
    site.run()
    site.active = []
    site.run()
    site.run()
    assert site.entry()["state"] == "stopped" and site.entry(number=9)["state"] == "running" and len(site.questions) == 1
    site.asked.clear()
    site.run()
    assert not [a for a in site.asked if "deploy" in a], "a stopped text is looked at only after its question is answered"


@pytest.mark.parametrize("before, failing, begun", [([], (0,), 2), ([OLD, OLD], (), 1)])
def test_only_a_failed_publication_that_held_the_page_uses_up_a_try(site, before, failing, begun):
    """Defect class: a page that waits for a run that ended, or that is stopped by failures from before its merge."""
    site.published, site.ends, site.failing = list(before), ["failure"] * len(before), failing
    landed(site)
    assert len(site.published) - len(before) == begun and site.looked == [PUBLIC]


def test_publication_that_fails_twice_needs_a_decision(site):
    """Defect class: a third try that nobody decided, or a look at a page that is not there."""
    site.failing = (0, 1, 2)
    landed(site)
    site.run()
    assert len(site.published) == 2 and not site.looked and "used up its tries without this page (last: failure)" in site.entry()["reason"] and len(site.questions) == 1


@pytest.mark.parametrize("refusal, words", [(None, "used up its tries without this page"), ("bio/other teacher_read", "The publication was refused")])
def test_fault_of_the_publication_is_one_question_for_all_pages_that_wait(site, refusal, words):
    """Defect class: two more failing publications and one more question for every page that is on main."""
    site.failing, site.refusal = range(9), refusal
    site.switch(True, PUBLIC, "bio/second")
    site.push(whole=["gpt", "claude"], open=[])
    site.push(8, "8", slug="second", ref="codex/branch-8", whole=["gpt", "claude"], open=[])
    site.rows = [*site.rows, proof.Step("bio/second", "teacher_read", 0, "run")]
    site.complete()
    site.merge(7, 8)
    site.index("bio/second")
    for _ in range(3):
        site.run()
    assert len(site.published) == (0 if refusal else 2) and site.tried == 2 and len(site.questions) == 1
    for entry in (site.entry(), site.entry("life/second", 8)):
        assert words in entry["reason"] and entry["state"] == "stopped"


def two_pages(site):
    site.switch(True, PUBLIC, "bio/second")
    site.push(whole=["gpt", "claude"], open=[])
    site.push(8, "8", slug="second", ref="codex/branch-8", whole=["gpt", "claude"], open=[])
    site.rows = [*site.rows, proof.Step("bio/second", "teacher_read", 0, "run")]
    site.complete()
    site.merge(7, 8)
    site.index("bio/second")


def wait_for_run(site, minutes):
    """The last publication was begun so long ago."""
    file = site.batch / history.DIR_NAME / public.TRIES
    tries = json.loads(file.read_text())
    tries[-1]["at"] = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    file.write_text(json.dumps(tries))


@pytest.mark.parametrize("first", ["failure", "refusal"])
def test_failed_run_and_refusal_share_the_two_tries_of_all_pages(site, monkeypatch, first):
    """Defect class: a third publication that nobody decided, because each kind of failure or each page has its own count."""
    site.failing, site.refusal = range(9), None if first == "failure" else "bio/other teacher_read"
    publisher = site.publisher

    def other_kind_next(*args, **kwargs):
        done = publisher(*args, **kwargs)
        site.refusal = "bio/other teacher_read" if first == "failure" else None
        return done

    monkeypatch.setattr(public, "run_command", other_kind_next)
    two_pages(site)
    for _ in range(4):
        site.run()
    assert site.tried == 2 and len(site.questions) == 1 and {site.entry()["state"], site.entry("life/second", 8)["state"]} == {"stopped"}


@pytest.mark.parametrize("answer", [0, 124])
def test_started_publication_without_a_run_is_not_started_again_until_somebody_decides(site, answer):
    """Defect class: a second publication of the same commit, or a wait for ever, because GitHub shows no run."""
    site.lost = answer
    two_pages(site)
    for _ in range(3):
        site.run()
    pages = [(PAGE, 7), ("life/second", 8)]
    assert site.tried == 1 and not site.questions and all("does not show it yet" in site.entry(*page)["reason"] for page in pages)
    wait_for_run(site, 11)
    site.run()
    site.run()
    assert site.tried == 1 and len(site.questions) == 1 and all(site.entry(*page)["state"] == "stopped" for page in pages)
    site.lost = None
    site.switch(True, {"page": PUBLIC, "runs": 3}, "bio/second")
    site.run()
    assert site.tried == 2 and sorted(site.looked) == [PUBLIC, "bio/second"]


def test_run_that_was_seen_is_asked_for_by_its_number_when_the_list_is_empty(site):
    """Defect class: a running publication forgotten, and one more begun, because GitHub's list was empty for a moment."""
    site.lost = 0
    landed(site)
    site.active, site.known = [5], {5: {"id": 5, "status": "in_progress", "head_sha": LANDED}}
    site.run()
    site.unlisted, site.active = True, []
    wait_for_run(site, 60)
    site.run()
    assert site.tried == 1 and site.entry()["reason"] == "A publication is running"
    site.known[5].update(status="completed", conclusion="failure")
    site.lost, site.unlisted = None, False
    site.run()
    assert site.tried == 2 and site.looked == [PUBLIC]
    site.known.clear()


def test_program_that_broke_off_while_it_published_has_used_a_try(site, monkeypatch):
    """Defect class: a publication that is known only to the run that began it."""
    def broken(*_args, **_kwargs):
        site.tried += 1
        raise OSError

    monkeypatch.setattr(public, "run_command", broken)
    landed(site)
    monkeypatch.setattr(public, "run_command", site.publisher)
    site.run()
    assert site.tried == 1 and "does not show it yet" in site.entry()["reason"]


@pytest.mark.parametrize("record", ["[]", "{}", "[5]", '[{"end": "failure"}]', "{"])
def test_damaged_record_of_the_publications_starts_none_and_asks_once(site, record):
    """Defect class: a lost count that allows more tries, or one broken file that ends the timer for every page."""
    (site.batch / history.DIR_NAME).mkdir(exist_ok=True)
    (site.batch / history.DIR_NAME / public.TRIES).write_text(record)
    two_pages(site)
    assert site.run() == [] and site.run() == []
    assert not site.tried and len(site.questions) == 1 and {site.entry()["state"], site.entry("life/second", 8)["state"]} == {"stopped"}


def later(site, sha, change):
    """Somebody else's commit on main is published, and it holds the commit that this page waits for."""
    before = site.trees[site.main[-1]]
    site.main.append(sha)
    site.trees[sha] = change(json.loads(json.dumps(before)))
    site.deployed = sha


def reach(site, stage):
    """The page waits for its first publication, or for the one with its number: before or after the program saw the record on main."""
    if stage == "new":
        site.push(whole=["gpt", "claude"], open=[])
        site.complete()
        site.merge()
        return
    landed(site)
    site.record()
    if stage == "recorded":
        site.active = [99]
        site.run()
        site.active = []
        assert site.entry()["recorded"] == "d" * 40


def hide(tree):
    del tree[public.INDEX.format(PUBLIC)]
    return {**tree, proof.SWITCH["bio"].format("example"): {"published": False}}


def replace(tree):
    tree[public.INDEX.format(PUBLIC)]["selected"]["sha256"] = "9" * 64
    return tree


@pytest.mark.parametrize("change", [hide, replace])
@pytest.mark.parametrize("stage", ["new", "numbered", "recorded"])
def test_page_that_a_later_publication_hid_or_replaced_is_not_called_checked(site, change, stage):
    """Defect class: a later deployment holds the commit, but no longer the page, and the page is called public and checked."""
    reach(site, stage)
    later(site, "a" * 40, change)
    site.run()
    done = stage != "new"  # The look and the small task of before. Nothing more is ordered.
    assert site.entry()["state"] == "stopped" and len(site.looked) == len(site.orders()) == done and len(site.questions) == 1


@pytest.mark.parametrize("stage", ["new", "numbered", "recorded"])
def test_later_publication_that_left_the_page_alone_counts(site, stage):
    """Defect class: a good page stopped because another one was published with it."""
    reach(site, stage)
    later(site, "a" * 40, lambda tree: {**tree, public.INDEX.format("bio/other"): {"selected": {"version": "1.0"}}})
    site.run()
    assert not site.questions and site.looked == [PUBLIC] and site.entry()["state"] == ("running" if stage == "new" else "done")


def test_page_hidden_during_its_look_is_not_taken_back_as_faulty(site, monkeypatch):
    """Defect class: a 404 that somebody ordered, answered with one more change of the page."""
    look, site.faults = site.look, ["there is no page at its public address (404)"]

    def hidden_meanwhile(*args):
        look(*args)
        later(site, "a" * 40, hide)

    monkeypatch.setattr(public, "look", hidden_meanwhile)
    landed(site)
    assert not site.orders() and site.entry()["state"] == "stopped" and "Main changed this page again" in site.entry()["reason"]


@pytest.mark.parametrize("proven", [True, False])
def test_record_of_an_older_program_without_the_time_does_not_stop_a_good_page(site, proven):
    """Defect class: a finished public page that ends as an error because one time was never saved."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    rows = history.read(site.batch, PAGE)["runner"]
    del rows[-1]["ready_at"]
    runner._save(site.batch, PAGE, rows)
    if not proven:
        next(site.batch.glob("page-history/packets/*/proof-*/proven")).unlink()
    site.merge()
    site.run()
    site.record()
    assert site.run() == []
    entry = site.entry()
    assert entry["state"] == "done" and entry["reason"].startswith(work.ONLINE) and ("public_after_s" in entry) == proven


def test_missing_time_of_a_ready_page_is_saved_on_the_next_visit(site):
    """Defect class: a page that stays without its time because its commit did not change."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    rows = history.read(site.batch, PAGE)["runner"]
    del rows[-1]["ready_at"]
    runner._save(site.batch, PAGE, rows)
    site.run()
    assert datetime.fromisoformat(site.entry()["ready_at"])


@pytest.mark.parametrize("broken", ['{"publish": true}', '["bio/example"]', '{"pages": [5], "publish": true}', "{"])
def test_list_that_is_broken_during_a_pass_publishes_nothing_and_is_named(site, monkeypatch, broken):
    """Defect class: a switch that counts although its list is not understood, or an error that ends the timer without a word."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    monkeypatch.setattr(work, "_run", lambda args, *rest: (site.batch / work.LIST).write_text(broken) and site.git(args, *rest))
    with pytest.raises(work.ListError):
        site.run()
    assert not site.tried and not site.looked


def test_publication_that_ended_well_without_the_page_is_not_waited_for_for_ever(site):
    """Defect class: a page that waits in silence for a run that is over."""
    site.push(whole=["gpt", "claude"], open=[])
    site.complete()
    site.merge()
    site.published, site.ends = [LANDED] * 2, ["success"] * 2
    site.run()
    assert "used up its tries without this page (last: success)" in site.entry()["reason"] and site.entry()["state"] == "stopped" and not site.looked


@pytest.mark.parametrize("faults", [[], ["390 px: picture does not show /a.webp"]])
def test_order_after_the_merge_that_is_lost_twice_stops_the_page(site, faults):
    """Defect class: a starter that leaves no task and is asked again for ever."""
    site.faults, site.lose = faults, True
    landed(site)
    for _ in range(4):
        rows = history.read(site.batch, PAGE)["runner"]
        for attempt in rows[-1]["attempts"]:
            attempt["handed_at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        runner._save(site.batch, PAGE, rows)
        site.run()
    assert len(site.orders()) == 2 and "left no task twice" in site.entry()["reason"] and len(site.questions) == 1


def test_refusal_of_the_publisher_is_named_and_the_page_goes_on_when_it_is_over(site):
    """Defect class: an unproven page elsewhere on main that stops this one for ever, or without a reason."""
    site.refusal = "bio/other teacher_read no finished run"
    landed(site)
    assert "The publication was refused (bio/other teacher_read no finished run)" in site.entry()["reason"] and not site.looked
    site.refusal = None
    site.run()
    assert site.tried == 2 and not site.looked
    site.switch(True, {"page": PUBLIC, "runs": 3})  # The coordinator's answer.
    site.run()
    assert site.tried == 3 and site.looked == [PUBLIC]


@pytest.mark.parametrize("former, words", [([FORMER], f"page_versions --switch {PUBLIC} {FORMER}"), ([], "Hide it again: set `published` to false")])
def test_fault_online_brings_the_earlier_state_back_and_stops_the_page(site, former, words):
    """Defect class: a faulty page that stays public until somebody sees it, or one that gets its number in spite of the fault."""
    site.kept = [{"sha256": "3" * 64, "state": "former"}, *({"sha256": digest, "state": "former"} for digest in former),
                 {"sha256": "4" * 64, "state": "waiting"}] if former else []
    site.faults = ["390 px: picture does not show /a.webp"]
    landed(site)
    assert [site.part(t) for t in site.orders()] == ["back-1"] and words in site.order() and "picture does not show /a.webp" in site.order()
    args = site.args[site.orders()[0]]
    assert {"site/page-versions/blobs/", "plans/bio-drafts/example/draft.md"} <= set(args) and "plans/shared.md" not in args
    # Its pull request changes the text of the page, and nobody reads that one as a new text.
    site.push(9, "5", agents=[f"claude/{site.orders()[0]}"], ref="claude/back")
    site.run()
    assert len(history.read(site.batch, PAGE)["runner"]) == 1
    if former:
        site.edition["sha256"] = FORMER
    site.merge(9, sha="e" * 40)
    if not former:
        site.trees["e" * 40] = {proof.SWITCH["bio"].format("example"): {"published": False}}
    site.finish()
    site.run()
    entry = site.entry()
    assert site.published == [LANDED, "e" * 40] and entry["state"] == "stopped" and "picture does not show" in entry["reason"]
    assert len(site.questions) == 1 and "public_after_s" not in entry


def test_take_back_of_first_publication_propagates_unreadable_switch(site):
    """Defect class: a failed read of the switch looks like a confirmed public page."""
    switch = proof.SWITCH["bio"].format("example")

    def get(endpoint):
        if endpoint.startswith(f"contents/{switch}?"):
            raise OSError("switch unavailable")
        return site.get(endpoint)

    publisher = public.Publisher(site.ctx, get, tutor=site.tutor, root=site.batch)
    with pytest.raises(OSError, match="switch unavailable"):
        publisher._recorded(PUBLIC, {"faults": ["missing picture"]}, NEW, None, LANDED)


@pytest.mark.parametrize("former, brought", [([], NEW), ([FORMER], NEW), (["3" * 64, FORMER], "3" * 64), ([], FORMER), ([], "index stays")])
def test_faulty_page_that_nobody_brought_back_is_not_called_repaired(site, former, brought):
    """Defect class: the word of the small task, or any other edition, counts instead of the one that was ordered."""
    site.kept = [{"sha256": digest, "state": "former"} for digest in former]
    site.faults = ["the words are not those that were approved"]
    landed(site)
    site.edition["sha256"] = brought
    site.main.append("d" * 40)
    site.index()
    if brought == "index stays":
        site.trees["d" * 40][proof.SWITCH["bio"].format("example")] = {"published": False}
    elif not former:
        del site.trees["d" * 40][public.INDEX.format(PUBLIC)]
    site.finish()
    site.run()
    assert len(site.published) == 1 and "its earlier state is not on main" in site.entry()["reason"]


@pytest.mark.parametrize("change, words", [({"fingerprint": "sha256-v2-b64:" + "x" * 43}, "not on main as it was made"),
                                           ({"checked_at": "2026-12-01T00:00:00Z"}, "not on main as it was made"),
                                           ({"checked_at": None}, "not on main as it was made"),
                                           ({"url": "https://example.org/bio/other/"}, "not on main as it was made"), ({"page": "bio/other"}, "not on main as it was made"), ({}, "not on main as it was made"), ({"version": "0.9"}, "did not get its number")])
def test_records_that_differ_from_the_look_stop_the_page(site, change, words):
    """Defect class: a page called checked on the word of the task that should have recorded it."""
    landed(site)
    site.record(**change)
    if not change:
        del site.trees["d" * 40][public.CHECKED.format(PUBLIC)]
    site.run()
    assert words in site.entry()["reason"] and site.entry()["state"] == "stopped" and len(site.published) == 1


def test_page_whose_index_is_gone_asks_instead_of_breaking_off(site):
    """Defect class: a record that the small task removed, and an error that nobody is told."""
    landed(site)
    site.record()
    del site.trees["d" * 40][public.INDEX.format(PUBLIC)]
    assert site.run() == [] and "no record of its editions" in site.entry()["reason"] and len(site.questions) == 1


def test_new_edition_after_the_first_release_waits_before_it_is_published(site):
    """Defect class: a draft without a number shown to the public."""
    site.edition["version"] = "draft of 1.1"
    landed(site)
    assert not site.published and "needs its number" in site.entry()["reason"]


@pytest.mark.parametrize("looks, stay, times", [
    ([["a", "b"], ["b"], ["b", "c"]], ["b"], 3), ([["a"], []], [], 2), ([[]], [], 1)])
def test_only_a_fault_that_stays_counts(tmp_path, monkeypatch, looks, stay, times):
    """Defect class: a good page taken back because one picture was slow or an old copy was still served."""
    calls, waits = [], []

    class Built:
        def __enter__(self):
            (tmp_path / "work/tree/site").mkdir(parents=True)
            return tmp_path / "work/tree", tmp_path / "work/dist", {}

        def __exit__(self, *_):
            return None

    def command(args, _cwd, _env):
        if args[0] == "curl":
            args[-2].write_bytes(b"<p>words <a href='https://example.org/audio/one'>")
            return "200"
        if args[0] != "node":
            return json.dumps([FINGERPRINT, "words", "words"])
        calls.append(args[-1])
        return json.dumps([f"{fault} {args[-1]}" for fault in looks[len(calls) - 1]])

    monkeypatch.setattr(work, "built", lambda *_: Built())
    monkeypatch.setattr(work, "_run", command)
    monkeypatch.setattr(public.time, "sleep", waits.append)
    public.look(tmp_path, PUBLIC, LANDED, tmp_path / "live")
    live = json.loads((tmp_path / "live/live.json").read_text())
    assert live["faults"] == [f"{fault} https://learn-ukrainian.github.io/{PUBLIC}/" for fault in stay] and len(calls) == times and len(set(calls)) == times and sum(waits) == sum(public._WAITS[:times])


@pytest.mark.parametrize("answers, faults", [
    (["404", "404", "404"], ["there is no page at its public address (404)"]), (["404", "503", "200"], []), (["503"] * 3, None),
    (["200 bad", "200 bad", "404"], None), (["404", "404", "200 bad"], None), (["200 bad", "503", "200 bad"], None)])
def test_address_that_does_not_serve_the_page(tmp_path, monkeypatch, answers, faults):
    """Defect class: a new address that needs a minute called broken, a missing page left there, or a good one taken back in an outage."""
    @contextlib.contextmanager
    def built(*_):
        (tmp_path / "work/tree/site").mkdir(parents=True)
        yield tmp_path / "work/tree", tmp_path / "work/dist", {}

    left, now = iter(answers), []

    def command(args, *_):
        if args[0] == "curl":
            args[-2].write_bytes(b"<p>")
            now.append(next(left))
            return now[-1].split()[0]
        return "[]" if args[0] == "node" else json.dumps([FINGERPRINT, "words", "others" if "bad" in now[-1] else "words"])

    monkeypatch.setattr(work, "built", built)
    monkeypatch.setattr(work, "_run", command)
    monkeypatch.setattr(public.time, "sleep", lambda _: None)
    if faults is None:
        with pytest.raises(work.BuildError, match="no fault in every look"):
            public.look(tmp_path, PUBLIC, LANDED, tmp_path / "live")
        return
    public.look(tmp_path, PUBLIC, LANDED, tmp_path / "live")
    assert json.loads((tmp_path / "live/live.json").read_text())["faults"] == faults and not list(left)


@pytest.mark.parametrize("online, shown, fault", [
    (b"<p>", "other words", None), (b"<audio src='x'>", "words", "cannot hear"), (b"{&quot;/audio/a.mp3&quot;}", "words", "cannot hear")])
def test_other_words_are_a_fault_and_sounds_are_not_passed_over(tmp_path, monkeypatch, online, shown, fault):
    """Defect class: an old or broken text called checked, or a lesson whose sounds nobody opened."""
    @contextlib.contextmanager
    def built(*_):
        (tmp_path / "work/tree/site").mkdir(parents=True)
        yield tmp_path / "work/tree", tmp_path / "work/dist", {}

    monkeypatch.setattr(work, "built", built)
    monkeypatch.setattr(work, "_run", lambda args, *_: "[]" if args[0] == "node" else
                        args[-2].write_bytes(online) and "200" if args[0] == "curl" else json.dumps([FINGERPRINT, "words", shown]))
    monkeypatch.setattr(public.time, "sleep", lambda _: None)
    if fault:
        with pytest.raises(work.BuildError, match=fault):
            public.look(tmp_path, PUBLIC, LANDED, tmp_path / "live")
        return
    public.look(tmp_path, PUBLIC, LANDED, tmp_path / "live")
    assert json.loads((tmp_path / "live/live.json").read_text())["faults"] == ["the words are not those that were approved"]


def test_change_sentence_cannot_add_a_command(site):
    """Defect class: words from a page's record that the small task runs as a command."""
    text, _ = public.number_order(PUBLIC, {"pr": 7}, {"url": "u", "at": "t", "fingerprint": FINGERPRINT},
                                  {"version": "0.9", "change": "Дім'я; echo gone."}, "page-x")
    released, _ = public.number_order(PUBLIC, {"pr": 7}, {"url": "u", "at": "t", "fingerprint": FINGERPRINT}, {"version": "1.0", "change": "x"}, "page-x")
    assert "--prepare" not in released
    line = next(row for row in text.splitlines() if "--prepare" in row)
    assert subprocess.run(["sh", "-c", f"set -- {line}; printf %s \"$7\""], capture_output=True, text=True, check=True, timeout=10).stdout == "Дім'я; echo gone."


@pytest.mark.parametrize("order", [
    lambda: public.number_order(PUBLIC, {"pr": 7}, {"url": "u", "at": "t", "fingerprint": FINGERPRINT}, {"version": "0.9", "change": "x"}, "page-x"),
    lambda: public.back_order(PUBLIC, {"pr": 7}, ["f"], FORMER, [], "page-x"), lambda: public.back_order(PUBLIC, {"pr": 7}, ["f"], None, [], "page-x")])
def test_commands_of_the_small_task_run_in_a_checkout_without_an_interpreter(tmp_path, order):
    """Defect class: an order that ends at its first command, because only the main checkout has the site's packages."""
    main, checkout = tmp_path / "main", tmp_path / "checkout"
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.org", "-C", str(main)]
    for args in (["git", "init", "-q", str(main)], [*git, "commit", "-q", "--allow-empty", "-m", "x"], [*git, "worktree", "add", "-q", str(checkout)]):
        subprocess.run(args, check=True, capture_output=True, timeout=30)
    (main / ".venv/bin").mkdir(parents=True)
    (main / ".venv/bin/python").write_text("#!/bin/sh\necho \"$2\"\n")
    (main / ".venv/bin/python").chmod(0o755)
    blocks = [part.split("```")[0] for part in order()[0].split("```sh\n")[1:]]
    done = subprocess.run(["sh", "-ec", "".join(blocks)], cwd=checkout, capture_output=True, text=True, check=True, timeout=30)
    assert len(done.stdout.split()) >= 2 and set(done.stdout.split()) <= {"scripts.review.page_versions", "scripts.review.teacher_read"}
