"""Coverage for lu_machinery/ci/queue_review_gate.py, the merge-queue review requirement.

Every case builds a real temporary repository shaped like a GitHub merge-queue candidate:
two PR heads branched from the branch tip, and a squash commit per PR stacked on the one
before, with the event's ``base_sha`` naming the earlier entry's candidate (as run
42975253378 did). Only GitHub's GraphQL API is replaced, by a function returning payloads
shaped like the live ``mergeQueue`` and ``object(oid:)`` reads.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.ci import queue_review_gate as gate
from tests.helpers import product_tree

configured_roots = product_tree.configured_roots
_GIT_BIN = os.environ.get("AGENT_REAL_GIT", "git")  # the agent shim refuses some plumbing
REPOSITORY = "owner/repo"
ENQUEUED_AT = "2026-11-11T10:00:00Z"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        [_GIT_BIN, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={**os.environ, **(env or {})},
    )
    assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout.strip()


class Candidate:
    """Branch tip ``tip``; PR 1 and PR 2 heads; squashes ``s1`` (on tip) and ``s2`` (on s1)."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "work"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        for key, value in (("user.name", "LU Unattributed"), ("user.email", "unattributed@local.invalid")):
            _git(self.repo, "config", key, value)
        self._index = root / "index"
        self.tip = self.commit(None, {"README.md": "base\n"}, "Initial commit")
        self.heads = {
            1: self.commit(self.tip, {"one.txt": "1\n"}, "one"),
            2: self.commit(self.tip, {"two.txt": "2\n"}, "two"),
        }
        self.s1 = self.squash(self.tip, self.heads[1], 1)
        self.s2 = self.squash(self.s1, self.heads[2], 2)

    def commit(self, parent: str | None, files: dict[str, str], message: str) -> str:
        env = {"GIT_INDEX_FILE": str(self._index)}
        if parent is None:
            _git(self.repo, "read-tree", "--empty", env=env)
        else:
            _git(self.repo, "read-tree", parent, env=env)
        for name, text in files.items():
            (self.repo / name).write_text(text, encoding="utf-8")
            blob = _git(self.repo, "hash-object", "-w", name)
            _git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
        tree = _git(self.repo, "write-tree", env=env)
        return _git(self.repo, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message)

    def squash(self, parent: str, head: str, number: int) -> str:
        tree = _git(self.repo, "merge-tree", "--write-tree", parent, head).split("\n", 1)[0]
        return _git(self.repo, "commit-tree", tree, "-p", parent, "-m", f"change {number} (#{number})")

    def event(self) -> gate.Event:
        return gate.Event(REPOSITORY, "main", self.s1, self.s2, 2)

    def entry(self, number: int, *, commit: str | None = None, head: str | None = None, position: int = 0) -> dict:
        return {
            "position": position or number,
            "enqueuedAt": ENQUEUED_AT,
            "headCommit": {"oid": commit or {1: self.s1, 2: self.s2}[number]},
            "pullRequest": {
                "number": number,
                "state": "OPEN",
                "baseRefName": "main",
                "headRefOid": head or self.heads[number],
                "isCrossRepository": False,
            },
        }


class FakeGitHub:
    """Serves queue pages and current review states; records every call."""

    def __init__(self, tip: str, pages: list[list[dict]], states: dict[str, str | None], total: int | None = None):
        self.tip, self.pages, self.states = tip, pages, states
        self.total = sum(len(page) for page in pages) if total is None else total
        self.calls: list[str] = []
        self.failures = 0
        self.pushed_after_enqueue: set[str] = set()

    def __call__(self, query: str, variables: dict) -> dict:
        if self.failures:
            self.failures -= 1
            self.calls.append("error")
            return {"errors": [{"message": "Something went wrong"}]}
        if query == gate.QUEUE_QUERY:
            index = int(variables["after"] or 0)
            self.calls.append(f"page{index}")
            more = index + 1 < len(self.pages)
            return {
                "data": {
                    "repository": {
                        "ref": {"target": {"oid": self.tip}},
                        "mergeQueue": {
                            "entries": {
                                "totalCount": self.total,
                                "pageInfo": {"hasNextPage": more, "endCursor": str(index + 1) if more else None},
                                "nodes": self.pages[index],
                            }
                        },
                    }
                }
            }
        self.calls.append("status")
        repository = {}
        for key, head in variables.items():
            if key.startswith("h"):
                state = self.states.get(head)
                created = "2026-11-11T10:05:00Z" if head in self.pushed_after_enqueue else "2026-11-11T09:55:00Z"
                repository[key] = {
                    "oid": head,
                    "checkSuites": {"totalCount": 1, "nodes": [{"createdAt": created}]},
                    "status": None
                    if state is None
                    else {"context": None if state == "NO_CONTEXT" else {"state": state}},
                }
        return {"data": {"repository": repository}}


