"""Integration checks against a real retention store and Git objects."""

import hashlib
import json
import subprocess
import zipfile
from datetime import timedelta
from random import Random

import pytest

from lu_machinery.api import page_history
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


def test_pack_preview_accounts_for_loose_media_and_verified_output(tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    noise = Random(7).randbytes(180_000)
    data = {"picture": ("photo.jpg", noise), "audio": ("voice.mp3", noise), "document": ("book.pdf", noise),
            "report": ("proof.json", b"x" * 200_000), "mixed": ("notes.txt", b"y" * 400_000)}
    before = {}
    for task, (name, payload) in data.items():
        _write_record(tasks, task, old=old)
        folder = tasks / f"{task}.artifacts"
        folder.mkdir()
        (folder / name).write_bytes(payload)
        if task == "mixed":
            (folder / "figure.png").write_bytes(noise)
        before[task] = sum(item.stat().st_blocks * 512 for item in (folder, *folder.iterdir()))
    _seed_stats(tasks)

    receipt = tmp_path / "receipt"
    assert retention.main(["--preview-packs", "--receipt", str(receipt), "--code-sha", "a" * 40]) == 0
    assert not list(tasks.glob("*.artifacts.*"))
    result = retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True,
                             settings={**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True})
    assert result.packs == 1 and not result.errors
    assert {path.stem for path in tasks.glob("*.artifacts")} == data.keys() - {"report"}
    assert (tasks / "mixed.artifacts/figure.png").read_bytes() == noise
    assert sorted(p.suffix for p in tasks.glob("*.artifacts.*")) == [".index", ".zip"]
    summary = json.loads(receipt.read_bytes())["packing"]
    after = sum(path.stat().st_blocks * 512 for path in tasks.glob("report.artifacts.*"))
    assert summary["low_savings_media_bytes"] == {"audio": len(noise), "image": 2 * len(noise), "pdf": len(noise)}
    assert summary["before_bytes"] == sum(before.values())
    assert summary["after_bytes"] == sum(before.values()) - before["report"] + after
    assert summary["loose_bytes"] == sum(before.values()) - before["report"]
    for task, kind in (("picture", "image"), ("audio", "audio"), ("document", "pdf")):
        row = summary["by_kind"][kind]
        assert row["tasks"] == 1 and row["loose_bytes"] == row["before_bytes"] == row["after_bytes"] == before[task]


@pytest.mark.parametrize("reader", ["history", "damaged_history", "prompt", "packet", "coordinator", "handover", "metrics", "evidence"])
def test_pack_preserves_loose_files_needed_by_old_readers(reader, tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    task = {"handover": "cto-finish-page", "metrics": "cto-install123b"}.get(reader, "source")
    file = {"evidence": "receipt.tar.gz", "metrics": "times.txt"}.get(reader, "order.md")
    role = {"orchestrator": {"stream": "epic:27"}} if reader == "coordinator" else {}
    _write_record(tasks, task, old=old, **role)
    folder = tasks / f"{task}.artifacts"
    folder.mkdir()
    content = b"## The page: a1/lesson-01\n" + b"proof" * 10000
    (folder / file).write_bytes(content)
    if reader in {"history", "damaged_history"}:
        page = "a1/lesson-01"
        history = page_history.read(tasks.parent, page)
        history["fleet_messages"] = [{"text": "open\nsource.artifacts/order.md"}]
        path = tasks.parent / page_history.DIR_NAME / (page + ".json")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(history) if reader == "history" else "{")
    elif reader in {"prompt", "packet"}:
        digest = hashlib.sha256(content).hexdigest()
        inputs = [{"path": "gone.md", "bytes": len(content), "sha256": digest}]
        _write_record(tasks, "reader", old=now, options={"inputs": json.dumps(inputs)}, write_boundary={"inputs": inputs})
        (tasks / "reader.prompt").write_text(digest if reader == "packet" else "use source.artifacts/order.md")
    _seed_stats(tasks)
    result = retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True,
                             settings={**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True})
    assert not result.packs and (folder / file).read_bytes() == content
    assert not list(tasks.glob("*.artifacts.*"))


def test_page_lookup_keeps_record_prompt_and_result_at_their_original_paths(tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "reader", old=old - timedelta(days=40))
    (tasks / "reader.prompt").write_text("assignment")
    (tasks / "reader.result").write_text("answer")
    page = "a1/lesson-01"
    history = page_history.read(tasks.parent, page)
    history["tasks"] = [{"task_id": "reader", "status": "done"}]
    _write_record(tasks, "cited", old=old - timedelta(days=40))
    (tasks / "cited.result").write_text("extra evidence")
    history["fleet_messages"] = [{"text": "another answer\tcited.result"}]
    path = tasks.parent / page_history.DIR_NAME / (page + ".json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(history))
    _seed_stats(tasks)
    retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True,
                    settings={**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True})
    assert (tasks / "cited.result").read_text() == "extra evidence"
    assert (tasks / "reader.json").exists()
    assert (tasks / "reader.prompt").read_text() == "assignment"
    assert (tasks / "reader.result").read_text() == "answer"


def test_damaged_pack_keeps_the_entire_loose_folder_even_during_test_cleanup(tmp_path, monkeypatch):
    tasks, _, _, _, now, old = _setup_store(tmp_path, monkeypatch)
    _write_record(tasks, "recover", old=old)
    _seed_stats(tasks)
    folder = tasks / "recover.artifacts"
    (folder / "node_modules").mkdir(parents=True)
    (folder / "node_modules/file").write_bytes(b"fixture")
    (folder / "proof").write_bytes(b"unique")
    (tasks / "recover.artifacts.zip").write_bytes(b"broken")
    result = retention.sweep(tasks, cutoff=now.timestamp()-604800, apply=True,
                             settings={**retention.load_config_data("task_log_retention.yaml"), "pack_artifacts": True})
    assert not result.packs and (folder / "proof").read_bytes() == b"unique"
    assert (folder / "node_modules/file").read_bytes() == b"fixture"
