"""Strict merge-check transport regressions for #9358; no network calls."""

import json
import subprocess
from pathlib import Path

import pytest

from lu_machinery.opsec.prepublish import PublishBlocked
from lu_machinery.publish import github as pub
from lu_machinery.publish.merge_guard import ensure_merge_ready
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.test_ci_recovery import setup  # noqa: F401


def merge_with_checks(stdout, returncode=0):
    def runner(args, **kwargs):
        if args[1] == "api":
            checks = json.loads(stdout)
            if "/check-runs?" in args[4]:
                body = {"total_count": len(checks), "check_runs": [
                    {"name": row["name"], "head_sha": "a" * 40,
                     "status": "in_progress" if row["bucket"] == "pending" else "completed",
                     "conclusion": "" if row["bucket"] == "pending" else
                         "failure" if row["bucket"] == "fail" else "success",
                     "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": i},
                     "details_url": f"https://github.com/unit/public/actions/runs/{i}/job/{i}"}
                    for i, row in enumerate(checks, 1)
                ]}
            else:
                i = int(args[4].rsplit("/", 1)[1])
                body = {"id": i, "head_sha": "a" * 40, "check_suite_id": i,
                        "workflow_id": i, "name": checks[i - 1].get("workflow")}
            return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
        if args[2] == "view":
            meta = {"number": 1, "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": "a" * 40}
            if "headRefOid,statusCheckRollup" in args:
                checks = json.loads(stdout)
                meta["statusCheckRollup"] = [
                    {"__typename": "CheckRun", "name": row["name"],
                     "detailsUrl": f"https://github.com/unit/public/actions/runs/{i}/job/{i}",
                     "status": "IN_PROGRESS" if row["bucket"] == "pending" else "COMPLETED",
                     "conclusion": "" if row["bucket"] == "pending" else
                         "FAILURE" if row["bucket"] == "fail" else "SUCCESS"}
                    for i, row in enumerate(checks, 1)
                ]
            return subprocess.CompletedProcess(args, 0, json.dumps(meta), "")
        assert args[2] == "checks"
        return subprocess.CompletedProcess(args, returncode, stdout, "")

    return ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})


@pytest.mark.parametrize("stdout", ["", " \n\t", "not JSON", "[", "null", "{}"])
def test_unestablished_check_state_is_refused(stdout):
    with pytest.raises(PublishBlocked, match="cannot establish check state"):
        merge_with_checks(stdout)


_NO_CHECKS = "OPSEC: merge refused: NO_CHECKS: the head has no blocking check."


@pytest.mark.parametrize("returncode,stdout,rollup", [
    (0, "[]", None),
    # gh's real answer for a head with no checks: exit 1, no output ("no checks reported").
    (1, "", []),
])
def test_head_without_a_blocking_check_is_refused(returncode, stdout, rollup):
    """Defect class: a head whose CI never ran (zero checks) passed as all-green."""
    def runner(args, **kwargs):
        if args[2] == "checks":
            return subprocess.CompletedProcess(args, returncode, stdout, "no checks reported" if returncode else "")
        meta = {"number": 1, "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": "a" * 40}
        if "headRefOid,statusCheckRollup" in args:
            assert rollup is not None, "an empty complete check list needs no rollup read"
            meta = {"headRefOid": "a" * 40, "statusCheckRollup": rollup}
        return subprocess.CompletedProcess(args, 0, json.dumps(meta), "")

    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == _NO_CHECKS


@pytest.mark.parametrize("returncode", [2, 3])
def test_valid_json_with_transport_failure_is_refused(returncode):
    with pytest.raises(PublishBlocked, match="cannot establish check state"):
        merge_with_checks("[]", returncode)


@pytest.mark.parametrize("returncode,bucket", [(1, "fail"), (8, "pending")])
def test_known_nonzero_check_statuses_still_block(returncode, bucket):
    with pytest.raises(PublishBlocked):
        merge_with_checks(json.dumps([{"name": "CI Gate", "bucket": bucket}]), returncode)


def test_empty_json_check_list_with_exit_code_1_is_refused():
    with pytest.raises(PublishBlocked, match="cannot establish check state"):
        merge_with_checks("[]", returncode=1)


