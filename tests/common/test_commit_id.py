"""Full Git object IDs through publication, review and the merge guard (#3888)."""

import json
import re
import subprocess

import pytest

from lu_machinery.common.repo_root import machinery_path, machinery_root
from lu_machinery.opsec import git_push, prepublish
from lu_machinery.publish import github
from lu_machinery.review import record_cf_verdict as recorder
from tests.dispatcher.test_real_run import World
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.opsec_fixtures import CATALOG

REPO = "unit/public"


class Sha256World(World):
    @staticmethod
    def git(cwd, *args):
        if args[0] == "init":
            args = ("init", "--object-format=sha256", *args[1:])
        return World.git(cwd, *args)


def test_verdict_round_trip_keeps_distinct_sha256_history_with_the_same_sha1_prefix():
    """Dropping the last 24 digits would collapse two distinct commits in the recorded history."""
    head, other = "a" * 64, "a" * 40 + "b" * 24
    comment = recorder.build_comment(
        sha=head, task_id="review-one", started="2026-10-29T10:00:00.000001+00:00",
        verdict="APPROVED", model="gpt-6.2-sol", family="openai", reply="VERDICT: APPROVE",
        review_mode="red_team", unknown_history=[head, other],
    )
    marker = recorder.parse_marker(comment)
    assert marker and marker["sha"] == head and tuple(marker["unknown_history"]) == (head, other)


def test_status_and_landing_reject_short_mixed_case_and_intermediate_ids():
    """Neither an abbreviation nor a 41–63 digit prefix may bind a status or a merge."""
    for verb, field, fields in (
        ("pr-merge", "match_head", {"number": 1}),
        ("commit-status", "sha", {"state": "success", "context": "review", "description": "Approved"}),
    ):
        for invalid in ["a" * n for n in range(66) if n not in (40, 64)] + ["A" * 40, "g" * 64, "a" * 64 + "\n"]:
            with pytest.raises(prepublish.PublishBlocked):
                github._validate(verb, {**fields, field: invalid})
        for valid in ("a" * 40, "b" * 64):
            github._validate(verb, {**fields, field: valid})


def test_delivery_readers_do_not_reintroduce_local_commit_width_checks():
    """Catch another SHA-1-only reader even on a delivery branch the fixture did not take."""
    package = machinery_root()
    readers = [machinery_path("agents_extensions/shared/hooks/guard-pr-merge.py")]
    for folder in ("publish", "review"):
        readers.extend((package / folder).rglob("*.py"))
    readers.extend(package / path for path in (
        "api/model_stats_rows.py", "common/github_client.py", "opsec/git_push.py", "orchestration/integration_sweep.py",
    ))
    # Separate contracts for workflow inputs, release proofs, queue branches, security alert dismissal, external drafts.
    off_path = {"contract_canary.py"}
    width = re.compile(r"\[(?:0-9a-f|a-f0-9)(?:A-F)?\]\{\{?40\}|len\([^)]+\)\s*[!=]=\s*40\b")
    copies = []
    for path in readers:
        if path.name in off_path:
            continue
        scope = ""
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if line.startswith("def "):
                scope = line.split("(", 1)[0].removeprefix("def ")
            if path.name == "github.py" and line.startswith("_WORKFLOW_SHA ="):
                continue
            if path.name == "github.py" and scope in {
                "_workflow_input_schema",
                "_validate_open_pr", "_open_pr_instance_matches_head", "_external_ready",
            }:
                continue
            if path.name == "model_stats_rows.py" and line.startswith("_GIT_HEAD_SHA ="):  # CI dashboard
                continue
            if width.search(line) and "gh-readonly-queue/" not in line:
                copies.append(f"{path.relative_to(package.parent)}:{i}")
    assert not copies, copies


@pytest.mark.usefixtures("configured_roots", "synthetic_opsec")
def test_push_scan_does_not_exclude_history_on_a_sha256_prefix(tmp_path, monkeypatch):
    """Git will resolve a 40-digit abbreviation in a SHA-256 repository. It cannot prove a public head."""
    monkeypatch.setattr(prepublish, "catalog", lambda: CATALOG)
    Sha256World.git(tmp_path, "init", "-q")
    World.git(tmp_path, "commit", "--allow-empty", "-qm", "base")
    head = World.git(tmp_path, "rev-parse", "HEAD")
    repo = git_push.Repository("git", {}, options=("-C", str(tmp_path)))

    def public_head(oid):
        def read(args, **kwargs):
            data = {"full_name": REPO, "default_branch": "main"} if args[-1] == f"repos/{REPO}" else {"sha": oid}
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

        client = git_push.CanonicalPublicRepository("github.com/" + REPO, {}, runner=read)
        return git_push.public_history(repo, client, repo.object_format())

    assert public_head(head) == (head, "present")
    assert public_head(head[:40])[1] != "present"
