"""Automatic path grants (#3322): the dispatcher widens a scope only by the reviewed rule."""

import concurrent.futures
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lu_machinery.config_layer import load_config
from lu_machinery.dispatcher import cli, ownership, path_grants, store
from lu_machinery.docs import policy
from lu_machinery.orchestration import task_record_store
from tests.dispatcher.conftest import run_git
from tests.helpers.product_tree import configured_roots  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.usefixtures("configured_roots")
PLAIN, NEW = "tests/api/test_news.py", "tests/api/test_brand_new.py"


@pytest.fixture
def task(tmp_path, monkeypatch):
    """A running write task in a checkout whose fetched default branch holds one file of each kind."""
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "--template=", "-b", "main")
    files = {
        PLAIN: "from lu_machinery.api import news_router\n", "CHANGELOG.md": "# Changelog\n",
        "tests/api/test_listed.py": "", "tests/api/conftest.py": "", "tests/api/data.json": "{}",
        "tests/api/test_covers.py": "from lu_machinery.dispatcher import store\n",
        "tests/api/test_names.py": "TARGET = 'lu_machinery/config/fleet_repos.yaml'\n",
        "tests/api/test_wide.py": "import pytest\npytestmark = pytest.mark.repo_wide\n",
        "tests/api/test_broken.py": "def (\n",
        "tests/api/test_joined.py": "SCRIPT = ROOT / 'services.sh'\n",
        "lu_machinery/ci/pr-affected-guards.txt": "tests/api/test_listed.py::test_one\n",
        "lu_machinery/dispatcher/store.py": "", "lu_machinery/dispatcher/__init__.py": "",
        "lu_machinery/config/fleet_repos.yaml": "", "services.sh": "", "pyproject.toml": "",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    (root / "tests/api/test_link.py").symlink_to("test_news.py")
    (root / "tests/work").symlink_to("api")
    run_git(root, "add", "-A")
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "base")
    run_git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    run_git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "worker")
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    (tmp_path / "tasks").mkdir()
    record = dict(schema_version=2, task_id="worker", run_nonce="nonce", status="running", mode="workspace-write",
                  worktree_path=str(root), repo="machinery", repository_id="org/repo", publish_branch="topic",
                  owned_paths=["original.txt"], options={})
    store.replace(record)
    return record


def ask(*paths, task_id="worker"):
    return store.auto_grant_paths(task_id, "nonce", list(paths), "Pins the renamed field")


def test_listed_files_are_granted_once_and_recorded(task):
    """Defect class: a grant that is not durable, not attributable to its rule, or doubled by a retry."""
    receipt = ask(NEW, PLAIN)
    assert ask(PLAIN, NEW)["grant_id"] == receipt["grant_id"]
    assert ask("CHANGELOG.md")["grant"]["rules"] == {"CHANGELOG.md": "changelog"}
    current = store.read("worker")
    first, second = current["owned_path_grants"]
    assert first["automatic"] and first["rules"] == {NEW: "python-tests", PLAIN: "python-tests"}
    assert (first["granted_by"], first["approval_ref"]) == ("dispatcher", path_grants.RULE)
    assert ownership.effective_scope(current) == ["original.txt", NEW, PLAIN, "CHANGELOG.md"]
    assert current["owned_paths"] == ["original.txt"] and second["owned_paths"] == ["CHANGELOG.md"]