@pytest.fixture
def candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Candidate:
    built = Candidate(tmp_path)
    monkeypatch.chdir(built.repo)
    return built


def _run(candidate: Candidate, github: FakeGitHub, attempts: int = 2) -> int:
    return gate.run(candidate.event(), github, attempts=attempts, delay=0, sleep=lambda _seconds: None)


def test_approved_earlier_and_last_members_pass(candidate: Candidate, capsys: pytest.CaptureFixture[str]) -> None:
    """Positive control for the stacked shape: a gate that maps members wrongly blocks every landing."""
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"},
    )
    assert _run(candidate, github) == 0
    out = capsys.readouterr().out
    assert "#1 (queue position 1" in out and "#2 (queue position 2" in out


def test_earlier_member_without_review_fails_the_candidate(
    candidate: Candidate, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect: checking only the ref's PR (event base..head) lets an unreviewed earlier entry land."""
    github = FakeGitHub(candidate.tip, [[candidate.entry(1), candidate.entry(2)]], {candidate.heads[2]: "SUCCESS"})
    assert _run(candidate, github) == 1
    out = capsys.readouterr().out
    assert "::error::queue review gate: #1 " in out and "no fleet/cross-family-review status" in out
    assert "#2 (queue position 2" in out and "success" in out


@pytest.mark.parametrize("state", ["FAILURE", "PENDING", "ERROR", "EXPECTED", "NO_CONTEXT"])
def test_current_state_other_than_success_fails(candidate: Candidate, state: str) -> None:
    """Defect: treating any status, or a status without the review context, as an approval.

    GitHub's ``context(name:)`` is the newest state for the context, so a later failure
    after an older success arrives here as FAILURE and must block.
    """
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: state},
    )
    assert _run(candidate, github) == 1


