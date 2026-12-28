import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from lu_machinery.orchestration import deleted_files as deleted


def _process(root, pid, maps="1000-80001000 r--p 0 00:01 1 /private pack (deleted)\n"):
    proc = root / str(pid)
    (proc / "fd").mkdir(parents=True)
    (proc / "maps").write_text(maps)
    (proc / "stat").write_text(f"{pid} (git worker) S " + "0 " * 19)
    (proc / "environ").write_bytes(b"SECRET=private\0LEARN_UKRAINIAN_DISPATCH_TASK_ID=pack-task\0")
    (root / "uptime").write_text("3600 0")
    return proc


def test_mapped_only_holder_survives_denied_stat_without_private_text(tmp_path, monkeypatch):
    _process(tmp_path, 42)
    monkeypatch.setattr(Path, "stat", Mock(side_effect=PermissionError))
    text = deleted.scan(1, tmp_path)
    assert "PID 42" in text and "2.0 GiB" in text and "3600s" in text and "pack-task" in text
    assert "mapped" in text and "private" not in text and "unknown processes: 1" in text


def test_shared_inode_counts_once_across_processes_mappings_and_fds(tmp_path, monkeypatch):
    for pid in (42, 43):
        (_process(tmp_path, pid) / "fd/9").touch()
    monkeypatch.setattr(Path, "stat", lambda path: SimpleNamespace(st_dev=1, st_ino=1, st_nlink=0, st_blocks=4194304))
    text = deleted.scan(1, tmp_path)
    assert "2.0 GiB total" in text and "PID 42" in text and "PID 43" in text


def test_fd_holders_ranked_with_cutoff_and_limit(tmp_path, monkeypatch):
    def stat(path):
        pid = int(path.parent.parent.name)
        return SimpleNamespace(st_dev=1, st_ino=pid, st_nlink=0, st_blocks=pid * 1_000_000)

    monkeypatch.setattr(Path, "stat", stat)
    for pid in range(1, 6):
        (_process(tmp_path, pid, "") / "fd/9").touch()
        if pid == 2:
            assert "PID 1 " not in deleted.scan(1, tmp_path)
    assert [row.split()[2] for row in deleted.scan(1, tmp_path).splitlines()[1:]] == ["5", "4", "3"]


def test_timeout_leaves_alert_with_unknown_space(tmp_path, monkeypatch):
    run = Mock(side_effect=subprocess.TimeoutExpired("scanner", 18))
    monkeypatch.setattr(subprocess, "run", run)
    assert "unknown" in deleted.report(lambda: tmp_path) and 0 < run.call_args.kwargs["timeout"] < 20
