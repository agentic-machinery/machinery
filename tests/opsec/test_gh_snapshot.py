"""Raw-gh read forwarding and retained exposure controls; synthetic inputs only."""

import pytest
from lu_machinery.opsec.gh_snapshot import admit
from lu_machinery.opsec.prepublish import PublishBlocked
from tests.helpers.product_tree import configured_roots  # noqa: F401





def read_api(*args):
    return admit(["api", *args], cwd=".", environment={})


def test_pr_revert_mutation_cannot_be_forwarded_as_a_native_read():
    for args in [["1"], ["1", "--title", "fixture", "--body", "fixture"], ["--repo=unit/public", "1"]]:
        with pytest.raises(PublishBlocked, match="typed publisher"):
            admit(["pr", "revert", *args], cwd=".", environment={"GH_REPO": "unit/public"})
    for args in [["pr", "view", "revert"], ["pr", "list", "--search", "revert"], ["release", "view", "revert"]]:
        result = admit(args, cwd=".", environment={"GH_REPO": "unit/public"})
        assert result.argv == args and not result.write


@pytest.mark.parametrize("args", [
    ["release", "delete-asset", "v1", "fixture-asset"],
    ["release", "delete-asset", "v1", "fixture-asset", "-y"],
    ["release", "delete-asset", "v1", "fixture-asset", "--yes"],
    ["repo", "set-default", "unit/public"],
    ["repo", "set-default", "origin"],
    ["repo", "set-default"],
    ["repo", "set-default", "--unset"],
    ["repo", "set-default", "-u"],
    ["repo", "set-default", "unit/public", "--view=false"],
    ["repo", "set-default", "unit/public", "--view", "-v=false"],
    ["repo", "set-default", "--view", "-uv=false"],
    ["repo", "set-default", "unit/public", "--", "--view"],
    ["pr", "update-branch", "1"],
    ["auth", "setup-git"],
])
@pytest.mark.parametrize("repo", ["unit/public", "unit/private"])
def test_compound_mutators_cannot_bypass_the_typed_write_boundary(args, repo):
    # Unsupported writes must be refused even when a private repo is selected.
    with pytest.raises(PublishBlocked, match="typed publisher"):
        admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))


@pytest.mark.parametrize("flags", [
    ["--view"], ["-v"], ["--view=true"], ["--view=1"], ["-v=T"],
    ["--view=false", "--view"], ["-uv"], ["-vu=false"],
    ["--view", "--unset"], ["--view", "--", "unit/public"],
])
def test_set_default_view_mode_never_becomes_a_raw_write(flags):
    args = ["repo", "set-default", *flags]
    result = admit(args, cwd=".", environment={})
    assert result.argv == args and not result.write


def test_nested_mutations_behind_flags_cannot_be_forwarded_as_native_reads():
    mutations = [
        ["deploy-key", "add", "synthetic-key-file"],
        ["deploy-key", "delete", "1"],
        ["autolink", "create", "FIXTURE-", "https://example.invalid/<num>"],
        ["autolink", "new", "FIXTURE-", "https://example.invalid/<num>"],
        ["autolink", "delete", "1"],
    ]
    selectors = [
        [], ["--repo", "unit/public"], ["--repo=unit/public"],
        ["-R", "unit/public"], ["-Runit/public"], ["-R=unit/public"],
        ["--help=false", "-R", "unit/public"], ["-h=false", "--repo=unit/public"],
        ["--repo", "add", "--repo=unit/public"],
    ]
    for group, action, *operands in mutations:
        for selector in selectors:
            for args in [
                ["repo", group, *selector, action, *operands],
                ["repo", group, action, *selector, *operands],
            ]:
                with pytest.raises(PublishBlocked, match="typed publisher"):
                    admit(args, cwd=".", environment={"GH_REPO": "unit/public"})
    # Native command lookup also accepts value-taking child flags before the action.
    with pytest.raises(PublishBlocked, match="typed publisher"):
        admit(["repo", "deploy-key", "--title", "fixture", "add", "synthetic-key-file"], cwd=".", environment={})
    reads = [
        ["repo", "deploy-key", "--repo", "add", "list"],
        ["repo", "deploy-key", "-Rdelete", "list"],
        ["repo", "deploy-key", "list", "--json", "id", "--jq", "add"],
        ["repo", "autolink", "--repo=unit/public", "view", "delete"],
        ["repo", "autolink", "list", "--json", "id", "--template", "create"],
        ["pr", "list", "--hostname", "example.invalid", "--limit", "invalid"],
    ]
    for args in reads:
        result = admit(args, cwd=".", environment={"GH_REPO": "unit/public"})
        assert result.argv == args and not result.write


@pytest.mark.parametrize("flag", ["-H", "--header"])
@pytest.mark.parametrize(
    "header",
    [
        "Authorization: fixture",
        "X-HTTP-Method-Override: POST",
        "Accept",
        ": fixture",
        " Accept: application/json",
        "Accept : application/json",
        "Accept: application/json\rX-Extra: fixture",
        "Accept: application/json\nX-Extra: fixture",
        "Accept: application/json\x00",
        "Accept: application/json\x1b[31m",
        "Accept: application/json\x7f",
    ],
)
def test_unapproved_or_malformed_headers_are_refused(flag, header):
    with pytest.raises(PublishBlocked):
        read_api("repos/unit/public/issues/1", flag, header)


@pytest.mark.parametrize("flag", ["-H", "--header", "--header="])
@pytest.mark.parametrize(
    "header", ["aCcEpT: application/json", 'If-None-Match: "fixture"', "X-GitHub-Api-Version: 2022-11-28"]
)
def test_allowed_header_names_are_case_insensitive(flag, header):
    args = [flag + header] if flag.endswith("=") else [flag, header]
    assert not read_api("repos/unit/public/issues/1", *args).write


@pytest.mark.parametrize("flag", ["--hostname", "--hostname="])
def test_api_hostname_is_refused(flag):
    args = [flag + "example.invalid"] if flag.endswith("=") else [flag, "example.invalid"]
    with pytest.raises(PublishBlocked):
        read_api("repos/unit/public/issues/1", *args)


@pytest.mark.parametrize("segment", ["unit%2Fextra", "unit%2fextra", "%2e", "%2E%2e", ".", "..", "..."])
@pytest.mark.parametrize("position", ["owner", "repo"])
def test_encoded_separators_and_dot_only_repository_segments_reach_gh(segment, position):
    owner, repo = (segment, "public") if position == "owner" else ("unit", segment)
    assert not read_api(f'repos/{owner}/{repo}/issues/1').write


