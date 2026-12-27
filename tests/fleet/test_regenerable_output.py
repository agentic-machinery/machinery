"""Build-writer examples and preservation boundaries for #10061."""

import json
import os
import subprocess

import pytest

from lu_machinery.fleet import ignored_task_output as output
from lu_machinery.fleet import regenerable_output as patterns
from lu_machinery.orchestration import worktree_claims
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.orchestration import test_worktree_artifacts as fixtures
from tests.orchestration import test_worktree_git as repo_fixtures

pytestmark = pytest.mark.usefixtures("configured_roots")

checkout = fixtures.checkout
hermetic_repo = repo_fixtures.hermetic_repo

# Independent concrete examples from the writers cited by the classifier.
BUILD_OUTPUTS = [
    "site/dist/index.html",
    "site/dist/b1/unit/lesson/index.html",
    "site/dist/b2/unit/lesson/index.html",
    "site/dist/api/lexicon/search/00.json",
    "site/dist/lexicon/example/index.html",
    "site/public/lexicon/practice-deck.teacher.json",
    "site/public/lexicon/practice-cloze.teacher.json",
    *[f"site/public/api/lexicon/practice-{kind}.C1.json" for kind in ("index", "lexemes", "cloze")],
    "site/public/lexicon/search/00.json",
    "site/public/atlas/current.json",
    "site/public/atlas/.current-123-abcdef12.json",
    "site/public/atlas/versions/v1/manifest.json",
    "site/public/atlas/versions/.export-123-abcdef12/manifest.json",
    "site/public/atlas/versions/v1/entries/00.json.gz",
    "site/public/atlas/versions/v1/search/articles/00.json.gz",
    "site/public/atlas/versions/v1/search/aliases/00.json.gz",
    *[f"site/public/atlas/versions/v1/decks/A1/{kind}.json.gz" for kind in ("index", "lexemes", "cloze")],
    "site/public/audio/pronunciation/manifest.json",
]

UNPUBLISHED_SITE_OUTPUTS = [
    "site/src/data/lexicon-manifest.json",
    "site/src/data/lexicon-manifest.json.tmp",
    *[
        f"site/public/lexicon/practice-{kind}.A1.json"
        for kind in (
            "index",
            "lexemes",
            "cloze",
            "stress",
            "classify",
            "paradigm",
            "synonym",
            "heritage",
            "paronym",
            "antonym",
            "homonym",
            "imperative",
        )
    ],
    "site/public/lexicon/practice-index.A1.json.tmp",
]


def ignore_site(repo):
    # Broad fixture ignore rules also exercise ignored *unlisted* output.
    (repo / ".gitignore").write_text("site\ndata/\nignored/\n")


@pytest.mark.parametrize("name", BUILD_OUTPUTS)
def test_build_output_skips_preservation_and_cap(checkout, monkeypatch, name):
    repo, primary, _ = checkout
    ignore_site(repo)
    fixtures.artifact(checkout, name, b"rebuildable" * 10)
    monkeypatch.setattr(output, "MAX_PRESERVED_BYTES", 1)
    monkeypatch.setattr(output.artifacts, "_fingerprint", lambda *_args, **_kwargs: pytest.fail("build bytes read"))
    assert patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=set())
    assert output._ignored_output_files(repo, primary, {}) == []
    assert fixtures.guard(checkout) == (True, "", None)


@pytest.mark.parametrize(
    "name",
    [
        *UNPUBLISHED_SITE_OUTPUTS,
        "ignored/large.bin",
        "site/public/unlisted.json",
        "site/public/api/lexicon/private.json",
        "site/public/lexicon/practice-unknown.A1.json",
        "site/public/lexicon/practice-imperative.A1.json.tmp",
        "site/public/lexicon/practice-cloze.A1.json/only-copy.json",
        "site/public/atlas/notes.json",
        "site/public/audio/pronunciation/only-copy.wav",
        "site/src/data/unlisted.json",
        "site/src/data/lexicon-manifest.staged.json",
        "site/src/data/lexicon-manifest.json.gz",
        "data/atlas.db",
        "site/dist/example.db",
        "site/dist/example.sqlite3",
        "site/dist/example.db.gz",
        "site/dist/example.db-wal",
        "site/dist/example.sqlite3-shm",
        "site/dist/nested/example.duckdb",
        "site/src/data/example.db",
    ],
)
def test_unlisted_ignored_output_still_blocks(checkout, monkeypatch, name):
    repo, primary, _ = checkout
    ignore_site(repo)
    path = fixtures.artifact(checkout, name, b"unique output" * 100)
    monkeypatch.setattr(output, "MAX_RESIDUE_RECEIPT_BYTES", 600)
    assert not patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=set())
    assert output._ignored_output_files(repo, primary, {}) == [name]
    ok, reason, receipt = fixtures.guard(checkout)
    assert ok and not reason and receipt["entries_truncated"] is True
    assert receipt["paths"] == [] and receipt["copied_bytes"] == 0
    assert len(json.dumps(receipt, sort_keys=True).encode()) <= 600 and receipt["inventory_complete"] is True
    assert receipt["count"] == 1 and receipt["bytes"] == path.stat().st_size
    assert path.exists()


