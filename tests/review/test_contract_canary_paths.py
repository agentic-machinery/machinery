"""Contract gates recognize changes to the machinery package's review contract files."""



import hashlib
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.review import contract_canary as canary
from lu_machinery.review.contract_canary import CONTRACT_PATHS, touches_contract
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots

CURRENT_SOL = current_sol()

GIB = 2**30

def test_contract_paths_match_product_layout() -> None:
    """Use the root runtime lock and the machinery modules, excluding retired product copies."""
    package_paths = [path for path in CONTRACT_PATHS if path.startswith("lu_machinery/")]
    assert set(CONTRACT_PATHS) - set(package_paths) == {"uv.lock"}
    for path in package_paths:
        assert touches_contract([path])
        assert not touches_contract([path.replace("lu_machinery/", "scripts/", 1)])
    assert not touches_contract(["schemas/code-review-findings.v1.schema.json"])
    assert not touches_contract(["lu_machinery/unrelated.py"])
    assert touches_contract(["uv.lock"])
    assert not touches_contract([".dagger/uv.lock"])


CONTRACT_FILE = "lu_machinery/review/review_contract.py"


RECEIPT = json.dumps({
    "schema_version": "code-review-findings.v1",
    "overall": {"correctness": "correct", "explanation": "No defects.", "confidence": 0.9, "review_complete": True},
    "findings": [],
})


MODELS = {
    "agy": "gemini-4-neon-high",
    "claude": "claude-opus-5-6",
    "codex": "gpt-6.3-astra",
    "grok": "grok-4.7",
    "muse": "muse-wonder-full-1.0",
}


GROK_BUILD = {"channel": "native", "version": "1.0.104", "banner": "grok 1.0.104 (c886b8920efa) [stable]",
              "sha256": "a" * 64, "requested_model": "grok-4.7", "effort": "high", "effort_source": "requested"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=sanitized_git_env(), timeout=10
    ).stdout.strip()


TASKS: dict[str, tuple[dict, str]] = {}


REAL_LOAD_TASK = canary._load_task


@pytest.fixture()
def tasks(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[dict, str]]:
    """The settled task records receipts name, in place of the dispatcher store."""
    TASKS.clear()

    def load(task_id: str) -> tuple[dict, str]:
        if task_id not in TASKS:
            raise ValueError("task not found")
        return TASKS[task_id]

    monkeypatch.setattr(canary, "_load_task", load)
    return TASKS


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    (root / "lu_machinery/review").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "trunk")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / CONTRACT_FILE).write_text("CONTRACT = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root, _git(root, "rev-parse", "HEAD")


def task(route: str, head: str, **changes: object) -> dict:
    record = {
        "task_id": f"contract-canary-1-{route}",
        "status": "done",
        "server": "main",
        "mode": "read-only",
        "require_review_verdict": True,
        "schema_version": 2,
        "review_profile": "code",
        "head_sha": head,
        "worktree_start_sha": head,
        "review_branch": None,
        "pr": None,
        "agent": route,
        "model": MODELS[route],
        "dispatcher_code": {"root": "/candidate", "head": head, "clean": True, "read_only": True},
        "dispatcher_code_start": {"root": "/candidate", "head": head, "clean": True, "read_only": True},
        "result_sha256": hashlib.sha256(RECEIPT.encode()).hexdigest(),
    }
    # The providers that attest the model from their own stream, as the live records show.
    if route == "grok":
        record.update(resolved_model="grok-4.7-build", resolved_model_known=True,
                      resolved_model_source="grok-model-usage", write_boundary={"status": "ran", "cli_build": dict(
                          GROK_BUILD, entry_point="/home/u/.local/lib/node_modules/@xai-official/grok/bin/grok-native",
                          stable=True)})
    elif route == "agy":
        record.update(resolved_model=MODELS["agy"], resolved_model_known=True, resolved_model_source="agy-stream-json")
    elif route == "codex":
        record.setdefault("effort", "medium")
    record.update(changes)
    return record


def write_all(root: Path, head: str) -> None:
    for route in canary.required_routes():
        record = task(route, head)
        TASKS[record["task_id"]] = (record, RECEIPT)
        receipt = canary.build_receipt(record, RECEIPT, head=head)
        path = canary.receipt_root(root) / head / f"{route}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt), encoding="utf-8")


@pytest.mark.usefixtures('configured_roots', 'tasks')
@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"head_sha": "f" * 40}, "did not review the PR head"),
        ({"worktree_start_sha": "f" * 40}, "did not review the PR head"),
        ({"review_branch": "claude/x"}, "branch- or PR-pinned"),
        ({"pr": 1}, "branch- or PR-pinned"),
        ({"status": "failed"}, "did not settle done"),
        ({"review_profile": "ukrainian"}, "did not settle through the receipt gate"),
        ({"review_attempt": "/manifest.json"}, "did not settle through the receipt gate"),
        ({"dispatcher_code": {"head": "f" * 40, "clean": True}}, "candidate's clean dispatcher"),
        ({"dispatcher_code": None}, "candidate's clean dispatcher"),
        ({"agent": "kimi"}, "not a required reviewer route"),
        ({"model": "claude-fable-5-1"}, "not a formal reviewer"),
        ({"language_lane": True}, "did not settle through the receipt gate"),
        ({"dispatcher_code_start": {"root": "/other", "head": "f" * 40, "clean": True}}, "candidate's clean dispatcher"),
        ({"dispatcher_code_start": None}, "candidate's clean dispatcher"),
        ({"result_sha256": "0" * 64}, "does not match"),
    ],
)
def test_record_refuses_a_task_that_is_not_canary_evidence(repo, changes: dict, why: str) -> None:
    _, head = repo
    with pytest.raises(canary.CanaryError, match=why):
        canary.build_receipt(task("claude", head, **changes), RECEIPT, head=head)


