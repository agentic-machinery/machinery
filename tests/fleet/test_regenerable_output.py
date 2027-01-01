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


def test_dir_tree_digest_canonical_order_empty_and_safety(tmp_path):
    """Defect class: lu.dir_tree_sha256.v1 sorts by DFS instead of UTF-8 rel_path bytes or accepts symlinks/FIFOs."""
    import hashlib

    from lu_machinery.common.task_scratch import fd_mount_id

    def digest_dir(folder):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            mount = fd_mount_id(fd)
            assert mount is not None
            return patterns.dir_tree_digest(fd, device=os.fstat(fd).st_dev, mount_id=mount)
        finally:
            os.close(fd)

    # Exact agreed empty-folder digest from contract with debt30-results-list3.
    empty = tmp_path / "empty.artifacts"
    empty.mkdir()
    empty_res = digest_dir(empty)
    assert (empty_res.files, empty_res.total_bytes, empty_res.sha256) == (
        0,
        0,
        "12f8974587e6285f6c9425ec8a4e0d01ba6e34aeb2be3dcd85bd07e0032007b9",
    )

    # '-' (0x2D) must sort before '/' (0x2F): "a" < "a-b" < "a/x" < "empty-sub" < "українська.txt".
    tree = tmp_path / "tree.artifacts"
    (tree / "a").mkdir(parents=True)
    (tree / "empty-sub").mkdir()
    (tree / "a" / "x").write_bytes(b"hello")
    (tree / "a-b").write_bytes(b"world!")
    (tree / "українська.txt").write_text("привіт", encoding="utf-8")
    actual = digest_dir(tree)

    expected_hash = hashlib.sha256(b"lu.dir_tree_sha256.v1\x00")
    expected_hash.update(b"dir\x00a\x00")
    expected_hash.update(
        b"file\x00a-b\x006\x00" + hashlib.sha256(b"world!").hexdigest().encode("ascii") + b"\x00"
    )
    expected_hash.update(
        b"file\x00a/x\x005\x00" + hashlib.sha256(b"hello").hexdigest().encode("ascii") + b"\x00"
    )
    expected_hash.update(b"dir\x00empty-sub\x00")
    uk_bytes = "привіт".encode()
    expected_hash.update(
        b"file\x00" + "українська.txt".encode() + b"\x00"
        + str(len(uk_bytes)).encode("ascii") + b"\x00"
        + hashlib.sha256(uk_bytes).hexdigest().encode("ascii") + b"\x00"
    )
    assert actual.files == 3
    assert actual.total_bytes == 5 + 6 + len(uk_bytes)
    assert actual.sha256 == expected_hash.hexdigest()

    # Same size with other content changes the digest.
    (tree / "a" / "x").write_bytes(b"HELLO")
    changed = digest_dir(tree)
    assert changed.total_bytes == actual.total_bytes and changed.sha256 != actual.sha256

    # Symlink and FIFO fail closed.
    sym = tmp_path / "sym.artifacts"
    sym.mkdir()
    (sym / "link").symlink_to(tree / "a-b")
    with pytest.raises(ValueError, match="unsafe_artifact_entry"):
        digest_dir(sym)

    fifo_dir = tmp_path / "fifo.artifacts"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "pipe")
    with pytest.raises(ValueError, match="unsafe_artifact_entry"):
        digest_dir(fifo_dir)


