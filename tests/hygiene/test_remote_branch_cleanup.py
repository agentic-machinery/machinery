"""Regression and contract tests for lu_machinery.hygiene.remote_branch_cleanup."""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import yaml

from lu_machinery.hygiene import remote_branch_cleanup as m
from tests.common.github_cache_isolation import isolate_github_client_cache

REPO = "agentic-machinery/machinery"
REPO_ID = 1445647449
HEAD = "a" * 40
OLD = "b" * 40
MOVED = "c" * 40
NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def isolated_github_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yield from isolate_github_client_cache(tmp_path, monkeypatch)


def _branch(name: str = "stale", head: str = OLD, protected: bool = False) -> dict:
    return {"name": name, "commit": {"sha": head}, "protected": protected}


def _pr(
    *,
    repo: str = REPO,
    name: str = "stale",
    number: int = 1,
    state: str = "open",
    head_sha: str = OLD,
    base_name: str = "main",
    head_repo: object = ...,
    base_repo: object = ...,
) -> dict:
    return {
        "number": number,
        "state": state,
        "head": {
            "repo": {"full_name": repo} if head_repo is ... else head_repo,
            "ref": name,
            "sha": head_sha,
        },
        "base": {
            "repo": {"full_name": REPO} if base_repo is ... else base_repo,
            "ref": base_name,
        },
    }


def _keep(text: str = "main\n") -> dict:
    raw = text.encode()
    return {
        "path": m.KEEP_PATH,
        "type": "file",
        "encoding": "base64",
        "sha": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False).hexdigest(),
        "content": base64.b64encode(raw).decode(),
    }


class StubAPI(m.GitHub):
    def __init__(self, *, private: bool = False) -> None:
        super().__init__(REPO, "fixture")
        self.objects: dict[str, dict] = {
            "": {"id": REPO_ID, "full_name": REPO, "private": private, "default_branch": "main"},
            "branches/main": _branch("main", HEAD, True),
            f"contents/{m.KEEP_PATH}?ref={HEAD}": _keep(),
            "branches/stale": _branch("stale", OLD, False),
            f"git/commits/{OLD}": {"sha": OLD, "committer": {"date": "2026-12-20T12:00:00Z"}},
            f"git/commits/{MOVED}": {"sha": MOVED, "committer": {"date": "2026-12-20T12:00:00Z"}},
            f"git/commits/{HEAD}": {"sha": HEAD, "committer": {"date": "2026-12-25T12:00:00Z"}},
        }
        self.pages_by_endpoint: dict[str, list[list[dict]]] = {
            "branches": [[_branch("main", HEAD, True), _branch("stale", OLD, False)]],
            "pulls?state=open": [[]],
        }
        self.calls: list[str] = []
        self.on_get = None

    def get(self, endpoint: str) -> tuple[object, str]:
        self.calls.append(endpoint)
        if self.on_get is not None:
            result = self.on_get(endpoint)
            if result is not None:
                return result
        if "per_page=" in endpoint:
            base, query = endpoint.split("per_page=100&page=")
            base = base.rstrip("?&")
            page = int(query)
            pages = self.pages_by_endpoint.get(base, [[]])
            data = copy.deepcopy(pages[page - 1]) if page <= len(pages) else []
            link = ""
            if page < len(pages):
                sep = "&" if "?" in base else "?"
                link = f'<{m.API}/repos/{self.repo}/{base}{sep}per_page=100&page={page + 1}>; rel="next"'
            return data, link
        return copy.deepcopy(self.objects[endpoint]), ""


def _wire_source_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_SHA", HEAD)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GH_TOKEN", "fixture")
    real_git = m.git

    def source_git(*args: str) -> str:
        if args[0] == "remote":
            return f"https://github.com/{REPO}.git\n"
        if args[0] == "rev-parse":
            return HEAD + "\n"
        return real_git(*args)

    monkeypatch.setattr(m, "git", source_git)