@pytest.mark.parametrize("name", UNPUBLISHED_SITE_OUTPUTS)
def test_unpublished_site_output_is_preserved_byte_for_byte(checkout, monkeypatch, name):
    repo, _primary, _ = checkout
    ignore_site(repo)
    payload = b'{"entries": ["unpublished"]}'
    path = fixtures.artifact(checkout, name, payload)
    monkeypatch.setattr(output, "MAX_PRESERVED_BYTES", len(payload))
    ok, reason, receipt = fixtures.guard(checkout)
    assert ok and not reason
    assert receipt["count"] == 1 and receipt["bytes"] == len(payload)
    assert [entry["path"] for entry in receipt["paths"]] == [name]
    fixtures.assert_record_only(receipt, {name: b'{"entries": ["unpublished"]}'})
    assert path.read_bytes() == payload


@pytest.mark.parametrize("name", [*BUILD_OUTPUTS, *UNPUBLISHED_SITE_OUTPUTS])
def test_tracked_build_path_is_never_regenerable(checkout, name):
    repo, primary, _ = checkout
    ignore_site(repo)
    fixtures.artifact(checkout, name)
    subprocess.run(
        ["git", "add", "-f", "--", name],
        cwd=repo,
        env=output.artifacts._safe_git_env(),
        check=True,
        capture_output=True,
        timeout=30,
    )
    tracked = set(output.artifacts._git_paths(repo, "--cached"))
    assert not patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=tracked)
    # Tracked content belongs to Git, never to the ignored-output inventory.
    assert output._ignored_output_files(repo, primary, {"response": f"Output `{name}`."}) == []


@pytest.mark.parametrize("link_name", ["site", "site/dist", "site/dist/link"])
def test_build_symlink_and_descendants_are_not_regenerable(checkout, link_name):
    repo, primary, _ = checkout
    ignore_site(repo)
    outside = repo.parent / "outside"
    target = outside / ("dist/index.html" if link_name == "site" else "index.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"only copy")
    link = repo / link_name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    name = f"{link_name}/" + ("dist/index.html" if link_name == "site" else "index.html")
    assert not patterns.is_regenerable_ignored_path(link_name, worktree=repo, tracked=set())
    assert not patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=set())
    assert link_name in output._ignored_output_files(repo, primary, {})
    assert target.read_bytes() == b"only copy"


@pytest.mark.parametrize(
    "name",
    [
        "",
        "/site/dist/index.html",
        "site/dist/../index.html",
        "site/dist/.venv/index.html",
    ],
)
def test_invalid_build_paths_are_refused(checkout, name):
    assert not patterns.is_regenerable_ignored_path(name, worktree=checkout[0], tracked=set())


def test_real_build_directory_is_not_a_subtree_exemption(checkout):
    repo, primary, _ = checkout
    ignore_site(repo)
    fixtures.artifact(checkout, "site/dist/index.html")
    fixtures.artifact(checkout, "site/dist/example.db")
    assert not patterns.is_regenerable_ignored_path("site/dist", worktree=repo, tracked=set())
    assert output._ignored_output_files(repo, primary, {}) == ["site/dist/example.db"]


def test_nonregular_build_output_is_refused(checkout):
    repo = checkout[0]
    name = "site/dist/pipe.json"
    pipe = repo / name
    pipe.parent.mkdir(parents=True)
    os.mkfifo(pipe)
    assert not patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=set())