@pytest.mark.usefixtures('configured_roots', 'tasks', 'grok_review_on')
@pytest.mark.parametrize(
    ("route", "changes"),
    [
        ("grok", {"resolved_model": "grok-4.7"}),  # the requested selector, not the runtime report
        ("grok", {"resolved_model_known": False}),
        ("grok", {"resolved_model_source": "cursor-stream-json"}),
        ("agy", {"resolved_model": "gemini-4-hydrogen-medium"}),
        ("agy", {"resolved_model_known": False}),
    ],
)
def test_record_refuses_a_route_whose_attested_model_is_not_formal(repo, route: str, changes: dict) -> None:
    _, head = repo
    canary.build_receipt(task(route, head), RECEIPT, head=head)  # the attested formal model passes
    with pytest.raises(canary.CanaryError, match="did not attest a formal reviewer"):
        canary.build_receipt(task(route, head, **changes), RECEIPT, head=head)


@pytest.mark.usefixtures('configured_roots', 'tasks', 'grok_review_on')
@pytest.mark.parametrize("build", [
    None, {}, {"stable": True}, {**GROK_BUILD, "stable": False}, {**GROK_BUILD, "sha256": ""},
    {**GROK_BUILD, "stable": "true"}, {**GROK_BUILD, "effort": "", "stable": True},
    {key: value for key, value in GROK_BUILD.items() if key != "effort_source"} | {"stable": True},
])
def test_a_grok_receipt_names_the_build_and_the_requested_effort_that_ran(repo, build) -> None:
    """Defect class (#1777, #2133): a native Grok canary receipt cannot say which grok build ran, or at which
    requested effort, so a pass stands in for another build, a build that changed mid-run, or another effort."""
    _, head = repo
    receipt = canary.build_receipt(task("grok", head), RECEIPT, head=head)
    assert receipt["cli_build"] == GROK_BUILD  # build, bytes and requested effort; never the host path
    with pytest.raises(canary.CanaryError, match="did not record the grok CLI build"):
        canary.build_receipt(task("grok", head, write_boundary={"cli_build": build}), RECEIPT, head=head)
    # A recorded build at another effort, or an effort claimed as runtime-reported, is no review-effort evidence.
    for other in ({"effort": "medium"}, {"effort": "low"}, {"effort_source": "runtime"}):
        wrong = {**GROK_BUILD, **other, "stable": True}
        with pytest.raises(canary.CanaryError, match="did not run grok at the requested review effort high"):
            canary.build_receipt(task("grok", head, write_boundary={"cli_build": wrong}), RECEIPT, head=head)


@pytest.mark.usefixtures('configured_roots', 'tasks', 'grok_review_off')
def test_a_switched_off_grok_route_is_neither_required_nor_canary_evidence(repo) -> None:
    """Defect class (#2133): Grok's formal review switch is off, yet the canary requires or records a grok
    route, or Cursor still counts as the xAI reviewer route."""
    _, head = repo
    assert "grok" not in canary.required_routes() and "cursor" not in canary.required_routes()
    with pytest.raises(canary.CanaryError, match="route 'grok' is not a required reviewer route"):
        canary.build_receipt(task("grok", head), RECEIPT, head=head)


def test_the_canary_plan_follows_the_grok_switch(runner_roots, monkeypatch, capsys, request):
    """Defect class (#2133, C-10094): the catalog's formal reviewer routes and the canary plan (which the release
    cut's allowance preflight reads) disagree, and a run scores green on a route set that is not the reviewer set."""
    assert set(canary._RUN_MODELS) == set(canary.required_routes()) == {"agy", "claude", "codex"}
    request.getfixturevalue("grok_review_on")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-585")
    monkeypatch.setattr(canary, "_invoke", lambda *a, **kw: pytest.fail("a refused run executed a command"))
    assert "grok" in canary.required_routes() and "grok" not in canary._RUN_MODELS
    assert canary.main(["run", "--head", "a" * 40, "--dry-run"]) == 2
    assert "required routes changed" in capsys.readouterr().err


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_a_verdict_line_is_not_a_canonical_receipt(repo) -> None:
    _, head = repo
    text = "VERDICT: APPROVE\n"
    record = task("claude", head, result_sha256=hashlib.sha256(text.encode()).hexdigest())
    with pytest.raises(canary.CanaryError, match="canonical receipt"):
        canary.build_receipt(record, text, head=head)


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_receipts_bound_to_another_route_or_head_refuse(repo) -> None:
    root, head = repo
    write_all(root, head)
    path = canary.receipt_root(root) / head / "agy.json"
    receipt = json.loads(path.read_text())
    path.write_text(json.dumps({**receipt, "dispatcher_head": "0" * 40}))
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: receipt for agy does not match its task"
    path.write_text("[" * 100_000 + "]" * 100_000)  # too deeply nested to decode: refuse, never crash
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: receipt for agy"
    path.write_text(json.dumps({**receipt, "route": "codex"}))
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: receipt for agy"
    path.write_text(json.dumps({**receipt, "eligible_as_review": True}))
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: receipt for agy"
    # The same receipts do not carry to a new head.
    (root / CONTRACT_FILE).write_text("CONTRACT = 2\n", encoding="utf-8")
    _git(root, "commit", "-qam", "change")
    assert canary.refusal([CONTRACT_FILE], _git(root, "rev-parse", "HEAD"), root).startswith("missing: ")


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_a_receipt_must_still_match_its_settled_task(repo, tasks) -> None:
    """A peer can run different code even when the main dispatcher attests the candidate head."""
    root, head = repo
    write_all(root, head)
    record, _ = tasks.pop("contract-canary-1-codex")
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: task behind the receipt for codex"
    tasks["contract-canary-1-codex"] = ({**record, "status": "failed"}, RECEIPT)
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: task behind the receipt for codex"
    for placed in (
        {**record, "server": "peer", "placement": {"server": "peer"}},
        {**record, "placement": {"server": "peer"}},
        {**record, "server": "peer"},
        {key: value for key, value in record.items() if key != "server"},
    ):
        tasks["contract-canary-1-codex"] = (placed, RECEIPT)
        with pytest.raises(canary.CanaryError, match="main server"):
            canary.build_receipt(placed, RECEIPT, head=head)
        assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: task behind the receipt for codex"
    tasks["contract-canary-1-codex"] = ({**record, "placement": {"server": "main"}}, RECEIPT)
    assert canary.refusal([CONTRACT_FILE], head, root) is None
    tasks["contract-canary-1-codex"] = (record, RECEIPT)
    path = canary.receipt_root(root) / head / "codex.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "model": "gpt-6-astra"}))
    assert canary.refusal([CONTRACT_FILE], head, root) == "unverifiable: receipt for codex does not match its task"


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_a_reply_with_carriage_returns_keeps_its_byte_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The dispatcher digests the result file's bytes; reading it must not translate newlines.
    from lu_machinery.dispatcher import store

    reply = RECEIPT.replace(",", ",\r\n")
    result = tmp_path / "t.result"
    result.write_bytes(reply.encode())
    head = "c" * 40
    record = task("claude", head, result_file=str(result), result_sha256=hashlib.sha256(result.read_bytes()).hexdigest())
    monkeypatch.setattr(store, "read", lambda task_id: record)
    _, text = REAL_LOAD_TASK("t")
    assert canary.build_receipt(record, text, head=head)["result_sha256"] == record["result_sha256"]


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_the_gate_trusts_the_candidate_settlement_not_mains_contract(repo, tasks) -> None:
    # A breaking contract change: main's parser would refuse the reply the candidate settled done.
    root, head = repo
    write_all(root, head)
    reply = json.dumps({"schema_version": "code-review-findings.v2", "verdict": "approve"})
    record, _ = tasks["contract-canary-1-codex"]
    tasks["contract-canary-1-codex"] = ({**record, "result_sha256": hashlib.sha256(reply.encode()).hexdigest()}, reply)
    path = canary.receipt_root(root) / head / "codex.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "result_sha256": tasks["contract-canary-1-codex"][0]["result_sha256"]}))
    assert canary.refusal([CONTRACT_FILE], head, root) is None
    with pytest.raises(canary.CanaryError, match="canonical receipt"):
        canary.build_receipt(tasks["contract-canary-1-codex"][0], reply, head=head)


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_the_gate_itself_is_a_contract_path() -> None:
    assert canary.touches_contract(["lu_machinery/review/contract_canary.py"])