def test_backup_manifest_loader_and_fetchback_week_boundaries(tmp_path):
    """Defect class: missing/old/incomplete/wrong manifest accepted, or 4-weekly / week-change fetchback miscalculated."""
    from datetime import UTC, date, datetime, timedelta, timezone

    tasks_root = tmp_path / "batch_state" / "tasks"
    tasks_root.mkdir(parents=True)
    as_of = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)
    snap_started = datetime(2026, 12, 27, 3, 0, 0, tzinfo=UTC)  # Sunday
    top_started = datetime(2026, 12, 30, 3, 0, 0, tzinfo=UTC)

    def make_manifest(**overrides):
        base = {
            "schema": patterns.BACKUP_MANIFEST_SCHEMA,
            "run": "20261230T030000Z",
            "complete": True,
            "status": "COMPLETE",
            "generated_at": "2026-12-30T04:00:00Z",
            "host": "main",
            "tasks_root": str(tasks_root),
            "snapshot": "a" * 64,
            "snapshot_started": top_started.isoformat().replace("+00:00", "Z"),
            "kept_until": "2027-01-05",
            "retention_policy": {"keep_daily": 7, "keep_weekly": 6, "prune_weekday": 6},
            "digest_format": patterns.BACKUP_DIGEST_FORMAT,
            "folders_total": 1,
            "folders_listed": 1,
            "folders_pending": 0,
            "incomplete_reason": None,
            "folders": {
                "w1.artifacts": {
                    "snapshot": "b" * 64,
                    "snapshot_started": snap_started.isoformat().replace("+00:00", "Z"),
                    "kept_until": "2027-01-31",
                    "weekly": True,
                    "files": 0,
                    "bytes": 0,
                    "sha256": "12f8974587e6285f6c9425ec8a4e0d01ba6e34aeb2be3dcd85bd07e0032007b9",
                    "excluded": [],
                }
            },
        }
        base.update(overrides)
        return base

    # Missing, unreadable, symlink, corrupt.
    assert patterns.load_backup_manifest(None, as_of=as_of, tasks_root=tasks_root).error == "backup_manifest_missing"
    assert patterns.load_backup_manifest(tmp_path / "absent.json", as_of=as_of, tasks_root=tasks_root).error == "backup_manifest_missing"
    real = tmp_path / "real.json"
    real.write_text(json.dumps(make_manifest()), encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    assert patterns.load_backup_manifest(link, as_of=as_of, tasks_root=tasks_root).error == "backup_manifest_unreadable"
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{truncated", encoding="utf-8")
    assert patterns.load_backup_manifest(corrupt, as_of=as_of, tasks_root=tasks_root).error == "backup_manifest_unreadable"

    # Valid manifest succeeds.
    ok = patterns.load_backup_manifest(real, as_of=as_of, tasks_root=tasks_root)
    assert ok.error is None and "w1.artifacts" in ok.folders

    # Incomplete, invalid, wrong root, stale (>72h).
    cases = [
        ({"complete": False}, "backup_manifest_incomplete"),
        ({"status": "INCOMPLETE"}, "backup_manifest_incomplete"),
        ({"folders_pending": 1}, "backup_manifest_incomplete"),
        ({"incomplete_reason": "time-budget-exceeded"}, "backup_manifest_incomplete"),
        ({"folders_total": 2}, "backup_manifest_incomplete"),
        ({"schema": "wrong.v1"}, "backup_manifest_invalid"),
        ({"digest_format": "sha1"}, "backup_manifest_invalid"),
        ({"snapshot_started": "2026-12-30T03:00:00"}, "backup_manifest_invalid"),  # naive
        ({"generated_at": "2026-12-30T02:00:00Z"}, "backup_manifest_invalid"),  # before snapshot_started
        ({"snapshot_started": (as_of + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
          "generated_at": (as_of + timedelta(hours=1, minutes=5)).isoformat().replace("+00:00", "Z")}, "backup_manifest_invalid"),
        ({"tasks_root": str(tmp_path / "other")}, "backup_manifest_wrong_root"),
        ({"snapshot_started": (as_of - timedelta(hours=72, seconds=1)).isoformat().replace("+00:00", "Z")}, "backup_manifest_stale"),
    ]
    for patch, expected_err in cases:
        p = tmp_path / f"case-{expected_err}.json"
        p.write_text(json.dumps(make_manifest(**patch)), encoding="utf-8")
        assert patterns.load_backup_manifest(p, as_of=as_of, tasks_root=tasks_root).error == expected_err, patch

    # F3: omitting incomplete_reason (instead of explicit JSON null) fails closed as backup_manifest_incomplete.
    omitted = make_manifest()
    omitted.pop("incomplete_reason")
    omitted_path = tmp_path / "case-omitted-incomplete-reason.json"
    omitted_path.write_text(json.dumps(omitted), encoding="utf-8")
    assert patterns.load_backup_manifest(omitted_path, as_of=as_of, tasks_root=tasks_root).error == "backup_manifest_incomplete"

    # Exactly 72h is still fresh.
    edge_path = tmp_path / "edge72.json"
    edge_path.write_text(
        json.dumps(make_manifest(snapshot_started=(as_of - timedelta(hours=72)).isoformat().replace("+00:00", "Z"))),
        encoding="utf-8",
    )
    assert patterns.load_backup_manifest(edge_path, as_of=as_of, tasks_root=tasks_root).error is None

    # Condition 11: 4 weekly copies = 21 days (< 28), 5 weekly copies drops below 28 right past midnight on Monday!
    pol4 = patterns.BackupRetentionPolicy(keep_daily=7, keep_weekly=4, prune_weekday=6)
    pol5 = patterns.BackupRetentionPolicy(keep_daily=7, keep_weekly=5, prune_weekday=6)
    pol6 = patterns.BackupRetentionPolicy(keep_daily=7, keep_weekly=6, prune_weekday=6)
    assert patterns.safe_backup_kept_until(snap_started, pol4) == date(2027, 1, 17)
    assert not patterns.backup_fetchback_sufficient(date(2027, 1, 17), as_of=snap_started + timedelta(hours=1))

    until5 = patterns.safe_backup_kept_until(snap_started, pol5)
    assert until5 == date(2027, 1, 24)
    assert patterns.backup_fetchback_sufficient(until5, as_of=datetime(2026, 12, 27, 23, 59, 59, tzinfo=UTC))
    assert not patterns.backup_fetchback_sufficient(until5, as_of=datetime(2026, 12, 28, 0, 0, 1, tzinfo=UTC))

    until6 = patterns.safe_backup_kept_until(snap_started, pol6)
    assert until6 == date(2027, 1, 31)
    assert patterns.backup_fetchback_sufficient(until6, as_of=datetime(2027, 1, 3, 23, 59, 59, tzinfo=UTC))

    # Non-UTC timezone shifts first unprotected UTC date earlier by 1 day when local midnight is before UTC midnight.
    snap_plus2 = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    assert patterns.safe_backup_kept_until(snap_plus2, pol6) == date(2027, 1, 30)


def test_media_classifier_signatures_extensions_and_unknown_binaries():
    """Defect class: renamed PDF/media or unknown binary evades pre-rule 5 MB media hold, or plain UTF-8 text is misclassified."""
    # Content signatures win even with misleading extensions.
    assert patterns._is_media_file("notes.txt", b"%PDF-1.7\n...", 1024)
    assert patterns._is_media_file("blob.dat", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, 1024)
    assert patterns._is_media_file("blob.dat", b"\xff\xd8\xff\xe0" + b"\x00" * 16, 1024)
    assert patterns._is_media_file("blob.dat", b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16, 1024)
    assert patterns._is_media_file("blob.dat", b"OggS" + b"\x00" * 16, 1024)
    assert patterns._is_media_file("blob.dat", b"ID3\x03\x00" + b"\x00" * 16, 1024)
    assert patterns._is_media_file("blob.dat", b"RIFF\x00\x00\x00\x00WAVE", 1024)
    assert patterns._is_media_file("blob.dat", b"RIFF\x00\x00\x00\x00WEBP", 1024)
    assert patterns._is_media_file("blob.dat", b"\x1a\x45\xdf\xa3" + b"\x00" * 16, 1024)
    # Extensions catch text-based media like SVG.
    assert patterns._is_media_file("diagram.svg", b"<svg></svg>", 11)
    # Unknown binary counts as media.
    assert patterns._is_media_file("opaque.bin", b"\x00\xff\xfe\x01\x02unknown", 6_000_000)
    # Plain UTF-8 text (including truncated multi-byte UTF-8 at probe boundary) is NOT media.
    uk = ("їжак " * 2000).encode("utf-8")
    assert not patterns._is_media_file("report.md", uk[: patterns._MEDIA_PROBE_BYTES], len(uk))
    assert not patterns._is_media_file("data.json", b'{"ok": true}\n', 13)
    # Known non-media binaries are NOT media.
    assert not patterns._is_media_file("archive.gz", b"\x1f\x8b\x08\x00" + b"\x00" * 16, 6_000_000)
    assert not patterns._is_media_file("index.sqlite", b"SQLite format 3\x00" + b"\x00" * 16, 6_000_000)
    assert not patterns._is_media_file("repo.bundle", b"# v2 git bundle\n\x00\xff", 6_000_000)


def test_dir_tree_digest_and_backup_proof_look_through_zst_media(tmp_path):
    """Defect class (F5): packing >5 MB WAV/media/unknown binary into .zst or corrupt .zst disarms media_lead_approval_required."""
    from compression import zstd
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from lu_machinery.common.task_scratch import fd_mount_id

    base_day = (datetime.now(UTC) + timedelta(days=1)).date()
    snap_date = base_day + timedelta(days=(6 - base_day.weekday()) % 7)
    snap_started = datetime(snap_date.year, snap_date.month, snap_date.day, 1, 0, 0, tzinfo=UTC)  # Sunday > st_ctime
    as_of = snap_started + timedelta(days=2)
    kept_until = snap_date + timedelta(days=42)
    finished = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    old_ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC).timestamp()

    def prove_folder(folder: Path, *, releases: patterns.MediaReleaseList | None = None):
        for node in [*folder.rglob("*"), folder]:
            os.utime(node, (old_ts, old_ts))
        parent_fd = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            dev = os.fstat(parent_fd).st_dev
            mount = fd_mount_id(parent_fd)
            assert mount is not None
            child_fd = os.open(folder.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                digest = patterns.dir_tree_digest(child_fd, device=dev, mount_id=mount)
            finally:
                os.close(child_fd)
            rel_key = folder.name
            manifest = patterns.BackupManifest(
                snapshot="a" * 64,
                snapshot_started=snap_started,
                generated_at=snap_started,
                kept_until=kept_until,
                retention_policy=patterns.BackupRetentionPolicy(keep_daily=7, keep_weekly=7, prune_weekday=0),
                folders={
                    rel_key: patterns.BackupFolderEntry(
                        snapshot="a" * 64,
                        snapshot_started=snap_started,
                        kept_until=kept_until,
                        weekly=True,
                        files=digest.files,
                        bytes=digest.total_bytes,
                        sha256=digest.sha256,
                    ),
                },
            )
            proof = patterns.prove_backed_up_artifacts(
                parent_fd,
                folder.name,
                rel_key,
                task_id="worker-1",
                manifest=manifest,
                media_releases=releases or patterns.MediaReleaseList(),
                as_of=as_of,
                newest_finished=finished,
                earliest_finished=finished,
                expected_dev=dev,
                expected_mount=mount,
            )
            return digest, proof
        finally:
            os.close(parent_fd)

    # 1. Packed 6 MB WAV shrinks well below 5 MB on disk yet still triggers media_lead_approval_required.
    wav_raw = b"RIFF\x00\x00\x00\x00WAVEfmt " + (b"\x00\x01\x02\x03" * 1_500_000)
    wav_dir = tmp_path / "wav.artifacts"
    wav_dir.mkdir()
    with zstd.ZstdFile(wav_dir / "take.wav.zst", mode="wb") as zf:
        zf.write(wav_raw)
    assert (wav_dir / "take.wav.zst").stat().st_size < patterns.MEDIA_HOLD_THRESHOLD_BYTES
    wav_digest, wav_proof = prove_folder(wav_dir)
    assert wav_digest.total_bytes == (wav_dir / "take.wav.zst").stat().st_size
    assert wav_digest.media_bytes == len(wav_raw)
    assert (wav_proof.reclaimable, wav_proof.reason) == (False, "media_lead_approval_required")
    _, wav_approved = prove_folder(wav_dir, releases=patterns.MediaReleaseList(approved=frozenset({"worker-1"})))
    assert (wav_approved.reclaimable, wav_approved.reason) == (True, "backed_up_weekly")

    # 2. Renamed PDF, SVG (suffix-only media), and unknown binary packed as .zst all count by unpacked size.
    for label, fname, payload in [
        ("pdf", "notes.txt.zst", b"%PDF-1.7\n" + b"0123456789\n" * 550_000),
        ("svg", "diagram.svg.zst", b"<svg>" + b"<g/>" * 1_400_000 + b"</svg>"),
        ("bin", "opaque.bin.zst", b"\x00\xff\xfe\x01" + b"\x00\x01\x02\x03" * 1_400_000),
    ]:
        d = tmp_path / f"{label}.artifacts"
        d.mkdir()
        (d / fname).write_bytes(zstd.compress(payload))
        dg, pr = prove_folder(d)
        assert dg.media_bytes == len(payload), label
        assert (pr.reclaimable, pr.reason) == (False, "media_lead_approval_required"), label

    # 3. Packed plain UTF-8 text and known non-media binary (SQLite) do NOT trigger the media hold.
    text_dir = tmp_path / "text.artifacts"
    text_dir.mkdir()
    (text_dir / "report.log.zst").write_bytes(zstd.compress(("hello українська\n" * 300_000).encode("utf-8")))
    (text_dir / "index.sqlite.zst").write_bytes(zstd.compress(b"SQLite format 3\x00" + b"\x00" * 6_000_000))
    text_dg, text_pr = prove_folder(text_dir)
    assert text_dg.media_bytes == 0
    assert (text_pr.reclaimable, text_pr.reason) == (True, "backed_up_weekly")

    # 4. Unreadable / corrupt / truncated / nested .zst fails closed as media regardless of small compressed size.
    for label, fname, raw_bytes in [
        ("corrupt", "bad.wav.zst", b"not a valid zstd stream at all"),
        ("trunc", "trunc.zst", zstd.compress(wav_raw)[:12]),
        ("nested", "nested.wav.zst.zst", zstd.compress(zstd.compress(wav_raw))),
    ]:
        d = tmp_path / f"{label}.artifacts"
        d.mkdir()
        (d / fname).write_bytes(raw_bytes)
        dg, pr = prove_folder(d)
        assert dg.media_bytes > patterns.MEDIA_HOLD_THRESHOLD_BYTES, label
        assert (pr.reclaimable, pr.reason) == (False, "media_lead_approval_required"), label


def test_media_bytes_for_file_detects_skippable_zstd_frames_without_zst_suffix(tmp_path):
    """Defect class (N1): zstd stream without .zst suffix starting with a skippable frame evades unpacked media check."""
    import struct
    from compression import zstd
    from datetime import UTC, datetime, timedelta

    from lu_machinery.common.task_scratch import fd_mount_id

    wav_raw = b"RIFF\x00\x00\x00\x00WAVEfmt " + (b"\x00\x01\x02\x03" * 1_500_000)
    wav_zst = zstd.compress(wav_raw)
    text_raw = ("hello українська\n" * 300_000).encode("utf-8")
    text_zst = zstd.compress(text_raw)

    def skippable(first_byte: int, payload: bytes = b"META") -> bytes:
        return bytes([first_byte, 0x2A, 0x4D, 0x18]) + struct.pack("<I", len(payload)) + payload

    # Boundary magic values 0x50 and 0x5f without .zst suffix must unpack and report full WAV media size.
    for tag, first_byte in (("low", 0x50), ("high", 0x5F)):
        stream = skippable(first_byte) + wav_zst
        assert len(stream) < patterns.MEDIA_HOLD_THRESHOLD_BYTES
        p = tmp_path / f"take_{tag}.bin"
        p.write_bytes(stream)
        with p.open("rb") as fh:
            head = fh.read(patterns._MEDIA_PROBE_BYTES)
            measured = patterns._media_bytes_for_file(p.name, fh, head, len(stream))
        assert measured == len(wav_raw), tag

    # Full dir_tree_digest + prove_backed_up_artifacts holds the folder on media_lead_approval_required.
    art = tmp_path / "skip_wav.artifacts"
    art.mkdir()
    (art / "recording.dat").write_bytes(skippable(0x50) + wav_zst)
    base_day = (datetime.now(UTC) + timedelta(days=1)).date()
    snap_date = base_day + timedelta(days=(6 - base_day.weekday()) % 7)
    snap_started = datetime(snap_date.year, snap_date.month, snap_date.day, 1, 0, 0, tzinfo=UTC)
    as_of = snap_started + timedelta(days=2)
    kept_until = snap_date + timedelta(days=42)
    finished = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    old_ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC).timestamp()
    for node in [*art.rglob("*"), art]:
        os.utime(node, (old_ts, old_ts))
    parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        dev, mnt = os.fstat(parent_fd).st_dev, fd_mount_id(parent_fd)
        assert mnt is not None
        child_fd = os.open(art.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            dg = patterns.dir_tree_digest(child_fd, device=dev, mount_id=mnt)
        finally:
            os.close(child_fd)
        assert dg.media_bytes == len(wav_raw)
        manifest = patterns.BackupManifest(
            snapshot="a" * 64,
            snapshot_started=snap_started,
            generated_at=snap_started,
            kept_until=kept_until,
            retention_policy=patterns.BackupRetentionPolicy(keep_daily=7, keep_weekly=7, prune_weekday=0),
            folders={
                art.name: patterns.BackupFolderEntry(
                    snapshot="a" * 64,
                    snapshot_started=snap_started,
                    kept_until=kept_until,
                    weekly=True,
                    files=dg.files,
                    bytes=dg.total_bytes,
                    sha256=dg.sha256,
                ),
            },
        )
        proof = patterns.prove_backed_up_artifacts(
            parent_fd,
            art.name,
            art.name,
            task_id="worker-skip",
            manifest=manifest,
            media_releases=patterns.MediaReleaseList(),
            as_of=as_of,
            newest_finished=finished,
            earliest_finished=finished,
            expected_dev=dev,
            expected_mount=mnt,
        )
        assert (proof.reclaimable, proof.reason) == (False, "media_lead_approval_required")
    finally:
        os.close(parent_fd)

    # Skippable-frame zstd of plain UTF-8 text without .zst suffix is not media.
    txt_file = tmp_path / "notes.dat"
    txt_stream = skippable(0x5A) + text_zst
    txt_file.write_bytes(txt_stream)
    with txt_file.open("rb") as fh:
        head = fh.read(patterns._MEDIA_PROBE_BYTES)
        assert patterns._media_bytes_for_file(txt_file.name, fh, head, len(txt_stream)) == 0

    # Nested zstd whose inner stream begins with a skippable frame fails closed.
    nested_file = tmp_path / "nested.dat"
    nested_stream = zstd.compress(skippable(0x53) + wav_zst)
    nested_file.write_bytes(nested_stream)
    with nested_file.open("rb") as fh:
        head = fh.read(patterns._MEDIA_PROBE_BYTES)
        assert patterns._media_bytes_for_file(nested_file.name, fh, head, len(nested_stream)) > patterns.MEDIA_HOLD_THRESHOLD_BYTES

    # Adjacent non-skippable first bytes (0x4f, 0x60) are not treated as zstd streams.
    for out_of_range in (0x4F, 0x60):
        raw = bytes([out_of_range, 0x2A, 0x4D, 0x18]) + b"\x00\xff" * 16
        p = tmp_path / f"not_zstd_{out_of_range:x}.bin"
        p.write_bytes(raw)
        with p.open("rb") as fh:
            head = fh.read(patterns._MEDIA_PROBE_BYTES)
            assert patterns._media_bytes_for_file(p.name, fh, head, len(raw)) == len(raw)

    # F3: a non-empty stream of skippable frames only unpacks to 0 bytes and must fail closed as unreadable media.
    skip_only = tmp_path / "skippable_only.bin"
    skip_only_bytes = skippable(0x50, b"RIFF-opaque-payload") + skippable(0x5F, b"EXTRA")
    skip_only.write_bytes(skip_only_bytes)
    with skip_only.open("rb") as fh:
        head = fh.read(patterns._MEDIA_PROBE_BYTES)
        measured_skip_only = patterns._media_bytes_for_file(skip_only.name, fh, head, len(skip_only_bytes))
    assert measured_skip_only == max(len(skip_only_bytes), patterns.MEDIA_HOLD_THRESHOLD_BYTES + 1)