@pytest.mark.parametrize(("path", "reason"), [
    ("tests/api/conftest.py", "not_on_the_allowlist"), ("tests/api/data.json", "not_on_the_allowlist"),
    ("tests/api/helpers.py", "not_on_the_allowlist"), ("tests/api", "not_on_the_allowlist"),
    ("tests/api/deep/test_x.py", "not_on_the_allowlist"), ("tests/dispatcher/test_x.py", "not_on_the_allowlist"),
    ("tests/machinery_tests.txt", "not_on_the_allowlist"), ("tests/flake_quarantine.yaml", "not_on_the_allowlist"),
    ("lu_machinery/api/news_router.py", "not_on_the_allowlist"), ("docs/release.md", "not_on_the_allowlist"),
    ("lu_machinery/config/path_grants.yaml", "not_on_the_allowlist"), (".github/workflows/x.yml", "literal"),
    ("tests/api/test_host_guard.py", "protected_name"), ("tests/api/test_reviewHook.py", "protected_name"),
    ("tests/api/test_listed.py", "guard_test"), ("tests/api/test_covers.py", "covers_a_protected_path"),
    ("tests/api/test_names.py", "covers_a_protected_path"), ("tests/api/test_wide.py", "covers_a_protected_path"),
    ("tests/api/test_broken.py", "covers_a_protected_path"), ("tests/api/test_link.py", "not_a_regular_file"),
    ("tests/work/test_news.py", "not_a_regular_file"), ("tests/ops/test_new_tree.py", "not_a_regular_file"),
    ("tests/api/../api/test_news.py", "literal"), ("tests/api/test_*.py", "literal"),
    ("tests/api/test_news.py/", "literal"), ("tests/api/test_[a].py", "literal"), ("/etc/hosts", "literal"),
])
def test_every_other_path_refuses_the_whole_request(task, path, reason):
    """Defect class: a guard, shared test file, registry, code path or ambiguous spelling is granted."""
    before = store.record_path("worker").read_bytes()
    with pytest.raises(ValueError, match=reason):
        ask(NEW, path)
    assert store.record_path("worker").read_bytes() == before


@pytest.mark.parametrize("name", [
    "test_CIHook.py", "test_XSSGuard.py", "test_APIAuth.py", "test_ciStatus.py", "test_guards.py", "test_hooks.py",
    "test_secrets.py", "test_dispatcher.py", "test_reviewer.py", "test_publisher.py", "test_guardrails.py",
    "test_authorization.py", "test_pathguard.py", "test_contracts.py", "test_preflight.py", "test_redacted_env.py",
    "test_opsec_scan.py", "test_full_restore.py", "test_self_symlinks.py", "test_lint_waits.py",
])
def test_every_form_of_a_protected_word_refuses(task, name):
    """Defect class: a plural, derived, joined or mixed-case guard word gets a guard test past the name check."""
    with pytest.raises(path_grants.Refused, match="protected_name"):
        ask(f"tests/api/{name}")


STORE = "lu_machinery/dispatcher/store.py"
SITE = ["site/package.json", "scripts/ci/check_x.ts", "scripts/ci/gates/index.ts", "site/src/lib/plain.ts"]


@pytest.mark.parametrize(("source", "covers"), [
    ("from ..dispatcher import store", True), ("from . import conftest", True),
    ("import lu_machinery.dispatcher.store as s", True), ("from lu_machinery import dispatcher", True),
    ("from lu_machinery.dispatcher.store import (\n    read,\n)", True), ("T = 'lu_machinery.dispatcher.store.read'", True),
    ("import importlib\nimportlib.import_module('lu_machinery.' + 'dispatcher')", True),
    ("__import__('lu_machinery.' + name)", True), ("P = ROOT / 'lu_machinery' / 'dispatcher' / 'store.py'", True),
    ("P = os.path.join(ROOT, 'dispatcher', 'store.py')", True), ("P = f'{pkg}/dispatcher/store.py'", True),
    (f"P = './{STORE}'", True), (f"P = '{STORE}:12'", True), ("P = ROOT / 'services.sh'", True),
    ("P = 'pyproject.toml'", True), ("ROOT = Path(__file__).parents[2]", True), ("R = Path.cwd()", True),
    ("import sys\nsys.path.insert(0, 'x')", True), ("from tests.launcher_sandbox import run", True),
    ("from tests.lib import test_launcher_contract", True), ("from tests.helpers.pages import page", False),
    ("from lu_machinery.api import news_router\nstore = news_router.store('a/b', 'x.json')", False),
])
def test_an_existing_python_test_that_reaches_a_protected_file_refuses(source, covers):
    """Defect class: a spelling of an import or path hides the protected file an existing test covers."""
    files = [STORE, "lu_machinery/dispatcher/__init__.py", "lu_machinery/api/news_router.py", "services.sh",
             "pyproject.toml", ".gitattributes"]
    assert path_grants._may_cover(PLAIN, source, files, "agentic-machinery/machinery", ["launch"]) is covers