@pytest.mark.usefixtures('configured_roots', 'tasks')
def test_a_change_outside_the_contract_needs_no_canary(repo) -> None:
    root, _ = repo
    # No git read at all: an unknown head does not matter outside the contract.
    assert canary.refusal(["scripts/example.py", "docs/review-protocol.md"], "not-a-sha", root) is None


@pytest.fixture
def runner_roots(tmp_path, configured_roots, monkeypatch):
    """A host context with all external orchestration replaced by an argv fake."""
    import sys

    from lu_machinery import host_context
    from lu_machinery.dispatcher import git as dispatch_git

    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "missing-host.v1.json")
    monkeypatch.delenv(host_context.CONTEXT_ENV, raising=False)
    monkeypatch.delenv("LU_CONFIG_DIR", raising=False)
    source = tmp_path / "registered-source"
    source.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(dispatch_git, "resolve_repo", lambda key: (
        source, {"github": "example/machinery", "key": key},
    ))
    # The runner reads the row's active slug: the test owns its transferred row and its host selector
    # (CI hosts have none), which keeps the baked slug active.
    from lu_machinery.common import git_credentials
    from lu_machinery.orchestration import fleet_repos

    row = fleet_repos.FleetRepo("machinery", "example/machinery", "machinery", "public-machinery", repository_id=1,
                                visibility="public", alternate_github="example-moved/machinery")
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *_args, **_kwargs: {"machinery": row})
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_kwargs: git_credentials.SelectorState(
        {"machinery": "example/machinery"}, "d" * 64))
    monkeypatch.delenv("LU_PRIMARY_REPO_ROOT", raising=False)
    monkeypatch.delenv("LU_PYTHON", raising=False)
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    # The space check reads the default refuse level and a roomy disk, never the host's.
    monkeypatch.setenv("DISPATCH_ADMISSION_ENV_FILE", "")
    monkeypatch.delenv("DISPATCH_DISK_REFUSE_USED_PERCENT", raising=False)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(used=GIB, free=1000 * GIB))
    (tmp_path / "wheelhouse").mkdir()
    monkeypatch.setenv(canary.WHEELHOUSE_ENV, str(tmp_path / "wheelhouse"))
    return home


def fake_setup(argv, cwd) -> None:
    """The files the setup commands leave that the runner reads or removes."""
    if argv[:2] == ["git", "init"]:
        Path(argv[-1]).mkdir()
    if argv[0] == "mksquashfs":
        Path(argv[2]).write_bytes(b"candidate image")
    if argv[0] == "snapfuse":
        # Only the image may remain: the checkout is gone before anything runs from the mount.
        assert not (cwd / "source").exists()