@pytest.mark.parametrize(
    "path", ["repos/unit/public/branches/feature%2Fextra", "repos/unit/public/commits/ref%2eextra"]
)
def test_encoded_dot_or_slash_in_suffix_is_refused(path):
    assert not read_api(path).write


@pytest.mark.parametrize(
    "path",
    [
        "repos/{owner}/{repo}/issues/1",
        "repos/unit.name/public.repo/compare/base...head",
        "repos/unit/public/branches/feature%20name",
        "repos/unit/public/pulls?head=unit%3Afeature%2Fextra",
    ],
)
def test_valid_segments_and_query_encoding_remain_allowed(path):
    assert not read_api(path).write


@pytest.mark.parametrize(
    "cmd",
    [
        ["api", "repos/unit/public/issues/1"],
        ["issue", "list"],
        ["pr", "view", "1"],
        ["pr", "checks", "1"],
        ["repo", "view"],
    ],
)
def test_gh_host_is_refused_for_reads(cmd):
    with pytest.raises(PublishBlocked, match="GH_HOST refused for reads"):
        admit(cmd, cwd=".", environment={"GH_HOST": "ghe.example.com"})


@pytest.mark.parametrize(
    "cmd",
    [
        ["issue", "list", "--repo", "ghe.example.com/unit/public"],
        ["issue", "list", "-R", "ghe.example.com/unit/public"],
        ["pr", "view", "1", "--repo", "https://gitlab.com/unit/public"],
        ["pr", "checks", "1", "-R", "other.invalid/unit/public"],
        ["repo", "view", "ghe.example.com/unit/public"],
        ["repo", "list", "ghe.example.com/unit"],
    ],
)
def test_non_github_repo_host_is_refused_for_reads(cmd):
    with pytest.raises(PublishBlocked, match=r"non-github\.com repository host refused"):
        admit(cmd, cwd=".", environment={})


@pytest.mark.parametrize(
    "cmd",
    [
        ["issue", "list", "--repo", "github.com/unit/public"],
        ["issue", "list", "--repo", "unit/public"],
        ["pr", "view", "1", "-R", "github.com/unit/public"],
        ["pr", "view", "1", "-R", "unit/public"],
        ["repo", "view", "github.com/unit/public"],
        ["repo", "view", "unit/public"],
    ],
)
def test_github_repo_host_remains_allowed_for_reads(cmd):
    cmd_admitted = admit(cmd, cwd=".", environment={})
    assert not cmd_admitted.write


@pytest.mark.parametrize(
    "path",
    [
        "repos/unit/public/releases/tags/..",
        "repos/unit/public/releases/tags/.",
        "repos/unit/public/branches/..",
        "repos/unit/public/branches/.",
        "repos/unit/public/commits/..",
        "repos/unit/public/actions/workflows/..",
        "repos/unit/public/compare/..",
    ],
)
def test_dot_only_segments_in_read_api_paths_reach_gh(path):
    assert not read_api(path).write


@pytest.mark.parametrize(
    "cmd",
    [
        ["release", "view", ".."],
        ["release", "download", ".."],
        ["issue", "list", "--repo", "unit/.."],
        ["issue", "list", "--repo", "../public"],
        ["issue", "list", "--repo", ".."],
        ["pr", "view", ".."],
        ["pr", "diff", ".."],
        ["pr", "checks", ".."],
        ["workflow", "view", ".."],
    ],
)
def test_dot_only_segments_in_read_commands_are_refused(cmd):
    if "--repo" in cmd:
        with pytest.raises(PublishBlocked, match="dot-only segments refused"):
            admit(cmd, cwd=".", environment={})
    else:
        assert not admit(cmd, cwd=".", environment={}).write


@pytest.mark.parametrize(
    "cmd",
    [
        ["issue", "list"],
        ["pr", "view", "1"],
    ],
)
def test_gh_repo_in_environment_refuses_non_github_host(cmd):
    with pytest.raises(PublishBlocked, match=r"non-github\.com repository host refused"):
        admit(cmd, cwd=".", environment={"GH_REPO": "ghe.example.com/unit/public"})


def test_gh_host_github_com_remains_allowed_for_reads():
    cmd = admit(["issue", "list"], cwd=".", environment={"GH_HOST": "github.com"})
    assert not cmd.write


@pytest.mark.parametrize(
    "cmd",
    [
        ["pr", "view", "https://ghe.example.com/unit/public/pull/1"],
        ["pr", "diff", "https://ghe.example.com/unit/public/pull/1"],
        ["pr", "checks", "https://ghe.example.com/unit/public/pull/1"],
        ["issue", "view", "https://ghe.example.com/unit/public/issues/1"],
    ],
)
def test_url_positional_arguments_refuse_non_github_hosts(cmd):
    with pytest.raises(PublishBlocked, match=r"non-github\.com repository host refused"):
        admit(cmd, cwd=".", environment={})


@pytest.mark.parametrize(
    "cmd",
    [
        ["pr", "view", "https://github.com/unit/public/pull/1"],
        ["issue", "view", "https://github.com/unit/public/issues/1"],
    ],
)
def test_url_positional_arguments_allow_github_com(cmd):
    cmd_admitted = admit(cmd, cwd=".", environment={})
    assert not cmd_admitted.write


@pytest.mark.parametrize(
    "cmd",
    [
        ["run", "view", "--job", ".."],
        ["run", "view", "--job", "../../../../user"],
        ["run", "view", "-j", ".."],
    ],
)
def test_dot_only_segments_in_job_flag_reach_gh(cmd):
    assert not admit(cmd, cwd='.', environment={}).write


DIAGNOSTIC_PATHS = [
    "code-scanning/alerts",
    "code-scanning/alerts?pr=1&ref=refs%2Fpull%2F1%2Fmerge",
    "code-scanning/alerts/1",
    "code-scanning/alerts/1/instances",
    "code-scanning/alerts/1/instances?ref=refs%2Fpull%2F1%2Fmerge",
    "check-runs/123/annotations",
    "check-runs/123/annotations?per_page=100&page=2",
]


def origin_reader(*args, **kwargs):
    from subprocess import CompletedProcess

    return CompletedProcess(args, 0, "https://github.com/unit/public.git\n", "")


