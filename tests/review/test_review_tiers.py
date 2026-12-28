"""Tiered landing regressions, ported from the recorder and publisher tests.

The source tests live in learn-ukrainian's test_record_cf_verdict.py and
publish/test_pr_merge_squash_scan.py. Machinery has no test suite yet.
"""

from __future__ import annotations

import json

import pytest

from lu_machinery.common import git_credentials
from lu_machinery.dispatcher.checks import check_model_admission
from lu_machinery.orchestration.integration_sweep import PR_FILES_LIMIT, GitHubAdapter, SweepError, reviews_of_record
from lu_machinery.publish import github as publisher
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.reviewer_resolver import resolve_reviewer
from lu_machinery.review.tiers import classify_pr_files, main
from tests.agent_runtime.product_roots import agent_runtime_roots  # noqa: F401
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_sol, product_tree
from tests.review.record_support import APPROVAL_REPLY


@pytest.fixture(autouse=True)
def _pre_transfer_selector(monkeypatch):
    """The registry's machinery row is dual-slug: the recorder binds its active slug, chosen by the host selector."""
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_k: git_credentials.SelectorState(
        {"machinery": "learn-ukrainian/machinery", "infra-private": "learn-ukrainian/learn-ukrainian-infra-private"}, "0" * 64))

CURRENT_SOL = current_sol()

configured_roots = product_tree.configured_roots