def test_runner_dry_run_never_mounts_dispatches_or_writes(runner_roots, monkeypatch, capsys):
    """Defect class: scoring candidate routes with an installed gate that rejects new models."""
    import sys

    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-585")
    monkeypatch.setattr(canary, "_invoke", lambda *a, **kw: pytest.fail("dry-run executed a command"))
    assert canary.main(["run", "--head", "a" * 40, "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "no live proof" in output
    assert "mksquashfs" in output and "snapfuse" in output and "fusermount" in output
    # Only the candidate commit is fetched, and its checkout goes before the mount is used.
    assert "git clone" not in output and "fetch --quiet --no-tags --depth 1 " in output
    assert output.index("mksquashfs") < output.index("/source (the image holds") < output.index("snapfuse")
    assert "dispatch admission's disk refuse level" in output
    assert "--no-emit-project --no-default-groups --all-extras --no-extra test" in output
    # lu-machinery is on no package index: the host wheelhouse supplies it, the lock's hashes pick the bytes.
    assert f"--require-hashes --only-binary=:all: --find-links {runner_roots.parent / 'wheelhouse'} -r " in output
    assert "--codex-account b-sub" in output and "--claude-account b" in output
    # Only the Codex unit drops an inherited Codex home or key.
    for line in output.splitlines():
        if line.startswith("systemd-run "):
            unit_args = shlex.split(line.partition(" -I -B -c ")[0])
            unset = next(arg.removeprefix("--property=UnsetEnvironment=").split()
                         for arg in unit_args
                         if arg.startswith("--property=UnsetEnvironment="))
            codex_unit = any(arg.startswith("--unit=") and arg.endswith("-codex") for arg in unit_args)
            assert ("CODEX_HOME" in unset) == codex_unit
    assert "--require-hashes" in output and "contract-canary.pth" in output
    assert "--pinned-head " + "a" * 40 in output
    assert "check --head " + "a" * 40 in output
    candidate = runner_roots / ".lu-contract-canary-DRY-RUN/consumer/bin/python"
    assert f"{candidate} -I -B -m lu_machinery.review.contract_canary check" in output
    assert f"{sys.executable} -I -B -m lu_machinery.review.contract_canary check" not in output
    assert output.count("systemd-run --user") == len(canary.required_routes()) == 3
    assert "--agent grok" not in output and "--agent cursor" not in output
    assert list(runner_roots.iterdir()) == []
    assert canary.main(["run", "--head", "a" * 40]) == 2
    assert "outside a dispatched worker" in capsys.readouterr().err
    monkeypatch.setenv(canary.WHEELHOUSE_ENV, "relative/wheelhouse")
    assert canary.main(["run", "--head", "a" * 40, "--dry-run"]) == 2
    assert "must be the absolute path of an existing wheelhouse" in capsys.readouterr().err
    monkeypatch.delenv(canary.WHEELHOUSE_ENV)
    assert canary.main(["run", "--head", "a" * 40, "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "--only-binary=:all: -r " in output and f"{canary.WHEELHOUSE_ENV} is unset" in output
    # A product head's dispatcher would be the installed wheel, which nothing can attest.
    assert canary.main(["run", "--repo", "public", "--head", "a" * 40, "--dry-run"]) == 2
    assert "only machinery heads can be canaried" in capsys.readouterr().err
    assert list(runner_roots.iterdir()) == []


def test_canary_plan_never_borrows_a_code_profile_from_a_different_account(monkeypatch):
    """The actual canary pins must be admitted by the same seat check as live code reviews."""
    from lu_machinery.dispatcher.checks import check_model_admission

    monkeypatch.delenv("LU_CONFIG_DIR", raising=False)
    for route, (model, flags) in canary.configured_canary_plan(canary._RUN_MODELS, env={}).items():
        options = {key[2:].replace("-", "_"): value for key, value in flags.items()}
        check_model_admission(route, model, "read-only", {**options, "review_profile": "code"}, b"Review")


def test_canary_dry_run_and_config_cli_follow_account_override(runner_roots, tmp_path, monkeypatch, capsys):
    """Defect class: the config CLI sees a changed account while the canary still plans an old account."""
    from lu_machinery.config_layer import cli

    directory = tmp_path / "overrides"
    directory.mkdir()
    override = directory / "contract_canary_accounts.yaml"
    monkeypatch.setenv("LU_CONFIG_DIR", str(directory))
    monkeypatch.setattr(canary, "_invoke", lambda *a, **kw: pytest.fail("dry-run executed a command"))

    override.write_text("codex: sub\nclaude: a\n", encoding="utf-8")
    assert cli.main(["show", override.name, "--key", "codex"]) == 0
    assert 'codex = "sub"  [override:contract_canary_accounts.yaml]' in capsys.readouterr().out
    args = ["run", "--head", "a" * 40, "--dry-run"]
    assert canary.main(args) == 0
    output = capsys.readouterr().out
    assert "--codex-account sub" in output and "--claude-account a" in output
    assert "--agent agy --model gemini-4-neon-high --agy-account b --effort high" in output

    override.write_text("codex: b-api\n", encoding="utf-8")
    assert cli.main(["check", override.name]) == 1
    assert "[codex]" in capsys.readouterr().err
    assert canary.main(args) == 2
    assert "[codex]" in capsys.readouterr().err

    override.unlink()
    assert cli.main(["show", override.name, "--key", "codex"]) == 0
    assert 'codex = "b-sub"  [packaged]' in capsys.readouterr().out
    assert canary.main(args) == 0
    output = capsys.readouterr().out
    assert "--codex-account b-sub" in output and "--claude-account b" in output
    assert list(runner_roots.iterdir()) == []


@pytest.mark.parametrize("failure", [
    None, "route", "check", "mount", "unmount", "unmount-noop", "interrupt", "unit-lost", "client-interrupt", "submit-interrupt",
])
def test_runner_failures_cannot_score_green_or_delete_a_live_mount(
    runner_roots, monkeypatch, capsys, failure,
):
    """Route/check failure fails closed; setup and cleanup errors preserve a mounted tree; a route that stops the
    collection early does not drop the other units' admission refusals from the log."""
    commands = []
    mounted = False

    def invoke(argv, *, cwd, env, check=True):
        nonlocal mounted
        commands.append(argv)
        assert "PYTHONPATH" not in env
        code, output = 0, ""
        fake_setup(argv, cwd)
        if argv[0] == "snapfuse":
            mounted = True
            if failure == "mount":
                raise canary.CanaryError("mount failed after becoming visible")
        if argv[0] == "systemd-run":
            assert mounted
            route = argv[argv.index("--agent") + 1]
            assert argv[argv.index("--mode") + 1] == "read-only"
            assert "--pr" not in argv and "--branch" not in argv
            assert argv[argv.index("--task-id") + 1][0].isalnum()
            assert any(a.startswith("--setenv=PATH=") for a in argv)
            assert any(a.startswith("--setenv=LEARN_UKRAINIAN_PRIMARY_REPO_ROOT=") for a in argv)
            assert any(a.startswith("--setenv=LU_PRODUCT_ROOT=") for a in argv)
            if failure == "interrupt":
                raise KeyboardInterrupt
            code = 1 if failure == "route" and route == "claude" else 0
            lost = failure == "unit-lost" and route == canary.required_routes()[0]
            output = "" if lost else "CANARY-ROUTE-SETTLED\n"
            return subprocess.CompletedProcess(argv, code, output, f"{route}-unit refused before launch\n")
        if "check" in argv:
            assert argv[:5] == [str(cwd / "consumer/bin/python"), "-I", "-B", "-m",
                               "lu_machinery.review.contract_canary"]
            code = 1 if failure == "check" else 0
            output = "needs-contract-canary: missing: codex\n" if code else "ok\n"
        if "-u" in argv:
            if failure == "unmount":
                raise canary.CanaryError("unmount busy")
            mounted = failure == "unmount-noop"
        return subprocess.CompletedProcess(argv, code, output, "")

    monkeypatch.setenv("PYTHONPATH", "/must/not/shadow/candidate")
    monkeypatch.setattr(canary, "_invoke", invoke)
    monkeypatch.setattr(canary.os.path, "ismount", lambda path: mounted)
    if failure == "submit-interrupt":
        real_submit = canary.ThreadPoolExecutor.submit

        def interrupted_submit(self, *args, **kwargs):
            real_submit(self, *args, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(canary.ThreadPoolExecutor, "submit", interrupted_submit)
    if failure == "client-interrupt":
        real_result = canary.Future.result

        def interrupted_result(self, *args, **kwargs):
            monkeypatch.setattr(canary.Future, "result", real_result)
            raise KeyboardInterrupt

        monkeypatch.setattr(canary.Future, "result", interrupted_result)
    expected = 0 if failure is None else 1 if failure in {"route", "check"} else 2
    if failure == "client-interrupt":
        with pytest.raises(KeyboardInterrupt):
            canary.main(["run", "--head", "b" * 40])
    else:
        assert canary.main(["run", "--head", "b" * 40]) == expected
    output = capsys.readouterr()
    if failure in {None, "route", "check"}:
        units = [cmd for cmd in commands if cmd[0] == "systemd-run"]
        assert len(units) == len(canary.required_routes())
        # Automatic placement can send a route away from the sealed candidate.
        for unit in units:
            dispatch = unit[unit.index("dispatch"):]
            assert dispatch.count("--server") == 1
            assert dispatch[dispatch.index("--server") + 1] == "main"
        assert "squashfs sha256:" in output.out
        assert "claude: FAIL" in output.out if failure == "route" else "claude: PASS" in output.out
    if failure == "unit-lost":
        assert all(output.err.count(f"{route}-unit refused before launch") == 1 for route in canary.required_routes())
    if failure in {"unmount", "unmount-noop", "interrupt", "unit-lost", "submit-interrupt"}:
        assert mounted
        assert "retained" in output.err
        assert len(list(runner_roots.iterdir())) == 1
    else:
        assert not mounted
        assert list(runner_roots.iterdir()) == []
    if failure not in {"mount", "unmount", "unmount-noop", "interrupt", "unit-lost", "submit-interrupt"}:
        assert sum("-u" in cmd for cmd in commands) == 1


def test_detached_release_canary_uses_configured_product_and_state(
    runner_roots, configured_roots, tmp_path, monkeypatch, capsys,
):
    """Defect class: a release engine's product overlays leak into bound canary children."""
    import sys

    from lu_machinery import host_context
    from lu_machinery.agent_runtime.sources_read_only import SERVER_RELATIVE_PATH, sources_tool_sets
    from lu_machinery.release_cut import Cut

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    binding = tmp_path / "host.v1.json"
    selector = tmp_path / "live-selector"
    binding.write_text(json.dumps({
        "schema": host_context.SCHEMA,
        "state_root": str(state),
        "runtime": {"python": sys.executable, "lu_machinery": "1.0", "wheel_sha256": "0" * 64},
        "repos": {"machinery": str(configured_roots.primary), "public": str(configured_roots.product)},
        "products": {"course": {"repo": "public", "python": str(tmp_path / "product-python")}},
        "default_product": "course",
        "private_tools": {},
        "cto": {"workspace": str(tmp_path), "starter": str(tmp_path / "starter"), "config_dir": str(tmp_path)},
        "selector_file": str(selector),
        "monitor_url": "http://127.0.0.1",
    }), encoding="utf-8")
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding))
    monkeypatch.setenv("LEARN_UK_REPO_ROOT", str(tmp_path / "product-overlay"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", str(tmp_path / "product-python"))
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LEARN_UKRAINIAN_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_TASKS_DIR", str(configured_roots.primary / "batch_state" / "tasks"))
    monkeypatch.delenv("LU_PROFILE_PATH", raising=False)
    monkeypatch.delenv("LU_FLEET_REPO_SELECTOR_FILE", raising=False)
    monkeypatch.delenv("LU_GITHUB_SLUG", raising=False)
    monkeypatch.delenv("LEARN_UKRAINIAN_GITHUB_SLUG", raising=False)
    cut = Cut(
        work=tmp_path, dry_run=True, machinery_remote="", product_remote="",
        machinery_repo="example/machinery", product_repo="example/product",
        host_python=Path(sys.executable), primary=configured_roots.primary,
        alert=False, x_agent="codex/fixture",
    )
    env = cut.env()
    product = env["LU_PRODUCT_ROOT"]
    assert product == str(configured_roots.product)
    assert sources_tool_sets(Path(product) / SERVER_RELATIVE_PATH)[0]
    assert env["LU_STATE_ROOT"] == str(state)
    cut.head = "a" * 40

    monkeypatch.setenv("DISPATCH_RELEASE_HOLD_S", "120")

    def run(argv, *, env, **kwargs):
        # The outer deadline covers the configured hold window before the routes' own allowance (#2132).
        assert kwargs["timeout"] == 2400 + 120
        assert env["LU_PRIMARY_REPO_ROOT"] == str(configured_roots.primary)
        assert env["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"] == str(configured_roots.primary)
        assert env["LU_FLEET_REPO_SELECTOR_FILE"] == str(selector)
        assert "LEARN_UK_REPO_ROOT" not in env
        assert "LEARN_UKRAINIAN_PYTHON" not in env
        with monkeypatch.context() as child:
            for key in os.environ.keys() - env.keys():
                child.delenv(key)
            for key, value in env.items():
                child.setenv(key, value)
            return subprocess.CompletedProcess(argv, canary.main(argv[3:]))

    monkeypatch.setattr(cut, "run", run)
    assert cut.contract_canary().returncode == 0
    assert os.environ["LEARN_UKRAINIAN_PYTHON"] == str(tmp_path / "product-python")
    assert os.environ["LEARN_UK_REPO_ROOT"] == str(tmp_path / "product-overlay")
    output = capsys.readouterr().out
    commands = [line for line in output.splitlines() if line.startswith("systemd-run ")]
    assert len(commands) == len(canary.required_routes())
    for line in commands:
        assert f"--setenv=LU_PRODUCT_ROOT={product}" in line
        assert f"--setenv=LU_STATE_ROOT={state}" in line
        assert f"--setenv=LU_TASKS_DIR={state / 'batch_state' / 'tasks'}" in line
        assert f"--setenv=LU_PYTHON={sys.executable}" in line
        assert f"--setenv=LEARN_UKRAINIAN_STATE_ROOT={state}" in line
        assert f"--setenv=LU_FLEET_REPO_SELECTOR_FILE={selector}" in line
        unset_arg = next(arg.removeprefix("--property=UnsetEnvironment=")
                         for arg in shlex.split(line.partition(" -I -B -c ")[0])
                         if arg.startswith("--property=UnsetEnvironment="))
        assert {"LEARN_UK_REPO_ROOT", "LEARN_UKRAINIAN_PYTHON", "LU_PROFILE_PATH",
                "LU_GITHUB_SLUG", "LEARN_UKRAINIAN_GITHUB_SLUG"} <= set(unset_arg.split())
    assert not (configured_roots.primary / "batch_state").exists()


def test_runner_starts_all_routes_before_waiting_for_settlement(runner_roots, monkeypatch):
    """Serial route waits deadlock this barrier; cleanup must follow every settlement."""
    from threading import Barrier

    routes = canary.required_routes()
    started = []
    settled = []
    barrier = Barrier(len(routes), timeout=5)
    cleanup = []

    def invoke(argv, *, cwd, env, check=True):
        output = ""
        fake_setup(argv, cwd)
        if argv[0] == "systemd-run":
            route = argv[argv.index("--agent") + 1]
            started.append(route)
            barrier.wait()
            assert set(started) == set(routes)
            settled.append(route)
            output = "CANARY-ROUTE-SETTLED\n"
        if "check" in argv or "-u" in argv:
            assert set(settled) == set(routes)
        if "-u" in argv:
            cleanup.append(argv)
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(canary, "_invoke", invoke)
    monkeypatch.setattr(canary.os.path, "ismount", lambda path: not cleanup)
    assert canary.main(["run", "--head", "b" * 40]) == 0
    assert len(cleanup) == 1
    assert list(runner_roots.iterdir()) == []


@pytest.mark.parametrize("bad_args", [
    ["--head", "main"], ["--head", "c" * 40, "--hard-timeout", "0"],
])
def test_runner_rejects_unpinned_or_unbounded_runs(runner_roots, monkeypatch, bad_args):
    """No task or image may be created for a ref or an unlimited provider run."""
    monkeypatch.setattr(canary, "_invoke", lambda *a, **kw: pytest.fail("invalid run executed"))
    assert canary.main(["run", *bad_args]) == 2
    assert list(runner_roots.iterdir()) == []


@pytest.mark.parametrize(("tree_gib", "used_gib", "free_gib", "starts"), [
    (1, 85, 15, True),  # 2 GiB tree + 0.5 GiB venv allowance: 87.5% used afterwards
    (3, 85, 15, False),  # 6.5 GiB would end at 91.5%
    (0, 90, 10, False),  # already at the refuse level
    (None, 0, 0, False),  # an unreadable disk is unknown, never room
])
def test_runner_never_starts_a_run_that_would_fill_the_disk_past_dispatch_refusal(
    runner_roots, monkeypatch, capsys, tree_gib, used_gib, free_gib, starts,
):
    """Defect class: a canary whose clone and image push the host disk to the level where every dispatch is refused."""
    def usage(path):
        if tree_gib is None:
            raise PermissionError("statvfs denied")
        return SimpleNamespace(used=used_gib * GIB, free=free_gib * GIB)

    commands = []

    def invoke(argv, *, cwd, env, check=True):
        commands.append(argv)
        if "ls-tree" in argv:
            assert argv[argv.index("-C") + 1] == str(runner_roots.parent / "registered-source")
            tree = f"100644 blob {'e' * 40} {2 * (tree_gib or 0) * GIB // 4}\tbig.bin\0"
            return subprocess.CompletedProcess(argv, 0, tree * 2 + f"160000 commit {'f' * 40}       -\tsub\0", "")
        raise canary.CanaryError("setup reached")

    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr(canary, "_invoke", invoke)
    assert canary.main(["run", "--head", "b" * 40]) == 2
    err = capsys.readouterr().err
    assert ("setup reached" in err) is starts
    assert ("dispatch admission refuses at 90%" in err) is (tree_gib is not None and not starts)
    assert ("cannot read free space" in err) is (tree_gib is None)
    assert len(commands) == (2 if starts else 1)  # the tree listing, then the first setup step
    assert list(runner_roots.iterdir()) == []


def test_runner_resolves_pr_head_once_before_planning(runner_roots, monkeypatch, capsys):
    """A moving PR never mixes the dispatch and score commits."""
    from lu_machinery.common import github_client

    reads = []

    def read(argv, **kwargs):
        reads.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"headRefOid": "d" * 40}), "")

    monkeypatch.setattr(github_client, "run", read)
    assert canary.main(["run", "--repo", "machinery", "--pr", "42", "--dry-run"]) == 0
    assert len(reads) == 1
    assert "--repo" in reads[0] and "example/machinery" in reads[0]
    assert "--pinned-head " + "d" * 40 in capsys.readouterr().out


def test_runner_reads_and_clones_the_active_slug(runner_roots, monkeypatch, capsys):
    """Defect class: reader acts on the baked slug after the selector flips to the alternate."""
    from lu_machinery.common import git_credentials, github_client

    reads = []

    def read(argv, **kwargs):
        reads.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"headRefOid": "d" * 40}), "")

    monkeypatch.setattr(github_client, "run", read)
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_kwargs: git_credentials.SelectorState(
        {"machinery": "example-moved/machinery"}, "d" * 64))
    assert canary.main(["run", "--repo", "machinery", "--pr", "42", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert reads == [["gh", "pr", "view", "42", "--repo", "example-moved/machinery", "--json", "headRefOid"]]
    assert "https://github.com/example-moved/machinery.git" in out
    assert "example/machinery" not in out
    # Without a trusted selector the transferred row fails closed before any read or plan.
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_kwargs: (_ for _ in ()).throw(
        git_credentials.SelectorError("fleet repository selector unavailable")))
    reads.clear()
    assert canary.main(["run", "--repo", "machinery", "--pr", "42", "--dry-run"]) == 2
    refused = capsys.readouterr()
    assert "selector" in refused.err and refused.out == ""
    assert reads == []


@pytest.mark.parametrize("outcome", [
    "done", "failed", "interrupted", "dispatch-error", "unknown-wait", "timeout-wait", "recovered-wait",
])
def test_route_bootstrap_records_only_terminal_success_and_cancels_interruption(monkeypatch, capsys, outcome):
    """Unknown dispatch/wait status never signals settlement or records a receipt."""
    import signal
    import sys

    from lu_machinery.dispatcher import cli

    calls = []
    receipts = []

    def main(argv):
        calls.append(argv[0])
        if argv[0] == "dispatch":
            print("canary-task\nnonce-42")
            return 2 if outcome == "dispatch-error" else 0
        assert argv[1:] == ["canary-task", "--run-nonce", "nonce-42"]
        if argv[0] == "wait" and calls.count("wait") == 1:
            if outcome == "interrupted":
                raise KeyboardInterrupt
            if outcome in {"unknown-wait", "recovered-wait"}:
                return 2
            if outcome == "timeout-wait":
                return 124
            return 1 if outcome == "failed" else 0
        if argv[0] == "wait" and outcome in {"unknown-wait", "timeout-wait"}:
            return 2
        return 0

    monkeypatch.setattr(cli, "main", main)
    monkeypatch.setattr(canary, "record", lambda task_id: receipts.append(task_id))
    monkeypatch.setattr(signal, "signal", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["bootstrap", "0", "dispatch", "--task-id", "canary-task"])
    if outcome == "done":
        exec(compile(canary._RUN_ROUTE, "<canary-bootstrap>", "exec"), {})
        assert calls == ["dispatch", "wait"]
        assert receipts == ["canary-task"]
    elif outcome == "failed":
        with pytest.raises(SystemExit) as exc:
            exec(compile(canary._RUN_ROUTE, "<canary-bootstrap>", "exec"), {})
        assert exc.value.code == 1
        assert calls == ["dispatch", "wait"]
        assert receipts == []
    elif outcome == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            exec(compile(canary._RUN_ROUTE, "<canary-bootstrap>", "exec"), {})
        assert calls == ["dispatch", "wait", "cancel", "wait"]
        assert receipts == []
    else:
        with pytest.raises(SystemExit) as exc:
            exec(compile(canary._RUN_ROUTE, "<canary-bootstrap>", "exec"), {})
        assert exc.value.code == (124 if outcome == "timeout-wait" else 2)
        assert calls == (["dispatch"] if outcome == "dispatch-error" else ["dispatch", "wait", "cancel", "wait"])
        assert receipts == []
    assert ("CANARY-ROUTE-SETTLED" in capsys.readouterr().out.splitlines()) == (
        outcome in {"done", "failed", "interrupted", "recovered-wait"}
    )


# --- Admission wait under a release hold (#2132) ----------------------------------------------------------------------

_POOL_REFUSAL = ("❌ dispatch admission refused for a read-only worker: lu.slice committed memory 19.0 GiB plus a "
                 "2.5 GiB worker reserve exceeds MemoryHigh 21.0 GiB; meter telemetry=not checked, effective cap=none")
_ROUTE_ARGV = ["dispatch", "--agent", "codex", "--task-id", "canary-codex", "--mode", "read-only"]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.waits: list[float] = []
        self.starts: list[float] = []
        self.late = 0.0  # extra seconds a sleep oversleeps, as a loaded host can

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds + self.late


def _refusing_main(attempts: list[list[str]], refusals: int, clock: _FakeClock | None = None):
    """A dispatcher that refuses at admission ``refusals`` times, then launches (prints its id and nonce)."""
    import sys

    def main(argv):
        attempts.append(list(argv))
        if clock is not None:
            clock.starts.append(clock.now)
        if len(attempts) <= refusals:
            print(_POOL_REFUSAL, file=sys.stderr)
            return 3
        print("canary-codex\nnonce-42")
        return 0

    return main


def test_a_route_refused_before_launch_waits_and_then_runs(capsys):
    """Defect class: a busy fleet's pre-launch admission refusal fails the release canary (cut097)."""
    clock = _FakeClock()
    attempts: list[list[str]] = []

    code, output = canary.dispatch_when_admitted(
        _refusing_main(attempts, refusals=2), _ROUTE_ARGV, clock.now + 900,
        task_exists=lambda task: False, clock=clock, sleep=clock.sleep,
    )

    assert (code, output) == (0, "canary-codex\nnonce-42\n")
    assert attempts == [_ROUTE_ARGV] * 3
    assert clock.waits == [5.0, 10.0]
    # Each refusal reason stays in the unit's log.
    assert capsys.readouterr().err.count("lu.slice committed memory") == 2


def test_sustained_admission_pressure_ends_with_a_distinct_timeout(monkeypatch, capsys):
    """Defect class: an admission wait that never clears is reported as 'route completion unknown', never ends,
    or starts a dispatch at or after the hold's deadline."""
    import signal
    import sys

    from lu_machinery.dispatcher import cli, store

    clock = _FakeClock()
    attempts: list[list[str]] = []
    deadline = clock.now + 30
    with pytest.raises(canary.AdmissionWaitTimeout, match=canary.ADMISSION_TIMEOUT_REASON):
        canary.dispatch_when_admitted(
            _refusing_main(attempts, refusals=10**6, clock=clock), _ROUTE_ARGV, deadline,
            task_exists=lambda task: False, clock=clock, sleep=clock.sleep,
        )
    # Backoff doubles; a retry that would start at or after the deadline is never made.
    assert clock.waits == [5.0, 10.0]
    assert clock.starts == [1000.0, 1005.0, 1015.0] and max(clock.starts) < deadline
    # A retry landing exactly on the deadline is refused too.
    exact, attempts = _FakeClock(), []
    with pytest.raises(canary.AdmissionWaitTimeout):
        canary.dispatch_when_admitted(_refusing_main(attempts, refusals=10**6, clock=exact), _ROUTE_ARGV,
                                      exact.now + 5, task_exists=lambda task: False, clock=exact, sleep=exact.sleep)
    assert exact.starts == [1000.0]
    # A backoff that wakes up late, past the deadline, never starts another dispatch.
    late, attempts = _FakeClock(), []
    late.late = 2.0
    with pytest.raises(canary.AdmissionWaitTimeout):
        canary.dispatch_when_admitted(_refusing_main(attempts, refusals=10**6, clock=late), _ROUTE_ARGV,
                                      late.now + 6, task_exists=lambda task: False, clock=late, sleep=late.sleep)
    assert late.starts == [1000.0] and late.waits == [5.0]
    capsys.readouterr()

    # The route's unit marks the timeout and never waits on, cancels or records a task that never started.
    calls: list[str] = []

    def unit_main(argv):
        calls.append(argv[0])
        print(_POOL_REFUSAL, file=sys.stderr)
        return 3

    monkeypatch.setattr(cli, "main", unit_main)
    monkeypatch.setattr(store, "read", lambda task, **_kw: None)
    monkeypatch.setattr(canary, "record", lambda task_id: pytest.fail("recorded a route that never started"))
    monkeypatch.setattr(signal, "signal", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["bootstrap", "0", *_ROUTE_ARGV])
    with pytest.raises(SystemExit) as exc:
        exec(compile(canary._RUN_ROUTE, "<canary-bootstrap>", "exec"), {})
    assert exc.value.code == 3
    assert calls == ["dispatch"]
    out = capsys.readouterr().out.splitlines()
    assert canary.ADMISSION_TIMEOUT_MARK in out and "CANARY-ROUTE-SETTLED" not in out


@pytest.mark.parametrize("code, stderr, recorded", [
    (3, _POOL_REFUSAL, True),  # refused, yet a record holds the id: a run may exist
    (3, "❌ release pause RP-1 is active; dispatch refused", False),  # not an admission refusal line
    (3, f"{_POOL_REFUSAL}\ndispatcher: supervisor exited", False),  # the refusal is not the last word
    (1, "dispatcher: failed to spawn worker for 'canary-codex'", False),
    (2, "dispatcher: task id already exists; choose a new task id", False),
])
def test_an_ambiguous_dispatch_outcome_is_never_launched_again(code, stderr, recorded):
    """Defect class: a retry after an outcome that may have started a run launches a route twice."""
    import sys

    attempts: list[list[str]] = []
    checked: list[str] = []

    def main(argv):
        attempts.append(list(argv))
        print(stderr, file=sys.stderr)
        return code

    def task_exists(task: str) -> bool:
        checked.append(task)
        return recorded

    clock = _FakeClock()
    result = canary.dispatch_when_admitted(main, _ROUTE_ARGV, clock.now + 900, task_exists=task_exists,
                                           clock=clock, sleep=clock.sleep)

    assert result == (code, "")
    assert len(attempts) == 1 and clock.waits == []
    # The record lookup is only the last proof for an otherwise retryable refusal.
    assert checked == (["canary-codex"] if code == 3 and stderr == _POOL_REFUSAL else [])


@pytest.mark.parametrize("timed_out", sorted(canary._RUN_MODELS))  # every route the canary runs (#2133)
def test_every_route_runs_under_the_hold_and_a_timed_out_route_fails_distinctly(
    runner_roots, monkeypatch, capsys, timed_out,
):
    """Defect class: the hold refuses the canary's own routes, outlives the run, a never-started route
    retains the candidate as 'route completion unknown', or a route that recovered loses its refusal reasons."""
    from lu_machinery.orchestration import dispatch_admission as adm

    seen: dict[str, tuple[str, float]] = {}
    cleanup = []

    def invoke(argv, *, cwd, env, check=True):
        output = ""
        fake_setup(argv, cwd)
        if argv[0] == "systemd-run":
            route = argv[argv.index("--agent") + 1]
            hold = json.loads(adm.release_hold_path(Path(env["LU_TASKS_DIR"])).read_text(encoding="utf-8"))
            nonce = next(a.split("=", 2)[2] for a in argv if a.startswith(f"--setenv={adm.ENV_RELEASE_HOLD_NONCE}="))
            admit_by = float(argv[argv.index("dispatch") - 1])
            seen[route] = (nonce, admit_by)
            assert nonce == hold["nonce"] and admit_by == pytest.approx(hold["expires_at"], abs=0.001)
            # The hold's own route is admitted by it; a launch without the nonce is held.
            limits = adm.load_thresholds()
            assert adm.release_hold_refusal(Path(env["LU_TASKS_DIR"]), limits, now=hold["created_at"],
                                            holder_nonce=nonce) is None
            assert adm.release_hold_refusal(Path(env["LU_TASKS_DIR"]), limits, now=hold["created_at"],
                                            holder_nonce=None).startswith(adm.RELEASE_HOLD_ACTIVE)
            output = canary.ADMISSION_TIMEOUT_MARK if route == timed_out else "CANARY-ROUTE-SETTLED"
            return subprocess.CompletedProcess(argv, 3 if route == timed_out else 0, output + "\n",
                                               f"{route}-unit {_POOL_REFUSAL}\n")
        if "-u" in argv:
            cleanup.append(argv)
        return subprocess.CompletedProcess(argv, 0, "ok\n" if "check" in argv else "", "")

    monkeypatch.setattr(canary, "_invoke", invoke)
    monkeypatch.setattr(canary.os.path, "ismount", lambda path: not cleanup)
    tasks = []
    real_remove = adm.remove_release_hold

    def remove(tasks_dir, nonce):
        tasks.append(tasks_dir)
        return real_remove(tasks_dir, nonce)

    monkeypatch.setattr(adm, "remove_release_hold", remove)

    assert canary.main(["run", "--head", "b" * 40]) == 1
    captured = capsys.readouterr()
    out = captured.out
    assert all(captured.err.count(f"{route}-unit {_POOL_REFUSAL}") == 1 for route in canary.required_routes())
    assert set(seen) == set(canary.required_routes())
    assert len({nonce for nonce, _ in seen.values()}) == 1
    assert f"{timed_out}: FAIL ({canary.ADMISSION_TIMEOUT_REASON}" in out
    assert all(f"{route}: PASS" in out for route in set(seen) - {timed_out})
    # No task started for the timed-out route, so the candidate is unmounted and nothing is retained.
    assert len(cleanup) == 1 and list(runner_roots.iterdir()) == []
    [tasks_dir] = tasks
    assert not adm.release_hold_path(tasks_dir).exists()