@pytest.mark.parametrize(("source", "covers"), [
    ("import pkg from '../../package.json'", True), ("import { x } from '../../../scripts/ci/check_x'", True),
    ("import { x } from '@ci/check_x.js'", True), ("import { x } from '../../../scripts/ci/gates'", True),
    ("const m = await import(`../${name}`)", True), ("const m = require(name)", True), ("import x from '..'", True),
    ("const root = join(__dirname, '..')", True), ("const root = process.cwd()", True),
    ("import { x } from '../../src/lib/plain'\nconst m = await import('../../src/lib/plain')", False),
])
def test_an_existing_site_test_that_reaches_a_protected_file_refuses(monkeypatch, source, covers):
    """Defect class: an import without extension, by alias or by a computed name hides the protected file."""
    monkeypatch.setattr(path_grants, "_tier", lambda path, slug: "medium" if "src/lib" in path else "high")
    assert path_grants._may_cover("site/tests/unit/a.test.ts", source, SITE, "org/site", []) is covers


def test_the_tasks_own_commit_does_not_clear_a_protected_test(task):
    """Defect class: the source is read from the task's branch, so a commit removes the protected reference."""
    root, path = Path(task["worktree_path"]), "tests/api/test_joined.py"
    (root / path).write_text("")
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-am", "looks harmless")
    with pytest.raises(path_grants.Refused, match="covers_a_protected_path"):
        ask(path)


