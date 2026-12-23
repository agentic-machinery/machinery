"""The advisory watch, replaying the domutils and pypdf advisories of 2026-12-22 as OSV published them (#3321)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.common.github_client import Result
from lu_machinery.security import advisory_match, advisory_watch, alerts

SLUG = "kube-dojo/kube-dojo.github.io"
START = datetime(2026, 12, 23, 2, 50, tzinfo=UTC)
REPOS = {"kube-dojo": {"milestone": "KubeDojo lane"}}
RECORDED = {
    ("npm", "domutils"): {
        "id": "GHSA-42h4-gpjh-8xhf", "aliases": ["CVE-2026-145165"],
        "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H"}],
        "database_specific": {"severity": "HIGH"},
        "affected": [{"package": {"name": "domutils", "ecosystem": "npm"},
                      "ranges": [{"type": "SEMVER", "events": [{"introduced": "1.3.0"}, {"fixed": "4.1.0"}]}]}],
    },
    ("PyPI", "pypdf"): {
        "id": "GHSA-vxwm-8m4v-3m2w", "aliases": ["CVE-2026-150312"],
        "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H"}],
        "database_specific": {"severity": "HIGH"},
        "affected": [{"package": {"name": "pypdf", "ecosystem": "PyPI"},
                      "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.2.0"}]}]}],
    },
}


class World:
    """GitHub, OSV and the three commands, as one tick sees them."""

    def __init__(self, tmp_path, monkeypatch):
        self.files = {}
        self.lock(domutils="3.2.2", pypdf="7.4.0")
        self.pulls = [self.pull(7, "claude/lesson")]
        self.issues, self.calls, self.osv_up, self.dispatch_reply = [], [], True, (0, "started")
        self.refused_sha, self.issue_refused, self.during_scan = "", False, None
        self.state_dir, self.tasks = tmp_path / "watch", tmp_path / "tasks"
        self.state_dir.mkdir()
        self.tasks.mkdir()
        monkeypatch.setattr(advisory_watch, "tasks_dir", lambda: self.tasks)
        worker = alerts.WorkerSelection("r", "s", "n", "m", "w", "f", "codex", "t", "high", ("dispatch",), "d")
        monkeypatch.setattr(alerts, "select_security_worker", lambda: worker)

    @staticmethod
    def pull(number, branch):
        repo = {"full_name": SLUG}
        return {"number": number, "head": {"ref": branch, "sha": f"{number:040x}", "repo": repo}, "base": {"repo": repo}}

    def lock(self, *, domutils, pypdf, nested=None):
        packages = {"node_modules/domutils": {"version": domutils}}
        if nested:
            packages["node_modules/htmlparser2/node_modules/domutils"] = {"version": nested}
        self.files["package-lock.json"] = json.dumps({"packages": packages})
        self.files["uv.lock"] = f'[[package]]\nname = "pypdf"\nversion = "{pypdf}"\n'

    def request(self, method, endpoint, **_kwargs):
        path = endpoint.removeprefix(f"repos/{SLUG}/")
        if path.startswith("git/trees/"):
            return Result(value={"truncated": False, "tree": [{"path": n, "type": "blob", "sha": n} for n in self.files]})
        if path.startswith("git/blobs/"):
            return Result(value={"content": base64.b64encode(self.files[path[10:]].encode()).decode()})
        if path.startswith("pulls?"):
            return Result(value=self.pulls)
        return Result(value=self.issues if path.startswith("issues?") else self.issues[0])

    def fetch(self, url, body, _timeout):
        if not self.osv_up:
            raise advisory_match.FeedReadError("timeout")
        if self.during_scan:
            self.during_scan = self.during_scan()
        if url == advisory_match.OSV_QUERYBATCH_URL:
            found = [RECORDED[q["package"]["ecosystem"], q["package"]["name"]] for q in json.loads(body)["queries"]]
            return json.dumps({"results": [{"vulns": [{"id": row["id"]}]} for row in found]}).encode()
        return json.dumps(next(row for row in RECORDED.values() if url.endswith(row["id"]))).encode()

    def run(self, argv, stdin):
        verb = next(word for word in ("issue-create", "issue-edit", "commit-status", "channel", "dispatch") if word in argv)
        self.calls.append((verb, list(argv), stdin or ""))
        if verb == "issue-create" and self.issue_refused:
            return 1, "github_unavailable"
        if verb == "issue-create":
            self.issues.append({"number": 12, "title": advisory_watch.ISSUE_TITLE, "body": stdin, "author_association": "MEMBER"})
            return 0, f"https://github.com/{SLUG}/issues/12"
        if verb == "issue-edit":
            self.issues[0]["body"] = stdin
        if verb == "commit-status" and self.refused_sha in argv:
            return 1, "commit not found"
        return self.dispatch_reply if verb == "dispatch" else (0, "")

    def tick(self, minutes):
        """Run one tick and return its calls grouped by verb."""
        self.calls = []
        self.result = advisory_watch.tick(repos=REPOS, state_dir=self.state_dir, client=self, run=self.run,
                                          fetcher=self.fetch, now=START + timedelta(minutes=minutes))["kube-dojo"]
        for verb, argv, stdin in self.calls:
            if verb.startswith(("issue", "commit")):  # everything public
                assert not any(word in f"{argv} {stdin}" for word in ("domutils", "pypdf", "GHSA", "CVE", "3.2.2", "2.8.0", "4.1.0"))
        return {verb: [(a, s) for v, a, s in self.calls if v == verb] for verb in {v for v, _, _ in self.calls}}

    def record(self, task_id, status="done"):
        (self.tasks / f"{task_id}.json").write_text(json.dumps({"task_id": task_id, "status": status}), encoding="utf-8")


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_new_advisory_gets_one_issue_and_one_task_and_waiting_pulls_name_them(world):
    """Defect class: a finding without an owner, a second task for it, or package details on a public page."""
    world.lock(domutils="3.2.2", pypdf="7.4.0", nested="2.8.0")
    first = world.tick(0)
    assert len(first["issue-create"]) == len(first["dispatch"]) == 1
    argv = first["dispatch"][0][0]
    assert argv[argv.index("--task-id") + 1] == "advisory-fix-kube-dojo-12-1"
    assert [argv[i + 1] for i, word in enumerate(argv) if word == "--owned-path"] == ["package-lock.json", "package.json"]
    detail = "domutils 3.2.2 (fixed in 4.1.0), 2.8.0 (fixed in 4.1.0); CVE-2026-145165, GHSA-42h4-gpjh-8xhf (high); package-lock.json"
    assert detail in first["channel"][0][1]
    assert detail in (world.state_dir / "advisory-fix-kube-dojo-12-1.md").read_text(encoding="utf-8")
    assert "issue #12. Do not analyse" in first["commit-status"][0][0][-1]

    world.pulls.append(world.pull(15, "codex/advisory-fix-kube-dojo-12-1"))
    second = world.tick(31)
    assert set(second) == {"issue-edit", "commit-status"}
    assert "Wait for: #15" in second["issue-edit"][0][1]
    assert len(second["commit-status"]) == 1  # the fix pull request is not waiting for itself
    assert "issue #12, wait for PR #15" in second["commit-status"][0][0][-1]
    assert world.tick(36) == {}

    world.record("advisory-fix-kube-dojo-12-1")
    assert set(world.tick(62)) == {"channel"}  # still on main: claude-cto hears it, no second task

    world.lock(domutils="4.1.2", pypdf="7.4.0")
    last = world.tick(93)
    assert set(last) == {"commit-status"}
    assert "is on main (issue #12)" in last["commit-status"][0][0][-1]
    assert world.tick(124) == {}

    world.lock(domutils="3.2.2", pypdf="7.4.0")  # a revert brings it back: a new task, and the issue names its pull request
    assert len(world.tick(155)["dispatch"]) == 1
    world.pulls.append(world.pull(21, "codex/advisory-fix-kube-dojo-12-2"))
    assert "Wait for: #21" in world.tick(160)["issue-edit"][0][1]


def test_finding_during_a_running_task_goes_to_that_task_and_is_not_lost(world):
    """Defect class: two tasks edit the same lock files, or a late finding stays without a task."""
    world.tick(0)
    world.lock(domutils="3.2.2", pypdf="6.21.4")
    late = world.tick(31)
    assert "dispatch" not in late
    (to_owner, details), (to_task, pointer) = late["channel"]
    assert (to_owner[to_owner.index("--recipient") + 1], to_task[to_task.index("--recipient") + 1]) == (
        "claude-cto", "advisory-fix-kube-dojo-12-1")
    assert "pypdf 6.21.4 (fixed in 7.2.0)" in details
    assert "pypdf" not in pointer and "GHSA" not in pointer and "Ask claude-cto" in pointer
    world.record("advisory-fix-kube-dojo-12-1", "running")
    assert "dispatch" not in world.tick(451)  # it waited for capacity and still runs after more than six hours
    world.record("advisory-fix-kube-dojo-12-1")
    started = world.tick(482)["dispatch"]
    assert len(started) == 1
    brief = (world.state_dir / "advisory-fix-kube-dojo-12-2.md").read_text(encoding="utf-8")
    assert "pypdf 6.21.4" in brief
    assert "domutils" not in brief
    assert "dispatch" not in world.tick(513)


def test_fix_merged_between_two_scans_alerts_nobody_and_starts_nothing(world):
    """Defect class: an ended task is judged by findings read before its fix was merged."""
    world.tick(0)
    world.lock(domutils="3.2.2", pypdf="6.21.4")
    world.tick(31)  # the running task hears of the second finding
    world.lock(domutils="4.1.2", pypdf="7.4.0")
    world.record("advisory-fix-kube-dojo-12-1")
    assert set(world.tick(36)) == {"commit-status"}  # the next scan is due at 61
    assert world.result == "findings=0"


def test_task_that_ends_during_a_scan_is_judged_by_the_next_one(world):
    """Defect class: a message or task for a finding that was fixed while main was being read."""
    world.tick(0)
    world.lock(domutils="3.2.2", pypdf="6.21.4")

    def merge_and_end():
        world.lock(domutils="4.1.2", pypdf="7.4.0")
        world.record("advisory-fix-kube-dojo-12-1")

    world.during_scan = merge_and_end
    assert world.tick(31) == {}
    assert set(world.tick(36)) == {"commit-status"}
    assert world.result == "findings=0"


def test_tick_stopped_after_the_start_reads_main_before_it_retries(world, monkeypatch):
    """Defect class: an interrupted start is retried with findings that the task has fixed since."""
    run = world.run

    def stop_after_start(argv, stdin):
        result = run(argv, stdin)
        if "--task-id" in argv:
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(world, "run", stop_after_start)
    with pytest.raises(KeyboardInterrupt):
        world.tick(0)
    monkeypatch.setattr(world, "run", run)
    world.lock(domutils="4.1.2", pypdf="7.4.0")
    assert world.tick(5) == {}
    assert world.result == "findings=0"


def test_alias_added_later_does_not_make_the_finding_new(world, monkeypatch):
    """Defect class: OSV adds a CVE to a published advisory and the same finding gets a second task."""
    row = RECORDED["npm", "domutils"]
    monkeypatch.setitem(RECORDED, ("npm", "domutils"), {**row, "aliases": []})
    world.tick(0)
    world.record("advisory-fix-kube-dojo-12-1")
    world.tick(5)
    monkeypatch.setitem(RECORDED, ("npm", "domutils"), row)
    renamed = world.tick(36)
    assert set(renamed) == {"channel"}  # only claude-cto, with the CVE
    assert "CVE-2026-145165" in renamed["channel"][0][1]
    assert world.result == "findings=1"


def test_closed_fix_pull_request_is_no_longer_named(world):
    """Defect class: workers wait for a pull request that was closed without a merge."""
    world.tick(0)
    world.pulls.append(world.pull(15, "codex/advisory-fix-kube-dojo-12-1"))
    assert "wait for PR #15" in world.tick(5)["commit-status"][0][0][-1]
    world.pulls.pop()
    assert world.tick(10) == {}  # it may be merged: the next tick reads main
    after = world.tick(15)
    assert advisory_watch.WAIT_LINE in after["issue-edit"][0][1]
    assert after["commit-status"][0][0][-1] == "Security fix for main: issue #12. Do not analyse it here."


def test_later_finding_never_points_to_the_issue_of_an_earlier_one(world):
    """Defect class: the numbers of a finished fix reach pull requests that wait for the next one."""
    world.tick(0)
    world.lock(domutils="4.1.2", pypdf="7.4.0")
    world.tick(31)
    world.issues.clear()
    world.lock(domutils="4.1.2", pypdf="6.21.4")
    world.issue_refused = True
    refused = world.tick(62)
    assert set(refused) == {"channel", "issue-create"}  # claude-cto knows of it even while no issue can be opened
    assert "pypdf 6.21.4" in refused["channel"][0][1]
    assert world.result.startswith("error: issue-create failed")


def test_refused_start_is_retried_under_the_same_task_id(world):
    """Defect class: a start refused for capacity drops the finding or doubles the issue, or one refused status hides the rest."""
    world.pulls.append(world.pull(8, "codex/other"))
    world.refused_sha = world.pulls[0]["head"]["sha"]
    world.dispatch_reply = (3, "host admission refused")
    refused = world.tick(0)
    assert world.result.startswith("error: fix task not started")
    assert len(refused["commit-status"]) == 2
    world.dispatch_reply = (2, "task id already exists; choose a new task id")
    again = world.tick(5)
    assert "issue-create" not in again
    assert again["dispatch"][0][0] == refused["dispatch"][0][0]
    assert "dispatch" not in world.tick(10)


def test_unreadable_scan_is_an_error_and_accepted_findings_open_nothing(world):
    """Defect class: an unreadable feed reads as a clean main, or an accepted advisory opens a task."""
    world.osv_up = False
    assert world.tick(0) == {}
    assert world.result == "error: osv_timeout"
    assert "has not read main" in world.tick(61)["channel"][0][1]
    world.osv_up = True
    accepted = "vulnerabilities:\n  - id: GHSA-42h4-gpjh-8xhf\n"
    world.files["scripts/config/npm-audit-ignore.yaml"] = accepted
    assert world.tick(66) == {}
    assert world.result == "findings=0"
    del world.files["scripts/config/npm-audit-ignore.yaml"]
    world.files["tests/fixtures/npm-audit-ignore.yaml"] = accepted  # no check reads this one
    world.files[".trivyignore"] = "# reason\nGHSA-42h4-gpjh-8xhf exp:2020-01-01\n"
    world.tick(97)
    assert world.result == "findings=1"