@pytest.mark.parametrize("identity", [
    {"workflow": "CI"}, {}, {"workflow": None}, {"workflow": ""}, {"workflow": "Nightly"}, {"workflowName": "CI"},
])
def test_failing_continue_on_error_job_blocks_merge(monkeypatch, tmp_path, identity):
    """Defect class: ci.yml's continue-on-error flag exempts a failing job's check from the merge guard (C-6339)."""
    from lu_machinery.ci import advisory_checks

    workflow = tmp_path / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_bytes((Path(__file__).resolve().parents[2] / "tests/fixtures/ci_advisory_workflow.yml").read_bytes())
    monkeypatch.setattr(advisory_checks, "product_root", lambda *_args, **_kwargs: tmp_path)
    checks = [
        {"name": "CI Gate", "bucket": "pass"},
        {"name": "Component shadow (advisory)", "bucket": "fail", **identity},
    ]
    with pytest.raises(PublishBlocked, match=r"merge refused: FAILING checks\."):
        merge_with_checks(json.dumps(checks), returncode=1)


# --- Head-bound check judgment ------------------------------------------------------------

HEAD = "a" * 40
VENDOR_APP = {"id": 987654, "slug": "example-vendor-app"}
VENDOR_NAME = "Vendor check"
ROWS = [{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}, {"name": VENDOR_NAME, "bucket": "pending"}]


BOUND_ROLLUP = [
    {"__typename": "CheckRun", "name": "CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "workflowName": "CI"},
    {"__typename": "CheckRun", "name": VENDOR_NAME, "status": "IN_PROGRESS", "conclusion": "", "workflowName": ""},
]
# A repeated name without workflow identity: judging it needs the exact-head REST check runs.
DUPLICATE_DETAILS = "https://github.com/unit/public/actions/runs/12/job/22"
DUPLICATE_ROLLUP = [{"__typename": "CheckRun", "name": "Body guard", "status": "COMPLETED", "conclusion": "SUCCESS",
                     "detailsUrl": DUPLICATE_DETAILS}] * 2
CHECK_RUNS = f"repos/unit/public/commits/{HEAD}/check-runs?filter=all&per_page=100"


def bound_runner(calls, *, head=HEAD, error=None, bound=None, documents=None):
    def runner(args, **kwargs):
        calls.append(args)
        if args[2:5] == ["view", "1", "--json"] and args[5] == "headRefOid,statusCheckRollup":
            reply = {"headRefOid": head, "statusCheckRollup": BOUND_ROLLUP} if bound is None else bound
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), "")
        if args[2] == "view":
            return subprocess.CompletedProcess(args, 0, json.dumps({"number": 1, "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": head}), "")
        if args[2] == "checks":
            return subprocess.CompletedProcess(args, 8, json.dumps(ROWS), "")
        if error is not None:
            raise error
        if args[:4] == ["gh", "api", "--method", "GET"] and args[4] in (documents or {}):
            return subprocess.CompletedProcess(args, 0, json.dumps(documents[args[4]]), "")
        return subprocess.CompletedProcess(args, 1, "", "HTTP 404")

    return runner