def test_low_same_family_non_author_approve_passes_recorder_and_landing(low_review, tmp_path):
    """A qualified second Sol task must approve a Low head without another family."""
    tasks, comments, statuses, _files, admit = low_review
    result = recorder.record("review-one", pr_number=1, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED"
    assert len(comments) == 1
    assert statuses[-1]["state"] == "success"
    assert admit() is None


def test_low_authors_own_approve_is_refused(low_review, tmp_path):
    """A different spelling of the author task must not bypass non-authorship."""
    tasks, comments, statuses, _files, _admit = low_review
    (tasks / "author-one.json").write_bytes((tasks / "review-one.json").read_bytes().replace(
        b'"review-one"', b'"author-one"',
    ))
    (tasks / "author-one.result").write_text(APPROVAL_REPLY)
    with pytest.raises(recorder.RecordError, match="SELF_REVIEW_DETECTED"):
        recorder.record("author-one", pr_number=1, task_root=tasks, lock_root=tmp_path / "locks")
    assert comments == [] and statuses == []


def test_low_without_approve_is_refused_at_landing(low_review):
    """Low never waives the recorded exact-head approval requirement."""
    _tasks, comments, _statuses, _files, admit = low_review
    assert comments == []
    with pytest.raises(publisher.gate.PublishBlocked, match="no non-author APPROVE"):
        admit()


def test_deleted_github_path_keeps_high_tier():
    """Removing a workflow must not receive the ordinary unused-code deletion waiver."""
    assert classify_pr_files([{"filename": ".github/workflows/old.yml", "status": "removed"}]) == "high"


def test_mixed_pr_takes_highest_tier():
    """Docs cannot dilute an ordinary code, learner-content, or protected change."""
    files = [
        {"filename": "docs/example.md", "status": "modified"},
        {"filename": "lu_machinery/common/unused.py", "status": "removed"},
    ]
    assert classify_pr_files(files) == "low"
    files.append({"filename": "lu_machinery/common/example.py", "status": "modified"})
    assert classify_pr_files(files) == "medium"
    files.append({"filename": "curriculum/l2-uk-en/a1/example.md", "status": "removed"})
    assert classify_pr_files(files) == "ukrainian-content"
    files.append({"filename": ".github/workflows/ci.yml", "status": "modified"})
    assert classify_pr_files(files) == "high"


def test_tier_cli_does_not_understate_recorder_security_risk(tmp_path, capsys, monkeypatch):
    """The review recommendation and resolver agree with the recorder's critical floor."""
    cases = (
        ([
            {"filename": f"lu_machinery/dispatcher/{name}.py", "status": "modified"}
            for name in ("cli", "store", "worker")
        ], "critical"),
        ([{
            "filename": "lu_machinery/common/moved.py", "status": "renamed",
            "previous_filename": "lu_machinery/dispatcher/old.py",
        }], "critical"),
        ([{"filename": "lu_machinery/common/example.py", "status": "modified"}], "medium"),
    )
    rows_file = tmp_path / "pr-files.json"
    for rows, expected in cases:
        paths = tuple(path for row in rows for path in (row.get("previous_filename"), row["filename"]) if path)
        facts = recorder.BranchReviewFacts(
            repository="agentic-machinery/machinery", base_tip_sha="a" * 40, head_sha="b" * 40,
            merge_base_sha="a" * 40, commits=(), existing_families=frozenset(), incoming_writer=None,
            incoming_family=None, changed_paths=paths, owned_paths=(), subject_seats=frozenset(),
            subject_families=frozenset(), subject_evidence=(),
        )
        resolution = resolve_reviewer(
            facts.resolver_inputs(
                risk="medium", author_model=CURRENT_SOL, claude_account=HOST_ACCOUNT, structural=True,
            ),
            recent_review_counts={},
        )
        rows_file.write_text(json.dumps(rows), encoding="utf-8")
        assert main(["--rows-file", str(rows_file)]) == 0
        assert json.loads(capsys.readouterr().out)["risk"] == resolution.resolved_risk == expected
        assert recorder._critical_review({}, facts) is (expected == "critical")

    def assert_unknown_scope_is_critical(args):
        assert main(args) == 0
        payload = json.loads(capsys.readouterr().out)
        assert (payload["tier"], payload["risk"]) == ("high", "critical")

    assert_unknown_scope_is_critical(["--rows-file", str(tmp_path / "missing.json")])
    for incomplete in (
        [{"filename": "ordinary.py", "status": "renamed"}],
        [{"filename": "lu_machinery/dispatcher/cli.py", "status": "modified"}] * PR_FILES_LIMIT,
    ):
        rows_file.write_text(json.dumps(incomplete), encoding="utf-8")
        assert_unknown_scope_is_critical(["--rows-file", str(rows_file)])

    def unavailable(*_args):
        raise SweepError("PR files unavailable")

    monkeypatch.setattr(GitHubAdapter, "pr_file_rows", unavailable)
    assert_unknown_scope_is_critical(["--pr", "1670", "--repository", "agentic-machinery/machinery"])


# Binding second review (operator 2026-11-11; ordered list Muse, Carbon, Sol, Opus since 2026-11-12).
SECURITY_FILES = (
    "scripts/audit/secret_scan_local.py",
    "scripts/ocr/_credentials.py",
    "packages/v4-runtime/src/learn_ukrainian_v4_runtime/credential_custody.py",
)


@pytest.mark.parametrize("path", SECURITY_FILES)
def test_security_paths_still_classify_without_a_second_review(path):
    """Defect class: removing the second-review gate changes how a security path is tiered."""
    rows = [{"filename": path, "status": "modified"}]
    assert classify_pr_files(rows) in {"medium", "high"}
    assert classify_pr_files([{"filename": "docs/example.md", "status": "modified"}]) != "high"


def _carbon_task(tasks, name="review-carbon", *, agent="agy", model="gemini-4-carbon-medium"):
    import json

    task = json.loads((tasks / "review-one.json").read_text())
    task.update(task_id=name, agent=agent, model=model)
    (tasks / f"{name}.json").write_text(json.dumps(task))
    (tasks / f"{name}.result").write_text(APPROVAL_REPLY)
    return name


def _record_of_record(comments):
    comments.append({
        "id": 2, "user": {"login": "fleet"}, "author_association": "MEMBER",
        "created_at": "2026-09-23T13:00:00Z", "updated_at": "2026-09-23T13:00:00Z",
        "body": recorder.build_comment(
            sha="a" * 40, task_id="review-opus", started="2026-09-23T12:00:00.000001+00:00",
            verdict="APPROVED", model="claude-opus-5-5", family="anthropic", reply="VERDICT: APPROVE",
            author_models=(CURRENT_SOL,),
        ),
    })


def test_retired_flash_result_is_refused_as_the_reviewer_of_record(low_review, tmp_path):
    """Defect class: a retired Flash result is recorded as a new formal verdict."""
    tasks, comments, statuses, files, _admit = low_review
    files[:] = [{"filename": SECURITY_FILES[0], "status": "modified"}]
    name = _carbon_task(tasks, "review-flash", model="gemini-3.8-flash-high")
    with pytest.raises(recorder.RecordError, match="is retired in the model catalog"):
        recorder.record(name, pr_number=1, task_root=tasks, lock_root=tmp_path / "locks")
    assert comments == [] and statuses == []


def test_advisory_neon_variants_do_not_qualify_as_formal_reviewers():
    """An advisory runtime selector cannot inherit the Neon High review seat."""
    for model in ("gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-xhigh"):
        check_model_admission("agy", model, "read-only", {"research_role": "advisory"}, b"")
        with pytest.raises(ValueError, match="REVIEW_SELECTOR_REFUSED"):
            check_model_admission("agy", model, "read-only", {"review_profile": "code"}, b"")
        with pytest.raises(recorder.RecordError, match="REVIEW_SELECTOR_REFUSED"):
            recorder.reviewer_identity({"agent": "agy", "model": model, "review_profile": "ukrainian"})
        assert not reviews_of_record(model, recorded=True)


def test_second_review_is_not_recorded(low_review, tmp_path):
    """Defect class: a new record still issues the historical second-review token."""
    tasks, comments, statuses, files, _admit = low_review
    files[:] = [{"filename": SECURITY_FILES[0], "status": "modified"}]
    name = _carbon_task(tasks)
    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record(name, pr_number=1, task_root=tasks, lock_root=tmp_path / "locks", second_review=True)
    assert comments == [] and statuses == []


def test_unreadable_pr_files_do_not_record_a_second_review(low_review, tmp_path, monkeypatch):
    """Defect class: a file-list failure still records a second review."""
    tasks, comments, statuses, _files, _admit = low_review

    def unavailable(*_args, **_kwargs):
        raise recorder.SweepError("files unavailable")

    monkeypatch.setattr(recorder.GitHubAdapter, "pr_file_rows", unavailable)
    name = _carbon_task(tasks)
    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record(name, pr_number=1, task_root=tasks, lock_root=tmp_path / "locks", second_review=True)
    assert comments == [] and statuses == []


def test_enqueue_admits_a_security_pr_on_one_cross_family_review(low_review):
    """Defect class: a security-sensitive PR is held for a second review."""
    _tasks, comments, _statuses, files, admit = low_review
    files[:] = [{"filename": SECURITY_FILES[0], "status": "modified"}]
    _record_of_record(comments)
    assert admit() is None


def test_recording_a_second_review_does_not_add_a_seat(low_review, tmp_path):
    """Defect class: a second-review record is still accepted beside the reviewer of record."""
    tasks, comments, statuses, files, admit = low_review
    files[:] = [{"filename": SECURITY_FILES[0], "status": "modified"}]
    _record_of_record(comments)
    name = _carbon_task(tasks)
    before = len(comments)
    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record(name, pr_number=1, task_root=tasks, lock_root=tmp_path / "locks", second_review=True)
    assert len(comments) == before and statuses == []
    assert admit() is None


def test_archived_task_path_alias_cannot_supply_both_review_runs(low_review, tmp_path, monkeypatch):
    """Defect class: one sealed provider run fills both seats through an archive path alias."""
    import hashlib
    import json
    from dataclasses import replace

    from lu_machinery.orchestration import integration_sweep as sweep

    tasks, comments, _statuses, files, admit = low_review
    facts = recorder.pr_review_facts(None)
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_, **__: replace(
        facts, commits=(replace(facts.commits[0], family="anthropic", author_models=("claude-opus-5-5",)),),
        existing_families=frozenset({"anthropic"}),
    ))
    files[:] = [{"filename": SECURITY_FILES[0], "status": "modified"}]
    path = tasks / "review-one.json"
    task = json.loads(path.read_text())
    task.update(run_nonce="one-provider-run", result_sha256=hashlib.sha256(
        (tasks / "review-one.result").read_bytes(),
    ).hexdigest())
    path.write_text(json.dumps(task))
    archive = tasks / "archive"
    archive.mkdir()
    path.rename(archive / path.name)
    (tasks / "review-one.result").rename(archive / "review-one.result")
    assert recorder.record("review-one", pr_number=1, task_root=tasks, lock_root=tmp_path / "locks")["verdict"] == "APPROVED"

    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record("archive/review-one", pr_number=1, task_root=tasks,
                        lock_root=tmp_path / "locks", second_review=True)
    assert len(comments) == 1

    # A historical second-review approval is not itself the reviewer of record.
    alias = {**comments[0], "body": recorder.build_comment(
        sha="a" * 40, task_id="archive/review-one", started=task["started_at"],
        verdict="APPROVED", model=task["model"], family="openai", reply="VERDICT: APPROVE",
        author_models=("claude-opus-5-5",), second_review=True,
    )}
    assert sweep.lookup_verdict([alias], "a" * 40, "fleet").state != "APPROVED"
    assert sweep.lookup_verdict(comments, "a" * 40, "fleet").state == "APPROVED"
    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record("review-two", pr_number=1, task_root=tasks,
                        lock_root=tmp_path / "locks", second_review=True)
    assert admit() is None


