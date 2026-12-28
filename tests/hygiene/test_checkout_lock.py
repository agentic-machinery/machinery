"""Checkout permission regressions. All operations target disposable Git copies."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile

import pytest

from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError, load_config
from lu_machinery.hygiene.checkout_lock import main


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, timeout=15).stdout


def checkout(root):
    root.mkdir()
    git(root, "init", "-qb", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    (root / "docs").mkdir()
    file = root / "docs/guide"
    for content in ("old", "new"):
        file.write_text(content + "\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", content)
    git(root, "branch", "older", "HEAD~1")
    git(root, "branch", "new-tip", "HEAD")
    return file


def test_mixed_runtime_exceptions_do_not_expose_policy_or_follow_release_links(tmp_path, capsys):
    root = tmp_path / "learn-ukrainian"
    doc = checkout(root)
    policy = root / ".agent/hooks/check"
    policy.parent.mkdir(parents=True)
    policy.touch(0o755)
    data = root / "data"
    data.mkdir()
    (data / "catalog").touch()
    git(root, "add", "data/catalog")
    for folder in (".worktrees", "logs", "site/.astro", "node_modules/.vitest-cache"):
        (root / folder).mkdir(parents=True)
    target = tmp_path / "release"
    target.mkdir()
    (root / ".venv").symlink_to(target)
    unknown = root / "unexpected.db"
    unknown.touch()
    assert main(["--dry-run", "lock", str(root)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["unknown_writer_paths"] == ["unexpected.db"] and report["changes"] > 0
    assert os.access(doc, os.W_OK) and os.access(root, os.W_OK)
    assert main(["lock", str(root)]) == 0
    try:
        for path in (root, doc, policy, policy.parent, unknown, data / "catalog"):
            assert not path.stat().st_mode & 0o222
        assert os.access(policy, os.X_OK)
        for folder in (".git", ".worktrees", ".agent", "data", "logs", "site/.astro", "node_modules/.vitest-cache"):
            (root / folder / "runtime").touch()
        assert os.access(target, os.W_OK)
    finally:
        assert main(["open", str(root)]) == 0
    assert os.access(root, os.W_OK) and os.access(doc, os.W_OK)


def test_failed_sync_release_and_rollback_relock_replacements_and_preserve_exit(tmp_path):
    root = tmp_path / "machinery"
    doc = checkout(root)
    git(root, "switch", "-qc", "incoming")
    doc.write_text("updated")
    git(root, "commit", "-qam", "update")
    git(root, "switch", "-q", "main")
    pointer = root / ".venv"
    pointer.symlink_to("old")
    assert main(["lock", str(root)]) == 0
    try:
        prefix = ["run", str(root), "--"]
        assert main([*prefix, "git", "-C", str(root), "merge", "--ff-only", "incoming"]) == 0
        assert doc.read_text() == "updated" and not os.access(doc, os.W_OK)
        for release in ("new", "old"):
            # Same atomic pointer replacement as release_switch_check._Host.move_pointer.
            code = """import sys
