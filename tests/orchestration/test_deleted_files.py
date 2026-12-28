import subprocess
from pathlib import Path
from types import SimpleNamespace

from lu_machinery.orchestration import deleted_files


def _process(root, pid):
    proc = root / str(pid)
    (proc / "fd").mkdir(parents=True)
    (proc / "maps").write_text("1000-2000 r--p 0 08:01 1 /private pack (deleted)\n")
    (proc / "stat").write_text(f"{pid} (git worker) S " + "0 " * 18 + "0")
    (proc / "environ").write_bytes(b"SECRET=private\0LEARN_UKRAINIAN_DISPATCH_TASK_ID=pack-task\0")
    (root / "uptime").write_text("3600 0")
    return proc


def test_mapped_only_deleted_file_is_counted_without_private_text(tmp_path, monkeypatch):
    _process(tmp_path, 42)
    monkeypatch.setattr(Path, "stat", lambda path: SimpleNamespace(st_dev=1, st_ino=1, st_nlink=0, st_blocks=4194304))
    text = deleted_files.scan(1, tmp_path)
    assert "PID 42" in text and "2.0 GiB" in text and "3600s" in text and "pack-task" in text
    assert "private" not in text


def test_shared_inode_counts_once_across_processes_mappings_and_fds(tmp_path, monkeypatch):
    for pid in (42, 43):
        proc = _process(tmp_path, pid)
        (proc / "fd/9").touch()
    monkeypatch.setattr(Path, "stat", lambda path: SimpleNamespace(st_dev=1, st_ino=1, st_nlink=0, st_blocks=4194304))
    text = deleted_files.scan(1, tmp_path)
    assert "2.0 GiB total" in text and "PID 42" in text and "PID 43" in text


def test_unreadable_process_is_unknown(tmp_path):
    _process(tmp_path, 42).joinpath("maps").unlink()
    assert "unknown processes: 1" in deleted_files.scan(1, tmp_path)


def test_fd_holders_ranked_with_cutoff_and_limit(tmp_path, monkeypatch):
    def stat(path):
        pid = int(path.parent.parent.name)
        return SimpleNamespace(st_dev=1, st_ino=pid, st_nlink=0, st_blocks=pid * 1_000_000)

    monkeypatch.setattr(Path, "stat", stat)
    for pid in range(1, 6):
        proc = _process(tmp_path, pid)
        (proc / "maps").write_text("")
        (proc / "fd/9").touch()
        if pid == 2:
            assert "PID 1 " not in deleted_files.scan(1, tmp_path)
    text = deleted_files.scan(1, tmp_path)
    assert [row.split()[2] for row in text.splitlines()[1:]] == ["5", "4", "3"]


def test_timeout_leaves_alert_with_unknown_space(tmp_path, monkeypatch):
    def timeout(argv, *, timeout, **kwargs):
        assert 0 < timeout < 20
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert "unknown" in deleted_files.report(tmp_path)