@pytest.mark.parametrize(
    "filename,valid",
    [
        ("package-lock.json", '{"lockfileVersion": 3}\n'),
        ("uv.lock", 'version = 1\n[[package]]\nname = "pytest"\nversion = "8.4.2"\n'),
        ("poetry.lock", '[[package]]\nname = "pytest"\nversion = "8.4.2"\n'),
        ("requirements.txt", "pytest==8.4.2\n"),
        ("requirements.lock", "pytest==8.4.2\n"),
    ],
)
def test_regenerable_proof_refuses_unparseable_lockfile(checkout, filename, valid):
    """Defect class: malformed tracked dependency inputs admitted ignored environment output."""
    repo = checkout[0]
    (repo / ".gitignore").write_text("node_modules/\n.venv/\n")
    name = "node_modules/package/index.js" if filename == "package-lock.json" else ".venv/lib/package.py"
    fixtures.artifact(checkout, name, b"dependency output")
    if filename != "package-lock.json":
        fixtures.artifact(checkout, ".venv/pyvenv.cfg", b"home = toolchain\n")
    lock = repo / filename
    for content, expected in [(valid, True), ("not lockfile content [\n", False)]:
        lock.write_text(content)
        repo_fixtures._run(["git", "add", ".gitignore", filename], cwd=repo)
        repo_fixtures._run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-m", "dependency input"], cwd=repo,
        )
        assert patterns.is_regenerable_ignored_path(
            name, worktree=repo, tracked={filename}, ignored={name}
        ) is expected


def _commit_dependency_lock(repo, content):
    (repo / ".gitignore").write_text("node_modules/\n")
    (repo / "package-lock.json").write_text(content)
    repo_fixtures._run(["git", "add", ".gitignore", "package-lock.json"], cwd=repo)
    repo_fixtures._run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-m", "dependency input"], cwd=repo,
    )


def _count_lock_parses(monkeypatch):
    calls = []
    original = patterns._parse_dependency_input
    monkeypatch.setattr(
        patterns, "_parse_dependency_input", lambda filename, payload: (calls.append(filename), original(filename, payload))[1]
    )
    return calls


def test_dependency_lock_validated_once_per_inventory(checkout, monkeypatch):
    """Defect class: every file under node_modules re-read and re-parsed the lock (#12345)."""
    repo = checkout[0]
    _commit_dependency_lock(repo, '{"lockfileVersion": 3}\n')
    names = [f"node_modules/package-{index}/index.js" for index in range(5)]
    for name in names:
        fixtures.artifact(checkout, name, b"dependency output")
    calls = _count_lock_parses(monkeypatch)
    verdicts: dict[str, bool] = {}
    assert all(
        patterns.is_regenerable_ignored_path(
            name, worktree=repo, tracked={"package-lock.json"}, ignored=set(names), dependency_locks=verdicts
        )
        for name in names
    )
    assert calls == ["package-lock.json"]
    assert verdicts == {"package-lock.json": True}


@pytest.mark.parametrize("refusal", ["untracked", "invalid"])
def test_refused_dependency_lock_keeps_every_file_as_output(checkout, monkeypatch, refusal):
    """Defect class: a shared lock verdict must not turn a failed proof into acceptance."""
    repo = checkout[0]
    _commit_dependency_lock(repo, "not lockfile content [\n" if refusal == "invalid" else '{"lockfileVersion": 3}\n')
    names = [f"node_modules/package-{index}/index.js" for index in range(3)]
    for name in names:
        fixtures.artifact(checkout, name, b"dependency output")
    calls = _count_lock_parses(monkeypatch)
    verdicts: dict[str, bool] = {}
    tracked = set() if refusal == "untracked" else {"package-lock.json"}
    assert not any(
        patterns.is_regenerable_ignored_path(
            name, worktree=repo, tracked=tracked, ignored=set(names), dependency_locks=verdicts
        )
        for name in names
    )
    assert verdicts == {"package-lock.json": False}
    assert len(calls) == (0 if refusal == "untracked" else 1)