@pytest.mark.parametrize(
    ("run_slug", "rollup_slug", "accepted"),
    [
        ("unit/public", "unit/public", True),
        ("neworg/public", "neworg/public", True),
        ("unit/public", "neworg/public", True),
        ("evil/public", "evil/public", False),
        ("unit/public", "evil/public", False),
    ],
)
def test_publisher_binds_canonical_check_urls_distinct_from_vendor_details(monkeypatch, run_slug, rollup_slug, accepted):
    """A rollup detailsUrl that is the run's canonical html_url binds it, not only its vendor details_url.

    Defect class: a payload naming the other baked slug of the same repository is refused, or a slug
    with the same repository name under another owner is accepted (canonical check URL under run_slug
    in the REST read and rollup_slug in the separate rollup read).
    """
    from tests.test_fleet_repos import transferred_catalog

    transferred_catalog(monkeypatch, github="unit/public", alternate="neworg/public")
    calls = []
    old = {"name": "Body guard", "head_sha": HEAD, "status": "completed", "conclusion": "cancelled",
           "started_at": "2026-10-23T20:00:00Z", "check_suite": {"id": 1},
           "app": {"id": 15368, "slug": "github-actions"},
           "details_url": "https://github.com/unit/public/actions/runs/11/job/21"}
    current = {**old, "conclusion": "success", "started_at": "2026-10-23T21:00:00Z",
               "check_suite": {"id": 2}, "details_url": "https://github.com/unit/public/actions/runs/12/job/22"}
    rest = [current, old,
            {"name": "CI Gate", "head_sha": HEAD, "status": "completed", "conclusion": "success",
             "details_url": "https://github.com/unit/public/runs/23"},
            {"name": VENDOR_NAME, "head_sha": HEAD, "status": "completed", "conclusion": "success", "app": VENDOR_APP,
             "id": 24, "html_url": f"https://github.com/{run_slug}/runs/24",
             "details_url": "https://example.invalid/gh/unit/public/trails/7"}]
    rollup = [{"__typename": "CheckRun", "name": row["name"], "status": row["status"].upper(),
               "conclusion": str(row.get("conclusion") or "").upper(),
               "detailsUrl": row.get("html_url", row["details_url"]).replace(f"/{run_slug}/", f"/{rollup_slug}/")}
              for row in rest]
    rollup.append({"__typename": "StatusContext", "context": "external-status", "state": "SUCCESS"})
    documents = {CHECK_RUNS: {"total_count": len(rest), "check_runs": rest},
                 "repos/unit/public/actions/runs/11": {"id": 11, "head_sha": HEAD, "check_suite_id": 1,
                                                       "workflow_id": 7, "name": "Body guard"},
                 "repos/unit/public/actions/runs/12": {"id": 12, "head_sha": HEAD, "check_suite_id": 2,
                                                       "workflow_id": 7, "name": "Body guard"}}
    runner = bound_runner(calls, bound={"headRefOid": HEAD, "statusCheckRollup": rollup}, documents=documents)
    if not accepted:
        with pytest.raises(PublishBlocked):
            ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={}, match_head=HEAD)
        return
    assert ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={}, match_head=HEAD) == HEAD
    assert [call[1:6] for call in calls] == [
        ["pr", "view", "1", "--json", "number,isDraft,headRefOid,mergeStateStatus"],
        ["pr", "checks", "1", "--json", "name,bucket,state,workflow"],
        ["pr", "view", "1", "--json", "headRefOid,statusCheckRollup"],
        ["api", "--method", "GET", CHECK_RUNS],
        ["api", "--method", "GET", "repos/unit/public/actions/runs/12"],
        ["api", "--method", "GET", "repos/unit/public/actions/runs/11"]]


@pytest.mark.parametrize("bound", [
    {"headRefOid": "b" * 40, "statusCheckRollup": BOUND_ROLLUP},
    {"statusCheckRollup": BOUND_ROLLUP},
    {"headRefOid": HEAD, "statusCheckRollup": None},
    {"headRefOid": HEAD},
    [],
])
def test_publisher_refuses_rows_not_bound_to_the_metadata_head(bound):
    calls = []
    runner = bound_runner(calls, bound=bound)
    with pytest.raises(PublishBlocked, match="cannot establish check state"):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={}, match_head=HEAD)
    assert all(call[1] != "api" for call in calls)


def test_publisher_judges_the_bound_rollup_not_the_headless_rows():
    red = [{**BOUND_ROLLUP[0], "conclusion": "FAILURE"}, BOUND_ROLLUP[1]]
    runner = bound_runner([], bound={"headRefOid": HEAD, "statusCheckRollup": red})
    with pytest.raises(PublishBlocked, match=r"merge refused: FAILING checks\."):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})


OLD_CLIENT = (
    "unknown flag: --json\n\nUsage:  gh pr checks [<number> | <url> | <branch>] [flags]\n\n"
    "Flags:\n      --fail-fast         Exit watch mode on first check failure\n"
)


@pytest.mark.parametrize("rollup,refusal", [
    (None, "cannot establish check state"), ({}, "cannot establish check state"),
    ("", "cannot establish check state"), (False, "cannot establish check state"),
    (0, "cannot establish check state"), ([], "NO_CHECKS"),
])
def test_publisher_old_client_rollup_must_be_a_list(rollup, refusal):
    def runner(args, **kwargs):
        if args[2] == "checks":
            return subprocess.CompletedProcess(args, 1, "", OLD_CLIENT)
        if "headRefOid,statusCheckRollup" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps({"headRefOid": HEAD, "statusCheckRollup": rollup}), "")
        return subprocess.CompletedProcess(args, 0, json.dumps({"number": 1, "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": HEAD}), "")

    with pytest.raises(PublishBlocked, match=refusal):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})


