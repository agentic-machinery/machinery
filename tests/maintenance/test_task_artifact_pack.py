"""Integration checks against a real retention store and Git objects."""

import hashlib
import json
import subprocess
import zipfile

from lu_machinery.fleet.regenerable_output import PublishedArtifactRoots
from lu_machinery.maintenance import task_log_retention as retention
from tests.maintenance.test_task_log_retention import _seed_stats, _setup_store, _write_record


def test_packing_cannot_drop_unique_bytes_or_count_external_links(tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True, timeout=30).strip()

    git("init", "-q")
    (repo / "image.png").write_bytes(b"published")
    git("add", "image.png")
    git("-c", "user.name=fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "image")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    roots = PublishedArtifactRoots((("fixture", repo),))
    for task in ("old", "reader", "recent", "held", "open"):
        _write_record(tasks, task, old=now if task == "recent" else old, worktree_retention_hold=task == "held")
        folder = tasks / f"{task}.artifacts"
        folder.mkdir()
        (folder / "a").write_bytes(b"unique" * 50000)
    _seed_stats(tasks)
    monkeypatch.setattr(retention, "_tracker_refs", lambda: {"open"})
    (tasks / "reader.artifacts/context-handoff-x.json").touch()
    source = tasks / "old.artifacts"
    (source / "b").hardlink_to(source / "a")
    (source / "renamed.png").write_bytes(b"published")
    (source / "external").write_bytes(b"x" * 50000)
    (tmp_path / "keep").hardlink_to(source / "external")
    expected = sum(p.stat().st_blocks * 512 for p in (source, source / "a", source / "renamed.png"))

    def run(apply):
        return retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=apply, published_roots=roots,
                               settings={**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True})

    archive = tasks / "old.artifacts.zip"
    retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True, published_roots=roots)
    assert source.exists() and not archive.exists()
    preview = run(False)
    assert source.exists() and not archive.exists()
    result = run(True)
    assert not source.exists() and result.errors == 0
    index = tasks / "old.artifacts.index"
    rows = json.loads(index.read_bytes())
    assert rows["renamed.png"]["git"] == ["fixture", git("rev-parse", "HEAD"), "image.png"]
    with zipfile.ZipFile(archive) as packed:
        assert len(packed.namelist()) == 3
        for key in ("a", "b"):
            data = packed.read(rows[key]["member"])
            assert data == b"unique" * 50000 and rows[key]["sha256"] == hashlib.sha256(data).hexdigest()
    assert preview.pack_bytes == result.pack_bytes == expected - (archive.stat().st_blocks + index.stat().st_blocks)*512
    assert all((tasks / f"{task}.artifacts/a").exists() for task in ("reader", "recent", "held", "open"))
    source.mkdir()
    (source / "renamed.png").write_bytes(b"published")
    (source / "a").write_bytes(data)
    (repo / "new").write_bytes(data)
    git("add", "new")
    git("-c", "user.name=fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "advance")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    retry = run(True)
    assert not source.exists() and json.loads(index.read_bytes()) == rows
    assert [e.state for e in retry.entries if e.name in (index.name, archive.name)] == ["held", "held"]


def test_interrupted_removal_never_replaces_full_archive_with_remainder(tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "recover", old=old)
    _seed_stats(tasks)
    folder = tasks / "recover.artifacts"
    folder.mkdir()
    for name in ("first", "last"):
        (folder / name).write_bytes(name.encode() * 20000)

    def run():
        retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True, settings={**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True})

    def interrupt(*args, **kwargs):
        (folder / "first").unlink()
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(retention, "_rmtree_fd", interrupt)
        run()
    archive = tasks / "recover.artifacts.zip"
    original = archive.read_bytes()
    archive.write_bytes(original[:10])
    run()
    assert (folder / "last").exists()
    archive.write_bytes(original)
    run()
    assert not folder.exists() and archive.read_bytes() == original


def test_swapped_archive_cannot_authorize_deletion(tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "swap", old=old)
    _seed_stats(tasks)
    folder = tasks / "swap.artifacts"
    folder.mkdir()
    (folder / "data").write_bytes(b"important")
    apply = retention._apply_family

    def swap(*args, **kwargs):
        (tasks / "swap.artifacts.zip").write_bytes(b"damaged")
        return apply(*args, **kwargs)

    monkeypatch.setattr(retention, "_apply_family", swap)
    settings = {**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True}
    result = retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True, settings=settings)
    assert (folder / "data").read_bytes() == b"important"
    assert result.errors and not result.packs