def test_database_file_under_dependency_directory_stays_output(checkout):
    """Defect class: the shared lock verdict must not exempt per-file database content."""
    repo = checkout[0]
    _commit_dependency_lock(repo, '{"lockfileVersion": 3}\n')
    code, database = "node_modules/package/index.js", "node_modules/package/cache.sqlite"
    for name in (code, database):
        fixtures.artifact(checkout, name, b"dependency output")
    verdicts: dict[str, bool] = {}
    arguments = {
        "worktree": repo, "tracked": {"package-lock.json"}, "ignored": {code, database}, "dependency_locks": verdicts,
    }
    assert patterns.is_regenerable_ignored_path(code, **arguments)
    assert verdicts == {"package-lock.json": True}
    assert not patterns.is_regenerable_ignored_path(database, **arguments)


def _commit_venv_lock(repo, content, *, prefix="", track=True):
    ignore = repo / ".gitignore"
    existing = ignore.read_text() if ignore.exists() else ""
    line = f"{prefix}.venv/\n"
    if line not in existing.splitlines(keepends=True):
        ignore.write_text(existing + line)
    lock = repo / f"{prefix}uv.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(content)
    to_add = [".gitignore", f"{prefix}uv.lock"] if track else [".gitignore"]
    repo_fixtures._run(["git", "add", *to_add], cwd=repo)
    repo_fixtures._run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-m", "venv dependency input"], cwd=repo,
    )


def test_venv_lock_validated_once_per_inventory(checkout, monkeypatch):
    """Defect class: every file under .venv re-read and re-parsed the dependency lock (#2152)."""
    repo = checkout[0]
    _commit_venv_lock(repo, "version = 1\n")
    _commit_venv_lock(repo, "version = 1\n", prefix="sub/")
    fixtures.artifact(checkout, ".venv/pyvenv.cfg", b"home = /usr/bin\n")
    fixtures.artifact(checkout, "sub/.venv/pyvenv.cfg", b"home = /usr/bin\n")
    root_names = [f".venv/lib/python3.14/site-packages/pkg_{index}.py" for index in range(5)]
    sub_names = [f"sub/.venv/lib/python3.14/site-packages/pkg_{index}.py" for index in range(3)]
    all_names = root_names + sub_names
    for name in all_names:
        fixtures.artifact(checkout, name, b"venv module\n")
    parse_calls = _count_lock_parses(monkeypatch)
    rebuild_calls = []
    original_rebuildable = patterns._venv_is_rebuildable
    monkeypatch.setattr(
        patterns,
        "_venv_is_rebuildable",
        lambda worktree, prefix, tracked: (
            rebuild_calls.append(prefix.as_posix()),
            original_rebuildable(worktree, prefix, tracked),
        )[1],
    )
    verdicts: dict[str, bool] = {}
    tracked = {"uv.lock", "sub/uv.lock"}
    assert all(
        patterns.is_regenerable_ignored_path(
            name, worktree=repo, tracked=tracked, ignored=set(all_names), dependency_locks=verdicts
        )
        for name in all_names
    )
    assert rebuild_calls == [".venv", "sub/.venv"]
    assert parse_calls == ["uv.lock", "uv.lock"]
    assert verdicts == {".venv": True, "sub/.venv": True}


@pytest.mark.parametrize("refusal", ["untracked", "invalid"])
def test_refused_venv_lock_keeps_every_file_as_output(checkout, monkeypatch, refusal):
    """Defect class: caching a refused .venv verdict must neither accept files nor re-parse per file (#2152)."""
    repo = checkout[0]
    _commit_venv_lock(repo, "not valid toml = [\n" if refusal == "invalid" else "version = 1\n", track=refusal == "invalid")
    fixtures.artifact(checkout, ".venv/pyvenv.cfg", b"home = /usr/bin\n")
    names = [f".venv/lib/python3.14/site-packages/pkg_{index}.py" for index in range(4)]
    for name in names:
        fixtures.artifact(checkout, name, b"venv module\n")
    parse_calls = _count_lock_parses(monkeypatch)
    rebuild_calls = []
    original_rebuildable = patterns._venv_is_rebuildable
    monkeypatch.setattr(
        patterns,
        "_venv_is_rebuildable",
        lambda worktree, prefix, tracked: (
            rebuild_calls.append(prefix.as_posix()),
            original_rebuildable(worktree, prefix, tracked),
        )[1],
    )
    verdicts: dict[str, bool] = {}
    tracked = set() if refusal == "untracked" else {"uv.lock"}
    assert not any(
        patterns.is_regenerable_ignored_path(
            name, worktree=repo, tracked=tracked, ignored=set(names), dependency_locks=verdicts
        )
        for name in names
    )
    assert rebuild_calls == [".venv"]
    assert verdicts == {".venv": False}
    assert len(parse_calls) == (0 if refusal == "untracked" else 1)