def test_review_exemption_requires_confirmed_repository_identity(low_review):
    """Defect class: ambiguous repository identity in a projected pull request."""
    from lu_machinery.common.github_client import _project

    _tasks, _comments, _statuses, files, admit = low_review
    files[:] = [_modified("README.md")]
    for row in ({"head": {}, "base": {}}, {"head": {"repo": None}, "base": {"repo": None}}):
        with pytest.raises(publisher.gate.PublishBlocked, match="APPROVE"):
            admit(is_cross_repository=_project(row, "pr")["isCrossRepository"])


def test_optional_recorder_requires_review_for_fork_and_unknown_origin(low_review, monkeypatch):
    """Defect class: inconsistent review requirements across repository origins."""
    _tasks, comments, _statuses, files, admit = low_review
    monkeypatch.setattr(publisher.gate, "catalog", lambda: {
        "public": {"github": "unit/public", "default": True, "verdict_recorder": False},
    })
    for path in ("CHANGELOG.md", "docs/guide.md", "src/example.py"):
        files[:] = [_modified(path)]
        assert admit() is None
        for origin in (True, None, 0):
            with pytest.raises(publisher.gate.PublishBlocked, match="APPROVE"):
                admit(is_cross_repository=origin)
    _record_of_record(comments)
    assert admit(is_cross_repository=True) is None