def test_open_pr_cross_page_pagination_shift_retries_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: concurrent PR open during multi-page pulls?state=open listing aborts with malformed open PR."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    pr_100 = _pr(name="other-100", number=100)
    pr_101 = _pr(name="other-101", number=101)
    pr_new = _pr(name="new-102", number=102)
    open_pr_reads = 0

    def on_get(endpoint: str):
        nonlocal open_pr_reads
        if not endpoint.startswith("pulls?state=open"):
            return None
        page = int(endpoint.rsplit("page=", 1)[1])
        if page == 1:
            open_pr_reads += 1
        link = f'<{m.API}/repos/{REPO}/pulls?state=open&per_page=100&page=2>; rel="next"'
        if open_pr_reads == 1:
            return ([pr_100], link) if page == 1 else ([pr_101], "")
        if open_pr_reads == 2:
            # Simulates PR #102 opening between page 1 and page 2, shifting #100 onto page 2.
            return ([pr_100], link) if page == 1 else ([pr_100, pr_101], "")
        return ([pr_new, pr_100], link) if page == 1 else ([pr_101], "")

    api.on_get = on_get
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    report = m.cleanup(api, NOW)
    assert report["failures"] == []
    assert report["deleted"] == []
    assert {"name": "stale", "reason": "eligibility evidence changed"} in report["retained"]
    assert deleted == []
    assert open_pr_reads == 3


def test_open_pr_same_page_duplicate_still_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: malformed duplicate PR number within a single page bypasses fail-closed refusal."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    dup = _pr(name="other", number=5)
    api.pages_by_endpoint["pulls?state=open"] = [[dup, dup]]
    monkeypatch.setattr(m, "delete", lambda _: pytest.fail("deletion after same-page duplicate PR"))

    report = m.cleanup(api, NOW)
    assert report["deleted"] == []
    assert report["failures"] == [{"reason": "malformed open PR"}]


def test_open_pr_persistent_cross_page_shift_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: persistent cross-page pagination shift loops indefinitely or accepts unstable open PRs."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    p1 = _pr(name="other-1", number=1)
    p2 = _pr(name="other-2", number=2)
    api.pages_by_endpoint["pulls?state=open"] = [[p1], [p1, p2]]
    monkeypatch.setattr(m, "delete", lambda _: pytest.fail("deletion after persistent pagination shift"))

    report = m.cleanup(api, NOW)
    assert report["deleted"] == []
    assert report["failures"] == [{"reason": "open PR pagination shifted"}]


def test_branch_cross_page_pagination_shift_retries_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: concurrent branch push during multi-page branches listing aborts with inconsistent inventory."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    branch_reads = 0

    def on_get(endpoint: str):
        nonlocal branch_reads
        if not endpoint.startswith("branches?"):
            return None
        page = int(endpoint.rsplit("page=", 1)[1])
        if page == 1:
            branch_reads += 1
        link = f'<{m.API}/repos/{REPO}/branches?per_page=100&page=2>; rel="next"'
        main_b = _branch("main", HEAD, True)
        stale_b = _branch("stale", OLD, False)
        if branch_reads == 1:
            return ([main_b], link) if page == 1 else ([main_b, stale_b], "")
        return ([main_b], link) if page == 1 else ([stale_b], "")

    api.on_get = on_get
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    report = m.cleanup(api, NOW)
    assert report["failures"] == []
    assert report["deleted"] == [{"name": "stale", "sha": OLD}]
    assert branch_reads == 3