def test_venv_per_file_checks_remain_enforced_with_cached_verdict(checkout):
    """Defect class: cached .venv rebuildability must not bypass per-file database, symlink, or hardlink checks (#2152)."""
    import os

    repo = checkout[0]
    _commit_venv_lock(repo, "version = 1\n")
    fixtures.artifact(checkout, ".venv/pyvenv.cfg", b"home = /usr/bin\n")
    regular = ".venv/lib/ok.py"
    database = ".venv/lib/state.sqlite"
    symlink = ".venv/bin/python"
    hardlink_target = ".venv/lib/target.py"
    hardlink = ".venv/lib/hardlink.py"
    for name in (regular, database, hardlink_target):
        fixtures.artifact(checkout, name, b"content\n")
    (repo / symlink).parent.mkdir(parents=True, exist_ok=True)
    (repo / symlink).symlink_to(repo / regular)
    os.link(repo / hardlink_target, repo / hardlink)
    ignored = {regular, database, symlink, hardlink_target, hardlink}
    verdicts: dict[str, bool] = {}
    arguments = {"worktree": repo, "tracked": {"uv.lock"}, "ignored": ignored, "dependency_locks": verdicts}
    assert patterns.is_regenerable_ignored_path(regular, **arguments)
    assert verdicts == {".venv": True}
    assert not patterns.is_regenerable_ignored_path(database, **arguments)
    assert not patterns.is_regenerable_ignored_path(symlink, **arguments)
    assert not patterns.is_regenerable_ignored_path(hardlink, **arguments)


@pytest.mark.parametrize(
    "remaining",
    [
        None,
        "data/atlas.db",
        "site/public/unlisted.json",
        "site/src/data/unlisted.json",
        "site/src/data/lexicon-manifest.json",
        "site/public/lexicon/practice-index.A1.json",
        "site/public/lexicon/practice-imperative.A1.json",
    ],
)
def test_guarded_removal_preserves_only_non_regenerable_build_output(hermetic_repo, monkeypatch, remaining):
    repo, tasks = hermetic_repo
    ignore_site(repo)
    repo_fixtures._run(["git", "add", ".gitignore"], cwd=repo)
    repo_fixtures._run(["git", "commit", "-m", "fixture build ignores"], cwd=repo)
    repo_fixtures._run(["git", "push", "origin", "main"], cwd=repo)
    tree = repo_fixtures._add_dispatch_worktree(repo, "codex", "site-build-10061")
    for name in [*BUILD_OUTPUTS, *([remaining] if remaining else [])]:
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 64)
    repo_fixtures._write_task_state(tasks, "site-build-10061", "done", tree, agent="codex")
    monkeypatch.setattr(output, "MAX_PRESERVED_BYTES", 1)
    row = worktree_claims.remove_unclaimed_worktree(
        tree, repo_root=repo, reason="fixture", owner_task_id=None, force=True, tasks_dir=tasks
    ).as_record()
    assert row["action"] == "removed" and not tree.exists(), row
    if remaining:
        fixtures.assert_record_only(row["preserved_artifacts"], {remaining: b"x" * 64})
        assert [entry["path"] for entry in row["preserved_artifacts"]["paths"]] == [remaining]
    else:
        assert not row.get("preserved_artifacts")
    assert not (repo / "batch_state/preserved").exists()


# --- #10519: issue-stream audit refresh sidecars -----------------------------
AUDIT_STATE_FILES = sorted(patterns.AUDIT_REFRESH_STATE_FILES)


def ignore_batch_state(repo):
    (repo / ".gitignore").write_text("batch_state/\n")


@pytest.mark.parametrize("name", AUDIT_STATE_FILES)
def test_audit_refresh_state_is_regenerable_and_not_inventoried(checkout, monkeypatch, name):
    repo, primary, _ = checkout
    ignore_batch_state(repo)
    fixtures.artifact(checkout, name, b'{"schema_version": 1}' if name.endswith(".json") else b"")
    monkeypatch.setattr(output.artifacts, "_fingerprint", lambda *_args, **_kwargs: pytest.fail("state bytes read"))
    assert patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=set())
    assert output._ignored_output_files(repo, primary, {}) == []