def test_optional_recorder_still_requires_one_review_on_a_security_path(low_review, monkeypatch):
    """Defect class: turning the verdict recorder off admits an unreviewed security PR."""
    _tasks, comments, _statuses, files, admit = low_review
    monkeypatch.setattr(publisher.gate, "catalog", lambda: {
        "public": {"github": "unit/public", "default": True, "verdict_recorder": False},
    })
    assert comments == []
    assert admit() is None
    for path in (SECURITY_FILES[0], ".github/workflows/ci.yml"):
        files[:] = [{"filename": path, "status": "modified"}]
        with pytest.raises(publisher.gate.PublishBlocked, match="no cross-family APPROVE"):
            admit()


@pytest.mark.parametrize("repository", [
    "learn-ukrainian/machinery",
    "learn-ukrainian/learn-ukrainian.github.io",
])
def test_recorded_approval_is_success_without_a_second_seat(low_review, tmp_path, monkeypatch, repository):
    """Defect class: one exact-head approval stays pending until a second review is recorded."""
    import json
    from dataclasses import replace

    tasks, comments, statuses, files, _admit = low_review
    path = tasks / "review-one.json"
    task = json.loads(path.read_text())
    task.update(repository=repository, model="claude-opus-5-6", agent="claude")
    path.write_text(json.dumps(task))
    original = recorder.pr_review_facts(None)
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_, **__: replace(original, repository=repository))
    files[:] = [{"filename": "lu_machinery/publish/github.py", "status": "modified"}]
    assert recorder.record("review-one", pr_number=1, task_root=tasks, lock_root=tmp_path / "locks")["verdict"] == "APPROVED"
    assert statuses[-1]["state"] == "success"
    name = _carbon_task(tasks)
    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record(name, pr_number=1, task_root=tasks, lock_root=tmp_path / "locks", second_review=True)
    assert len(comments) == 1 and statuses[-1]["state"] == "success"


@pytest.mark.parametrize("repository", ["learn-ukrainian/machinery", "learn-ukrainian/learn-ukrainian.github.io"])
@pytest.mark.parametrize("state", ["OPEN", "MERGED", "CLOSED"])
def test_recording_requires_an_open_pr(monkeypatch, repository, state):
    """Defect class: a merged or closed PR can still be recorded."""
    payload = {"number": 1, "headRefOid": "a" * 40, "headRefName": "codex/fixture", "state": state}
    monkeypatch.setattr(recorder, "_run_json", lambda *_: payload)
    if state == "OPEN":
        assert recorder._pr(repository, "codex/fixture", 1) == payload
    else:
        with pytest.raises(recorder.RecordError, match="PR is not open"):
            recorder._pr(repository, "codex/fixture", 1)


def test_second_review_is_refused_before_a_merged_pr_is_read(low_review, tmp_path):
    """Defect class: a second review is still recorded against a merged PR."""
    import json

    tasks, comments, statuses, files, _admit = low_review
    files[:] = [{"filename": "lu_machinery/publish/github.py", "status": "modified"}]
    _record_of_record(comments)
    name = _carbon_task(tasks)
    path = tasks / (name + ".json")
    task = json.loads(path.read_text())
    task["repository"] = "learn-ukrainian/machinery"
    path.write_text(json.dumps(task))
    before = len(comments)
    with pytest.raises(recorder.RecordError, match="second review is not recorded"):
        recorder.record(name, pr_number=1, task_root=tasks, lock_root=tmp_path / "locks", second_review=True)
    assert len(comments) == before and statuses == []


# Trivial tier (operator 2026-11-17): required CI only, exactly the files review policy section 2 names.
LOCK_BUMP = """@@ -1,5 +1,5 @@
-lu-machinery==0.1.25 \\
-    --hash=sha256:c61c2df718fe2aba37846a9bede0a4fe8b8b79bcca76278c8784374f1cdb744a
+lu-machinery==0.1.26 \\
+    --hash=sha256:4402d4615237001bcccedd64d61f2dbb9bd3174262e962ff9977316ff1fc5a3d
 # lu-machinery release dependency lock: every transitive runtime dependency of
 # pyproject.toml, exact version and SHA-256 hashes of the accepted wheels.
 # docs/release.md is the procedure; a consumer's requirements-machinery.lock is"""