def test_an_uncommitted_link_and_an_unfetched_default_branch_refuse(task):
    """Defect class: the check trusts the worktree's file type, or passes when the trusted tree is unknown."""
    root = Path(task["worktree_path"])
    (root / NEW).symlink_to("conftest.py")
    with pytest.raises(path_grants.Refused, match="not_a_regular_file"):
        ask(NEW)
    run_git(root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    with pytest.raises(path_grants.Refused, match="default_branch_unreadable"):
        ask(PLAIN)


def test_six_paths_are_the_lifetime_limit(task):
    """Defect class: the limit counts one request, so repeated requests widen a scope without end."""
    for index in range(5):
        ask(f"tests/api/test_new_{index}.py")
    with pytest.raises(path_grants.Refused, match="more_than_6"):
        ask(NEW, PLAIN)
    ask(NEW)
    with pytest.raises(path_grants.Refused, match="more_than_6"):
        ask(PLAIN)
    assert len(store.read("worker")["owned_path_grants"]) == 6


@pytest.mark.parametrize(("other", "refusal"), [
    ({"owned_paths": [PLAIN]}, "owned_by"), ({"owned_paths": ["tests"]}, "owned_by"),
    ({"owned_paths": ["tests/**"]}, "owned_by"), ({"owned_paths": []}, "owned_by"),
    ({"owned_paths": ["docs"], "status": "spawning", "owned_path_grants": [
        {"task_id": "other", "run_nonce": "n", "grant_id": "g", "owned_paths": [PLAIN]}]}, "owned_by"),
    ({"owned_paths": ["docs"], "owned_path_grants": [{"task_id": "wrong"}]}, "live_owner_unknown"),
    ({"owned_paths": ["docs"]}, None), ({"owned_paths": ["tests"], "repo": "public"}, None),
    ({"owned_paths": ["tests"], "status": "done"}, None), ({"owned_paths": ["tests"], "mode": "read-only"}, None),
])
def test_live_owners_refuse(task, other, refusal):
    """Defect class: a live owner is missed, whichever way its scope covers the path."""
    store.replace({**task, "task_id": "other", "run_nonce": "n", **other})
    if refusal is None:
        assert ask(PLAIN)["owned_paths"] == [PLAIN]
        return
    with pytest.raises(path_grants.Refused, match=refusal) as caught:
        ask(PLAIN)
    assert "other:" not in str(caught.value)


def test_review_skips_unrelated_settled_tasks_without_losing_either_branch_or_id(task):
    """A review reads every finished record or loses grants from one of the three author matches."""
    for i in range(task_record_store._TASK_INDEX_MIN_FILES):
        path = store.record_path(f"done-{i}")
        path.write_text(json.dumps({"task_id": path.stem, "status": "done"}))
        os.utime(path, (1, 1))
    for name, fields in (("by-id", {}), ("by-publish", {"publish_branch": "topic"}),
                         ("by-worktree", {"worktree_branch": "topic"})):
        path = store.record_path(name)
        grant = {"automatic": True, "rules": {PLAIN: "python-tests"}, "reason": name}
        path.write_text(json.dumps(dict(task_id=name, repo=task["repo"], status="done",
                                        owned_path_grants=[grant], **fields)))
        os.utime(path, (1, 1))
    cold = path_grants.review_note("by-id", "topic", task["repo"])
    with patch.object(store, "parse_task_record", wraps=store.parse_task_record) as parsed:
        assert path_grants.review_note("by-id", "topic", task["repo"]) == cold
    assert all(f"task {name})" in cold for name in ("by-id", "by-publish", "by-worktree"))
    assert [call.args[0].stem for call in parsed.call_args_list] == ["by-id", "by-publish", "by-worktree", "worker"]


@pytest.fixture
def trees(task, monkeypatch):
    """The rule with approved trees and a test list, and files below them that only look harmless."""
    root = Path(task["worktree_path"])
    files = {
        "tests/common/deep/test_plain.py": "", "tests/githooks/test_plain.py": "", "tests/common/pre-commit": "#!/bin/sh\n",
        "tests/common/deep/test_covers.py": "from lu_machinery.dispatcher import store\n",
        "tests/listed.txt": "tests/dispatcher/test_x.py\n", "tests/shards.json": "{}",
        "docs/runbooks/pages.md": "See `lu_machinery/dispatcher/store.py`.\n", "docs/runbooks/release-steps.md": "",
        "docs/runbooks/run.sh": "", "docs/rules/pages.md": "", "docs/other/pages.md": "",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    (root / "docs/runbooks/linked").symlink_to("../rules")
    run_git(root, "add", "-A")
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "trees")
    run_git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    layer = load_config("path_grants.yaml")
    rule = copy.deepcopy(layer.data)
    rules = rule["repositories"]["machinery"]["rules"]
    rules["any-test"] = {"trees": ["tests"], "prefix": "test_", "suffix": ".py", "approved": True}
    rules["list"] = {"files": ["tests/listed.txt"], "approved": True}
    rules["pages"] = {"trees": ["docs/runbooks", "docs/rules"], "prefix": "", "suffix": ".md", "approved": True}
    monkeypatch.setattr("lu_machinery.config_layer.load_config", lambda name: SimpleNamespace(data=rule))
    return rules


def test_an_approved_tree_grants_below_it_and_an_unapproved_one_nothing(trees):
    """Defect class: a rule works before the council approved it, or a listed test directory stops working below a tree."""
    asked = {"tests/common/deep/test_plain.py": "any-test", "tests/common/test_new.py": "any-test",
             PLAIN: "python-tests", "tests/listed.txt": "list", "docs/runbooks/pages.md": "pages"}
    for name in ("any-test", "list", "pages"):
        trees[name]["approved"] = False
    for path in asked.keys() - {PLAIN}:
        with pytest.raises(path_grants.Refused, match="not_on_the_allowlist"):
            ask(path)
    for name in ("any-test", "list", "pages"):
        trees[name]["approved"] = True
    assert ask(*asked)["grant"]["rules"] == asked


@pytest.mark.parametrize(("path", "reason"), [
    ("tests/githooks/test_plain.py", "protected_name"), ("tests/common/pre-commit", "not_on_the_allowlist"),
    ("tests/common", "not_on_the_allowlist"), ("tests/common/conftest.py", "not_on_the_allowlist"),
    ("tests/common/deep/test_covers.py", "covers_a_protected_path"), ("tests/shards.json", "not_on_the_allowlist"),
    ("docs/runbooks/release-steps.md", "protected_name"), ("docs/runbooks/run.sh", "not_on_the_allowlist"),
    ("docs/rules/pages.md", "protected_name"), ("docs/other/pages.md", "not_on_the_allowlist"),
    ("docs/runbooks/linked/pages.md", "not_a_regular_file"), ("docs/runbooks/../rules/pages.md", "not_a_literal_file"),
    ("docs/runbooks-old/pages.md", "not_on_the_allowlist"), ("tests/newtree/test_x.py", "not_a_regular_file"),
    (".github/hooks/test_x.py", "not_a_literal_file"),
])
def test_a_path_that_only_looks_harmless_is_refused_below_a_tree(trees, path, reason):
    """Defect class: a tree also grants the hook, guard test, shared file, link target or neighbour below its name."""
    before = store.record_path("worker").read_bytes()
    with pytest.raises(ValueError, match="traversal" if ".." in path else reason):
        ask("tests/common/test_new.py", path)
    assert store.record_path("worker").read_bytes() == before


TIES = "docs/knowledge/docs-as-code.yaml"


@pytest.fixture
def tied(task):
    """A default branch with invented ties; the task owns tied files and a directory that holds one."""
    root = Path(task["worktree_path"])
    ties = {
        "lib/engine.py": ["docs/guides/engine.md", "docs/guides/parts.md", "docs/guides/publish-engine.md"],
        "lib/other.py": ["docs/guides/other.md"],
        "lib/": ["docs/guides/folder.md"], "lib/wide/": ["docs/guides/wide.md"], "lib/wide/part.py": ["docs/guides/part.md"],
        "lib/risky.py": ["services.sh", "docs/guides/link.md", "tests/api/test_listed.py"],
        "docs/guides/a.md": ["docs/guides/b.md"], "docs/guides/b.md": ["docs/guides/a.md"],
    }
    files = {TIES: json.dumps({"version": 1, "mappings": ties})}
    files |= {doc: "Text\n" for docs in ties.values() for doc in docs if doc.startswith("docs/") and "link" not in doc}
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    (root / "docs/guides/link.md").symlink_to("engine.md")
    run_git(root, "add", "-A")
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "ties")
    run_git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    record = {**task, "owned_paths": ["lib/engine.py", "lib/risky.py", "lib/wide"]}
    store.replace(record)
    return record


