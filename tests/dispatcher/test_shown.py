"""What the owner's app may show of a run (#4063): decided at the start, later only narrowed, never part of the start."""

from __future__ import annotations

import dataclasses
import json
import uuid
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import (
    agy_sandbox,
    cli,
    git,
    host_admission,
    placement,
    queue,
    shown,
    store,
    task_inputs,
    worker,
    write_boundary,
)
from lu_machinery.orchestration import fleet_repos
from tests.dispatcher.test_continue_session import followup, saved_run  # noqa: F401
from tests.dispatcher.test_task_inputs import _clean_caller_env, _write_task
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

MACHINERY = {"repo": "machinery", "repository": "agentic-machinery/machinery"}
OPEN = {**MACHINERY, shown.KEY: shown.TEXT}
NONCE = "a" * 32

pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.mark.parametrize(("repo", "expected"), [
    ("public", "text"), ("kube-dojo", "text"), ("kubedojo-labs", "text"), ("machinery", "text"),
    ("ukrainian-llm-eval", "text"), ("infra-private", "text"),
    ("hramatka", "state"), ("mnq-orb", "state"), ("willow", "state"), ("not-registered", "state"), (None, "state"),
])
def test_each_project_class(repo, expected):
    """Defect class: a private project that nobody listed shows its orders, or a listed project shows none."""
    assert shown.at_start({"repo": repo}) == expected
    assert shown.answer({"repo": repo, shown.KEY: "text"}) == expected


def test_a_project_that_is_private_in_the_registry_needs_no_list_here(monkeypatch):
    """Defect class: a new private project, or a public one made private, shows text until somebody edits a list."""
    repos = fleet_repos.load_fleet_repos()
    repos["machinery"] = dataclasses.replace(repos["machinery"], visibility="private")
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda: repos)
    assert shown.at_start(MACHINERY) == shown.answer(OPEN) == "state"


def test_an_unreadable_registry_shows_no_text(monkeypatch):
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", Mock(side_effect=fleet_repos.FleetRepoError("unreadable")))
    assert shown.at_start(MACHINERY) == shown.answer(OPEN) == "state"


@pytest.mark.parametrize("change", [
    {shown.KEY: None}, {shown.KEY: "state"}, {shown.KEY: "all"}, {shown.KEY: ["text"]},
    {"data_class": "private-code"}, {"data_class": "private-input"}, {"data_class": 1},
    {"data_class": "public-code", "options": {"data_class": "public-docs"}},
    {"options": {"data_class": "private-docs"}}, {"ticket": "learn-ukrainian/hramatka#1"},
], ids=str)
def test_the_reader_shows_only_what_was_allowed(change):
    """Defect class: an old, unknown, contradicting or later narrowed record is read as text."""
    assert shown.answer({**OPEN, "ticket": "agentic-machinery/machinery#1", "data_class": "public-code"}) == "text"
    assert shown.answer({**OPEN, **change}) == "state"