PYPROJECT_BUMP = """@@ -5,6 +5,6 @@
 [project]
 name = "lu-machinery"
-version = "0.1.28"
+version = "0.1.29"
 description = "Shared agent orchestration and development tooling"
 readme = "README.md"
 license = "MIT\""""
PACKAGE_BUMP = """@@ -1,6 +1,6 @@
 {
   "name": "lu-machinery-acp",
-  "version": "0.1.28",
+  "version": "0.1.29",
   "private": true,
   "engines": {
     "node": "22.x\""""
PACKAGE_LOCK_BUMP = """@@ -1,12 +1,12 @@
 {
   "name": "lu-machinery-acp",
-  "version": "0.1.28",
+  "version": "0.1.29",
   "lockfileVersion": 3,
   "requires": true,
   "packages": {
     "": {
       "name": "lu-machinery-acp",
-      "version": "0.1.28",
+      "version": "0.1.29",
       "dependencies": {
         "@agentclientprotocol/claude-agent-acp": "0.95.0",
         "@agentclientprotocol/codex-acp": "1.13.1","""


def _modified(path: str, patch: str | None = None) -> dict[str, str]:
    row = {"filename": path, "status": "modified"}
    if patch is not None:
        row["patch"] = patch
    return row


def _release_cut() -> list[dict[str, str]]:
    return [
        _modified("CHANGELOG.md"),
        _modified("package-lock.json", PACKAGE_LOCK_BUMP),
        _modified("package.json", PACKAGE_BUMP),
        _modified("pyproject.toml", PYPROJECT_BUMP),
    ]


@pytest.mark.usefixtures("configured_roots")
def test_docs_only_pr_is_trivial():
    """Defect class: root documentation for people still demands a review of record."""
    repo = "learn-ukrainian/learn-ukrainian.github.io"
    assert classify_pr_files([_modified("CHANGELOG.md"), _modified("README.md")], repository=repo) == "trivial"
    assert classify_pr_files([{"filename": "SECURITY.md", "status": "removed"}], repository=repo) == "trivial"


@pytest.mark.usefixtures("configured_roots")
def test_trivial_doc_plus_code_takes_code_tier():
    """Defect class: mixing a Trivial file into a code change lowers the code change's review."""
    assert classify_pr_files([_modified("README.md"), _modified("lu_machinery/common/x.py")]) == "medium"
    assert classify_pr_files([_modified("README.md"), _modified("tests/test_x.py")]) == "low"
    lock = _modified("requirements-machinery.lock", LOCK_BUMP)
    assert classify_pr_files([lock, _modified("lu_machinery/common/x.py")]) == "medium"
    assert classify_pr_files([lock, _modified(".github/workflows/ci.yml")]) == "high"


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    "path",
    [
        "agents_extensions/shared/skills/review-loop/references/policy.md",
        "agents_extensions/README.md",
        "docs/best-practices/test-quality.md",
        "docs/runbooks/ci-gate.md",
        "docs/prompts/x.md",
        "docs/rules/x.md",
        "plans/a1/x.md",
        "CLAUDE.md",
        "lu_machinery/agent_runtime/profiles/README.md",
        "tests/fixtures/README.md",
        # Code and agents read these as input or procedure: docs/ is never Trivial.
        "docs/review-protocol.md",
        "docs/session-state/current.md",
        "docs/release.md",
        "docs/decisions/x.md",
        "drill/clean-machine/README.md",
    ],
)
def test_agents_extensions_and_model_facing_docs_are_not_trivial(path):
    """Defect class: text a model reads as instructions lands with no review."""
    assert classify_pr_files([_modified(path)]) != "trivial"


