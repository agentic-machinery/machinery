"""Exercise the installed audit delegator, including its stdin boundary."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_root
from tests.host_context.conftest import host_layout as host_layout


@pytest.fixture
def audit_wrapper(host_layout):
    root = Path(host_layout.data["repos"]["public"])
    hooks = root / ".githooks"
    shutil.copytree(Path(__file__).resolve().parents[2] / ".githooks", hooks)
    env = {**host_layout.env, "PATH": os.defpath, "LU_PYTHON": str(host_layout.python)}
    subprocess.run(
        ["bash", machinery_root() / "install_git_hooks.sh"],
        cwd=root, env=env, check=True, timeout=30, capture_output=True,
    )
    # Observe the two boundaries independently. Replace only the fixture's symlink.
    host_layout.python.unlink()
    host_layout.python.write_text("#!/bin/bash\necho launch >&2\necho 'worktree_root=$PWD'\n")
    host_layout.python.chmod(0o755)
    (hooks / "reference-transaction").write_text('#!/bin/bash\necho "$@"\ncat\n')

    def invoke(phase, payload):
        return subprocess.run(
            [root / ".git/hooks/reference-transaction", phase],
            cwd=root, env=env, input=payload, check=True, timeout=10, capture_output=True,
        )

    return invoke


def test_discarded_updates_never_start_python(audit_wrapper):
    for phase, payload in (
        ("prepared", b"a b HEAD\n"),
        ("aborted", b"a b refs/heads/main\n"),
        ("committed", b""),
        ("committed", b"a b refs/remotes/origin/HEAD\na b refs/tags/heads/main\n"),
        ("committed", b"a b refs/heads-old/main\0a b HEADx\0"),
        ("committed", b"a b HEAD extra\n"),
    ):
        result = audit_wrapper(phase, payload)
        assert (result.stderr, result.stdout) == (b"", b""), (phase, payload)


def test_late_audited_ref_keeps_entire_transaction_and_phase(audit_wrapper):
    for payload in (
        b"a b refs/tags/x\n" * 5000 + b"b c HEAD",
        b"a b refs/tags/x\0b c refs/heads/topic\0c d HEAD\0",
        b"a b refs/remotes/origin/main\n  b c  refs/heads/topic  \nc d refs/tags/y\n",
    ):
        result = audit_wrapper("committed", payload)
        assert result.stderr == b"launch\n"
        assert result.stdout == b"committed\n" + payload