def test_a_tied_document_is_granted_and_recorded_with_its_tie(tied):
    """Defect class: a worker waits for the document CI demands, or the record hides which tie gave it."""
    rules = dict.fromkeys(["docs/guides/engine.md", "docs/guides/parts.md"], f"{TIES}: lib/engine.py")
    receipt = ask(*rules)
    assert receipt["grant"]["rules"] == rules
    current = store.read("worker")
    assert current["owned_path_grants"] == [receipt["grant"]] and receipt["grant"]["automatic"]
    assert set(rules) < set(ownership.effective_scope(current))
    assert f"- `docs/guides/engine.md` (rule {TIES}: lib/engine.py, task worker)" in path_grants.review_note(
        "worker", None, "machinery")
    assert {row["path"]: row["rule"] for row in path_grants.report(1)["automatic_paths"]} == rules


@pytest.mark.parametrize(("path", "reason"), [
    ("docs/guides/untied.md", "not_on_the_allowlist"), ("docs/guides/other.md", "not_on_the_allowlist"),
    ("docs/guides/folder.md", "not_on_the_allowlist"), ("docs/guides/wide.md", "not_on_the_allowlist"),
    ("docs/guides/part.md", "not_on_the_allowlist"), (TIES, "not_on_the_allowlist"),
    ("services.sh", "protected_path"), ("tests/api/test_listed.py", "guard_test"),
    ("docs/guides/link.md", "not_a_regular_file"), ("docs/guides/publish-engine.md", "protected_name"),
])
def test_a_document_without_an_exact_tie_to_an_owned_file_or_behind_a_protection_is_refused(tied, path, reason):
    """Defect class: a loose, foreign or directory tie widens the scope, or a tie opens a protected file or a link."""
    before = store.record_path("worker").read_bytes()
    with pytest.raises(path_grants.Refused, match=reason):
        ask("docs/guides/engine.md", path)
    assert store.record_path("worker").read_bytes() == before