from pathlib import Path
root = Path(sys.argv[1])
temp = root / 'replacement'
temp.symlink_to(sys.argv[2])
temp.replace(root / '.venv')
(root / 'new-output').write_text(sys.argv[2])
sys.exit(23)
"""
            assert main([*prefix, sys.executable, "-c", code, str(root), release]) == 23
            assert os.readlink(pointer) == release
            assert (root / "new-output").read_text() == release
            for path in (root, root / "docs", doc, root / "new-output"):
                assert not os.access(path, os.W_OK)
        assert main([*prefix, str(tmp_path / "absent")]) != 0
        assert not os.access(root, os.W_OK)
    finally:
        assert main(["open", str(root)]) == 0


def test_hardlink_cannot_change_external_mode_and_partial_open_relocks(tmp_path):
    root = tmp_path / "machinery"
    doc = checkout(root)
    assert main(["lock", str(root)]) == 0
    outside = tmp_path / "outside"
    outside.touch(0o400)
    root.chmod(0o755)
    (root / "alias").hardlink_to(outside)
    root.chmod(0o555)
    marker = tmp_path / "ran"
    try:
        assert main(["run", str(root), "--", "touch", str(marker)]) != 0
        assert not marker.exists() and not os.access(outside, os.W_OK)
        assert not os.access(doc, os.W_OK) and not os.access(root, os.W_OK)
    finally:
        root.chmod(0o755)
        (root / "alias").unlink()
        assert main(["open", str(root)]) == 0


# Trial 2. Use real history even for reset, and inspect bytes because Git
# can move a ref despite being unable to replace the working file.
CASES = {
    "redirect-new": "echo x > new",
    "redirect-existing": "echo x > docs/guide",
    "tee": "echo x | tee docs/guide",
    "sed": "sed -i s/new/other/ docs/guide",
    "copy": "cp ../source docs/guide",
    "move": "mv ../source docs/guide",
    "unlink": "unlink docs/guide",
    "mkdir": "mkdir new",
    "script": '"$1" ../write.py',
    "replace": '''"$1" -c 'import os; os.replace("../source", "docs/guide")' ''',
    "relative": "cd docs && echo x > hidden",
    "awk": """awk 'BEGIN {print 1 > 0}'""",
    "apply": "git apply ../patch",
    "checkout": "git checkout older -- docs/guide",
    "switch": "git switch older",
    "reset": "git reset --hard HEAD~1",
    "stash": "git stash",
    "clean": "git clean -f -- leftover",
    "tar": "tar xf ../change.tar",
}


@pytest.mark.parametrize("case", CASES)
def test_locked_directories_prevent_indirect_replacement_even_when_git_returns_success(tmp_path, case):
    root = tmp_path / "machinery"
    doc = checkout(root)
    source = tmp_path / "source"
    source.write_text("other")
    (tmp_path / "write.py").write_text("open('docs/guide','w').write('other')")
    (tmp_path / "patch").write_bytes(git(root, "diff", "HEAD", "older"))
    with tarfile.open(tmp_path / "change.tar", "w") as archive:
        archive.add(source, arcname="docs/guide")
    (root / "leftover").touch()
    if case == "stash":
        doc.write_text("local")

    def snapshot():
        return {p.relative_to(root): p.read_bytes() if p.is_file() else None
                for p in root.rglob("*") if ".git" not in p.relative_to(root).parts}

    before = snapshot()
    args = ["sh", "-c", CASES[case], "trial", sys.executable]
    assert main(["lock", str(root)]) == 0
    try:
        result = subprocess.run(args, cwd=root, capture_output=True, timeout=15, check=False)
        assert snapshot() == before, result.stderr
    finally:
        assert main(["open", str(root)]) == 0
    # Positive control: the same invocation can actually change this fixture.
    if case in {"switch", "reset", "stash", "checkout"}:
        git(root, "symbolic-ref", "HEAD", "refs/heads/main")
        git(root, "reset", "--mixed", "new-tip")
    subprocess.run(args, cwd=root, check=True, capture_output=True, timeout=15)
    assert snapshot() != before


def test_root_database_blocks_lock_before_other_checkouts_change(tmp_path, capsys):
    root, infra = tmp_path / "machinery", tmp_path / "machinery-infra"
    checkout(root)
    checkout(infra)
    database = infra / ".ai-agent-bridge.sqlite3"
    database.touch()
    args = ["lock", str(root), str(infra)]
    assert main(["--dry-run", *args]) != 0
    assert database.name in [row[0] for row in json.loads(capsys.readouterr().out.splitlines()[-1])["errors"]]
    try:
        assert main(args) != 0
        assert os.access(root, os.W_OK) and os.access(database, os.W_OK)
    finally:
        assert main(["open", str(root), str(infra)]) == 0


def test_signal_during_maintenance_relocks_every_checkout_including_linked_binaries(tmp_path):
    roots = [tmp_path / "machinery", tmp_path / "kube-dojo"]
    for root in roots:
        doc = checkout(root)
        (root / "alias").hardlink_to(doc)
    names = list(map(str, roots))
    # Signal the wrapper only after the child has observed the writable window.
    code = """import os, signal, sys
for name in sys.argv[1:]:
    with open(name + '/alias', 'w') as stream:
        stream.write('installed')
os.kill(int(os.environ['WRAPPER_PID']), signal.SIGTERM)
"""
    start = """import os, sys
from lu_machinery.hygiene.checkout_lock import main
os.environ['WRAPPER_PID'] = str(os.getpid())
sys.exit(main())
"""
    command = [sys.executable, "-c", start, "run", *names, "--", sys.executable,
               "-c", code, *names]
    try:
        assert main(["lock", *names]) == 0
        result = subprocess.run(command, capture_output=True, timeout=15, check=False)
        assert result.returncode == 143, result.stderr
        for root in roots:
            assert (root / "docs/guide").read_text() == "installed"
            assert not os.access(root, os.W_OK) and not os.access(root / "alias", os.W_OK)
    finally:
        assert main(["open", *names]) == 0


def test_stalled_maintenance_cannot_hold_checkout_open_indefinitely(tmp_path, monkeypatch):
    root = tmp_path / "machinery"
    doc = checkout(root)
    overrides = tmp_path / "overrides"
    overrides.mkdir()
    (overrides / "checkout_lock.yaml").write_text("maintenance_s: 1\n")
    monkeypatch.setenv(CONFIG_DIR_ENV, str(overrides))
    child = """import signal, sys
signal.alarm(5)
with open(sys.argv[1], 'w') as stream:
    stream.write('partial')
signal.pause()
"""
    assert main(["lock", str(root)]) == 0
    try:
        assert main(["run", str(root), "--", sys.executable, "-c", child, str(doc)]) == 124
        assert doc.read_text() == "partial"
        assert not os.access(root, os.W_OK) and not os.access(doc, os.W_OK)
    finally:
        assert main(["open", str(root)]) == 0


def test_invalid_deadline_cannot_open_an_unbounded_write_window(tmp_path, monkeypatch):
    root = tmp_path / "machinery"
    doc = checkout(root)
    marker = tmp_path / "ran"
    assert main(["lock", str(root)]) == 0
    try:
        overrides = tmp_path / "overrides"
        overrides.mkdir()
        (overrides / "checkout_lock.yaml").write_text("maintenance_s: 0\n")
        with monkeypatch.context() as patch:
            patch.setenv(CONFIG_DIR_ENV, str(overrides))
            with pytest.raises(ConfigOverrideError):
                load_config("checkout_lock.yaml")
            assert main(["run", str(root), "--", "touch", str(marker)]) != 0
        assert not marker.exists() and not os.access(doc, os.W_OK)
    finally:
        assert main(["open", str(root)]) == 0