@pytest.mark.parametrize("suffix", DIAGNOSTIC_PATHS)
@pytest.mark.parametrize("prefix", ["repos/unit/public/", "https://api.github.com/repos/unit/public/"])
@pytest.mark.parametrize("method", [[], ["--method", "GET"], ["-X", "GET"]])
def test_diagnostic_get_paths_are_admitted(suffix, prefix, method):
    result = admit(["api", prefix + suffix, *method], cwd=".", environment={}, reader=origin_reader)
    assert not result.write


@pytest.mark.parametrize("suffix", DIAGNOSTIC_PATHS)
@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE", "PUT", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("flag", ["--method", "-X"])
def test_diagnostic_non_get_methods_are_refused(suffix, method, flag):
    args = ["api", "repos/unit/public/" + suffix, flag, method]
    if method in {"HEAD", "OPTIONS"}:
        assert not admit(args, cwd=".", environment={}, reader=origin_reader).write
    else:
        with pytest.raises(PublishBlocked):
            admit(args, cwd=".", environment={}, reader=origin_reader)


@pytest.mark.parametrize(
    "suffix",
    [
        "code-scanning/alerts",
        "code-scanning/alerts/1",
        "code-scanning/alerts/1/instances",
        "check-runs/123/annotations",
    ],
)
@pytest.mark.parametrize("flag", ["-f", "-F", "--field", "--raw-field", "--input"])
@pytest.mark.parametrize("method", [[], ["--method", "GET"]])
def test_diagnostic_fields_follow_native_method_and_upload_semantics(suffix, flag, method):
    value = "-" if flag == "--input" else "state=fixture"
    args = ["api", "repos/unit/public/" + suffix, *method, flag, value]
    if method and flag != "--input":
        assert not admit(args, cwd=".", environment={}, reader=origin_reader).write
    else:
        with pytest.raises(PublishBlocked):
            admit(args, cwd=".", environment={}, reader=origin_reader)


@pytest.mark.parametrize(
    "suffix",
    [
        "code-scanning",
        "code-scanning/alerts/",
        "code-scanning/alerts/1/../x",
        "code-scanning/alerts/1/instances/extra",
        "code-scanning/alerts/1/extra",
        "code-scanning/alerts/abc",
        "code-scanning/alerts/../instances",
        "code-scanning/alerts/%31",
        "code-scanning/alerts/1/%2e%2e/x",
        "check-runs/123",
        "check-runs/123/annotations/extra",
        "check-runs/../annotations",
        "check-runs/abc/annotations",
        "check-runs/123/rerequest",
    ],
)
def test_out_of_pattern_diagnostic_paths_reach_gh(suffix):
    assert not admit(['api', 'repos/unit/public/' + suffix], cwd='.', environment={}, reader=origin_reader).write


@pytest.mark.parametrize("suffix", DIAGNOSTIC_PATHS)
@pytest.mark.parametrize(
    "prefix,refused",
    [
        ("repos/other/public/", False),
        ("repos/unit/other/", False),
        ("https://other.invalid/repos/unit/public/", True),
    ],
)
def test_diagnostic_other_repository_or_host_is_refused(suffix, prefix, refused):
    if refused:
        with pytest.raises(PublishBlocked):
            admit(["api", prefix + suffix], cwd=".", environment={}, reader=origin_reader)
    else:
        assert not admit(["api", prefix + suffix], cwd=".", environment={}, reader=origin_reader).write


@pytest.mark.parametrize("suffix", DIAGNOSTIC_PATHS)
def test_diagnostic_gh_repo_does_not_require_origin(suffix):
    assert not admit(['api', 'repos/other/public/' + suffix], cwd='.', environment={'GH_REPO': 'other/public'}, reader=origin_reader).write


def test_diagnostic_unknown_origin_does_not_block_reads():
    assert not admit(['api', 'repos/unit/public/code-scanning/alerts'], cwd='.', environment={}, reader=lambda *a, **k: None).write


@pytest.mark.parametrize("repo", ["unit/public", "unit/private"])
@pytest.mark.parametrize("args", [
    ["issue", "transfer", "7", "unit/private"],
    ["issue", "transfer", "7", "unit/private", "--repo", "unit/public"],
    ["--repo", "unit/public", "issue", "transfer", "7", "unit/private"],
    ["issue", "transfer", "--help"],
])
def test_raw_issue_transfer_stays_refused_beside_the_typed_verb(args, repo):
    # The typed publisher's issue-transfer verb is the only transfer path (C-4682).
    with pytest.raises(PublishBlocked, match="typed publisher"):
        admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))


def test_raw_graphql_transfer_mutation_is_refused():
    query = "query=mutation{transferIssue(input:{issueId:\"I\",repositoryId:\"R\"}){issue{number}}}"
    with pytest.raises(PublishBlocked):
        admit(["api", "graphql", "-f", query], cwd=".", environment={})


pytestmark = pytest.mark.usefixtures("configured_roots")


def test_dismissal_keeps_raw_patch_worker_broker_and_reviewer_relays_closed(monkeypatch):
    """A new interactive verb must not grant a worker broker or reviewer a dismissal transport."""
    import importlib.util
    import json
    import threading
    from pathlib import Path
    from lu_machinery.dispatcher import agy_sandbox, write_boundary

    with pytest.raises(PublishBlocked):
        admit(["api", "-X", "PATCH", "repos/unit/public/code-scanning/alerts/1", "-f", "state=dismissed"],
              cwd=".", environment={}, reader=origin_reader)
    assert agy_sandbox.gh_refusal(["api", "-X", "PATCH", "repos/unit/public/code-scanning/alerts/1"])
    spec = importlib.util.spec_from_file_location(
        "dismissal_reviewer_guard", Path(__file__).resolve().parents[2] / "agents_extensions/shared/hooks/guard-reviewer-publish.py",
    )
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert guard.blocked("/fixture/bin/python -m lu_machinery.publish code-scanning-dismiss --number 1")
    assert "code-scanning-dismiss" not in write_boundary._BROKER_VERBS

    class Connection:
        def __init__(self):
            self.request = json.dumps({"verb": "code-scanning-dismiss", "request_id": "fixture", "payload": {}}).encode()
            self.reply = None

        def settimeout(self, value):
            pass

        def recv(self, size):
            value, self.request = self.request, b""
            return value

        def sendall(self, value):
            self.reply = json.loads(value)

    broker = write_boundary._Broker.__new__(write_boundary._Broker)
    # Hand-built without its socket: set what __init__ gives every connection thread (the records and their lock).
    broker.records, broker.state = [], threading.Lock()
    monkeypatch.setattr(broker, "_peer_inside", lambda connection: True)
    connection = Connection()
    broker._handle(connection)
    assert connection.reply["returncode"] == 2
    assert "the verb is not one of" in connection.reply["stderr"]