def test_changed_reviewed_head_refuses_whatever_the_checks_say():
    runner = bound_runner([])
    with pytest.raises(PublishBlocked, match="reviewed head changed"):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={}, match_head="b" * 40)


def test_rate_limit_during_a_check_run_read_is_not_masked():
    from lu_machinery.common.github_client import GitHubRateLimited

    limited = GitHubRateLimited(None, "fixture")
    runner = bound_runner([], error=limited, bound={"headRefOid": HEAD, "statusCheckRollup": DUPLICATE_ROLLUP})
    with pytest.raises(GitHubRateLimited):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})


def test_garbage_check_run_reply_is_refused():
    base = bound_runner([], bound={"headRefOid": HEAD, "statusCheckRollup": DUPLICATE_ROLLUP})

    def runner(args, **kwargs):
        if args[1] == "api":
            return subprocess.CompletedProcess(args, 0, "not JSON", "")
        return base(args, **kwargs)

    with pytest.raises(PublishBlocked, match="cannot establish check state"):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})


# --- pr-merge's own read transport over a multi-page head ------------------------------------
# The publisher sends the guard's reads through merge_readiness_runner, where github_client
# translates `gh pr view --json statusCheckRollup` and `gh api` into REST pages. A head with
# more check runs than one page must reach the verdict a plain gh runner reaches.

API = "https://api.github.com/"
ACTIONS = {"id": 15368, "slug": "github-actions"}


def _check_run(number, name="", **fields):
    return {"id": number, "name": name or f"Job {number}", "head_sha": HEAD, "status": "completed",
            "conclusion": "success", "html_url": f"https://github.com/unit/public/runs/{number}",
            "details_url": f"https://example.invalid/{number}", "started_at": "2026-10-28T16:00:00Z", **fields}


def _multi_page_head(runs, *, second_total=None):
    """REST documents for a head whose check runs span two pages of 100."""
    pull = {"number": 1, "state": "open", "draft": False, "mergeable_state": "clean", "head": {"sha": HEAD, "ref": "fix", "repo": {"full_name": "unit/public"}},
            "base": {"ref": "main", "repo": {"full_name": "unit/public"}}}
    documents = {"repos/unit/public/pulls/1": (pull, None),
                 f"repos/unit/public/commits/{HEAD}/status?per_page=100": ({"total_count": 0, "statuses": []}, None)}
    for endpoint in (f"repos/unit/public/commits/{HEAD}/check-runs?per_page=100",
                     f"repos/unit/public/commits/{HEAD}/check-runs?filter=all&per_page=100"):
        documents[endpoint] = ({"total_count": len(runs), "check_runs": runs[:100]}, f"{API}{endpoint}&page=2")
        documents[endpoint + "&page=2"] = ({"total_count": second_total or len(runs), "check_runs": runs[100:]}, None)
    return documents


def _publisher_transport(tmp_path, monkeypatch, documents, checks):
    """merge_readiness_runner over a real GitHubClient whose HTTP and native gh are fixtures."""
    from lu_machinery.common import github_client as gh
    from lu_machinery.publish.github import merge_readiness_runner

    real_client, requested = gh.GitHubClient, []

    def transport(method, endpoint, headers, body, timeout):
        path = endpoint.removeprefix(API)
        requested.append(path)
        if path not in documents:
            return gh.Response(404, {"X-RateLimit-Remaining": "5000"}, b'{"message": "Not Found"}')
        value, link = documents[path]
        reply = {"ETag": f'"{len(requested)}"', "X-RateLimit-Remaining": "5000", "X-RateLimit-Reset": "2000"}
        if link:
            reply["Link"] = f'<{link}>; rel="next"'
        return gh.Response(200, reply, json.dumps(value).encode())

    def native(args, **kwargs):
        assert args[1:3] == ["pr", "checks"], args
        return subprocess.CompletedProcess(args, 0, json.dumps(checks).encode(), b"")

    monkeypatch.setenv("LU_GITHUB_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(gh, "GitHubClient", lambda **kwargs: real_client(
        **{**kwargs, "cache_dir": tmp_path, "transport": transport, "runner": native}))
    return merge_readiness_runner(), requested