def test_approval_on_a_head_the_candidate_did_not_include_fails(
    candidate: Candidate, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect: an approved newer head vouching for the older head the candidate was built from."""
    moved = candidate.commit(candidate.heads[1], {"one.txt": "changed\n"}, "one, amended")
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1, head=moved), candidate.entry(2)]],
        {moved: "SUCCESS", candidate.heads[2]: "SUCCESS"},
    )
    assert _run(candidate, github) == 1
    assert "#1 (queue position 1, candidate commit" in (out := capsys.readouterr().out)
    assert "tree mismatch" in out


@pytest.mark.parametrize("change", ["identical-tree", "empty-commit"])
def test_head_pushed_after_the_enqueue_fails_even_with_an_identical_tree(
    candidate: Candidate, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    """Defect: tree equality standing in for head identity, so an approved later head vouches for
    the unapproved head the candidate was built from (review round 1, F1)."""
    if change == "identical-tree":
        moved = candidate.commit(candidate.heads[2], {"one.txt": "1\n"}, "copy the earlier change")
    else:
        moved = candidate.commit(candidate.heads[2], {}, "empty head move")
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2, head=moved)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "FAILURE", moved: "SUCCESS"},
    )
    github.pushed_after_enqueue.add(moved)
    assert _run(candidate, github) == 1
    assert "no pre-enqueue check-suite witness" in capsys.readouterr().out


def test_entries_on_a_later_page_are_members(candidate: Candidate) -> None:
    """Defect: reading only the first page misses members beyond it."""
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(2)], [candidate.entry(1)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"},
    )
    assert _run(candidate, github) == 0
    assert github.calls == ["page0", "page1", "status"]


def test_short_queue_read_fails_closed(candidate: Candidate) -> None:
    """Defect: trusting a page set that returned fewer entries than the reported total."""
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"},
        total=3,
    )
    assert _run(candidate, github) == 1
    assert "status" not in github.calls


def test_api_errors_fail_closed_after_bounded_retries(candidate: Candidate) -> None:
    """Defect: an API error read as an empty queue or an approval."""
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"},
    )
    github.failures = 5
    assert _run(candidate, github, attempts=3) == 1
    assert github.calls == ["error", "error", "error"]


def test_transient_error_recovers_on_a_fresh_read(candidate: Candidate) -> None:
    """Defect: one transient API error ejecting an approved candidate (no bounded retry)."""
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2)]],
        {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"},
    )
    github.failures = 1
    assert _run(candidate, github) == 0


def test_chain_commit_without_a_queue_entry_fails(candidate: Candidate) -> None:
    """Defect: a candidate commit that no queue entry accounts for is silently skipped."""
    github = FakeGitHub(candidate.tip, [[candidate.entry(2)]], {candidate.heads[2]: "SUCCESS"})
    assert _run(candidate, github) == 1


def test_rebuilt_queue_after_predecessor_ejection_does_not_fail_obsolete_run(
    candidate: Candidate, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run 50644906888: GitHub rebuilt the last PR without the failed entry ahead of it."""
    rebuilt = candidate.squash(candidate.tip, candidate.heads[2], 2)
    github = FakeGitHub(candidate.tip, [[candidate.entry(2, commit=rebuilt, position=1)]], {})
    assert _run(candidate, github) == 0
    out = capsys.readouterr().out
    assert "superseded" in out and candidate.s2 in out and rebuilt in out
    assert "approved" not in out and "status" not in github.calls

    # The replacement has its own check. It still needs a current review.
    replacement = gate.Event(REPOSITORY, "main", candidate.tip, rebuilt, 2)
    assert gate.run(replacement, github, attempts=1, delay=0) == 1
    assert "no fleet/cross-family-review status" in capsys.readouterr().out


@pytest.mark.parametrize(
    "case", ["missing", "unbuilt", "wrong-base", "closed", "duplicate", "other-member", "short", "event-in-use"]
)
def test_ambiguous_queue_is_not_proof_of_supersession(candidate: Candidate, case: str) -> None:
    """Defect: losing the event SHA on a bad queue read bypasses the review requirement."""
    rebuilt = candidate.squash(candidate.tip, candidate.heads[2], 2)
    entry = candidate.entry(2, commit=rebuilt, position=1)
    entries = [entry]
    if case == "missing":
        entries.clear()
    elif case == "unbuilt":
        entry["headCommit"] = None
    elif case == "wrong-base":
        entry["pullRequest"]["baseRefName"] = "elsewhere"
    elif case == "closed":
        entry["pullRequest"]["state"] = "CLOSED"
    elif case == "duplicate":
        entries.append(candidate.entry(2))
    elif case == "other-member":
        entry["headCommit"]["oid"] = candidate.s1
    elif case == "event-in-use":
        entries.append(candidate.entry(1, commit=candidate.s2))
    github = FakeGitHub(candidate.tip, [entries], {}, total=2 if case == "short" else None)
    assert _run(candidate, github) == 1
    assert "status" not in github.calls


def test_already_landed_candidate_does_not_require_a_queue_entry(
    candidate: Candidate, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect: a late check reports a missing review after the entire candidate has landed."""
    tip = candidate.commit(candidate.s2, {}, "later landing")
    github = FakeGitHub(tip, [[]], {})
    assert _run(candidate, github) == 0
    out = capsys.readouterr().out
    assert "already landed" in out and "approved" not in out and "status" not in github.calls


def test_landed_earlier_member_is_not_required_in_the_queue(candidate: Candidate) -> None:
    """Defect: ejecting a candidate because the entry ahead merged while it was testing."""
    github = FakeGitHub(candidate.s1, [[candidate.entry(2, position=1)]], {candidate.heads[2]: "SUCCESS"})
    assert _run(candidate, github) == 0


@pytest.mark.parametrize("field", ["number", "commit"])
def test_entry_that_disagrees_with_the_chain_fails(candidate: Candidate, field: str) -> None:
    """Defect: binding a review to the wrong PR when the entry and the squash subject disagree."""
    wrong = candidate.entry(1)
    if field == "number":
        wrong["pullRequest"]["number"] = 3
    else:
        wrong["headCommit"]["oid"] = candidate.s2
    github = FakeGitHub(
        candidate.tip, [[wrong, candidate.entry(2)]], {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"}
    )
    assert _run(candidate, github) == 1


def test_event_whose_ref_disagrees_with_its_base_is_refused() -> None:
    """Defect: trusting a queue ref whose embedded base is not the event's base."""
    payload = {
        "action": "checks_requested",
        "repository": {"full_name": REPOSITORY},
        "merge_group": {
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "base_ref": "refs/heads/main",
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-7-{'c' * 40}",
        },
    }
    with pytest.raises(gate.GateError):
        gate.parse_event(payload)
    payload["merge_group"]["head_ref"] = f"refs/heads/gh-readonly-queue/main/pr-7-{'a' * 40}"
    assert gate.parse_event(payload) == gate.Event(REPOSITORY, "main", "a" * 40, "b" * 40, 7)


def _first_member_changes(candidate: Candidate, files: dict[str, str]) -> None:
    """Rebuild PR 1 (and the stacked squashes) so PR 1 changes ``files``."""
    for name in files:
        (candidate.repo / name).parent.mkdir(parents=True, exist_ok=True)
    candidate.heads[1] = candidate.commit(candidate.tip, files, "first")
    candidate.s1 = candidate.squash(candidate.tip, candidate.heads[1], 1)
    candidate.s2 = candidate.squash(candidate.s1, candidate.heads[2], 2)


@pytest.mark.usefixtures("configured_roots")
def test_trivial_member_passes_without_review_status(
    candidate: Candidate, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the queue ejects a Trivial PR for a review status the Trivial tier does not require."""
    from lu_machinery.orchestration import fleet_repos

    real_catalog = fleet_repos.load_fleet_repos()
    monkeypatch.setattr(
        fleet_repos,
        "load_fleet_repos",
        lambda *_a, **_kw: {
            **real_catalog,
            "owner-repo": fleet_repos.FleetRepo(
                key="owner-repo",
                github=REPOSITORY,
                local_name="owner-repo",
                role="public-monorepo",
                default=False,
                admission_policy=fleet_repos.POLICY_REL,
            ),
        },
    )
    _first_member_changes(candidate, {"README.md": "1\n"})
    github = FakeGitHub(candidate.tip, [[candidate.entry(1), candidate.entry(2)]], {candidate.heads[2]: "SUCCESS"})
    assert _run(candidate, github) == 0
    out = capsys.readouterr().out
    assert "#1 (queue position 1" in out and "Trivial tier, no review required" in out
    # Each member needs positive same-repository evidence to use the Trivial rule.
    for origin in (True, None, 0):
        first = candidate.entry(1)
        first["pullRequest"]["isCrossRepository"] = origin
        github = FakeGitHub(candidate.tip, [[first, candidate.entry(2)]], {candidate.heads[2]: "SUCCESS"})
        assert _run(candidate, github) == 1
        assert "no fleet/cross-family-review status" in capsys.readouterr().out
    # A rejection recorded on the Trivial head still fails it.
    github = FakeGitHub(
        candidate.tip,
        [[candidate.entry(1), candidate.entry(2)]],
        {candidate.heads[1]: "FAILURE", candidate.heads[2]: "SUCCESS"},
    )
    assert _run(candidate, github) == 1


@pytest.mark.usefixtures("configured_roots")
def test_non_trivial_member_still_needs_status(candidate: Candidate, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: a code change rides into the queue on a Trivial file's exemption."""
    _first_member_changes(candidate, {"README.md": "1\n", "tool.py": "print(1)\n"})
    github = FakeGitHub(candidate.tip, [[candidate.entry(1), candidate.entry(2)]], {candidate.heads[2]: "SUCCESS"})
    assert _run(candidate, github) == 1
    out = capsys.readouterr().out
    assert "::error::queue review gate: #1 " in out
    assert "no fleet/cross-family-review status on the current head (tier medium)" in out


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci-gate.yml"
GATE_COMMAND = '"$RUNNER_TEMP/review-gate/bin/python" -P -m lu_machinery.ci.queue_review_gate'
MERGE_GROUP = "github.event_name == 'merge_group'"


def _gate_job_steps() -> tuple[dict, list[dict], int]:
    """The CI Gate job, its steps and the index of its one review-gate step."""
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert "merge_group" in workflow["on"]
    job = workflow["jobs"]["ci-gate"]
    steps = job["steps"]
    gate_steps = [index for index, step in enumerate(steps) if "lu_machinery.ci.queue_review_gate" in step.get("run", "")]
    assert len(gate_steps) == 1
    return job, steps, gate_steps[0]


def test_required_ci_gate_runs_the_review_gate_last_on_merge_group() -> None:
    """Defect class: the review gate exists in code but no required check runs it (#3054).

    Branch protection requires the ``CI Gate`` context and the merge queue waits for it, so
    the gate must be a failing step of that job on ``merge_group``, run after every other job
    (a verdict posted while the queue tested still counts), with the token scopes its reads need.
    """
    job, steps, index = _gate_job_steps()
    assert job["name"] == "CI Gate" and job["if"] == "always()"
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "statuses": "read"}
    step = steps[index]
    assert step["run"] == GATE_COMMAND
    assert step["if"] == MERGE_GROUP
    assert "continue-on-error" not in step
    assert step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    names = [item.get("name") for item in steps]
    assert index > names.index("Require every job to succeed")


def test_review_gate_code_and_policy_come_from_main_not_the_candidate() -> None:
    """Defect class: the candidate supplies the verifier or tier policy that admits it (#3059 F1).

    Protected main is checked out at the workspace root (code, policy, Python setup, lock); the
    candidate is checked out under ``candidate/`` as Git data only, where the gate runs.
    """
    _job, steps, index = _gate_job_steps()
    step = steps[index]
    names = [item.get("name") for item in steps]
    setup = steps[names.index("Require every job to succeed") + 1 : index]
    checkouts = [item for item in setup if item.get("uses", "").startswith("actions/checkout@")]
    assert [item["if"] for item in checkouts] == [MERGE_GROUP, MERGE_GROUP]
    trusted, candidate = checkouts
    assert trusted["with"] == {"ref": "${{ github.event.merge_group.base_ref }}", "persist-credentials": "false"}
    assert candidate["with"] == {
        "ref": "${{ github.event.merge_group.head_sha }}",
        "path": "candidate",
        "persist-credentials": "false",
        "fetch-depth": "0",
    }
    install = next(item for item in setup if "review-gate" in item.get("run", ""))
    assert "uv sync --locked" in install["run"] and install["if"] == MERGE_GROUP
    assert "working-directory" not in install
    uv_python = next(item for item in setup if item.get("uses", "").startswith("./.github/actions/uv-python"))
    pins = next(item for item in setup if item.get("id") == "main-uv")
    assert setup.index(candidate) < setup.index(pins) < setup.index(uv_python) < setup.index(install)
    assert "working-directory" not in pins and pins["if"] == MERGE_GROUP
    assert uv_python["with"] == {
        "uv-version": "${{ steps.main-uv.outputs.version }}",
        "uv-sha256": "${{ steps.main-uv.outputs.sha256 }}",
    }
    assert step["working-directory"] == "candidate"
    assert step["env"]["PYTHONPATH"] == "${{ github.workspace }}"


def test_gate_uv_pins_come_from_main_and_match_its_required_version(tmp_path: Path) -> None:
    """Defect class: the gate's uv binary pin comes from the candidate while ``uv sync`` reads main's
    ``required-version``, so a queued uv upgrade fails its own merge group (#3059 F2).

    Runs the pin-reading step's literal script on main's ``pins.txt`` and on a malformed copy.
    """
    _job, steps, _index = _gate_job_steps()
    step = next(item for item in steps if item.get("id") == "main-uv")
    repo = WORKFLOW.parents[2]
    required = re.search(r'^required-version = "==([0-9.]+)"$', (repo / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    assert required is not None

    def run(pins: str) -> tuple[int, dict[str, str]]:
        workspace = tmp_path / f"workspace{len(list(tmp_path.iterdir()))}"
        (workspace / ".github" / "workflows").mkdir(parents=True)
        (workspace / ".github" / "workflows" / "pins.txt").write_text(pins, encoding="utf-8")
        output = workspace / "github-output"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", step["run"]],
            cwd=workspace,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GITHUB_OUTPUT": str(output)},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        lines = output.read_text(encoding="utf-8").splitlines()
        return result.returncode, dict(line.split("=", 1) for line in lines)

    main_pins = (WORKFLOW.parent / "pins.txt").read_text(encoding="utf-8")
    code, outputs = run(main_pins)
    assert code == 0
    assert outputs["version"] == required[1]
    assert f"UV_LINUX_X86_64_SHA256={outputs['sha256']}" in main_pins.splitlines()
    assert run(main_pins + "UV_VERSION=0.0.1\n") == (1, {})


def test_gate_command_imports_the_trusted_verifier_from_the_candidate_directory(tmp_path: Path) -> None:
    """Defect class: ``python -m`` from the candidate checkout imports the candidate's own verifier.

    Runs the workflow step's literal command, with stub ``lu_machinery`` packages in the
    workspace root (main) and in ``candidate/``; only the root one may run.
    """
    _job, steps, index = _gate_job_steps()
    step = steps[index]
    workspace = tmp_path / "workspace"
    for root, label in ((workspace, "trusted"), (workspace / step["working-directory"], "candidate")):
        package = root / "lu_machinery" / "ci"
        package.mkdir(parents=True)
        (root / "lu_machinery" / "__init__.py").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "queue_review_gate.py").write_text(f"print({label!r})\n", encoding="utf-8")
    runner_temp = tmp_path / "runner"
    (runner_temp / "review-gate" / "bin").mkdir(parents=True)
    (runner_temp / "review-gate" / "bin" / "python").symlink_to(sys.executable)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "RUNNER_TEMP": str(runner_temp),
        "PYTHONPATH": step["env"]["PYTHONPATH"].replace("${{ github.workspace }}", str(workspace)),
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=workspace / step["working-directory"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "trusted"


@pytest.mark.parametrize(("states", "expected"), [("unreviewed", 1), ("reviewed", 0)])
def test_merge_group_entry_point_fails_unreviewed_and_passes_reviewed(
    candidate: Candidate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    states: str,
    expected: int,
) -> None:
    """Defect class: the CI Gate step's entry point lets an unreviewed queued PR land (#3054).

    Drives ``main()``, what the workflow step runs, from a real ``merge_group`` event payload.
    """
    payload = {
        "action": "checks_requested",
        "repository": {"full_name": REPOSITORY},
        "merge_group": {
            "base_sha": candidate.s1,
            "head_sha": candidate.s2,
            "base_ref": "refs/heads/main",
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-2-{candidate.s1}",
        },
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload), encoding="utf-8")
    approved = {candidate.heads[1]: "SUCCESS", candidate.heads[2]: "SUCCESS"}
    if states == "unreviewed":
        del approved[candidate.heads[2]]
    github = FakeGitHub(candidate.tip, [[candidate.entry(1), candidate.entry(2)]], approved)
    monkeypatch.setattr(gate, "graphql_post", lambda: github)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_TOKEN", "unit-token")
    assert gate.main(["--attempts", "1", "--retry-delay", "0"]) == expected
    out = capsys.readouterr().out
    if expected:
        assert "::error::queue review gate: #2 " in out and "no fleet/cross-family-review status" in out
    else:
        assert f"every PR in candidate {candidate.s2} has an approved current head" in out


def test_queue_replays_release_against_squash_parent_and_refuses_extra_edits(candidate, monkeypatch):
    """A valid PR replay must not cover an extra lock edit, a different pin or stale release evidence."""
    from lu_machinery import release_cut
    from lu_machinery.review import release_proof as proof

    repo = "agentic-machinery/machinery"
    product = "learn-ukrainian/learn-ukrainian.github.io"
    day = "2026-12-27"
    title = "chore(release): record 0.1.2 and start 0.1.3"
    npm = {"name": "lu-machinery-acp", "version": "0.1.2"}
    old = {
        "pyproject.toml": '[project]\nname = "lu-machinery"\nversion = "0.1.2"\n',
        "package.json": json.dumps(npm, indent=2) + "\n",
        "package-lock.json": json.dumps({**npm, "packages": {"": npm}}, indent=2) + "\n",
        "uv.lock": '[[package]]\nname = "lu-machinery"\nversion = "0.1.2"\nsource = { editable = "." }\n',
        "CHANGELOG.md": f"## [Unreleased]\n\n## [0.1.1] - 2026-12-26\n\n[Unreleased]: https://github.com/{repo}/compare/v0.1.1...HEAD\n",
        proof.PIN: "commit " + "1" * 40 + "\ntest tests/test_guard.py\n",
    }
    new = {name: content.replace("0.1.2", "0.1.3") for name, content in old.items()}
    new["CHANGELOG.md"] = release_cut.record_changelog(
        old["CHANGELOG.md"], version="0.1.2", previous="0.1.1", date=day, notes="### Fixed\n\n- One", repo=repo,
    )
    new[proof.PIN] = release_cut.update_product_consumer_pin(
        old[proof.PIN], product_commit="2" * 40, version="0.1.2", product_repo=product,
        date=day, adopt_pr=4, commit_kind="merged_adoption",
    )
    (candidate.repo / ".github").mkdir()
    parent = candidate.commit(candidate.tip, old, "prior queue entry")
    head = candidate.commit(parent, new, title)
    wheel = "lu_machinery-0.1.2-py3-none-any.whl"
    api: dict[str, dict] = {
        f"repos/{repo}/pulls/1": {
            "number": 1, "state": "open", "base": {"sha": parent, "ref": "main", "repo": {"full_name": repo}},
            "head": {"sha": head, "repo": {"full_name": repo}}, "title": title, "changed_files": len(new),
            "created_at": day + "T19:00:00Z",
        },
        f"repos/{repo}/releases/tags/v0.1.2": {
            "tag_name": "v0.1.2", "draft": False, "prerelease": False, "published_at": day,
            "body": "### Fixed\n\n- One\n\n## Build\n...",
            "assets": [{"name": wheel, "state": "uploaded", "digest": "sha256:" + "a" * 64,
                        "browser_download_url": f"https://github.com/{repo}/releases/download/v0.1.2/{wheel}"}],
        },
        f"repos/{product}/pulls/4": {
            "number": 4, "merged": True, "base": {"ref": "main", "repo": {"full_name": product}},
            "head": {"ref": "release/lu-machinery-0.1.2", "repo": {"full_name": product}},
            "merge_commit_sha": "2" * 40, "title": "chore(deps): adopt lu-machinery 0.1.2",
        },
    }
    monkeypatch.setattr(proof, "_api", api.__getitem__)

    url = f"https://github.com/{repo}/releases/download/v0.1.2/{wheel}"
    product_lock = (
        f'[[package]]\nname = "lu-machinery"\nversion = "0.1.2"\nsource = {{ url = "{url}" }}\n'
        f'wheels = [{{ url = "{url}", hash = "sha256:{"a" * 64}" }}]\n'
    )
    pins = {"2" * 40: {"uv.lock": product_lock}}
    monkeypatch.setattr(proof, "_blobs", lambda *_: pins)

    def tier(changes):
        sha = candidate.commit(parent, {**new, **changes}, title + " (#1)")
        member = gate.Member(gate.Squash(sha, parent, 1), 1, head, gate._timestamp(ENQUEUED_AT), False)
        return gate.member_tier(member, repository=repo)

    assert tier({}) == "trivial"
    pins["2" * 40]["uv.lock"] = product_lock.replace("a" * 64, "b" * 64)
    assert tier({}) == "high"
    pins["2" * 40]["uv.lock"] = product_lock
    for path, addition in [
        ("pyproject.toml", "dependencies = []\n"), ("uv.lock", "# extra\n"), ("package.json", " "),
        ("CHANGELOG.md", "manual\n"), (proof.PIN, "test tests/extra.py\n"), ("extra.txt", "extra\n"),
    ]:
        assert tier({path: new.get(path, "") + addition}) == "high"
    api[f"repos/{product}/pulls/4"]["merged"] = False
    assert tier({}) == "high"
    api.clear()
    assert tier({}) == "high"