def test_gh_snapshot_and_prepublish_reject_non_ascii_urls_hosts_and_whitespace(tmp_path):
    """Defect class: non-ASCII write URLs, NBSP-padded GH_HOST/repo selectors, or NBSP-padded normalize_repository inputs bypass OPSEC checks."""
    from lu_machinery.opsec import prepublish

    assert prepublish.normalize_repository("\u00a0learn-ukrainian/machinery") == "unknown"
    assert prepublish.normalize_repository("learn-u\u212arainian/machinery") == "unknown"

    with pytest.raises(PublishBlocked, match="non-ASCII"):
        admit(["pr", "view", "1", "--repo", "learn-u\u212arainian/machinery"], cwd=tmp_path, environment={})
    with pytest.raises(PublishBlocked, match="GH_HOST"):
        admit(["pr", "view", "1"], cwd=tmp_path, environment={"GH_HOST": "\u00a0github.com"})
    with pytest.raises(PublishBlocked):
        admit(
            ["pr", "comment", "https://github.com/learn-u\u212arainian/infra-private/pull/1", "--body", "hi"],
            cwd=tmp_path,
            environment={},
        )


def test_publish_github_and_client_url_repo_mismatch_guards(tmp_path):
    """Defect class: non-ASCII publisher payloads/URLs or cross-repo URL operands bypass publish/github and github_client guards."""
    import json
    import subprocess
    from types import SimpleNamespace

    from lu_machinery.common import github_client
    from lu_machinery.publish import github as pub_github

    def fake_reader(argv, **_kw):
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({
                "state": "open",
                "number": 42,
                "node_id": "I_kwDO123",
                "repository_url": "\u00a0https://api.github.com/repos/learn-ukrainian/machinery",
                "html_url": "https://github.com/learn-ukrainian/machinery/issues/\u0664\u0662",
            }),
            stderr="",
        )

    assert pub_github._issue_node(fake_reader, "learn-ukrainian/machinery", 42, tmp_path, {}) is None
    assert pub_github._pr_closing_issues(
        "Fixes https://GitHub.com/learn-ukrainian/machinery/issues/42", "learn-ukrainian/machinery"
    ) == [42]
    assert pub_github._pr_closing_issues(
        "Fixes https://github.com/learn-u\u212arainian/machinery/issues/42", "learn-ukrainian/machinery"
    ) == []
    assert pub_github._pr_closing_issues("Fixes #4\u0662", "learn-ukrainian/machinery") == []
    assert pub_github._pr_closing_issues("Fixes #" + "9" * 4301, "learn-ukrainian/machinery") == []
    with pytest.raises(PublishBlocked, match="repository allowlist malformed"):
        pub_github._catalog_fleet_repos({
            "\u212ait": {"github": "learn-ukrainian/machinery", "role": "public-labs", "default": True},
        })
    assert (
        pub_github._created_resource_number(
            "\u00a0https://github.com/learn-ukrainian/machinery/pull/42\n", kind="pull"
        )
        is None
    )
    assert (
        pub_github._created_resource_number(
            "https://github.com/learn-u\u212arainian/machinery/pull/42\n", kind="pull"
        )
        is None
    )
    assert (
        pub_github._created_resource_number(
            "https://github.com/learn-ukrainian/machinery/issues/4\u0662\n", kind="issues"
        )
        is None
    )
    assert (
        pub_github._created_resource_number(
            "https://GitHub.com/learn-ukrainian/machinery/pull/42\n", kind="pull"
        )
        == 42
    )

    def lookalike_repo_reader(argv, **_kw):
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({"default_branch": "main", "full_name": "learn-u\u212arainian/machinery"}),
            stderr="",
        )

    with pytest.raises(PublishBlocked, match="BRANCH_DELETE_REFUSED"):
        pub_github._publish_branch_delete(
            {"branch": "topic"},
            gh_repo="learn-ukrainian/machinery",
            runner=lookalike_repo_reader,
            cwd=tmp_path,
            environment={},
            capture_output=True,
            text=True,
        )

    # F9: URL operand naming a different ASCII repository than --repo is refused before any request.
    seen_paths: list[str] = []

    class DummyClient:
        def request(self, method, path, **_kw):
            seen_paths.append(path)
            return SimpleNamespace(value=[], stale=False, error=None)

    res = github_client._read_command(
        DummyClient(),
        "pr",
        "view",
        {"--repo": ["learn-ukrainian/machinery"], "--json": ["number"]},
        ["https://github.com/other/repo/pull/5"],
        timeout=5,
        fresh=True,
    )
    assert res.status == 400 and res.error == "github_invalid_command" and res.reason == "repository_mismatch"
    res_kelvin = github_client._read_command(
        DummyClient(),
        "pr",
        "view",
        {"--repo": ["learn-u\u212arainian/machinery"], "--json": ["number"]},
        ["https://github.com/learn-ukrainian/machinery/pull/5"],
        timeout=5,
        fresh=True,
    )
    assert res_kelvin.status == 400 and res_kelvin.error == "github_invalid_command" and res_kelvin.reason == "repository_mismatch"
    assert seen_paths == []


# --- PR approval, merge and merge-queue writes require the typed publisher ---


@pytest.fixture()
def _private_public_catalog(monkeypatch):
    from lu_machinery.opsec import prepublish as gate
    from tests.opsec_fixtures import CATALOG

    monkeypatch.setattr(gate, "catalog", lambda: CATALOG)
    monkeypatch.setattr(gate, "_packaged_catalog", lambda: CATALOG)
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)