def test_publisher_transport_reads_every_check_run_page_of_a_multi_page_head(tmp_path, monkeypatch):
    """136 check runs, two of one name superseded across workflow runs: READY, as with plain gh."""
    runs = [_check_run(n) for n in range(1, 135)]
    runs += [_check_run(135, "Body guard", conclusion="cancelled", app=ACTIONS, check_suite={"id": 1},
                        started_at="2026-10-28T15:00:00Z",
                        details_url="https://github.com/unit/public/actions/runs/11/job/135"),
             _check_run(136, "Body guard", app=ACTIONS, check_suite={"id": 2},
                        details_url="https://github.com/unit/public/actions/runs/12/job/136")]
    documents = _multi_page_head(runs)
    for run_id, suite in ((11, 1), (12, 2)):
        documents[f"repos/unit/public/actions/runs/{run_id}"] = (
            {"id": run_id, "head_sha": HEAD, "check_suite_id": suite, "workflow_id": 7, "name": "Body guard"}, None)
    checks = [{"name": row["name"], "bucket": "pass", "state": "SUCCESS", "workflow": ""} for row in runs]
    runner, requested = _publisher_transport(tmp_path, monkeypatch, documents, checks)
    environment = {"GH_HOST": "github.com", "GH_TOKEN": "fixture-only"}
    assert ensure_merge_ready("unit/public", 1, runner=runner, cwd=tmp_path, environment=environment,
                              match_head=HEAD) == HEAD
    assert f"repos/unit/public/commits/{HEAD}/check-runs?per_page=100&page=2" in requested
    assert f"repos/unit/public/commits/{HEAD}/check-runs?filter=all&per_page=100&page=2" in requested
    assert {"repos/unit/public/actions/runs/11", "repos/unit/public/actions/runs/12"} <= set(requested)


def test_publisher_transport_refusal_names_the_read_that_failed(tmp_path, monkeypatch):
    """A rollup whose total shifts between pages stays unverifiable, and the refusal says which read."""
    runs = [_check_run(n) for n in range(1, 137)]
    documents = _multi_page_head(runs, second_total=137)
    checks = [{"name": row["name"], "bucket": "pass", "state": "SUCCESS", "workflow": ""} for row in runs]
    runner, _ = _publisher_transport(tmp_path, monkeypatch, documents, checks)
    environment = {"GH_HOST": "github.com", "GH_TOKEN": "fixture-only"}
    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=tmp_path, environment=environment)
    assert str(refused.value) == (
        "OPSEC: merge refused: cannot establish check state (pr view rollup: github_checks_incomplete).")


@pytest.mark.parametrize("second", [
    {"total_count": 101, "check_runs": [_check_run(101), _check_run(102)]},
    {"total_count": True, "check_runs": [_check_run(101)]},
    {"total_count": 101.0, "check_runs": [_check_run(101)]},
    {"total_count": 101},
])
def test_publisher_transport_refuses_an_inexact_multi_page_walk(tmp_path, monkeypatch, second):
    """More rows than the total, a non-integer total or a page without its collection is incomplete."""
    runs = [_check_run(n) for n in range(1, 101)]
    documents = _multi_page_head([*runs, _check_run(101)])
    for endpoint in [path for path in documents if path.endswith("&page=2")]:
        documents[endpoint] = (second, None)
    checks = [{"name": row["name"], "bucket": "pass", "state": "SUCCESS", "workflow": ""} for row in runs]
    runner, _ = _publisher_transport(tmp_path, monkeypatch, documents, checks)
    environment = {"GH_HOST": "github.com", "GH_TOKEN": "fixture-only"}
    with pytest.raises(PublishBlocked, match=r"pr view rollup: github_checks_incomplete"):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=tmp_path, environment=environment)


def test_publisher_transport_refuses_a_repeated_check_run_across_pages(tmp_path, monkeypatch):
    runs = [_check_run(n) for n in range(1, 137)]
    runs[120] = runs[5]
    checks = [{"name": row["name"], "bucket": "pass", "state": "SUCCESS", "workflow": ""} for row in runs]
    runner, _ = _publisher_transport(tmp_path, monkeypatch, _multi_page_head(runs), checks)
    environment = {"GH_HOST": "github.com", "GH_TOKEN": "fixture-only"}
    with pytest.raises(PublishBlocked, match=r"pr view rollup: github_checks_incomplete"):
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=tmp_path, environment=environment)