def test_oversized_file_under_an_audit_sidecar_name_is_preserved(checkout):
    repo, primary, _ = checkout
    ignore_batch_state(repo)
    name = AUDIT_STATE_FILES[0]
    fixtures.artifact(checkout, name, b"x" * (patterns.AUDIT_REFRESH_STATE_MAX_BYTES + 1))
    assert not patterns.is_regenerable_ignored_path(name, worktree=repo, tracked=set())
    assert output._ignored_output_files(repo, primary, {}) == [name]


def test_prove_reclaimable_artifacts_publication_proof_and_fail_closed(tmp_path):
    """Defect class: ended-task artifact proof misclassifies unmatched dist files, remote/reflog/hidden-edit clones, audio stores, or unsafe links."""
    from lu_machinery.common.task_scratch import fd_mount_id

    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    repo, audio_store, art = tmp_path / "repos/fixture", tmp_path / "audio_store", tmp_path / "tasks"
    write(repo / "site/src/data/a1/lessons/l1.json", b'{"id":"l1"}\n')
    for cmd in (["git", "init", "-b", "main"], ["git", "add", "."], ["git", "-c", "user.name=F", "-c", "user.email=f@e.invalid", "commit", "-m", "pub"]):
        repo_fixtures._run(cmd, cwd=repo)
    pub_sha = repo_fixtures._run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    repo_fixtures._run(["git", "update-ref", "refs/remotes/origin/main", pub_sha], cwd=repo)
    write(repo / "site/dist/a1.html", b"<h1>pub</h1>")
    write(audio_store / "pronunciation/word.opus", b"OggS" + b"\x02" * 1600)
    roots = patterns.PublishedArtifactRoots(repos=(("fixture", repo),), audio_roots=(audio_store,))
    art.mkdir()
    pfd = os.open(art, os.O_RDONLY | os.O_DIRECTORY)
    dev, mount = os.fstat(pfd).st_dev, fd_mount_id(pfd)
    assert mount is not None
    try:
        def check(name):
            return patterns.prove_reclaimable_artifacts(pfd, name, art / name, roots=roots, expected_dev=dev, expected_mount=mount)
        write(art / "p.artifacts/site/dist/a1.html", b"<h1>pub</h1>")
        write(art / "unmatched.artifacts/dist/report.md", b"unique report\n")
        write(art / "a.artifacts/audio/pronunciation/word.opus", b"OggS" + b"\x02" * 1600)
        repo_fixtures._run(["git", "clone", "--bare", str(repo), str(art / "r.artifacts/bare.git")], cwd=tmp_path)
        (art / "sym.artifacts").mkdir()
        (art / "sym.artifacts/link.json").symlink_to(repo / "site/src/data/a1/lessons/l1.json")
        assert (check("p.artifacts").reason, check("a.artifacts").reason, check("r.artifacts").reason) == ("published_pages", "published_audio", "published_repositories")
        assert check("unmatched.artifacts") == patterns.ArtifactProof(False, "task_deliverable") and check("sym.artifacts") == patterns.ArtifactProof(False, "artifact_proof_failed")
        for tag, tweak in (("reflog", lambda d: (write(d / "x", b"1"), repo_fixtures._run(["git", "add", "x"], cwd=d), repo_fixtures._run(["git", "-c", "user.name=F", "-c", "user.email=f@e.invalid", "commit", "-m", "drop"], cwd=d), repo_fixtures._run(["git", "reset", "--hard", "HEAD~1"], cwd=d))),
                           ("skipwt", lambda d: (repo_fixtures._run(["git", "update-index", "--skip-worktree", "site/src/data/a1/lessons/l1.json"], cwd=d), write(d / "site/src/data/a1/lessons/l1.json", b"edited")))):
            cl = art / f"{tag}.artifacts/clone"
            repo_fixtures._run(["git", "clone", str(repo), str(cl)], cwd=tmp_path)
            tweak(cl)
            assert check(f"{tag}.artifacts") == patterns.ArtifactProof(False, "task_deliverable")
    finally:
        os.close(pfd)