def test_two_requested_documents_never_vouch_for_each_other(tied):
    """Defect class: a requested path counts as owned, so files tied to each other are both granted to a stranger."""
    with pytest.raises(path_grants.Refused, match="not_on_the_allowlist"):
        ask("docs/guides/a.md", "docs/guides/b.md")


def test_the_tasks_own_commit_adds_no_tie(tied):
    """Defect class: the tie is read from the task's branch, so a worker commits the tie it wants."""
    root = Path(tied["worktree_path"])
    (root / TIES).write_text(json.dumps({"version": 1, "mappings": {"lib/engine.py": ["docs/guides/other.md"]}}))
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-am", "own tie")
    with pytest.raises(path_grants.Refused, match="not_on_the_allowlist"):
        ask("docs/guides/other.md")


def test_an_unreadable_tie_list_refuses(tied):
    """Defect class: a damaged list of ties on the default branch ends in a crash or in a grant."""
    root = Path(tied["worktree_path"])
    (root / TIES).write_text("version: 1\nmappings: [\n")
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-am", "damaged")
    run_git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    with pytest.raises(path_grants.Refused, match="default_branch_unreadable"):
        ask("docs/guides/engine.md")


def test_the_real_tie_of_the_launcher_core_is_found():
    """Defect class: the grant reads another place or shape than the real list, so real ties are missed (#3923)."""
    root, document = Path(__file__).parents[2], "docs/runbooks/driver-seat-cli-move.md"
    tree = policy.Tree.resolve(root, "HEAD")
    with patch.object(policy.Tree, "resolve", return_value=tree):
        assert path_grants._tied(root, document, ["lu_machinery/lib/launcher_core.sh"])
        assert path_grants._tied(root, document, ["lu_machinery/lib/other.sh"]) is None


def test_a_list_that_another_live_task_owns_is_refused(trees, task):
    """Defect class: a shared registry line is granted while the owner of the registry is still at work."""
    store.replace({**task, "task_id": "other", "owned_paths": ["tests/listed.txt"]})
    with pytest.raises(path_grants.Refused, match="owned_by_another_live_task"):
        ask("tests/listed.txt")


def test_a_path_that_brings_a_generated_file_is_refused(trees, monkeypatch):
    """Defect class: the grant silently adds the generated registry that a gate ties to the asked path."""
    monkeypatch.setattr("lu_machinery.dispatcher.scope.GENERATED_OUTPUTS", {"machinery": {"docs/runbooks": "gen.json"}})
    with pytest.raises(path_grants.Refused, match="not_a_literal_file"):
        ask("docs/runbooks/pages.md")
    assert "owned_path_grants" not in store.read("worker")