def _assert_one_line_publisher_refusal(message: str, verb: str) -> None:
    assert "\n" not in message and "\r" not in message, f"refusal must be one line: {message!r}"
    assert f"python -m lu_machinery.publish {verb}" in message, f"expected {verb} in {message!r}"


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "args",
    [
        ["pr", "merge", "1"],
        ["pr", "merge"],
        ["pr", "merge", "1", "--squash"],
        ["pr", "merge", "1", "-s"],
        ["pr", "merge", "1", "--merge"],
        ["pr", "merge", "1", "-m"],
        ["pr", "merge", "1", "--rebase"],
        ["pr", "merge", "1", "-r"],
        ["pr", "merge", "1", "--auto"],
        ["pr", "merge", "1", "--auto", "--squash"],
        ["pr", "merge", "1", "--admin"],
        ["pr", "merge", "1", "--match-head-commit", "a" * 40],
        ["pr", "merge", "1", "--subject", "title", "--body", "body"],
        ["pr", "merge", "1", "--disable-auto", "--squash"],
        ["pr", "merge", "1", "--disable-auto", "--auto"],
        ["pr", "merge", "1", "--disable-auto=false"],
        ["pr", "merge", "1", "--", "--disable-auto"],
        ["pr", "merge", "1", "--future-merge-flag"],
        ["pr", "enqueue", "1"],
        ["pr", "queue", "1"],
        ["pr", "auto-merge", "1"],
        ["pr", "automerge", "1"],
        ["pr", "land", "1"],
    ],
)
def test_raw_cli_pr_merge_and_queue_ways_are_refused(args, repo):
    """Defect class: raw gh pr merge/queue commands bypass typed publisher readiness checks."""
    with pytest.raises(PublishBlocked) as refused:
        admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(refused.value), "pr-merge")

    # Leading repository selector global flags must hit the exact same refusal.
    with pytest.raises(PublishBlocked) as prefixed:
        admit(["-R", repo, *args], cwd=".", environment={}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(prefixed.value), "pr-merge")


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "args",
    [
        ["pr", "review", "1", "--approve"],
        ["pr", "review", "1", "-a"],
        ["pr", "review", "1", "--approve", "--body", "looks good"],
        ["pr", "review", "1", "--approve=true"],
        ["pr", "review", "1", "-ac"],
        ["pr", "review", "1", "--comment", "--approve"],
        ["pr", "review", "1", "--request-changes", "-a"],
        ["pr", "review", "1"],
        ["pr", "review", "1", "--body", "ambiguous review without verdict flag"],
        ["pr", "review", "1", "--comment", "--request-changes"],
        ["pr", "review", "1", "--future-review-flag"],
        ["pr", "approve", "1"],
    ],
)
def test_raw_cli_pr_approval_and_ambiguous_review_ways_are_refused(args, repo):
    """Defect class: raw gh pr review --approve or ambiguous review bypasses typed publisher."""
    with pytest.raises(PublishBlocked) as refused:
        admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(refused.value), "pr-review")

    with pytest.raises(PublishBlocked) as prefixed:
        admit(["-R", repo, *args], cwd=".", environment={}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(prefixed.value), "pr-review")


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "args",
    [
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/merge"],
        ["api", "--method", "PUT", "repos/{repo}/pulls/1/merge", "-f", "merge_method=squash"],
        ["api", "-XPUT", "repos/{repo}/pulls/1/merge"],
        ["api", "-iXPUT", "repos/{repo}/pulls/1/merge"],
        ["api", "-X", "POST", "repos/{repo}/pulls/1/merge"],
        ["api", "-X", "PUT", "/repos/{repo}/pulls/1/merge"],
        ["api", "-X", "PUT", "https://api.github.com/repos/{repo}/pulls/1/merge"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/MERGE"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/%6derge"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/comments/../merge"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/merge?extra=1"],
        ["api", "-X", "PUT", "repositories/12345/pulls/1/merge"],
        ["api", "-X", "PUT", "repos/{owner}/{repo}/pulls/1/merge"],
        ["api", "-X", "POST", "repos/{repo}/pulls/1/enqueue"],
        ["api", "-X", "POST", "repos/{repo}/pulls/1/merge-queue"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/auto-merge"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/merge", "--paginate"],
        ["api", "-X", "GET", "repos/{repo}/pulls/1/merge", "--input", "-"],
    ],
)
def test_raw_rest_pr_merge_and_queue_ways_are_refused(args, repo):
    """Defect class: raw REST PR merge/queue API calls bypass typed publisher checks."""
    resolved = [token.replace("{repo}", repo) if "{owner}" not in token else token for token in args]
    with pytest.raises(PublishBlocked) as refused:
        admit(resolved, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(refused.value), "pr-merge")


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "args",
    [
        ["api", "repos/{repo}/pulls/1/reviews", "-f", "event=APPROVE"],
        ["api", "repos/{repo}/pulls/1/reviews", "-F", "event=APPROVE"],
        ["api", "repos/{repo}/pulls/1/reviews", "--raw-field", "event=approve"],
        ["api", "-X", "POST", "repos/{repo}/pulls/1/reviews", "-fevent=APPROVE"],
        ["api", "repos/{repo}/pulls/1/reviews", "-f", "body=pending review without event"],
        ["api", "repos/{repo}/pulls/1/reviews", "-F", "event=null"],
        ["api", "repos/{repo}/pulls/1/reviews", "-f", "event="],
        ["api", "repos/{repo}/pulls/1/reviews", "--input", "-"],
        ["api", "repos/{repo}/pulls/1/reviews", "--input", "{file}"],
        ["api", "repos/{repo}/pulls/1/reviews", "-F", "event=@-"],
        ["api", "repos/{repo}/pulls/1/reviews", "-F", "event=@{file}"],
        ["api", "repos/{repo}/pulls/1/reviews?event=APPROVE", "-f", "event=COMMENT"],
        ["api", "-X", "PUT", "repos/{repo}/pulls/1/reviews", "-f", "event=COMMENT"],
        ["api", "repos/{repo}/pulls/1/reviews/99/events", "-f", "event=APPROVE"],
        ["api", "repos/{repo}/pulls/1/reviews/99/events", "-f", "body=missing event"],
        ["api", "repos/{repo}/pulls/1/reviews/99/events", "--input", "{file}"],
        ["api", "repos/{repo}/pulls/1/reviews/99/events", "--input", "-"],
        ["api", "repos/{repo}/pulls/1/REVIEWS", "-f", "event=APPROVE"],
        ["api", "repos/{repo}/pulls/1/%72eviews", "-f", "event=APPROVE"],
        ["api", "repositories/12345/pulls/1/reviews", "-f", "event=APPROVE"],
        ["api", "repositories/12345/pulls/1/reviews/99/events", "-f", "event=APPROVE"],
        ["api", "-X", "POST", "repos/{repo}/pulls/1/approve"],
        ["api", "repos/{repo}/pulls/1/reviews", "-f", "event=COMMENT", "-f", "event=APPROVE"],
        ["api", "repos/{repo}/pulls/1/reviews", "-f", "event=COMMENT", "-f", "EVENT=APPROVE"],
    ],
)
def test_raw_rest_pr_approval_and_opaque_review_ways_are_refused(args, repo, tmp_path):
    """Defect class: raw REST PR review approval or opaque/pending review bypasses typed publisher."""
    payload = tmp_path / "review.json"
    payload.write_text('{"event":"APPROVE","body":"ok"}', encoding="utf-8")
    resolved = [token.replace("{repo}", repo).replace("{file}", str(payload)) for token in args]
    with pytest.raises(PublishBlocked) as refused:
        admit(resolved, cwd=tmp_path, environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(refused.value), "pr-review")