def test_refusal_names_a_failed_check_run_read_for_a_plain_runner():
    base = bound_runner([], bound={"headRefOid": HEAD, "statusCheckRollup": DUPLICATE_ROLLUP})

    def runner(args, **kwargs):
        if args[1] == "api" and args[4] == CHECK_RUNS:
            return subprocess.CompletedProcess(args, 1, "", "")
        return base(args, **kwargs)

    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == "OPSEC: merge refused: cannot establish check state (check runs: exit 1)."


def test_refusal_names_a_failed_actions_run_read_with_gh_http_status():
    rest = [{"name": "Body guard", "head_sha": HEAD, "status": "completed", "conclusion": "success",
             "check_suite": {"id": 2}, "app": ACTIONS, "details_url": DUPLICATE_DETAILS}]
    documents = {CHECK_RUNS: {"total_count": 1, "check_runs": rest}}
    base = bound_runner([], documents=documents, bound={"headRefOid": HEAD, "statusCheckRollup": DUPLICATE_ROLLUP})

    def runner(args, **kwargs):
        if args[1] == "api" and args[4] == "repos/unit/public/actions/runs/12":
            return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")
        return base(args, **kwargs)

    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == (
        "OPSEC: merge refused: cannot establish check state (actions run: exit 1 HTTP 404).")


def test_refusal_names_a_read_that_raised():
    base = bound_runner([])

    def runner(args, **kwargs):
        if "headRefOid,statusCheckRollup" in args:
            raise subprocess.TimeoutExpired(args, 15)
        return base(args, **kwargs)

    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == "OPSEC: merge readiness unverifiable (pr view rollup: TimeoutExpired)."


@pytest.mark.parametrize("returncode,stdout,stderr,named", [
    (1, "", "gh: Not Found (HTTP 404)", "pr checks: exit 1 HTTP 404"),
    (0, "{}", "", "pr checks: invalid shape"),
    (0, "not JSON", "", "pr checks: malformed JSON"),
    (1, "[]", "", "pr checks: empty failing list"),
])
def test_refusal_names_how_the_checks_read_failed(returncode, stdout, stderr, named):
    def runner(args, **kwargs):
        if args[2] == "checks":
            return subprocess.CompletedProcess(args, returncode, stdout, stderr)
        return subprocess.CompletedProcess(args, 0, json.dumps({"number": 1, "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": HEAD}), "")

    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == f"OPSEC: merge refused: cannot establish check state ({named})."


@pytest.mark.parametrize("bound,named", [
    ({"headRefOid": HEAD, "statusCheckRollup": None}, "pr view rollup: invalid shape"),
    (None, "no read failed; check rows unverifiable"),
])
def test_refusal_names_an_invalid_shape_or_says_no_read_failed(bound, named):
    rollup = {"headRefOid": "b" * 40, "statusCheckRollup": BOUND_ROLLUP} if bound is None else bound
    runner = bound_runner([], bound=rollup)
    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == f"OPSEC: merge refused: cannot establish check state ({named})."


def test_refusal_names_a_check_run_read_of_the_wrong_shape():
    base = bound_runner([], bound={"headRefOid": HEAD, "statusCheckRollup": DUPLICATE_ROLLUP})

    def runner(args, **kwargs):
        if args[1] == "api" and args[4] == CHECK_RUNS:
            return subprocess.CompletedProcess(args, 0, json.dumps({"check_runs": []}), "")
        return base(args, **kwargs)

    with pytest.raises(PublishBlocked) as refused:
        ensure_merge_ready("unit/public", 1, runner=runner, cwd=".", environment={})
    assert str(refused.value) == "OPSEC: merge refused: cannot establish check state (check runs: invalid shape)."


# One recovery allowance reruns every failed PR run that is proven CI infrastructure (#2985).
REPO = "unit/public"
FAILED_RUNS = (123, 124, 125)
ADVISORY_RUN = 126