@pytest.mark.usefixtures("configured_roots")
def test_obsolete_lock_bump_cannot_bypass_review():
    """Defect class: a retired lock still grants a review exemption."""
    repo = "learn-ukrainian/learn-ukrainian.github.io"
    assert classify_pr_files([_modified("requirements-machinery.lock", LOCK_BUMP)], repository=repo) == "medium"
    # The adoption PR that also fixes product tests keeps the lock’s tier.
    assert classify_pr_files([
        _modified("requirements-machinery.lock", LOCK_BUMP), _modified("tests/test_orient_api.py"),
    ]) == "medium"
    # Machinery's post-release bump keeps its review: a patch cannot prove TOML or JSON scope.
    assert classify_pr_files(_release_cut()) == "high"


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("path", "patch"),
    [
        # A dependency pin moved with the version.
        ("requirements-machinery.lock", LOCK_BUMP.replace(
            " # lu-machinery release", "-pyyaml==6.0.2 \\\n+pyyaml==6.0.3 \\\n # lu-machinery release", 1,
        )),
        # An old hash kept as context on the new version.
        ("requirements-machinery.lock", LOCK_BUMP.replace(
            " # lu-machinery release",
            "     --hash=sha256:" + "0" * 64 + "\n # lu-machinery release", 1,
        )),
        # A dependency's own version line: no package name line above it.
        ("package-lock.json", """@@ -20,7 +20,7 @@
     "node_modules/@agentclientprotocol/claude-agent-acp": {
-      "version": "0.1.28",
+      "version": "0.1.29",
       "resolved": "https://registry.npmjs.org/x.tgz","""),
        # A dependency added next to the version.
        ("pyproject.toml", PYPROJECT_BUMP.replace(
            ' description = "Shared', '+dependencies = ["requests"]\n description = "Shared', 1,
        )),
        ("package.json", PACKAGE_BUMP.replace('   "private": true,', '+  "postinstall": "x",\n   "private": true,', 1)),
        # A dependency entry that carries its own name line (an npm alias).
        ("package-lock.json", """@@ -20,7 +20,7 @@
     "node_modules/alias": {
       "name": "some-dependency",
-      "version": "0.1.28",
+      "version": "0.1.29",
       "resolved": "https://registry.npmjs.org/x.tgz","""),
        # The lock block below line 1, or a second hunk after it.
        ("requirements-machinery.lock", LOCK_BUMP.replace("@@ -1,5 +1,5 @@", "@@ -3,5 +3,5 @@", 1)),
        ("requirements-machinery.lock", LOCK_BUMP + "\n@@ -40,2 +40,2 @@\n-pyyaml==6.0.2 \\\n+pyyaml==6.0.3 \\"),
        # A second hunk that only adds another package's hash.
        ("requirements-machinery.lock", LOCK_BUMP + "\n@@ -40,2 +40,3 @@\n pyyaml==6.0.2 \\\n+    --hash=sha256:"
         + "1" * 64 + " \\\n     --hash=sha256:" + "2" * 64),
        # Valid nested JSON shaped like the root object (round-2 repro).
        ("package-lock.json", """@@ -6,7 +6,7 @@
     "node_modules/example":
 {
   "name": "example",
-  "version": "9.1.0",
+  "version": "9.1.1",
   "dev": true
 }"""),
        # Another TOML table's name and version.
        ("pyproject.toml", """@@ -40,6 +40,6 @@
 [tool.poetry]
 name = "lu-machinery"
-version = "0.1.28"
+version = "0.1.29"
 description = "x\""""),
    ],
)
def test_version_file_with_dependency_change_is_not_trivial(path, patch):
    """Defect class: a dependency or script change hides inside a release version bump."""
    assert classify_pr_files([_modified(path, patch)]) != "trivial"
    rows = [row if row["filename"] != path else _modified(path, patch) for row in _release_cut()]
    if path in {row["filename"] for row in rows}:
        assert classify_pr_files(rows) != "trivial"