@pytest.mark.usefixtures("_private_public_catalog")
def test_unknown_future_pulls_rest_subendpoint_is_refused_for_private_repo():
    """Defect class: unknown/future REST sub-endpoint under pulls/ slips past private API wildcard."""
    with pytest.raises(PublishBlocked):
        admit(
            ["api", "-X", "POST", "repos/unit/private/pulls/1/new-landing-action"],
            cwd=".",
            environment={"GH_REPO": "unit/private"},
            reader=lambda *a, **k: pytest.fail("no execution"),
        )


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "verb,query",
    [
        ("pr-merge", 'mutation{mergePullRequest(input:{pullRequestId:"PR_1"}){pullRequest{merged}}}'),
        ("pr-merge", 'mutation{enqueuePullRequest(input:{pullRequestId:"PR_1"}){mergeQueueEntry{position}}}'),
        ("pr-merge", 'mutation{enablePullRequestAutoMerge(input:{pullRequestId:"PR_1"}){pullRequest{id}}}'),
        ("pr-merge", 'mutation{m:mergePullRequest(input:{pullRequestId:"PR_1"}){pullRequest{merged}}}'),
        ("pr-merge", 'mutation{... on Mutation{enqueuePullRequest(input:{pullRequestId:"PR_1"}){clientMutationId}}}'),
        ("pr-review", 'mutation{addPullRequestReview(input:{pullRequestId:"PR_1",event:APPROVE}){pullRequestReview{id}}}'),
        ("pr-review", 'mutation{submitPullRequestReview(input:{pullRequestReviewId:"PRR_1",event:APPROVE}){pullRequestReview{id}}}'),
    ],
)
@pytest.mark.parametrize(
    "transport", ["post-inline", "get-inline", "input-file", "field-file", "get-field-file", "slash-endpoint"]
)
def test_raw_graphql_pr_merge_queue_and_approval_mutations_are_refused(verb, query, transport, repo, tmp_path):
    """Defect class: raw GraphQL PR merge, merge-queue, auto-merge or review mutations bypass typed publisher."""
    import json

    if transport == "post-inline":
        args = ["api", "graphql", "-f", f"query={query}"]
    elif transport == "get-inline":
        args = ["api", "graphql", "-X", "GET", "-f", f"query={query}"]
    elif transport == "input-file":
        doc = tmp_path / "mutation.json"
        doc.write_text(json.dumps({"query": query}), encoding="utf-8")
        args = ["api", "graphql", "--input", str(doc)]
    elif transport == "field-file":
        doc = tmp_path / "mutation.gql"
        doc.write_text(query, encoding="utf-8")
        args = ["api", "graphql", "-F", f"query=@{doc}"]
    elif transport == "get-field-file":
        doc = tmp_path / "mutation.gql"
        doc.write_text(query, encoding="utf-8")
        args = ["api", "graphql", "-X", "GET", "-F", f"query=@{doc}"]
    else:
        args = ["api", "https://api.github.com/graphql", "-f", f"query={query}"]
    with pytest.raises(PublishBlocked) as refused:
        admit(args, cwd=tmp_path, environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(refused.value), verb)