class Outage:
    """The PR #14086 shape: three failed runs and one failed advisory job in a run concluded success."""

    def __init__(self, transport):
        self.transport = transport
        self.writes = transport.writes
        self.refuse_rerun_of = None
        self.runs, self.jobs, self.records = {}, {}, {}
        for run_id in (*FAILED_RUNS, ADVISORY_RUN):
            self.add(run_id, "success" if run_id == ADVISORY_RUN else "failure")

    def add(self, run_id, conclusion, *, workflow_id=None, job="failure", started="2026-12-18T20:02:00Z"):
        self.runs[run_id] = {
            "id": run_id, "event": "pull_request", "status": "completed", "conclusion": conclusion,
            "run_attempt": 1, "head_sha": HEAD, "pull_requests": [{"number": 42, "head": {"sha": HEAD}}],
            "check_suite_id": run_id + 1000, "workflow_id": workflow_id or run_id, "name": f"wf-{workflow_id or run_id}",
        }
        self.jobs[run_id] = [{
            "id": run_id * 10, "run_id": run_id, "name": "check", "status": "completed", "conclusion": job,
            "started_at": started, "completed_at": "2026-12-18T20:09:00Z",
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{run_id * 10}",
        }]
        self.records[run_id] = {
            "pr": 42, "head": HEAD, "run_id": run_id, "job_ids": [run_id * 10], "tested_sha": HEAD,
            "failure_evidence": "actions/checkout: network error before any step of the change ran",
            "unrelated_to_diff": "GitHub-side network outage; no test node ran",
            "diagnosis": "infrastructure", "undermines_approval": False,
        }

    def _raw(self, endpoint):
        if "/check-runs?" in endpoint:
            rows = [
                {"id": job["id"], "name": job["name"], "head_sha": HEAD, "status": job["status"],
                 "conclusion": job["conclusion"], "app": {"slug": "github-actions", "id": 15368},
                 "check_suite": {"id": run_id + 1000}, "details_url": job["html_url"],
                 "started_at": job["started_at"], "completed_at": job["completed_at"]}
                for run_id, jobs in self.jobs.items() for job in jobs
            ]
            return {"total_count": len(rows), "check_runs": rows}
        run_id = int(endpoint.split("/actions/runs/")[1].split("?")[0].split("/")[0])
        if "/jobs" in endpoint:
            return {"total_count": len(self.jobs[run_id]), "jobs": self.jobs[run_id]}
        return self.runs[run_id]

    def __call__(self, argv, **kwargs):
        endpoint = next((arg for arg in argv if arg.startswith(f"repos/{REPO}/")), "")
        if "--slurp" not in argv and ("/check-runs?" in endpoint or "/actions/runs/" in endpoint):
            return subprocess.CompletedProcess(argv, 0, json.dumps(self._raw(endpoint)), "")
        inner = self.transport
        inner.runs = self.runs
        inner.run_pages = [{"total_count": len(self.runs), "workflow_runs": list(self.runs.values())}]
        inner.run_jobs = {
            run_id: [{"total_count": len(jobs), "jobs": jobs}] for run_id, jobs in self.jobs.items()
        }
        inner.proof, *inner.sibling_proofs = self.records.values()
        result = inner(argv, **kwargs)
        if argv[:3] == ["gh", "run", "rerun"] and argv[3] == str(self.refuse_rerun_of):
            return subprocess.CompletedProcess(argv, 1, "", "rerun request failed")
        return result


@pytest.fixture
def outage(setup, configured_roots):  # noqa: F811 - imported pytest fixtures
    root, transport = setup
    return root, Outage(transport)


def rerun(outage, run_id=123):
    root, transport = outage
    return pub.publish("run-rerun", number=run_id, repo=REPO, cwd=root, env={}, runner=transport)


def expected(*run_ids):
    return [["gh", "run", "rerun", str(run_id), "--repo", REPO, "--failed"] for run_id in run_ids]


def prior(outage):
    return pub.recovery.first_attempt(pub.recovery.ledger_path(outage[0]), REPO, 42, HEAD)