def test_the_real_checkout_refuses_a_link_that_main_cannot_see(tmp_path):
    """Defect class: a placed task's path is judged only by main's worktree, where the worker's link is absent (#2950)."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "secret.py").write_text("")
    (tmp_path / "tests/test_link.py").symlink_to("../secret.py")
    (tmp_path / "docs").symlink_to("tests")
    (tmp_path / "tests/test_self.py").symlink_to("test_self.py")
    (tmp_path / "tests/loop").symlink_to("pool")
    (tmp_path / "tests/pool").symlink_to("loop")
    (tmp_path / "tests/plain.py").write_text("")
    path_grants.check_checkout(tmp_path, ["tests/test_new.py", "tests/plain.py", "tests/new/test_new.py"])
    for path, reason in (("tests/test_self.py", "not_a_regular_file"), ("tests/loop/test_x.py", "not_a_regular_file"),
                         ("tests/plain.py/test_x.py", "not_a_regular_file"), ("tests/test_link.py", "not_a_regular_file"), ("docs/test_new.py", "not_a_regular_file"),
                         ("tests", "not_a_regular_file"), ("tests/../secret.py", "not_a_literal_file")):
        with pytest.raises(path_grants.Refused, match=reason):
            path_grants.check_checkout(tmp_path, ["tests/test_new.py", path])


def test_a_refusal_tells_the_worker_what_to_do_next(task):
    """Defect class: a worker that already owns the path, or meets another owner, is sent to wait for the coordinator."""
    store.replace({**task, "owned_paths": [PLAIN]})
    with pytest.raises(path_grants.Refused) as owned:
        ask(PLAIN)
    store.replace({**task, "task_id": "other", "owned_paths": [NEW]})
    with pytest.raises(path_grants.Refused) as taken:
        ask(NEW)
    with pytest.raises(path_grants.Refused) as code:
        ask("lu_machinery/api/news_router.py")
    store.replace({**task, "owned_paths": []})
    with pytest.raises(path_grants.Refused) as unlimited:
        ask(PLAIN)
    refusals = [caught.value for caught in (owned, unlimited, taken, code)]
    steps = [refusal.next_step for refusal in refusals]
    assert len(set(steps)) == 4 and "coordinator" not in steps[0] + steps[1] and "coordinator" in steps[3]
    assert all(refusal.next_step in str(refusal) for refusal in refusals)


def test_an_unreadable_task_record_refuses(task):
    """Defect class: a live owner whose record cannot be read counts as no owner."""
    store.record_path("damaged").write_text('{"task_id": "damaged", "status": "running"')
    with pytest.raises(path_grants.Refused, match="live_tasks_unreadable"):
        ask(PLAIN)


def test_two_tasks_never_get_the_same_path(task):
    """Defect class: the ownership check and the grant are two steps, so concurrent requests both pass."""
    names = [f"worker-{index}" for index in range(4)]
    for name in names:
        store.replace({**task, "task_id": name})

    def attempt(name):
        try:
            return bool(ask(PLAIN, task_id=name))
        except path_grants.Refused:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(attempt, names)) == [False, False, False, True]


@pytest.mark.parametrize(("change", "reason"), [
    ({"mode": "read-only"}, "sealed"), ({"research_task_family": "bounded_implementation"}, "sealed"),
    ({"bounded": True}, "sealed"), ({"review_attempt": {}}, "sealed"), ({"rules_seat": "short"}, "short_rules_scope"),
    ({"orchestrator": {}}, "orchestrator"), ({"settling_at": "now"}, "not settling"),
    ({"repo": "willow"}, "repository_not"), ({"repo": None}, "repository_not"),
    ({"repo": "unknown"}, "repository_not"), ({"owned_paths": []}, "unrestricted"),
])
def test_sealed_tasks_and_unlisted_repositories_get_nothing(task, change, reason):
    """Defect class: a task whose scope is sealed, unrestricted or outside the allowlist is widened."""
    store.replace({**task, **change})
    with pytest.raises(ValueError, match=reason):
        ask(PLAIN)
    assert "owned_path_grants" not in store.read("worker")


def test_a_listed_external_repository_is_refused(task, monkeypatch):
    """Defect class: listing an external repository by mistake opens it."""
    monkeypatch.setattr("lu_machinery.dispatcher.git.resolve_repo", lambda key: (Path(), {"external": True}))
    with pytest.raises(path_grants.Refused, match="repository_not_on_the_allowlist"):
        ask(PLAIN)


def test_command_serves_only_the_task_itself(task, monkeypatch, capsys):
    """Defect class: one task widens another, or a multi-line reason reaches the reviewer's brief."""
    args = ["request-paths", "worker", "--run-nonce", "nonce", "--owned-path", PLAIN, "--reason", "Pins the field"]
    monkeypatch.setenv(ownership.TASK_ID_ENV, "other")
    assert cli.main(args) == 2 and "only the running task itself" in capsys.readouterr().err
    monkeypatch.setenv(ownership.TASK_ID_ENV, "worker")
    with monkeypatch.context() as brokered:
        brokered.setenv("LU_AGY_REVIEW_BROKER", "broker.sock")
        assert cli.main(args) == 2 and "Next: " in capsys.readouterr().err
    assert "owned_path_grants" not in store.read("worker")
    assert cli.main([*args[:-1], "two\nlines"]) == 2
    capsys.readouterr()
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["grant"]["rules"] == {PLAIN: "python-tests"}