@pytest.mark.usefixtures("_private_public_catalog")
def test_gh_entry_refuses_closed_commands_without_running_gh(monkeypatch, tmp_path, capsys):
    """Defect class: gh_entry executes a closed merge/approve/queue command instead of exiting 2 with one-line refusal."""
    from lu_machinery.common import github_client
    from lu_machinery.opsec import gh_entry

    fake_gh = tmp_path / "real-gh"
    fake_gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_gh.chmod(0o755)
    monkeypatch.setenv("GH_REPO", "unit/private")
    monkeypatch.setattr(github_client, "run", lambda *a, **k: pytest.fail("gh_entry must not invoke github_client.run"))

    cases = [
        (["pr", "merge", "1", "--squash"], "pr-merge"),
        (["pr", "review", "1", "--approve"], "pr-review"),
        (["api", "-X", "PUT", "repos/unit/private/pulls/1/merge"], "pr-merge"),
        (["api", "repos/unit/private/pulls/1/reviews", "-f", "event=APPROVE"], "pr-review"),
        (
            ["api", "graphql", "-f", 'query=mutation{enqueuePullRequest(input:{pullRequestId:"PR_1"}){clientMutationId}}'],
            "pr-merge",
        ),
    ]
    for argv, verb in cases:
        monkeypatch.setattr("sys.argv", ["gh_entry", str(fake_gh), "shim", *argv])
        assert gh_entry.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        lines = captured.err.splitlines()
        assert len(lines) == 1
        _assert_one_line_publisher_refusal(lines[0], verb)


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "group",
    ["pr", "issue", "release", "label", "run", "workflow", "repo", "auth", "gist", "search", "ruleset"],
)
@pytest.mark.parametrize("subcommand", ["landit", "merge-when-ready", "unit-unknown", "custom-alias"])
def test_unknown_or_aliased_gh_subcommands_are_refused(group, subcommand, repo):
    """Defect class: unknown or nested-alias gh subcommands in any group pass through as reads and can merge or approve."""
    for args in ([group, subcommand, "1"], ["-R", repo, group, subcommand, "1"]):
        with pytest.raises(PublishBlocked) as refused:
            admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
        message = str(refused.value)
        assert "\n" not in message and "\r" not in message
        assert "python -m lu_machinery.publish" in message


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "parent",
    [
        ["repo", "autolink"],
        ["repo", "deploy-key"],
        ["repo", "gitignore"],
        ["repo", "license"],
    ],
)
def test_unknown_or_aliased_nested_gh_subcommands_are_refused(parent, repo):
    """Defect class: unknown or nested-alias subcommands under nested gh parent commands pass through as reads."""
    for args in (
        [*parent, "landit"],
        [*parent],
        [*parent, "--unknown-bool", "add", "list"],
        [*parent, "-h", "list", "landit"],
        [*parent, "--help=false", "list", "landit"],
    ):
        with pytest.raises(PublishBlocked) as refused:
            admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
        message = str(refused.value)
        assert "\n" not in message and "\r" not in message
        assert "python -m lu_machinery.publish" in message


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "args",
    [
        # Top-level aliases and extensions
        ["landit", "1"],
        ["extension", "exec", "merge-pr"],
        ["alias", "set", "pr landit", "pr merge --squash"],
        ["copilot", "suggest", "merge"],
        # Flags before the group (other than separate -R/--repo)
        ["--repo=unit/private", "pr", "merge", "1"],
        ["-Runit/private", "pr", "merge", "1"],
        ["--help", "pr", "view", "1"],
        ["--", "pr", "view", "1"],
        ["-R", "unit/private", "api", "-X", "PUT", "repos/unit/private/pulls/1/merge"],
        # gh api with empty --method/-X (which real gh defaults to POST when fields exist)
        ["api", "--method=", "repos/unit/private/pulls/1/reviews", "-f", "event=APPROVE"],
        ["api", "-X", "", "repos/unit/private/pulls/1/merge", "-f", "merge_method=squash"],
        ["api", "--method=", "repos/unit/public/issues/1", "-f", "body=hi"],
        # gh api with write method/field on non-allowlisted endpoints
        ["api", "-X", "POST", "repos/unit/private/merges", "-f", "base=main", "-f", "head=feat"],
        ["api", "-X", "POST", "repos/unit/public/issues/1"],
        ["api", "repos/unit/public/issues/1", "-f", "body=hi"],
        ["api", "-X", "GET", "repos/unit/public/issues/1", "--input", "-"],
    ],
)
def test_non_allowlisted_gh_dispatch_classes_are_refused(args, repo):
    """Defect class: aliases, extensions, leading flags, empty-method gh api, or write gh api bypass the read allowlist."""
    with pytest.raises(PublishBlocked) as refused:
        admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    message = str(refused.value)
    assert "\n" not in message and "\r" not in message
    assert "python -m lu_machinery.publish" in message


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize(
    "args,verb",
    [
        (['api', 'graphql?query=mutation{mergePullRequest(input:{pullRequestId:"PR_1"}){clientMutationId}}'], "pr-merge"),
        (['api', 'graphql#mutation{enqueuePullRequest(input:{pullRequestId:"PR_1"}){clientMutationId}}'], "pr-merge"),
        (
            ['api', 'graphql?query=mutation{mergePullRequest(input:{pullRequestId:"PR_1"}){clientMutationId}}', "-f", "query=query{viewer{login}}"],
            "pr-merge",
        ),
        (['api', 'graphql?query=mutation{addPullRequestReview(input:{pullRequestId:"PR_1",event:APPROVE}){clientMutationId}}'], "pr-review"),
    ],
)
def test_graphql_endpoint_query_string_or_fragment_is_refused(args, verb, repo):
    """Defect class: GraphQL endpoint carrying a URL query string or fragment bypasses body inspection."""
    with pytest.raises(PublishBlocked) as refused:
        admit(args, cwd=".", environment={"GH_REPO": repo}, reader=lambda *a, **k: pytest.fail("no execution"))
    _assert_one_line_publisher_refusal(str(refused.value), verb)


@pytest.mark.usefixtures("_private_public_catalog")
def test_allowed_non_approval_and_disarm_commands_still_work(tmp_path):
    """Limits: comments, non-approving reviews, labels, edits, reads and --disable-auto remain admitted."""
    private_env = {"GH_REPO": "unit/private"}

    # Allowed private writes: disarm auto-merge, comment/request-changes reviews, comments, labels, edits.
    allowed_private_writes = [
        ["pr", "merge", "1", "--disable-auto"],
        ["pr", "merge", "--disable-auto"],
        ["-R", "unit/private", "pr", "merge", "1", "--disable-auto"],
        ["pr", "review", "1", "--comment", "--body", "note"],
        ["pr", "review", "1", "-c", "-b", "note"],
        ["pr", "review", "1", "--request-changes", "--body", "please fix"],
        ["pr", "review", "1", "-r", "-F", str(tmp_path / "review.md")],
        ["pr", "comment", "1", "--body", "comment"],
        ["pr", "edit", "1", "--add-label", "bug", "--title", "new title"],
        ["issue", "comment", "1", "--body", "comment"],
        ["label", "create", "triage", "--color", "ededed"],
        ["api", "repos/unit/private/pulls/1/reviews", "-f", "event=COMMENT", "-f", "body=note"],
        ["api", "repos/unit/private/pulls/1/reviews", "-f", "event=COMMENT", "-f", "body=APPROVE mentioned in text"],
        ["api", "repos/unit/private/pulls/1/reviews", "-f", "event=REQUEST_CHANGES", "-f", "body=fix"],
        ["api", "repos/unit/private/pulls/1/reviews/99/events", "-f", "event=COMMENT", "-f", "body=note"],
        ["api", "repos/unit/private/pulls/1/reviews/99/events", "-f", "event=REQUEST_CHANGES", "-f", "body=fix"],
        ["api", "repos/unit/private/issues/1/comments", "-f", "body=note"],
        ["api", "repos/unit/private/pulls/comments/9/reactions", "-f", "content=+1"],
        ["api", "-X", "DELETE", "repos/unit/private/pulls/comments/9/reactions/42"],
        ["api", "-X", "PATCH", "repos/unit/private/pulls/1", "-f", "title=updated"],
    ]
    for args in allowed_private_writes:
        frozen = admit(args, cwd=tmp_path, environment=private_env)
        assert frozen.write is True
        assert frozen.destination == "github.com/unit/private"

    # Disarming auto-merge on a public repo stays refused and names pr-disarm.
    with pytest.raises(PublishBlocked) as public_disarm:
        admit(["pr", "merge", "1", "--disable-auto"], cwd=tmp_path, environment={"GH_REPO": "unit/public"})
    _assert_one_line_publisher_refusal(str(public_disarm.value), "pr-disarm")

    # Allowed reads (including GET on /pulls/1/merge and /pulls/1/reviews, and GraphQL queries).
    allowed_reads = [
        ["pr", "view", "1"],
        ["pr", "list"],
        ["pr", "ls"],
        ["pr", "status"],
        ["pr", "diff", "1"],
        ["pr", "checks", "1"],
        ["repo", "read-file", "README.md"],
        ["repo", "read-dir", "docs"],
        ["api", "repos/unit/private/pulls/1/merge"],
        ["api", "repos/unit/public/pulls/1/merge"],
        ["api", "repos/unit/private/pulls/1/reviews"],
        ["api", "repos/unit/public/pulls/1/reviews"],
        ["api", "graphql", "-f", "query=query{viewer{login}}"],
        ["api", "repos/unit/public/issues", "--slurp"],
    ]
    for args in allowed_reads:
        frozen = admit(args, cwd=tmp_path, environment=private_env)
        assert frozen.write is False

    # pr checkout remains admitted inside a verified dispatch worktree.
    import subprocess

    dispatch_worktree = tmp_path / ".worktrees/dispatch/unit/task"
    dispatch_worktree.mkdir(parents=True)
    checkout_frozen = admit(
        ["pr", "checkout", "1"],
        cwd=dispatch_worktree,
        environment=private_env,
        reader=lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, str(dispatch_worktree), ""),
    )
    assert checkout_frozen.write is False