@pytest.mark.parametrize("named", FAILED_RUNS)
def test_one_allowance_reruns_every_proven_failed_run(outage, named):
    """Defect class: an outage that broke several runs stays unrepaired because the first rerun spends the allowance."""
    assert rerun(outage, named).returncode == 0
    assert outage[1].writes == expected(*FAILED_RUNS)
    assert [row["run_id"] for row in prior(outage)["failed_runs"]] == list(FAILED_RUNS)
    with pytest.raises(PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        rerun(outage, 124)
    assert outage[1].writes == expected(*FAILED_RUNS)


@pytest.mark.parametrize("case, reason", [
    ("no record", "RECOVERY_EVIDENCE_MISSING"),
    ("failing test node", "RECOVERY_TEST_FAILURE_FORBIDDEN"),
    ("no positive diagnosis", "RECOVERY_INFRA_DIAGNOSIS_REQUIRED"),
    ("undiagnosed failed job", "RECOVERY_EVIDENCE_MISMATCH"),
    ("second attempt", "RECOVERY_RUN_INVALID"),
    ("no failed job", "RECOVERY_EVIDENCE_MISSING: failed run 125"),
    ("queued successor", "RECOVERY_EVIDENCE_MISSING"),
    ("queued successor, check URL under another slug", "RECOVERY_RUN_INVALID"),
    ("advisory failure without record", "RECOVERY_EVIDENCE_MISSING"),
    ("missing approval", "RECOVERY_APPROVAL_MISSING"),
    ("moved head", "RECOVERY_HEAD_MOVED"),
])
def test_one_unproven_run_refuses_all(outage, case, reason):
    """Defect class: the shared allowance is spent, or a real failure is rerun, while one failed run lacks proof."""
    transport = outage[1]
    if case == "no record":
        del transport.records[125]
    elif case == "failing test node":
        transport.records[125]["failed_tests"] = ["tests/test_x.py::test_y"]
    elif case == "no positive diagnosis":
        del transport.records[125]["diagnosis"]
    elif case == "undiagnosed failed job":
        transport.jobs[125].append({**transport.jobs[125][0], "id": 1259, "name": "other",
                                    "html_url": f"https://github.com/{REPO}/actions/runs/125/job/1259"})
    elif case == "second attempt":
        transport.runs[125]["run_attempt"] = 2
    elif case == "no failed job":
        transport.jobs[125][0]["conclusion"] = "success"
    elif case.startswith("queued successor"):
        # The newer run has no checks yet, so run 125 still owns its workflow's failed check.
        transport.add(130, None, workflow_id=125)
        transport.runs[130]["status"], transport.jobs[130] = "queued", []
        for run_id in (124, 125, 130):
            del transport.records[run_id]
        del transport.runs[124], transport.jobs[124]
        if case.endswith("another slug"):
            url = transport.jobs[125][0]["html_url"]
            transport.jobs[125][0]["html_url"] = url.replace(REPO, "unit/previous")
    elif case == "advisory failure without record":
        del transport.records[ADVISORY_RUN]
    elif case == "missing approval":
        transport.transport.approved = False
    else:
        transport.transport.moved = True
    with pytest.raises(PublishBlocked, match=reason):
        rerun(outage)
    assert transport.writes == []
    assert prior(outage) is None


def test_superseded_failed_run_is_neither_proven_nor_rerun(outage):
    """Defect class: an old failed run that a newer run of its workflow replaced blocks or joins the recovery."""
    transport = outage[1]
    transport.add(110, "cancelled", workflow_id=124, job="cancelled", started="2026-12-18T19:00:00Z")
    del transport.records[110]
    rerun(outage)
    assert transport.writes == expected(*FAILED_RUNS)


@pytest.mark.parametrize("superseded", [False, True])
def test_single_failed_run_keeps_its_evidence_rule(outage, superseded):
    """Defect class: the batch proof tightens the evidence a lone failed run needs, or a superseded run triggers it."""
    transport = outage[1]
    if superseded:
        transport.add(110, "cancelled", workflow_id=123, job="cancelled", started="2026-12-18T19:00:00Z")
        del transport.records[110]
    for run_id in (124, 125, ADVISORY_RUN):
        del transport.runs[run_id], transport.jobs[run_id], transport.records[run_id]
    del transport.records[123]["diagnosis"], transport.records[123]["undermines_approval"]
    rerun(outage)
    assert transport.writes == expected(123)
    assert "failed_runs" not in prior(outage)


def test_refused_request_stops_the_batch_and_keeps_the_allowance_spent(outage):
    """Defect class: a partial batch reports success or refunds the allowance."""
    transport = outage[1]
    transport.refuse_rerun_of = 124
    assert rerun(outage).returncode == 1
    assert transport.writes == expected(123, 124)
    with pytest.raises(PublishBlocked, match="RECOVERY_ALLOWANCE_SPENT"):
        rerun(outage, 125)