def test_reviewer_and_audit_see_every_automatic_path(task, monkeypatch, capsys):
    """Defect class: a scope widened without the coordinator stays invisible to the reviewer or the audit."""
    assert path_grants.review_note("worker", "topic", "machinery") == ""
    ask(PLAIN)
    monkeypatch.delenv(ownership.TASK_ID_ENV)
    store.grant_paths("worker", "nonce", ["docs/x.md"], "reason", "message")
    for author, branch in (("worker", None), (None, "topic")):
        note = path_grants.review_note(author, branch, "machinery")
        assert f"- `{PLAIN}` (rule python-tests, task worker): Pins the renamed field" in note
        assert "docs/x.md" not in note
    assert path_grants.review_note(None, None, "machinery") == path_grants.review_note("worker", "topic", "public") == ""
    assert cli.main(["path-grants"]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert list(audit["grants_per_day"].values()) == [{"automatic": 1, "coordinator": 1}]
    assert [(row["task_id"], row["path"]) for row in audit["automatic_paths"]] == [("worker", PLAIN)]
    assert [cli.main(["path-grants", "--days", days]) for days in ("0", "9999999", "99999999999")] == [2, 2, 2]


@pytest.mark.parametrize("approved", [False, True])
def test_no_tracked_guard_or_protected_file_is_on_this_repository_list(approved):
    """Defect class: a rule, in force or waiting for approval, lists a guard test or a High path of machinery itself."""
    root = Path(__file__).parents[2]
    rule = copy.deepcopy(load_config("path_grants.yaml").data)
    machinery = rule["repositories"]["machinery"]
    if approved:
        for entry in machinery["rules"].values():
            entry["approved"] = True
    # From Git: CI tests the installed wheel and removes the source package from the checkout.
    guards = {line.split("::")[0] for line in run_git(root, "show", f"HEAD:{machinery['guard_list']}").split()}
    tracked = run_git(root, "ls-files").split("\n")
    granted = set()
    for path in filter(None, tracked):
        try:
            path_grants._rule(path, machinery, rule["protected_words"])
        except path_grants.Refused:
            continue
        granted.add(path)
    assert "tests/api/test_news_router.py" in granted
    assert ("docs/runbooks/placement.md" in granted) is approved
    assert not {path for path in granted if path.startswith((".github/", ".githooks/", "lu_machinery/", "agents_ext"))}
    # A waiting tree also names guard tests and High files; `check` refuses those by the guard list and the tier.
    if not approved:
        assert not granted & guards
        assert {path_grants._tier(path, "agentic-machinery/machinery") for path in granted} == {"trivial", "low"}