@pytest.mark.usefixtures("_private_public_catalog")
@pytest.mark.parametrize("repo", ["unit/private", "unit/public"])
@pytest.mark.parametrize("queued", [False, True])
def test_ac03_typed_publisher_merge_and_approval_dry_run_not_caught_by_guard(
    synthetic_opsec, repo, queued, tmp_path, monkeypatch
):
    """AC-03: typed publisher merge, queue enqueue, keeper Request, and approval dry runs bypass raw gh guard."""
    import json
    import subprocess
    from pathlib import Path

    from lu_machinery.publish import github as pub
    from tests.opsec_fixtures import recorded_approval

    head = "a" * 40
    writes: list[list[str]] = []

    def dry_runner(args, **kwargs):
        if args[1:3] == ["pr", "view"] and "id,headRefOid,isCrossRepository,baseRefName,labels" in args:
            body = {"id": "PR_fixture_1", "headRefOid": head, "isCrossRepository": False, "baseRefName": "main", "labels": []}
        elif args[1:3] == ["pr", "view"]:
            body = {
                "number": 1,
                "isDraft": False,
                "mergeStateStatus": "CLEAN",
                "headRefOid": head,
                "statusCheckRollup": [{"__typename": "CheckRun", "name": "CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        elif args[1:3] == ["pr", "checks"]:
            body = [{"name": "CI Gate", "bucket": "pass"}]
        elif args[1:5] == ["api", "--method", "POST", "graphql"]:
            doc = json.loads(Path(args[args.index("--input") + 1]).read_text(encoding="utf-8"))
            if doc["query"].startswith("mutation"):
                writes.append(list(args))
                # The exact raw argv emitted by the publisher IS refused if sent through the raw gh guard.
                with pytest.raises(PublishBlocked) as raw_refused:
                    admit(args[1:], cwd=tmp_path, environment={"GH_REPO": repo})
                _assert_one_line_publisher_refusal(str(raw_refused.value), "pr-merge")
                return subprocess.CompletedProcess(args, 0, '{"data":{"enqueuePullRequest":{"mergeQueueEntry":{"position":1}}}}', "")
            if doc["query"] == pub.QUEUE_ENTRY_QUERY:
                body = {"data": {"repository": {"pullRequest": {
                    "headRefOid": head, "isInMergeQueue": True,
                    "mergeQueueEntry": {"headCommit": {"oid": head}}, "autoMergeRequest": None,
                }}}}
                return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
            if doc["query"] == pub.GQL_READS["queue-status"]:
                body = {"data": {"repository": {"pullRequest": {"headRefOid": head, "isInMergeQueue": False}}}}
                return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
            body = {"data": {"repository": {"pullRequest": {
                "id": "PR_fixture_1", "headRefOid": head, "isMergeQueueEnabled": queued,
                "title": "Change", "labels": {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}},
                "viewerMergeHeadlineText": "clean (#1)", "viewerMergeBodyText": "clean",
            }}}}
        elif args[1:4] == ["api", "--method", "GET"]:
            if "/pulls/1/files" in args[4]:
                body = [[{"filename": "lu_machinery/example.py"}]]
            elif "/issues/1/comments" in args[4]:
                body = [[recorded_approval(head)]]
            else:
                body = {"login": "unit"}
        else:
            writes.append(list(args))
            expected_verb = "pr-review" if args[1:3] == ["pr", "review"] else "pr-merge"
            with pytest.raises(PublishBlocked) as raw_refused:
                admit(args[1:], cwd=tmp_path, environment={"GH_REPO": repo})
            _assert_one_line_publisher_refusal(str(raw_refused.value), expected_verb)
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, json.dumps(body), "")

    # 1. Typed publisher pr-merge (direct squash or merge-queue enqueue) and merge-queue keeper Request path.
    merge_result = pub.request_run(
        pub.Request("pr-merge", repo=repo, number=1, match_head=head, expect_queue="true" if queued else "false"),
        runner=dry_runner,
        env={},
    )
    assert merge_result.returncode == 0
    assert len(writes) == 1
    if queued:
        assert writes[0][1:5] == ["api", "--method", "POST", "graphql"]
    else:
        assert writes[0][1:3] == ["pr", "merge"] and "--squash" in writes[0]

    # 2. Typed publisher pr-review --verdict approve dry run.
    review_result = pub.publish("pr-review", repo=repo, number=1, verdict="approve", body="clean approval", runner=dry_runner, env={})
    assert review_result.returncode == 0
    assert len(writes) == 2
    assert writes[1][1:3] == ["pr", "review"] and "--approve" in writes[1]

    # 3. Real _send(runner=None) transport with agent shim first on PATH invokes AGENT_REAL_GH, never gh_entry/admit.
    if not queued:
        seen_real: Path = tmp_path / "seen-real-gh.txt"
        fake_real_gh = tmp_path / "real-gh"
        fake_real_gh.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" > '{seen_real}'\nexit 0\n",
            encoding="utf-8",
        )
        fake_real_gh.chmod(0o755)
        shim_dir = Path(__file__).resolve().parents[2] / "lu_machinery/agent_runtime/shims"
        env = {
            "PATH": f"{shim_dir}:{tmp_path}",
            "AGENT_REAL_GH": str(fake_real_gh),
        }
        monkeypatch.setattr("lu_machinery.opsec.gh_snapshot.admit", lambda *a, **k: pytest.fail("publisher must not hit raw gh admit"))
        direct = pub.publish("pr-review", repo=repo, number=1, verdict="approve", body="clean approval", env=env)
        assert direct.returncode == 0
        assert "--approve" in seen_real.read_text(encoding="utf-8")