@pytest.fixture
def start(tmp_path, monkeypatch, hermetic_monitor):
    """Start one read-only worker through the ordinary command and give what the launch got."""
    tasks = tmp_path / "tasks"
    (tmp_path / "checkout").mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv(placement.SETTINGS_ENV, raising=False)  # this host's servers are no part of the test
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    repos = fleet_repos.load_fleet_repos()

    def resolve(key=None):
        row = repos[key or "public"]
        return tmp_path / "checkout", {"key": row.key, "github": row.github, "visibility": row.authorized_visibility}

    monkeypatch.setattr(git, "resolve_repo", resolve)
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_kw: (tmp_path / "wt", "codex/run", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda: None)
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(cli.providers, "read_only_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.checks, "check_model_admission", lambda *_a, **_kw: None)
    launched = []

    def launch(spec, record, prompt, timeout):
        launched.append((spec, record, prompt, timeout))
        store.create(record, prompt)

    monkeypatch.setattr(worker, "start", launch)

    def run(*flags, repo="machinery", task="run", agent="codex", model=None, code=0):
        launched.clear()
        assert cli.main(["dispatch", "--agent", agent, "--model", model or current_sol(), "--repo", repo, "--task-id", task,
                         "--mode", "read-only", "--prompt", "Look at this.", *flags]) == code
        return launched[0] if launched else None

    run.tasks = tasks
    return run


def _source(tasks, **extra):
    _write_task(tasks, "source", run_nonce=NONCE, extra={**OPEN, **extra})
    return "--input-from-task", f"source:{NONCE}"


def test_a_run_of_a_public_project_and_its_public_input_show_text(start):
    """Defect class: a rule is so strict that nothing can be read."""
    assert start(*_source(start.tasks))[1][shown.KEY] == "text"
    assert shown.answer(store.read("run")) == "text"


@pytest.mark.parametrize("way", [
    "asked", "private project", "card of a private project", "two cards", "private input", "input of a run that was state",
    "input of a run without the field", "file laid in by hand",
])
def test_each_way_a_start_becomes_state(start, way):
    flags, repo = (), "machinery"
    if way == "asked":
        flags = "--app-shows", "state"
    elif way == "private project":
        repo = "willow"
    elif way == "card of a private project":
        flags = "--prompt", "Card: learn-ukrainian/hramatka#1\n\nLook at this."
    elif way == "two cards":  # the dispatcher cannot tell which one counts
        flags = "--prompt", "Card: agentic-machinery/machinery#1\nCard: agentic-machinery/machinery#2\n\nLook at this."
    elif way == "private input":
        flags = _source(start.tasks, repo="infra-private", repository="agentic-machinery/machinery-infra")
    elif way == "input of a run that was state":
        flags = _source(start.tasks, **{shown.KEY: "state"})
    elif way == "input of a run without the field":
        flags = _source(start.tasks, **{shown.KEY: None})
    else:
        (start.tasks / "run.inputs").mkdir(parents=True)
        (start.tasks / "run.inputs" / "notes.txt").write_text("unknown", encoding="utf-8")
    assert start(*flags, repo=repo)[1][shown.KEY] == "state"


PRIVATE_CARD, PUBLIC_CARD = "learn-ukrainian/hramatka#1", "agentic-machinery/machinery#1"


@pytest.mark.parametrize(("flag", "order", "authors", "expected"), [
    (PUBLIC_CARD, PUBLIC_CARD, PUBLIC_CARD, "text"), (None, PRIVATE_CARD, "none", "state"),
    (None, PRIVATE_CARD, PUBLIC_CARD, "state"), (PUBLIC_CARD, PRIVATE_CARD, PUBLIC_CARD, "state"),
    (PRIVATE_CARD, PUBLIC_CARD, PUBLIC_CARD, "state"), (None, PUBLIC_CARD, PRIVATE_CARD, "state"),
    (None, PUBLIC_CARD, None, "state"), (None, PUBLIC_CARD, "two cards", "state"),
])
def test_a_review_needs_every_card_to_allow_text(start, monkeypatch, flag, order, authors, expected):
    """Defect class: one card takes the place of a private or unreadable one, and the review shows its text."""
    _write_task(start.tasks, "author", run_nonce=NONCE, extra={**OPEN, "ticket": authors})
    monkeypatch.setattr(cli.checks, "check_branch_author_families", lambda *_a, **_kw: "author")
    monkeypatch.setattr(git, "review_branch_start", lambda *_a, **_kw: "a" * 40)
    monkeypatch.setattr(cli.checks, "check_task_card", lambda *_a, **_kw: {})  # it would ask GitHub
    record = start("--branch", "claude/change", "--review-mode", "cross_family", "--review-author-model", "claude-opus-5-6",
                   "--prompt", f"Card: {order}\n\nReview this change.", *(("--task-card", flag) if flag else ()))[1]
    if authors == PUBLIC_CARD:  # the record itself says nothing of a private card
        assert record["ticket"] == authors
    assert record[shown.KEY] == shown.answer(record) == expected


def test_a_dry_run_says_what_the_start_would_record(start, capsys):
    """Defect class: the preview promises text for a run that the start then closes."""
    private = _source(start.tasks, repo="infra-private", repository="agentic-machinery/machinery-infra")
    for flags, expected in ((), "text"), (private, "state"):
        capsys.readouterr()
        assert start("--dry-run", *flags) is None
        assert json.loads(capsys.readouterr().out)[shown.KEY] == expected


def test_a_private_data_class_and_a_bound_host_file_are_state(tmp_path):
    """Savant and AGY alone take these, so the decision is asked directly."""
    assert shown.at_start({**MACHINERY, "options": {"data_class": "public-code"}}) == "text"
    assert shown.at_start({**MACHINERY, "options": {"data_class": "private-code"}}) == "state"
    assert shown.unknown_inputs({"inputs": "[]"}, tmp_path / "none")
    assert not shown.unknown_inputs({}, tmp_path / "none")


@pytest.mark.parametrize(("before", "expected"), [("text", "text"), ("state", "state"), (None, "state")])
def test_a_continued_run_shows_no_more_than_the_run_before(before, expected):
    record = {**MACHINERY, **({shown.KEY: before} if before else {})}
    assert shown.at_start(MACHINERY, continues=record) == expected


def test_a_source_that_the_other_server_never_gets_closes_nothing(start):
    """Defect class: a refused private source leaves the target without text, although nothing was sent."""
    start()
    store.replace({**store.read("run"), "status": "running", "server": "peer", "placement": {"server": "peer"}},
                  store.record_path("run"))
    _source(start.tasks, repo="willow", repository="krisztiankoos/willow")
    with pytest.raises(ValueError, match="private_source_unsupported"):
        task_inputs.stage_result("source", NONCE, "run", env={"SESSION_SEAT": "cto"})
    assert store.read("run")[shown.KEY] == "text"


def test_the_wish_for_state_is_no_part_of_the_job_or_of_an_advisory_digest(start, monkeypatch):
    """Defect class: a repeat with the flag counts as another job, or an approved envelope no longer fits it."""
    seen = []
    real = cli.checks.check_helper_admission
    monkeypatch.setattr(cli.checks, "check_helper_admission", lambda args, model, repo, tree, sha, prompt: (
        seen.append((queue.job_key(args, "codex", "machinery", "b"), cli.checks.advisory_binding(args, prompt)[2])),
        real(args, model, repo, tree, sha, prompt))[1])
    start("--dry-run")
    start("--dry-run", "--app-shows", "state")
    assert len(seen) == 2 and seen[0] == seen[1]


def test_no_starter_can_ask_for_more(start, capsys):
    with pytest.raises(SystemExit):
        start("--app-shows", "text", repo="willow")
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("source", [
    {"repo": "infra-private", "repository": "agentic-machinery/machinery-infra"}, {shown.KEY: "state"},
], ids=["private project", "state"])
def test_an_input_during_the_run_closes_it_for_good(start, capsys, source):
    """Defect class: a private result arrives, or the supervisor writes its older copy back, and the text stays open."""
    start()
    record = store.read("run")
    store.replace({**record, "status": "running"}, store.record_path("run"))
    supervisor = store.read("run")
    assert supervisor[shown.KEY] == "text"
    _source(start.tasks, **source)
    (start.tasks / "run.inputs").mkdir(exist_ok=True)
    assert cli.main(["stage-result", "source", "--run-nonce", NONCE, "--to", "run"]) == 0, capsys.readouterr().err
    assert store.read("run")[shown.KEY] == "state"
    for copy in (supervisor, {key: value for key, value in supervisor.items() if key != shown.KEY}):
        store.replace(dict(copy), store.record_path("run"))
        assert store.read("run")[shown.KEY] == "state"


def test_a_run_on_the_other_server_is_closed_before_the_file_leaves(start, monkeypatch):
    """Defect class: the answer of the other server is lost after it wrote the file, and the text stays open."""
    start()
    store.replace({**store.read("run"), "status": "running"}, store.record_path("run"))
    _source(start.tasks, **{shown.KEY: "state"})
    monkeypatch.setattr(placement, "is_local_task", lambda _record: False)

    def lost(*_args):
        assert store.read("run")[shown.KEY] == "state"
        raise ValueError("no answer")

    monkeypatch.setattr(task_inputs, "_stage_on_peer", lost)
    with pytest.raises(ValueError, match="no answer"):
        task_inputs.stage_result("source", NONCE, "run", env={"SESSION_SEAT": "cto"})


_ORDERS = {
    "public": {}, "private project": {"repo": "infra-private"},
    "refused": {"repo": "willow", "agent": "opencode", "model": "deepseek-v4.1-flash", "code": 2},
}


@pytest.mark.parametrize("order", _ORDERS.values(), ids=_ORDERS)
def test_the_answer_changes_nothing_else_about_a_start(start, monkeypatch, capsys, order):
    """Defect class: the answer reaches admission, route, model, sandbox or the upload for the other server."""
    volatile = {"started_at", "requested_at", "admitted_at", "run_nonce", "trace_id", "span_id", "admission", "pool_shadow",
                "admission_hold", "job_shadow", "start_time", "start_page_sha256", "options", shown.KEY}
    monkeypatch.setattr(write_boundary, "github_networks", lambda: ("192.0.2.0/24",))
    seen = []
    for number, (answer, flags) in enumerate([("text", ()), ("state", ()), ("state", ("--app-shows", "state"))]):
        monkeypatch.setattr(shown, "at_start", lambda *_a, _answer=answer, **_kw: _answer)
        got = start(*flags, task=f"run-{number}", **order)
        said = capsys.readouterr().err
        if got is None:
            assert "private input is not permitted" in said
            seen.append(said.replace(f"run-{number}", "run"))
            continue
        spec, record, prompt, timeout = got
        assert record[shown.KEY] == answer
        wire = json.loads(placement.pack_launch(spec, record, {}, 1 << 20)["spec"])
        parts = [dataclasses.asdict(spec), spec.options, record, wire, wire["options"]]
        plain = json.dumps([
            *({name: value for name, value in part.items() if name not in volatile} for part in parts),
            prompt.decode(), timeout,
        ], default=str, sort_keys=True)
        seen.append(plain.replace(f"run-{number}", "run"))
    assert seen[0] and seen[0] == seen[1] == seen[2]


@pytest.mark.parametrize(("before", "expected"), [("text", "text"), ("state", "state"), (None, "state")])
def test_a_follow_up_start_reads_the_run_that_it_continues(start, monkeypatch, before, expected):
    """Defect class: the start forgets the earlier run, and a follow-up on a closed run shows text."""
    start(task="first")
    first = store.read("first")
    first.pop(shown.KEY)
    first.update({"server": "main", "owned_paths": [], **({shown.KEY: before} if before else {})})
    store.record_path("first").write_text(json.dumps(first), encoding="utf-8")
    raw = json.dumps(dict(task_id="first", run_nonce=first["run_nonce"], provider="codex", account="sub", id=str(uuid.uuid4()),
                          kind="kept", location="0" * 64))
    dispatch = cli._dispatch

    def continued(args, *rest, **kwargs):
        args.continuation = raw
        return dispatch(args, *rest, **kwargs)

    monkeypatch.setattr(cli, "_dispatch", continued)
    record = start("--codex-account", "sub", "--account-reason", "continued session", "--server", "main")[1]
    assert record["continued_from"]["task_id"] == "first"
    assert record[shown.KEY] == expected


@pytest.mark.parametrize("relayed", [False, True])
def test_a_follow_up_can_ask_for_state(followup, monkeypatch, relayed):  # noqa: F811
    """Defect class: a private question to a run that showed text cannot be closed, or the relay loses the wish."""
    from lu_machinery.dispatcher import session_continue
    from lu_machinery.fleet_comms import peer_relay

    home, _ = followup.prepare()
    monkeypatch.setattr(session_continue, "account_home", lambda *_a: home)
    started = []
    monkeypatch.setattr(cli, "_dispatch", lambda args: started.append(getattr(args, "app_shows", None)) or 0)
    command = [*followup.command, "--app-shows", "state"]
    if relayed:
        parent = {"task_id": "turn-1", "run_nonce": "f" * 32}
        followup.record.update(parent_task_id="turn-1", parent_run_nonce=parent["run_nonce"])
        followup.path.write_text(json.dumps(followup.record), encoding="utf-8")
        request = {"task": "turn-1", "nonce": parent["run_nonce"], "verb": "turn-dispatch", "continue_task": "audit",
                   "idempotency_key": "send", "app_shows": "state"}
        with pytest.raises(peer_relay.Refused):
            peer_relay.parse_request(json.dumps({**request, "app_shows": "text"}))
        peer_relay.parse_request(json.dumps(request))
        monkeypatch.setattr(peer_relay, "_local_agy_turn", lambda *_a: parent)
        sent = []
        monkeypatch.setattr(peer_relay, "_start_relayed_child", lambda *a, **kw: sent.append((a, kw)) or 0)
        peer_relay._coordinator_turn_dispatch(None, request, "hello")
        [(args, options)] = sent
        command = options["argv_for"](args[4])
        assert options["asks_state"]
    assert cli.main(command) == 0
    assert started == ["state"]