@pytest.mark.usefixtures("configured_roots")
def test_version_downgrade_or_missing_patch_is_not_trivial():
    """Defect class: a lowered, disagreeing or unreadable version change passes as a release cut."""
    downgrade = LOCK_BUMP.replace("0.1.25", "0.1.X").replace("0.1.26", "0.1.25").replace("0.1.X", "0.1.26")
    assert classify_pr_files([_modified("requirements-machinery.lock", downgrade)]) != "trivial"
    assert classify_pr_files([_modified("requirements-machinery.lock")]) != "trivial"
    assert classify_pr_files([_modified("pyproject.toml")]) == "high"
    added = [{"filename": "requirements-machinery.lock", "status": "added", "patch": LOCK_BUMP}]
    assert classify_pr_files(added) != "trivial"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_ukrainian_code_review_prose_and_decision_records_pass_while_invented_gloss_refused():
    """Defect class (LU #13731): ordinary English review prose and metadata-only curriculum records
    trigger Ukrainian-claim refusals or Ukrainian-content tiering, while an invented Ukrainian gloss
    in an excerpt escapes verification.
    """
    from lu_machinery.ci.deploy_paths import decide_auto_deploy
    from lu_machinery.orchestration.integration_sweep import changes_learner_content
    from lu_machinery.review.review_contract import (
        captured_sources_events,
        validate_ukrainian_reply_claims,
    )

    product_repo = "learn-ukrainian/learn-ukrainian.github.io"
    metadata_paths = [
        "curriculum/l2-uk-en/curriculum_manifest.sha256.json",
        "curriculum/l2-uk-en/lesson-plans/a1/_decisions.yaml",
        "curriculum/l2-uk-en/lesson-plans/a2/_decisions.yaml",
        "curriculum/l2-uk-en/lesson-plans/b1/_decisions.yaml",
        "curriculum/l2-uk-en/lesson-plans/b2/_decisions.yaml",
    ]
    metadata_rows = [_modified(path) for path in metadata_paths]
    assert classify_pr_files(metadata_rows, repository=product_repo) == "medium"
    assert changes_learner_content(metadata_paths, repository=product_repo) is False
    assert decide_auto_deploy(metadata_paths).reason == "content_drift"
    # Unresolved or unregistered repositories stay conservative (ukrainian-content).
    assert classify_pr_files(metadata_rows, repository=None) == "ukrainian-content"
    assert classify_pr_files(metadata_rows, repository="unknown/repo") == "ukrainian-content"
    # Adding a real learner plan or renaming from one keeps ukrainian-content tier and quorum.
    learner = "curriculum/l2-uk-en/lesson-plans/a1/who-am-i.yaml"
    assert classify_pr_files([*metadata_rows, _modified(learner)], repository=product_repo) == "ukrainian-content"
    assert changes_learner_content([*metadata_paths, learner], repository=product_repo) is True
    rename_row = {
        "filename": metadata_paths[1],
        "previous_filename": learner,
        "status": "renamed",
    }
    assert classify_pr_files([rename_row], repository=product_repo) == "ukrainian-content"

    # Captured relay trace with compact structuredContent JSON as Claude Code displays it.
    relay_trace = json.dumps(
        {
            "tool": "verify_words",
            "arguments": {"words": ["викладач"]},
            "result": {
                "content": [{"type": "text", "text": "Found: 1/1\n- **викладач** — FOUND"}],
                "structuredContent": {"result": {"found": 1, "total": 1, "matches": {"викладач": [{"lemma": "викладач"}]}}},
                "isError": False,
            },
        },
        ensure_ascii=False,
    ) + "\n"
    events = captured_sources_events(relay_trace, trusted_relay=True)
    clean_summary = (
        "Branch agy/a1-20-p3 cites V-219 and matches p3 under the validation rule. "
        "Ran --not-checked-when-unavailable vesum and --skip=puls; checked dictionary forms, git tags, and plan-schema §2b."
    )
    clean_reply = (
        "VERDICT: APPROVE\n```json\n"
        + json.dumps(
            {"summary": clean_summary, "sources": '"found":1,"total":1; Found: 1/1'},
            ensure_ascii=False,
        )
        + "\n```\n"
    )
    _, clean_result = validate_ukrainian_reply_claims(clean_reply, tool_events=events)
    assert clean_result.claims_unsupported == 0

    # Long hyphenated Cyrillic and CLI-flag-like runs scan in linear time (no ReDoS).
    for long_summary in ("а\u0301-" * 5000 + "а\u0301", "--a-" * 5000 + "b", "--" * 5000):
        long_reply = (
            "VERDICT: APPROVE\n```json\n"
            + json.dumps({"summary": long_summary, "sources": "Found: 1/1"}, ensure_ascii=False)
            + "\n```\n"
        )
        _, long_result = validate_ukrainian_reply_claims(long_reply, tool_events=events)
        assert long_result.claims_unsupported == 0

    # Rewritten JSON spacing must not match compact-only relay structuredContent.
    spaced_reply = (
        "VERDICT: APPROVE\n```json\n"
        + json.dumps({"summary": "Looks good.", "sources": '"found": 1, "total": 1'}, ensure_ascii=False)
        + "\n```\n"
    )
    _, spaced_result = validate_ukrainian_reply_claims(spaced_reply, tool_events=events)
    assert spaced_result.claims_unsupported == 1
    assert spaced_result.dropped_claims[0]["reason"] == "claim_not_in_captured_output"

    for bad_summary in (
        "Looks good. викладач means 'driver' in this lesson.",
        "Looks good. викладач ('driver') fits the lesson.",
        "Looks good. викладач (водій) fits the lesson.",
        "Looks good. викладач (воді\u0301й) fits the lesson.",
        "Looks good. виклада\u0301ч (воді\u0301й) fits the lesson.",
        "Looks good. викладач (driver\n) fits the lesson.",
        "Looks good. викладач (водій\n) fits the lesson.",
        "Looks good. викладач (driver\u00a0) fits the lesson.",
        "Looks good. виклада\u0301ч (воді\u0301й\u00a0) fits the lesson.",
        "Looks good. викладач — 'driver' is appropriate.",
        "Looks good. викладач — водій is appropriate.",
        "Looks good. виклада\u0301ч — воді\u0301й is appropriate.",
        "Looks good. The gloss of виклада\u0301ч is 'driver'.",
        "Looks good. викладач означає 'водій'.",
        "Looks good. vesum confirms викладач is a noun.",
        "Looks good. --flag VESUM confirms викладач.",
        "Looks good. puls lists дизайнер at A2.",
    ):
        bad_reply = (
            "VERDICT: APPROVE\n```json\n"
            + json.dumps({"summary": bad_summary, "sources": "Found: 1/1"}, ensure_ascii=False)
            + "\n```\n"
        )
        _, bad_result = validate_ukrainian_reply_claims(bad_reply, tool_events=events)
        assert bad_result.claims_unsupported == 0, bad_summary
        _, bad_result = validate_ukrainian_reply_claims(
            bad_reply.replace('"Found: 1/1"', json.dumps(bad_summary, ensure_ascii=False)), tool_events=events,
        )
        assert bad_result.claims_unsupported == 1, bad_summary
        assert bad_result.dropped_claims[0]["reason"] == "claim_not_in_captured_output"