def test_private_repository_refused_by_default_and_allowed_with_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: private repository accepted without --allow-private, refused with it, or ignores visibility flip."""
    api = StubAPI(private=True)
    _wire_source_env(monkeypatch)
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)
    monkeypatch.setattr(m, "GitHub", lambda *args: api)

    assert m.main(["--repo", REPO]) == 1
    default_report = json.loads(capsys.readouterr().out)
    assert default_report["deleted"] == []
    assert default_report["failures"] == [{"reason": "repository identity/public state mismatch"}]

    assert m.main(["--repo", REPO, "--allow-private"]) == 0
    allowed_report = json.loads(capsys.readouterr().out)
    assert allowed_report["failures"] == []
    assert allowed_report["deleted"] == [{"name": "stale", "sha": OLD}]

    deleted.clear()
    repo_reads = 0

    def flip_private(endpoint: str):
        nonlocal repo_reads
        if endpoint == "":
            repo_reads += 1
            if repo_reads == 2:
                api.objects[""]["private"] = False
        return None

    api.on_get = flip_private
    flip_report = m.cleanup(api, NOW, allow_private=True)
    assert flip_report["failures"] == []
    assert flip_report["deleted"] == []
    assert {"name": "stale", "reason": "eligibility evidence changed"} in flip_report["retained"]


def test_protected_prefixes_salvage_and_cto_seat_retained(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: salvage/ or claude/cto-opus56-seat* branches older than 48h deleted by cleanup."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    salvage = "salvage/old-work"
    seat = "claude/cto-opus56-seat56b"
    api.objects[f"branches/{quote(salvage, safe='')}"] = _branch(salvage, OLD, False)
    api.objects[f"branches/{quote(seat, safe='')}"] = _branch(seat, OLD, False)
    api.pages_by_endpoint["branches"] = [[
        _branch("main", HEAD, True),
        _branch(salvage, OLD, False),
        _branch(seat, OLD, False),
        _branch("stale", OLD, False),
    ]]
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    report = m.cleanup(api, NOW)
    assert report["failures"] == []
    assert report["deleted"] == [{"name": "stale", "sha": OLD}]
    retained = {item["name"]: item["reason"] for item in report["retained"]}
    assert retained[salvage] == "ineligible"
    assert retained[seat] == "ineligible"


def test_require_closed_pr_retains_no_pr_and_moved_head_and_deletes_matching_closed_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: --require-closed-pr deletes no-PR or post-PR-pushed branches, or misses exact closed-PR match."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    owner = REPO.split("/", 1)[0]
    for name, head in [("no-pr", OLD), ("moved-head", MOVED), ("matching-pr", OLD)]:
        api.objects[f"branches/{name}"] = _branch(name, head, False)
    api.pages_by_endpoint["branches"] = [[
        _branch("main", HEAD, True),
        _branch("no-pr", OLD, False),
        _branch("moved-head", MOVED, False),
        _branch("matching-pr", OLD, False),
    ]]
    api.pages_by_endpoint[f"pulls?state=closed&head={quote(f'{owner}:no-pr', safe='')}"] = [[]]
    api.pages_by_endpoint[f"pulls?state=closed&head={quote(f'{owner}:moved-head', safe='')}"] = [[
        _pr(name="moved-head", number=11, state="closed", head_sha=OLD),
    ]]
    api.pages_by_endpoint[f"pulls?state=closed&head={quote(f'{owner}:matching-pr', safe='')}"] = [[
        _pr(name="matching-pr", number=12, state="closed", head_sha=OLD),
    ]]
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    report = m.cleanup(api, NOW, require_closed_pr=True)
    assert report["failures"] == []
    assert report["deleted"] == [{"name": "matching-pr", "sha": OLD}]
    retained = {item["name"]: item["reason"] for item in report["retained"]}
    assert retained["no-pr"] == "no matching closed PR"
    assert retained["moved-head"] == "no matching closed PR"


def test_require_closed_pr_refuses_malformed_payload_and_ignores_deleted_fork(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: malformed closed-PR record fails open or deleted-fork head_repo=None crashes/matches."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    owner = REPO.split("/", 1)[0]
    key = f"pulls?state=closed&head={quote(f'{owner}:stale', safe='')}"
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    api.pages_by_endpoint[key] = [[_pr(name="stale", number=20, state="closed", head_sha=OLD, head_repo=None)]]
    report = m.cleanup(api, NOW, require_closed_pr=True)
    assert report["failures"] == []
    assert report["deleted"] == []
    assert {"name": "stale", "reason": "no matching closed PR"} in report["retained"]

    api.pages_by_endpoint[key] = [[_pr(name="stale", number=21, state="open", head_sha=OLD)]]
    bad_report = m.cleanup(api, NOW, require_closed_pr=True)
    assert bad_report["deleted"] == []
    assert bad_report["failures"] == [{"name": "stale", "reason": "malformed closed PR"}]


def test_actual_git_lease_deletion_and_moved_ref_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: git push --force-with-lease fails to delete matching ref or overwrites a moved ref."""
    remote = tmp_path / "owned.git"
    local = tmp_path / "local"
    local.mkdir()

    def run(*args: str, cwd: Path = local) -> str:
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, timeout=30).strip()

    run("init", "--bare", str(remote))
    run("init", "--initial-branch=main")
    run("config", "core.hooksPath", "/dev/null")
    run("config", "user.email", "fixture@example.invalid")
    run("config", "user.name", "Fixture")
    run("remote", "add", "origin", str(remote))
    run("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "first")
    first = run("rev-parse", "HEAD")
    run("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "second")
    second = run("rev-parse", "HEAD")
    run("fetch", str(local), f"{first}:refs/heads/matching", f"{second}:refs/heads/moved", cwd=remote)

    monkeypatch.chdir(local)
    m.delete(m.Candidate("matching", first, NOW, False))
    assert run("ls-remote", "origin", "refs/heads/matching") == ""
    with pytest.raises(m.Unknown):
        m.delete(m.Candidate("moved", first, NOW, False))
    assert run("ls-remote", "origin", "refs/heads/moved") == f"{second}\trefs/heads/moved"


def test_machinery_workflow_and_keep_file_contract() -> None:
    """Defect class: stale-branch-cleanup workflow drops least-privilege guards/--require-closed-pr or keep file has bad ref."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/stale-branch-cleanup.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    job = workflow["jobs"]["cleanup"]
    assert job["if"] == "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    assert job["permissions"] == {"contents": "write", "pull-requests": "read"}
    checkout = job["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    run_step = job["steps"][-1]
    assert "--require-closed-pr" in run_step["run"]
    assert "LU_GITHUB_CACHE_DIR" in run_step["env"]

    keep_lines = [
        line
        for line in (ROOT / m.KEEP_PATH).read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    assert "main" in keep_lines
    for entry in keep_lines:
        assert m.branch_name(entry) == entry


def test_merge_queue_branches_skipped_before_read_and_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: gh-readonly-queue/ branches are read via per-branch API calls or disrupt cleanup when they vanish."""
    api = StubAPI()
    _wire_source_env(monkeypatch)
    queue_branch = f"gh-readonly-queue/main/pr-3529-{HEAD}"
    branch_list_reads = 0

    def on_get(endpoint: str):
        nonlocal branch_list_reads
        if endpoint.startswith("branches/gh-readonly-queue"):
            raise AssertionError(f"merge queue branch must not be read: {endpoint}")
        if endpoint.startswith("branches?"):
            branch_list_reads += 1
            if branch_list_reads == 1:
                return [
                    _branch("main", HEAD, True),
                    _branch(queue_branch, HEAD, True),
                    _branch("stale", OLD, False),
                ], ""
            # Queue branch disappears before the pre-delete evidence reread.
            return [_branch("main", HEAD, True), _branch("stale", OLD, False)], ""
        return None

    api.on_get = on_get
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    report = m.cleanup(api, NOW)
    assert report["failures"] == []
    assert report["deleted"] == [{"name": "stale", "sha": OLD}]
    retained = {item["name"]: item["reason"] for item in report["retained"]}
    assert retained[queue_branch] == "merge queue branch"
    assert not any(call.startswith("branches/gh-readonly-queue") for call in api.calls)

    evidence, _ = m.read_evidence(api)
    assert not m.eligible(m.Candidate(queue_branch, OLD, NOW - timedelta(days=5), False), evidence, REPO, NOW)


def test_vanished_branch_404_ignored_while_other_errors_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: branch deleted (HTTP 404) between listing and read aborts cleanup, or non-404/commit errors fail open."""
    _wire_source_env(monkeypatch)
    client = m.GitHub(REPO, "fixture")
    objects: dict[str, dict] = {
        "": {"id": REPO_ID, "full_name": REPO, "private": False, "default_branch": "main"},
        "branches/main": _branch("main", HEAD, True),
        f"contents/{m.KEEP_PATH}?ref={HEAD}": _keep(),
        "branches/vanished-reread": _branch("vanished-reread", OLD, False),
        "branches/stale": _branch("stale", OLD, False),
        "branches/missing-commit": _branch("missing-commit", MOVED, False),
        f"git/commits/{OLD}": {"sha": OLD, "committer": {"date": "2026-12-20T12:00:00Z"}},
        f"git/commits/{HEAD}": {"sha": HEAD, "committer": {"date": "2026-12-25T12:00:00Z"}},
    }
    branch_listing: list[dict] = [
        _branch("main", HEAD, True),
        _branch("vanished-first", OLD, False),
        _branch("vanished-reread", OLD, False),
        _branch("stale", OLD, False),
    ]
    reread_count = 0
    error_status: dict[str, int] = {"branches/vanished-first": 404}

    def open_request(request, timeout):
        nonlocal reread_count
        root = f"{m.API}/repos/{REPO}"
        endpoint = "" if request.full_url == root else request.full_url.removeprefix(f"{root}/")
        parsed = urlsplit(endpoint)
        query = parse_qs(parsed.query)
        status = 200
        if endpoint == "branches/vanished-reread":
            reread_count += 1
            if reread_count == 2:
                status = 404
        elif endpoint in error_status:
            status = error_status[endpoint]
        if status != 200:
            payload = {"message": "Not Found" if status == 404 else "Server Error"}
        elif "page" in query:
            payload = branch_listing if parsed.path == "branches" else []
        else:
            payload = objects[endpoint]
        response = io.BytesIO(json.dumps(payload).encode())
        response.status = status
        response.headers = {}
        return response

    monkeypatch.setattr(client.opener, "open", open_request)
    deleted: list[m.Candidate] = []
    monkeypatch.setattr(m, "delete", deleted.append)

    report = m.cleanup(client, NOW)
    assert report["failures"] == []
    assert report["deleted"] == [{"name": "stale", "sha": OLD}]
    retained = {item["name"]: item["reason"] for item in report["retained"]}
    assert retained["vanished-first"] == "gone before read"
    assert retained["vanished-reread"] == "gone before read"

    # A non-404 error on a branch read must still stop the run.
    deleted.clear()
    branch_listing[:] = [_branch("main", HEAD, True), _branch("broken", OLD, False), _branch("stale", OLD, False)]
    error_status.clear()
    error_status["branches/broken"] = 500
    err_report = m.cleanup(client, NOW)
    assert err_report["deleted"] == []
    assert err_report["failures"] == [{"name": "broken", "reason": "API unavailable or malformed"}]

    # A 404 on a commit object (not a vanished branch) must still stop the run.
    deleted.clear()
    branch_listing[:] = [_branch("main", HEAD, True), _branch("missing-commit", MOVED, False), _branch("stale", OLD, False)]
    error_status.clear()
    error_status[f"git/commits/{MOVED}"] = 404
    commit_404_report = m.cleanup(client, NOW)
    assert commit_404_report["deleted"] == []
    assert commit_404_report["failures"] == [{"name": "missing-commit", "reason": "API unavailable or malformed"}]
