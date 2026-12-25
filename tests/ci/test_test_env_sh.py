"""Behavior tests for scripts/ci/test_env.sh (#9450)."""

from __future__ import annotations

import os
import stat
import subprocess
import time
import venv
from hashlib import sha256
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = machinery_path('ci/test_env.sh')
def _seed(tmp_path: Path, tasks: dict[str, tuple[str | None, str]]) -> Path:
    """Create the state `start` leaves behind: tasks, logs and optional rc files."""
    env_dir = tmp_path / "test-env"
    env_dir.mkdir()
    (env_dir / "tasks").write_text("".join(f"{name}\n" for name in tasks))
    for name, (rc, log) in tasks.items():
        (env_dir / f"{name}.log").write_text(log)
        if rc is not None:
            (env_dir / f"{name}.rc").write_text(f"{rc}\n")
    return env_dir


def _wait(tmp_path: Path, limit: str | None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "RUNNER_TEMP": str(tmp_path)}
    env.pop("TEST_ENV_WAIT_TIMEOUT_S", None)
    if limit is not None:
        env["TEST_ENV_WAIT_TIMEOUT_S"] = limit
    return subprocess.run(
        ["bash", str(SCRIPT), "wait"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_missing_marker_fails_within_limit_and_names_task(tmp_path: Path) -> None:
    _seed(tmp_path, {"postgres": (None, "starting postgres\n")})
    started = time.monotonic()
    result = _wait(tmp_path, "2")
    elapsed = time.monotonic() - started
    assert result.returncode == 1
    assert elapsed < 10
    assert "::error::postgres setup did not finish within 2s" in result.stdout
    assert "starting postgres" in result.stdout


def test_empty_marker_is_not_finished_yet(tmp_path: Path) -> None:
    env_dir = _seed(tmp_path, {"postgres": (None, "pg log\n")})
    (env_dir / "postgres.rc").write_text("")
    result = _wait(tmp_path, "2")
    assert result.returncode == 1
    assert "exit )" not in result.stdout
    assert "::error::postgres setup did not finish within 2s" in result.stdout


def test_start_publishes_marker_atomically(tmp_path: Path) -> None:
    env = {**os.environ, "RUNNER_TEMP": str(tmp_path)}
    started = subprocess.run(
        ["bash", str(SCRIPT), "start", "bogus"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert started.returncode == 0
    result = _wait(tmp_path, "20")
    assert result.returncode == 1
    assert "::group::bogus setup (exit 2)" in result.stdout
    assert "unknown task: bogus" in result.stdout
    assert not (tmp_path / "test-env" / "bogus.rc.tmp").exists()


@pytest.mark.parametrize("parallel", ["works", "refused"])
def test_bytecode_task_compiles_packages_and_survives_a_broken_module(tmp_path: Path, parallel: str) -> None:
    """Defect class: tests recompile every import, or one uncompilable module of a dependency fails the shard.

    ``refused``: a sandbox where the parallel compiler cannot start, which then left every module uncompiled.
    """
    venv.EnvBuilder(with_pip=False, symlinks=True).create(tmp_path / "test-venv")
    python = tmp_path / "test-venv/bin/python"
    wrapper = python.with_name("real-python")
    python.rename(wrapper)
    # The real interpreter, except that the standard library it names is a small one.
    stdlib = tmp_path / "stdlib"
    packages = tmp_path / "packages"
    for root in (stdlib, packages):
        root.mkdir()
        (root / "good.py").write_text("VALUE = 1\n")
    (packages / "broken.py").write_text("def broken(:\n")
    refusal = 'case " $* " in *" -j 0 "*) exit 1;; esac\n' if parallel == "refused" else ""
    python.write_text(f'#!/bin/sh\nif [ "$2" = -c ]; then printf "%s\\n" "{stdlib}" "{packages}"; exit; fi\n'
                      f'{refusal}exec "{wrapper}" "$@"\n')
    python.chmod(0o755)
    subprocess.run(["bash", str(SCRIPT), "start", "bytecode"], env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
                   timeout=60, check=True)
    result = _wait(tmp_path, "50")
    assert result.returncode == 0, result.stdout
    assert "some modules have no bytecode" in result.stdout
    compiled = sorted(path.name.split(".")[0] for root in (stdlib, packages) for path in root.rglob("*.pyc"))
    assert compiled == ["good", "good"]


def test_marker_is_never_visible_while_its_write_is_in_flight(tmp_path: Path) -> None:
    """Stall the writer between creating the temp file and publishing it."""
    # `mv` is the publish step; a stand-in that sleeps first holds the writer in
    # the window where `.rc.tmp` exists but `.rc` must not.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    slow_mv = fake_bin / "mv"
    release = tmp_path / "release-mv"
    slow_mv.write_text(
        f'#!/bin/sh\nwhile [ ! -e "{release}" ]; do sleep 0.01; done\nexec /bin/mv "$@"\n'
    )
    slow_mv.chmod(slow_mv.stat().st_mode | stat.S_IXUSR)
    env = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
    }
    started = subprocess.run(
        ["bash", str(SCRIPT), "start", "bogus"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert started.returncode == 0
    env_dir = tmp_path / "test-env"
    marker, temp = env_dir / "bogus.rc", env_dir / "bogus.rc.tmp"
    deadline = time.monotonic() + 60
    while not temp.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    # The writer is now stalled in `mv`: nothing may be published yet.
    try:
        assert temp.exists(), "temp marker was never created"
        assert not marker.exists(), "marker visible before it was published"
    finally:
        release.touch()
    deadline = time.monotonic() + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert marker.read_text().strip() == "2"
    assert not temp.exists()


def test_finished_tasks_success_unchanged(tmp_path: Path) -> None:
    _seed(tmp_path, {"postgres": ("0", "pg ok\n"), "npm": ("0", "npm ok\n")})
    result = _wait(tmp_path, None)
    assert result.returncode == 0
    assert "::group::postgres setup (exit 0)\npg ok\n::endgroup::" in result.stdout
    assert "::group::npm setup (exit 0)\nnpm ok\n::endgroup::" in result.stdout
    assert "::error::" not in result.stdout


def test_finished_task_failure_unchanged(tmp_path: Path) -> None:
    _seed(tmp_path, {"postgres": ("0", "pg ok\n"), "npm": ("1", "npm boom\n")})
    result = _wait(tmp_path, None)
    assert result.returncode == 1
    assert "::group::npm setup (exit 1)\nnpm boom\n::endgroup::" in result.stdout
    assert "::error::npm setup failed (exit 1); see its log group above" in result.stdout
    assert "did not finish" not in result.stdout


def test_postgres_start_resolves_sibling_from_foreign_cwd(tmp_path: Path) -> None:
    """Installed shell resources must find siblings outside the caller's checkout."""
    resources = tmp_path / "installed resources"
    resources.mkdir()
    script = resources / "test_env.sh"
    script.write_bytes(SCRIPT.read_bytes())
    (resources / "start_postgres.sh").write_text('echo "sibling postgres started"\n')
    caller = tmp_path / "product"
    caller.mkdir()
    env = {**os.environ, "RUNNER_TEMP": str(tmp_path)}
    started = subprocess.run(
        ["bash", str(script), "start", "postgres"], cwd=caller, env=env,
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert started.returncode == 0
    result = subprocess.run(
        ["bash", str(script), "wait"], cwd=caller, env=env,
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "sibling postgres started" in result.stdout


_SNAPSHOT_ORIGIN = "https://snapshot.ubuntu.com/ubuntu/20250101T000000Z"
_SECURITY_ORIGIN = "https://security.ubuntu.com/ubuntu"
_DEB_NAME = "bubblewrap_9.9.9-1_amd64.deb"


def _prepare(
    tmp_path: Path, *, snapshot_503: bool = False, digest: str, cache_hit: bool = False,
) -> subprocess.CompletedProcess[str]:
    setup = machinery_path("ci/setup_bubblewrap.sh").read_text()
    # Evaluate the two archive functions only. The setup script never runs.
    start = setup.index("download_bubblewrap() {")
    end = setup.index("\n}\n", setup.index("prepare_bubblewrap_package() {")) + len("\n}\n")
    functions = setup[start:end]
    return subprocess.run(
        [
            "bash", "-c",
            "set -euo pipefail\n"
            'curl() {\n'
            '  local destination="${@: -2:1}" url="${@: -1}"\n'
            '  printf "%s\\n" "$url"\n'
            '  if [[ "$snapshot_503" == yes && "$url" == "$snapshot/"* ]]; then\n'
            '    printf "partial download" > "$destination"\n'
            '    echo "curl: (22) The requested URL returned error: 503" >&2\n'
            '    return 22\n'
            '  fi\n'
            '  printf "fixture .deb bytes" > "$destination"\n'
            '}\n'
            'timeout() {\n'
            '  [[ "$1 $2" == "--kill-after=1 14" ]] || return 99\n'
            '  shift 2\n'
            '  [[ " $* " == *" --max-time 5 --retry 2 "* ]] || return 99\n'
            '  "$@"\n'
            '}\n'
            'snapshot="$1"\n'
            'snapshot_503="$2"\n'
            + functions + 'prepare_bubblewrap_package "$snapshot" "$3" "$4" "$5"\n',
            "_", _SNAPSHOT_ORIGIN, "yes" if snapshot_503 else "no",
            str(tmp_path / "archive.deb"), _DEB_NAME, digest,
        ],
        env={**os.environ, "BUBBLEWRAP_CACHE_HIT": "true" if cache_hit else ""},
        capture_output=True, text=True, timeout=10, check=False,
    )


def test_bubblewrap_cache_hit_verifies_without_downloading(tmp_path: Path) -> None:
    """A cache hit must use and verify the existing archive without contacting either mirror."""
    archive = tmp_path / "archive.deb"
    archive.write_bytes(b"fixture .deb bytes")
    result = _prepare(tmp_path, cache_hit=True, digest=sha256(archive.read_bytes()).hexdigest())
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [f"Verified cached bubblewrap package {_DEB_NAME}"]
    assert result.stderr == ""
    assert archive.read_bytes() == b"fixture .deb bytes"


def test_bubblewrap_cache_hit_rejects_missing_corrupt_or_linked_archive(tmp_path: Path) -> None:
    """A cache hit with missing or untrusted bytes must fail without network access."""
    archive = tmp_path / "archive.deb"
    digest = sha256(b"fixture .deb bytes").hexdigest()

    missing = _prepare(tmp_path, cache_hit=True, digest=digest)
    assert missing.returncode == 1, missing.stdout + missing.stderr
    assert missing.stdout == ""
    assert "reported a hit without the pinned archive" in missing.stderr
    assert not archive.exists()

    archive.write_bytes(b"unexpected archive bytes")
    corrupt = _prepare(tmp_path, cache_hit=True, digest=digest)
    assert corrupt.returncode == 1, corrupt.stdout + corrupt.stderr
    assert corrupt.stdout == ""
    assert "pinned SHA-256" in corrupt.stderr
    assert archive.read_bytes() == b"unexpected archive bytes"

    archive.unlink()
    target = tmp_path / "other.deb"
    target.write_bytes(b"fixture .deb bytes")
    archive.symlink_to(target)
    linked = _prepare(tmp_path, cache_hit=True, digest=digest)
    assert linked.returncode == 1, linked.stdout + linked.stderr
    assert linked.stdout == ""
    assert "not a regular file" in linked.stderr
    assert archive.is_symlink()


def test_bubblewrap_installs_executable_from_verified_archive() -> None:
    """The CI install must not fetch package indexes or resolve other packages."""
    setup = machinery_path("ci/setup_bubblewrap.sh").read_text()
    prepare = 'prepare_bubblewrap_package "$snapshot_url" "$archive" "$deb" "$digest"'
    extract = 'dpkg-deb --fsys-tarfile "$archive" | tar -xOf - -- ./usr/bin/bwrap'
    install = 'sudo install -o root -g root -m 0755 -- "$scratch/bwrap" /usr/local/bin/bwrap'
    assert setup.index(prepare) < setup.index(extract) < setup.index(install)
    assert "profile v4_ci_bwrap /usr/local/bin/bwrap flags=(default_allow)" in setup
    assert "apt-get" not in setup
    assert "dpkg --install" not in setup


def test_bubblewrap_snapshot_503_falls_back_to_official_security_pool(tmp_path: Path) -> None:
    """A failed snapshot transfer must not leave CI dependent on that origin."""
    result = _prepare(tmp_path, snapshot_503=True, digest=sha256(b"fixture .deb bytes").hexdigest())
    assert result.returncode == 0, result.stdout + result.stderr
    assert "503" in result.stderr
    assert result.stdout.splitlines() == [
        f"{_SNAPSHOT_ORIGIN}/pool/main/b/bubblewrap/{_DEB_NAME}",
        f"{_SECURITY_ORIGIN}/pool/main/b/bubblewrap/{_DEB_NAME}",
        f"Verified downloaded bubblewrap package {_DEB_NAME}",
    ]
    assert (tmp_path / "archive.deb").read_bytes() == b"fixture .deb bytes"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["archive.deb"]


def test_bubblewrap_hash_mismatch_fails_closed_at_either_source(tmp_path: Path) -> None:
    """An HTTP success must never authorize mismatched bytes or a retry after an integrity failure."""
    for snapshot_503, origins in ((False, (_SNAPSHOT_ORIGIN,)), (True, (_SNAPSHOT_ORIGIN, _SECURITY_ORIGIN))):
        result = _prepare(tmp_path, snapshot_503=snapshot_503, digest="0" * 64)
        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stdout.splitlines() == [f"{origin}/pool/main/b/bubblewrap/{_DEB_NAME}" for origin in origins]
        assert f"::error::SHA-256 verification failed for {_DEB_NAME} from {origins[-1]}" in result.stderr
        assert list(tmp_path.iterdir()) == []