@pytest.mark.usefixtures("configured_roots")
def test_adoption_requires_published_wheel_and_trusted_product_gate(monkeypatch):
    """A two-file adoption must not pass on an untrusted runtime, wrong digest, edit or moved head."""
    from lu_machinery.review import release_proof as proof

    repo = "learn-ukrainian/learn-ukrainian.github.io"
    source = "agentic-machinery/machinery"
    base, head = "b" * 40, "a" * 40
    rows = [_modified("uv.lock"), _modified("pyproject.toml")]

    def files(version, digest):
        url = f"https://github.com/{source}/releases/download/v{version}/lu_machinery-{version}-py3-none-any.whl"
        return {
            "pyproject.toml": (
                f'[project]\ndependencies = ["lu-machinery=={version}"]\n[tool.uv.sources]\n'
                f'lu-machinery = {{ url = "{url}" }}\n[tool.uv.exclude-newer-package]\nlu-machinery = false\n'
            ),
            "uv.lock": (
                f'[[package]]\nname = "lu-machinery"\nversion = "{version}"\nsource = {{ url = "{url}" }}\n'
                f'wheels = [{{ url = "{url}", hash = "sha256:{digest}" }}]\n'
            ),
        }

    wheel = "lu_machinery-0.1.3-py3-none-any.whl"
    api = {
        f"repos/{repo}/pulls/7": {
            "number": 7, "state": "open", "base": {"sha": base, "ref": "main", "repo": {"full_name": repo}},
            "head": {"sha": head, "repo": {"full_name": repo}}, "title": "chore(deps): adopt lu-machinery 0.1.3",
            "changed_files": 2,
        },
        f"repos/{repo}/compare/{base}...{head}": {"files": rows, "merge_base_commit": {"sha": base}},
        f"repos/{source}/releases/tags/v0.1.3": {
            "tag_name": "v0.1.3", "draft": False, "prerelease": False, "published_at": "2026-12-27",
            "assets": [{"name": wheel, "state": "uploaded", "digest": "sha256:" + "3" * 64,
                        "browser_download_url": f"https://github.com/{source}/releases/download/v0.1.3/{wheel}"}],
        },
    }
    blobs = {base: files("0.1.2", "2" * 64), head: files("0.1.3", "3" * 64)}
    monkeypatch.setattr(proof, "_api", api.__getitem__)
    monkeypatch.setattr(proof, "_blobs", lambda *_: blobs)

    def tier():
        return classify_pr_files(rows, repository=repo, pr_number=7, expected_head=head)

    blobs[base][proof.WORKFLOW] = "jobs: {ci-gate: {steps: []}}"
    assert tier() == "high"
    blobs[base][proof.WORKFLOW] = (
        "jobs:\n  ci-gate:\n    steps:\n      - run: python -m lu_machinery.ci.queue_review_gate\n"
        "        env: {LU_REVIEW_RUNTIME: trusted-main}\n"
    )
    assert tier() == "trivial"
    assert classify_pr_files(rows, repository=repo) == "high"
    assert classify_pr_files(rows, repository=repo, pr_number=7, expected_head="c" * 40) == "high"
    assert classify_pr_files([*rows, _modified("tests/extra.py")], repository=repo, pr_number=7) == "high"
    for version, digest in [("0.1.1", "3" * 64), ("0.1.3", "4" * 64)]:
        blobs[head] = files(version, digest)
        assert tier() == "high"
    for path, extra in [("uv.lock", '[[package]]\nname = "other"\n'), ("pyproject.toml", "# edit\n")]:
        blobs[head] = files("0.1.3", "3" * 64)
        blobs[head][path] += extra
        assert tier() == "high"
    blobs[head] = files("0.1.3", "3" * 64)
    blobs[head]["pyproject.toml"] = blobs[head]["pyproject.toml"].replace("github.com", "example.org")
    assert tier() == "high"
