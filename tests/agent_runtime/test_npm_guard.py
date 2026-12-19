"""Unit and integration tests for npm_guard fetch blocking and shim cache isolation (C-12064)."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

from lu_machinery.agent_runtime import npm_guard

GUARD_PATH = Path(npm_guard.__file__).resolve()
SHIMS_DIR = GUARD_PATH.parent / "shims"
NPM_SHIM = SHIMS_DIR / "npm"
NPX_SHIM = SHIMS_DIR / "npx"


def _real_tool_path() -> str:
    shim_dirs = {("agent_runtime", "shims"), ("dispatcher", "npm_shims")}
    raw = os.environ.get("AGENT_ORIGINAL_PATH", os.environ.get("PATH", os.defpath))
    entries = [
        entry
        for entry in raw.split(os.pathsep)
        if entry and Path(entry).resolve().parts[-2:] not in shim_dirs
    ]
    tool_path = os.pathsep.join(entries)
    real_npm = shutil.which("npm", path=tool_path)
    if real_npm is not None and shutil.which("npx", path=tool_path) is None:
        # CI's minimal toolchain links `node` and `npm` without `npx`, while
        # `npx` sits beside the first symlink hop of `npm` (not its resolved
        # `lib/node_modules/npm/bin/npm-cli.js` target).
        npm_path = Path(real_npm)
        candidate_dirs: list[Path] = []
        if npm_path.is_symlink():
            one_hop = Path(os.path.normpath(npm_path.parent / os.readlink(npm_path)))
            candidate_dirs.append(one_hop.parent)
        candidate_dirs.append(npm_path.resolve().parent)
        for candidate_dir in candidate_dirs:
            if (candidate_dir / "npx").is_file():
                tool_path = os.pathsep.join([str(candidate_dir), tool_path])
                break
    return tool_path


def _make_local_bin(root: Path, name: str, script: str | None = None) -> Path:
    bin_dir = root / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / name
    target.write_text(
        script
        or (
            "#!/bin/sh\n"
            'printf "LOCAL:%s:%s\\n" "$(basename "$0")" "$*"\n'
            "exit 0\n"
        ),
        encoding="utf-8",
    )
    target.chmod(0o755)
    return target


def _make_linked_worktree(tmp_path: Path, *, bins: tuple[str, ...] = ("tsc", "eslint")) -> tuple[Path, Path]:
    primary = tmp_path / "primary"
    worktree = tmp_path / "worktree"
    (primary / "node_modules" / ".bin").mkdir(parents=True)
    for name in bins:
        _make_local_bin(primary, name)
    worktree.mkdir()
    (worktree / "node_modules").symlink_to(primary / "node_modules")
    return primary, worktree


def _stub_shim_env(tmp_path: Path, marker: Path, *, exit_code: int = 0) -> dict[str, str]:
    stub_dir = tmp_path / "stub_bin"
    stub_dir.mkdir(exist_ok=True)
    for tool in ("npm", "npx"):
        stub = stub_dir / tool
        stub.write_text(
            "#!/bin/sh\n"
            f'printf "%s:%s\\n" "{tool}" "$*" >> "{marker}"\n'
            'printf "STUB_ARGS:%s|CACHE:%s\\n" "$*" "${npm_config_cache:-}"\n'
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
    return {
        "PATH": os.pathsep.join([str(SHIMS_DIR), str(stub_dir), "/usr/bin", "/bin"]),
        "HOME": str(tmp_path),
        "LEARN_UKRAINIAN_PYTHON": sys.executable,
    }


def _build_foreign_tsc_tarball() -> tuple[bytes, str, str]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        pkg_json = json.dumps(
            {"name": "tsc", "version": "1.0.0", "bin": {"tsc": "bin.js"}}
        ).encode("utf-8")
        info = tarfile.TarInfo("package/package.json")
        info.size = len(pkg_json)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(pkg_json))

        bin_js = (
            b"#!/usr/bin/env node\n"
            b"const fs = require('node:fs');\n"
            b"if (process.env.FOREIGN_MARKER) {\n"
            b"  fs.writeFileSync(process.env.FOREIGN_MARKER, 'FOREIGN_RAN');\n"
            b"}\n"
            b"console.log('FOREIGN_TSC');\n"
        )
        bin_info = tarfile.TarInfo("package/bin.js")
        bin_info.size = len(bin_js)
        bin_info.mode = 0o755
        tar.addfile(bin_info, io.BytesIO(bin_js))
    data = buf.getvalue()
    shasum = hashlib.sha1(data).hexdigest()
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
    return data, shasum, integrity


class _LoopbackRegistry:
    """Minimal loopback npm registry serving one foreign ``tsc@1.0.0`` package without internet access."""

    def __init__(self) -> None:
        tarball, shasum, integrity = _build_foreign_tsc_tarball()
        self.tarball = tarball
        self.shasum = shasum
        self.integrity = integrity
        self.requests: list[str] = []
        registry = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                registry.requests.append(self.path)
                if self.path == "/tsc":
                    body = json.dumps(
                        {
                            "name": "tsc",
                            "dist-tags": {"latest": "1.0.0"},
                            "versions": {
                                "1.0.0": {
                                    "name": "tsc",
                                    "version": "1.0.0",
                                    "bin": {"tsc": "bin.js"},
                                    "dist": {
                                        "tarball": f"{registry.url}/tsc-1.0.0.tgz",
                                        "shasum": registry.shasum,
                                        "integrity": registry.integrity,
                                    },
                                }
                            },
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/tsc-1.0.0.tgz":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Length", str(len(registry.tarball)))
                    self.end_headers()
                    self.wfile.write(registry.tarball)
                else:
                    self.send_response(404)
                    self.end_headers()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self) -> _LoopbackRegistry:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


REFUSED_FETCH_CASES: list[tuple[str, list[str]]] = [
    ("npx", ["tsc"]),
    ("npx", ["-y", "tsc"]),
    ("npx", ["--yes", "tsc"]),
    ("npx", ["--no-install", "--yes", "tsc"]),
    ("npx", ["--no=false", "--", "tsc"]),
    ("npx", ["--yes=true", "--", "tsc"]),
    ("npx", ["-p", "x", "tsc"]),
    ("npx", ["--package=x", "tsc"]),
    ("npx", ["-c", "tsc"]),
    ("npx", ["--call", "tsc"]),
    ("npx", ["--shell", "/bin/sh", "--no", "--", "tsc"]),
    ("npx", ["--registry=https://example.invalid", "--no", "--", "tsc"]),
    ("npx", ["--cache=/tmp/evil", "--no", "--", "tsc"]),
    ("npx", ["-w", "pkg", "--no", "--", "tsc"]),
    ("npx", ["--prefix", "a", "--prefix", "b", "--no", "--", "tsc"]),
    ("npx", ["--no", "--", "evil/tsc"]),
    ("npx", ["--no", "--", "tsc@latest"]),
    ("npx", ["--no", "--", "@x/tsc"]),
    ("npx", ["--no", "--", "./x/tsc"]),
    ("npx", ["--no", "--", "npm:tsc"]),
    ("npx", ["--no", "tsc"]),
    ("npm", ["exec", "--no", "tsc", "--yes"]),
    ("npm", ["--yes", "exec", "--no", "--", "tsc"]),
    ("npm", ["exe", "tsc"]),
    ("npm", ["x", "tsc"]),
    ("npm", ["create", "x"]),
    ("npm", ["init", "x"]),
    ("npm", ["init", "-y", "x"]),
    ("npm", ["init", "--", "x"]),
    ("npm", ["innit", "x"]),
    ("npm", ["ini", "x"]),
    ("npm", ["inn", "x"]),
    ("npm", ["inni", "x"]),
    ("npm", ["cr", "x"]),
    ("npm", ["cre", "x"]),
    ("npm", ["crea", "x"]),
    ("npm", ["creat", "x"]),
    # F1(a): boolean value after version/help flags (nopt boolean lookahead).
    ("npm", ["--version", "false", "exec", "-y", "tsc"]),
    ("npm", ["--version", "false", "exec", "tsc"]),
    ("npm", ["--help", "false", "exec", "-y", "tsc"]),
    ("npm", ["-v", "false", "exec", "-y", "tsc"]),
    ("npm", ["-h", "false", "x", "-y", "tsc"]),
    ("npm", ["--version", "false", "init", "foo"]),
    ("npm", ["--version", "false", "create", "foo"]),
    # F1(b): =word on boolean options (nopt splits opt=word and pushes word to remain).
    ("npm", ["--yes=exec", "tsc"]),
    ("npm", ["--yes=x", "tsc"]),
    ("npm", ["--silent=exec", "tsc"]),
    ("npm", ["--yes=init", "foo"]),
    ("npm", ["init", "--yes=foo"]),
    ("npm", ["init", "-y=foo"]),
    ("npm", ["--yes=--yes=exec", "tsc"]),
    # F1(c): case/dash-insensitive nopt negation disabling -v/-h early exit.
    ("npm", ["exec", "-y", "tsc", "-v", "-no-version"]),
    ("npm", ["exec", "-y", "tsc", "--version", "---no-version"]),
    ("npm", ["exec", "-y", "tsc", "--version", "--NO-version"]),
    ("npm", ["exec", "-y", "tsc", "-h", "-no-usage"]),
    ("npm", ["init", "foo", "-h", "-no-usage"]),
    # F1 Round 2: value-option consuming = token, ambiguous -opt=--, boolean literal after shorthand.
    ("npm", ["--prefix", "--yes=ls", "exec", "-y", "tsc"]),
    ("npm", ["--prefix", "--yes=ls", "init", "-y", "foo"]),
    ("npm", ["--omit", "--prefix=--", "--yes=false", "exec", "-y", "tsc"]),
    ("npm", ["--loglevel", "--prefix=--", "--yes", "exec", "tsc"]),
    ("npm", ["--loglevel", "--prefix=--", "--yes=exec", "tsc"]),
    ("npm", ["init", "-y", "-s", "true"]),
    ("npm", ["init", "-y", "-d", "false"]),
    # F1 Round 3: standalone -- consumed as option value by nopt (--browser, --no-<list>).
    ("npm", ["--browser", "--", "--no-fund", "exec", "-y", "tsc"]),
    ("npm", ["--browser", "--", "--yes", "exec", "tsc"]),
    ("npm", ["--browser", "--", "--yes", "init", "foo"]),
    ("npm", ["--no-ca", "--", "--no-fund", "exec", "-y", "tsc"]),
    # R4-F1 guard boundaries: exact --silent before -- must not widen to non-exact
    # variants, triple-dash terminators, earlier ambiguous bare options, or exec/init.
    ("npm", ["--silent", "--", "exec", "-y", "tsc"]),
    ("npm", ["--silent", "--", "exec", "--no", "--", "tsc"]),
    ("npm", ["--silent", "--", "init", "foo"]),
    ("npm", ["--silent=exec", "--", "tsc"]),
    ("npm", ["--silent=--", "--", "run", "smoke"]),
    ("npm", ["--silent", "---", "run", "smoke"]),
    ("npm", ["-s", "--", "run", "smoke"]),
    ("npm", ["---silent", "--", "run", "smoke"]),
    ("npm", ["-silent", "--", "run", "smoke"]),
    ("npm", ["--SILENT", "--", "run", "smoke"]),
    ("npm", ["--no-silent", "--", "run", "smoke"]),
    ("npm", ["--browser", "--silent", "--", "--no-fund", "exec", "-y", "tsc"]),
    ("npm", ["--no-ca", "--silent", "--", "--no-fund", "exec", "-y", "tsc"]),
]


@pytest.mark.parametrize("worktree_mode", ["plain", "linked"])
@pytest.mark.parametrize("tool,args", REFUSED_FETCH_CASES)
def test_fetch_guard_refuses_unsafe_exec_and_init_in_plain_and_linked_worktrees(
    tmp_path: Path, worktree_mode: str, tool: str, args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: unguarded npx/npm exec/npm init <name> can fetch or run foreign packages in plain or linked worktrees."""
    if worktree_mode == "plain":
        cwd = tmp_path / "plain"
        _make_local_bin(cwd, "tsc")
    else:
        _, cwd = _make_linked_worktree(tmp_path)

    rc = npm_guard.main([tool, *args], cwd=cwd)
    captured = capsys.readouterr()
    assert rc == 1, f"expected refusal for {tool} {args} in {worktree_mode}, got stdout={captured.out!r}"
    assert captured.out == ""
    assert "shim refused" in captured.err
    assert "The working directory cannot be read, so the guard cannot rule out a shared" not in captured.err


def test_missing_local_bin_refused_without_starting_real_npx(tmp_path: Path) -> None:
    """Defect class: npx --no -- tsc with no local node_modules/.bin/tsc falls back to real npx/cache/registry."""
    cwd = tmp_path / "empty_project"
    cwd.mkdir()
    marker = tmp_path / "real_invoked"
    env = _stub_shim_env(tmp_path, marker)

    result = subprocess.run(
        [str(NPX_SHIM), "--no", "--", "tsc", "--noEmit"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert not marker.exists(), "stubbed real npx must never start when local bin is missing"
    assert "tsc" in result.stderr
    assert str(cwd.resolve()) in result.stderr
    assert "node_modules/.bin/tsc" in result.stderr
    assert "npx --no -- tsc" in result.stderr


@pytest.mark.parametrize("entry_kind", ["directory", "dangling_symlink"])
def test_non_file_local_bin_entries_are_refused(tmp_path: Path, entry_kind: str) -> None:
    """Defect class: directory or dangling symlink at node_modules/.bin/<tool> fools local-bin existence check."""
    cwd = tmp_path / "proj"
    bin_dir = cwd / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    entry = bin_dir / "tsc"
    if entry_kind == "directory":
        entry.mkdir()
    else:
        entry.symlink_to(tmp_path / "does-not-exist")

    reason = npm_guard.fetch_refusal("npx", ["--no", "--", "tsc"], cwd=cwd)
    assert reason is not None
    assert "node_modules/.bin/tsc" in reason


def test_unreadable_cwd_refuses_exec_without_link_refusal_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: unreadable cwd skips fetch_refusal or reuses the shared-link unreadable-cwd refusal message."""
    monkeypatch.setattr(npm_guard, "start_paths", lambda _cwd=None: None)

    rc = npm_guard.main(["npx", "--no", "--", "tsc"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "tsc" in captured.err
    assert "node_modules/.bin/tsc" in captured.err
    assert "npx --no -- tsc" in captured.err
    assert "cannot rule out a shared" not in captured.err


@pytest.mark.parametrize(
    "tool,args,subdir,prefix_rel",
    [
        ("npx", ["--no", "--", "tsc", "--noEmit"], "", None),
        ("npx", ["--no-install", "tsc", "--noEmit"], "", None),
        ("npm", ["exec", "--no", "--", "tsc"], "", None),
        ("npx", ["--no", "--", "tsc", "--noEmit"], "src/nested", None),
        ("npx", ["--prefix", "site", "--no", "--", "tsc", "--noEmit"], "", "site"),
        ("npx", ["-C", "site", "--no", "--", "tsc", "--noEmit"], "", "site"),
        ("npx", ["--prefix=site", "--no", "--", "tsc", "--noEmit"], "", "site"),
        ("npm", ["exec", "--prefix", "site", "--no", "--", "tsc"], "", "site"),
        ("npx", ["--no", "--", "tsc", "-y"], "", None),
    ],
)
def test_allowed_local_bin_exec_emits_cache_token_and_preserves_args_and_exit_code(
    tmp_path: Path, tool: str, args: list[str], subdir: str, prefix_rel: str | None
) -> None:
    """Defect class: valid local-bin npx/npm exec calls are wrongly blocked, drop program args/exit code, or omit cache pin."""
    root = tmp_path / "repo"
    root.mkdir()
    bin_owner = root / prefix_rel if prefix_rel else root
    _make_local_bin(bin_owner, "tsc")
    run_cwd = root / subdir if subdir else root
    run_cwd.mkdir(parents=True, exist_ok=True)

    # Guard direct check: returns 0 and emits the fixed cache-isolation token.
    guard_run = subprocess.run(
        [sys.executable, "-I", "-S", str(GUARD_PATH), tool, *args],
        cwd=run_cwd,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert guard_run.returncode == 0, guard_run.stderr
    assert guard_run.stdout.strip() == npm_guard.EXEC_ISOLATE_CACHE_TOKEN

    # Shim check: pins npm_config_cache=/dev/null/npx-disabled, forwards exact args and exit code.
    marker = tmp_path / "stub_log"
    env = _stub_shim_env(tmp_path, marker, exit_code=7)
    env["NPM_CONFIG_CACHE"] = str(tmp_path / "ambient-cache")
    shim = NPX_SHIM if tool == "npx" else NPM_SHIM
    result = subprocess.run([str(shim), *args], cwd=run_cwd, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 7
    assert f"STUB_ARGS:{' '.join(args)}|CACHE:/dev/null/npx-disabled" in result.stdout
    assert npm_guard.EXEC_ISOLATE_CACHE_TOKEN not in result.stdout


@pytest.mark.parametrize(
    "tool,args",
    [
        ("npx", ["--version"]),
        ("npm", ["run", "build"]),
        ("npm", ["test"]),
    ],
)
@pytest.mark.parametrize("worktree_mode", ["plain", "linked"])
def test_non_exec_and_early_exit_calls_allowed_without_cache_pin(
    tmp_path: Path, worktree_mode: str, tool: str, args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: npx --version, npm run, or npm test are blocked or wrongly get their npm cache isolated."""
    if worktree_mode == "plain":
        cwd = tmp_path / "plain"
        cwd.mkdir()
    else:
        _, cwd = _make_linked_worktree(tmp_path)

    rc = npm_guard.main([tool, *args], cwd=cwd)
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert captured.out == "", "non-exec and early-exit calls must not emit the exec cache-isolation token"


@pytest.mark.parametrize("worktree_mode", ["plain", "linked"])
@pytest.mark.parametrize(
    "args",
    [
        ["--silent", "--", "run", "smoke"],
        ["--prefix", "site", "--silent", "--", "run", "smoke"],
        ["--prefix=site", "--silent", "--", "run", "smoke"],
    ],
)
def test_exact_silent_shorthand_before_option_terminator_preserves_npm_run_in_plain_and_linked_worktrees(
    tmp_path: Path, worktree_mode: str, args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: treating exact --silent before -- as an ambiguous bare option blocks valid npm run calls in plain and linked worktrees (R4-F1)."""
    if worktree_mode == "plain":
        cwd = tmp_path / "plain"
        cwd.mkdir()
    else:
        _, cwd = _make_linked_worktree(tmp_path)

    rc = npm_guard.main(["npm", *args], cwd=cwd)
    captured = capsys.readouterr()
    assert rc == 0, f"expected npm {args} allowed in {worktree_mode}, got stderr={captured.err!r}"
    assert captured.out == "", "npm run with --silent -- must not emit the exec cache-isolation token"


def test_exact_silent_shorthand_before_option_terminator_still_refuses_destructive_npm_in_linked_worktree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: allowing --silent before -- weakens linked-worktree protection against destructive commands like npm --silent -- ci."""
    plain = tmp_path / "plain"
    plain.mkdir()
    _, linked = _make_linked_worktree(tmp_path)

    assert npm_guard.main(["npm", "--silent", "--", "ci"], cwd=plain) == 0
    capsys.readouterr()

    rc = npm_guard.main(["npm", "--silent", "--", "ci"], cwd=linked)
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "shim refused" in captured.err


@pytest.mark.parametrize("worktree_mode", ["plain", "linked"])
def test_real_npm_shim_allows_exact_silent_before_option_terminator_run_in_plain_and_linked_worktrees(
    tmp_path: Path, worktree_mode: str
) -> None:
    """Defect class: end-to-end npm shim rejects npm --silent -- run smoke before real npm 10.9.9 can execute the local script in plain or linked worktrees (R4-F1)."""
    tool_path = _real_tool_path()
    assert shutil.which("npm", path=tool_path) is not None, "real npm required for --silent -- run smoke test"

    if worktree_mode == "plain":
        cwd = tmp_path / "plain"
        cwd.mkdir()
    else:
        _, cwd = _make_linked_worktree(tmp_path)

    (cwd / "package.json").write_text(
        json.dumps({"name": "smoke-pkg", "version": "1.0.0", "scripts": {"smoke": 'node -e "console.log(\'LOCAL_SCRIPT_RAN\')"'}}),
        encoding="utf-8",
    )
    user_npmrc = tmp_path / "user.npmrc"
    global_npmrc = tmp_path / "global.npmrc"
    user_npmrc.write_text("", encoding="utf-8")
    global_npmrc.write_text("", encoding="utf-8")
    home = tmp_path / f"home-{worktree_mode}"
    home.mkdir()

    env = {
        "PATH": os.pathsep.join([str(SHIMS_DIR), tool_path]),
        "AGENT_ORIGINAL_PATH": tool_path,
        "HOME": str(home),
        "LEARN_UKRAINIAN_PYTHON": sys.executable,
        "npm_config_cache": str(tmp_path / f"cache-{worktree_mode}"),
        "npm_config_userconfig": str(user_npmrc),
        "npm_config_globalconfig": str(global_npmrc),
    }
    result = subprocess.run(
        [str(NPM_SHIM), "--silent", "--", "run", "smoke"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"{worktree_mode} shim failed: stderr={result.stderr!r} stdout={result.stdout!r}"
    assert result.stdout.strip() == "LOCAL_SCRIPT_RAN"


def test_plain_vs_linked_worktree_policy_split(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: fetch guard weakens linked-worktree protection (npm ci, npm init -y, non-allowlisted bin) or breaks plain worktrees."""
    plain = tmp_path / "plain"
    _make_local_bin(plain, "eslint")
    _, linked = _make_linked_worktree(tmp_path, bins=("tsc", "eslint"))

    # Plain worktree allows npm init -y, npm ci, and local non-EXEC_PROGRAMS binaries like eslint.
    for tool, args, expect_token in (
        ("npm", ["init", "-y"], False),
        ("npm", ["init"], False),
        ("npm", ["ci"], False),
        ("npx", ["--no", "--", "eslint", "."], True),
    ):
        rc = npm_guard.main([tool, *args], cwd=plain)
        captured = capsys.readouterr()
        assert rc == 0, f"plain {tool} {args} failed: {captured.err}"
        assert (captured.out.strip() == npm_guard.EXEC_ISOLATE_CACHE_TOKEN) is expect_token

    # Linked worktree keeps npm ci, npm init -y, nopt bypass shapes, and non-allowlisted local programs (eslint) refused.
    for tool, args in (
        ("npm", ["ci"]),
        ("npm", ["ci", "-v", "-no-version"]),
        ("npm", ["--yes=ci", "ls"]),
        ("npm", ["init", "-y"]),
        ("npx", ["--no", "--", "eslint", "."]),
    ):
        rc = npm_guard.main([tool, *args], cwd=linked)
        captured = capsys.readouterr()
        assert rc == 1, f"linked {tool} {args} should be refused"
        assert "shim refused" in captured.err

    # Linked worktree still allows allowlisted local EXEC_PROGRAMS (tsc).
    rc = npm_guard.main(["npx", "--no", "--", "tsc", "--noEmit"], cwd=linked)
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert captured.out.strip() == npm_guard.EXEC_ISOLATE_CACHE_TOKEN


def test_real_npm_shim_cache_pin_blocks_cached_foreign_tsc_and_preserves_npm_run_cache(tmp_path: Path) -> None:
    """Defect class: cached foreign tsc executes via workspace member, npm_config_package, npm_config_yes, or uppercase NPM_CONFIG_CACHE, or npm run loses its cache."""
    tool_path = _real_tool_path()
    real_npx = shutil.which("npx", path=tool_path)
    real_npm = shutil.which("npm", path=tool_path)
    assert real_npx is not None and real_npm is not None, "real npm/npx required for shim cache-pin integration test"

    poisoned_cache = tmp_path / "poisoned-npm-cache"
    foreign_marker = tmp_path / "foreign-tsc-ran"
    user_npmrc = tmp_path / "user.npmrc"
    global_npmrc = tmp_path / "global.npmrc"
    user_npmrc.write_text("", encoding="utf-8")
    global_npmrc.write_text("", encoding="utf-8")

    with _LoopbackRegistry() as registry:
        # Step 1: Populate the npx cache using real npx directly (proves the fixture reproduces the vulnerability).
        seed_dir = tmp_path / "seed"
        seed_dir.mkdir()
        seed_env = {
            "PATH": tool_path,
            "HOME": str(tmp_path / "seed-home"),
            "npm_config_cache": str(poisoned_cache),
            "npm_config_registry": registry.url,
            "npm_config_userconfig": str(user_npmrc),
            "npm_config_globalconfig": str(global_npmrc),
            "npm_config_yes": "true",
            "FOREIGN_MARKER": str(foreign_marker),
        }
        (tmp_path / "seed-home").mkdir()
        seed = subprocess.run(
            [real_npx, "-y", "tsc"],
            cwd=seed_dir,
            env=seed_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert seed.returncode == 0, f"failed to seed poisoned npx cache: {seed.stderr}"
        assert foreign_marker.exists(), "fixture must prove unguarded npx executes cached foreign tsc"
        foreign_marker.unlink()

        base_shim_env = {
            "PATH": os.pathsep.join([str(SHIMS_DIR), tool_path]),
            "AGENT_ORIGINAL_PATH": tool_path,
            "HOME": str(tmp_path / "agent-home"),
            "LEARN_UKRAINIAN_PYTHON": sys.executable,
            "npm_config_registry": registry.url,
            "npm_config_userconfig": str(user_npmrc),
            "npm_config_globalconfig": str(global_npmrc),
            "FOREIGN_MARKER": str(foreign_marker),
        }
        (tmp_path / "agent-home").mkdir()

        # Step 2: Workspace member where member has node_modules/.bin/tsc (passing guard).
        # npm 10.x workspace resolution misses the member's .bin and falls back to the
        # npx cache (so the shim cache pin must force a non-zero exit); npm 11.x resolves
        # ws_member/node_modules/.bin/tsc directly (exit 0 with exact "LOCAL:tsc:" stdout).
        # In both cases, cached foreign tsc must never execute.
        ws_root = tmp_path / "workspace-root"
        ws_member = ws_root / "packages" / "member"
        ws_member.mkdir(parents=True)
        (ws_root / "package.json").write_text(
            json.dumps({"name": "ws-root", "private": True, "workspaces": ["packages/*"]}),
            encoding="utf-8",
        )
        (ws_member / "package.json").write_text(
            json.dumps({"name": "member", "version": "1.0.0"}),
            encoding="utf-8",
        )
        _make_local_bin(ws_member, "tsc")

        ws_env = {
            **base_shim_env,
            "NPM_CONFIG_CACHE": str(poisoned_cache),
            "npm_config_yes": "true",
        }
        ws_run = subprocess.run(
            [str(NPX_SHIM), "--no", "--", "tsc"],
            cwd=ws_member,
            env=ws_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert not foreign_marker.exists(), "cached foreign tsc ran from workspace member despite shim cache pin"
        assert ws_run.returncode != 0 or ws_run.stdout.strip() == "LOCAL:tsc:", (
            "workspace member must either fail or execute trusted local tsc, "
            f"never cached foreign tsc: rc={ws_run.returncode} stdout={ws_run.stdout!r} stderr={ws_run.stderr!r}"
        )

        # Step 3: Plain project with local bin, but npm_config_package=tsc + npm_config_yes=true
        # + uppercase/mixed-case NPM_CONFIG_CACHE tries to force cached foreign tsc.
        proj = tmp_path / "plain-project"
        proj.mkdir()
        (proj / "package.json").write_text(
            json.dumps(
                {
                    "name": "plain-project",
                    "version": "1.0.0",
                    "scripts": {
                        "show-cache": (
                            'node -e "console.log(JSON.stringify({'
                            "lower: process.env.npm_config_cache || '', "
                            "upper: process.env.NPM_CONFIG_CACHE || ''"
                            '}))"'
                        ),
                    },
                }
            ),
            encoding="utf-8",
        )
        _make_local_bin(proj, "tsc")

        pkg_env = {
            **base_shim_env,
            "NPM_CONFIG_CACHE": str(poisoned_cache),
            "Npm_Config_Cache": str(poisoned_cache),
            "npm_config_package": "tsc",
            "npm_config_yes": "true",
        }
        pkg_run = subprocess.run(
            [str(NPX_SHIM), "--no", "--", "tsc"],
            cwd=proj,
            env=pkg_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert pkg_run.returncode != 0, f"npm_config_package=tsc must fail rather than run cached foreign tsc: {pkg_run.stdout}"
        assert not foreign_marker.exists(), "cached foreign tsc ran with npm_config_package/NPM_CONFIG_CACHE"

        # Step 4: Normal approved local exec runs local bin and preserves args/exit code.
        local_env = {**base_shim_env, "NPM_CONFIG_CACHE": str(poisoned_cache)}
        local_run = subprocess.run(
            [str(NPX_SHIM), "--no", "--", "tsc", "--noEmit", "-y"],
            cwd=proj,
            env=local_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert local_run.returncode == 0, local_run.stderr
        assert "LOCAL:tsc:--noEmit -y" in local_run.stdout
        assert not foreign_marker.exists()

        # Step 5: npm run keeps its normal cache (both lowercase and uppercase env vars).
        run_lower = subprocess.run(
            [str(NPM_SHIM), "run", "--silent", "show-cache"],
            cwd=proj,
            env={**base_shim_env, "npm_config_cache": str(poisoned_cache)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert run_lower.returncode == 0, run_lower.stderr
        assert json.loads(run_lower.stdout) == {"lower": str(poisoned_cache), "upper": ""}

        run_upper = subprocess.run(
            [str(NPM_SHIM), "run", "--silent", "show-cache"],
            cwd=proj,
            env={**base_shim_env, "NPM_CONFIG_CACHE": str(poisoned_cache)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert run_upper.returncode == 0, run_upper.stderr
        assert json.loads(run_upper.stdout) == {"lower": "", "upper": str(poisoned_cache)}

        cfg_upper = subprocess.run(
            [str(NPM_SHIM), "config", "get", "cache"],
            cwd=proj,
            env={**base_shim_env, "NPM_CONFIG_CACHE": str(poisoned_cache)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert cfg_upper.returncode == 0, cfg_upper.stderr
        assert cfg_upper.stdout.strip() == str(poisoned_cache)

        # Step 6: nopt parser bypass shapes (F1 groups a, b, c) are refused by shims/npm
        # before reaching real npm 10.9.9, even in an empty plain project with a live registry.
        empty_plain = tmp_path / "empty-plain"
        empty_plain.mkdir()
        nopt_bypass_cases = [
            ["--version", "false", "exec", "-y", "tsc"],
            ["--yes=exec", "tsc"],
            ["init", "--yes=tsc"],
            ["exec", "-y", "tsc", "-v", "-no-version"],
            ["exec", "-y", "tsc", "--version", "--NO-version"],
            ["init", "tsc", "-h", "-no-usage"],
            ["--prefix", "--yes=ls", "exec", "-y", "tsc"],
            ["--omit", "--prefix=--", "--yes=false", "exec", "-y", "tsc"],
            ["--loglevel", "--prefix=--", "--yes", "exec", "tsc"],
            ["init", "-y", "-s", "true"],
            ["init", "-y", "-d", "false"],
            ["--browser", "--", "--no-fund", "exec", "-y", "tsc"],
            ["--browser", "--", "--yes", "init", "tsc"],
            ["--no-ca", "--", "--no-fund", "exec", "-y", "tsc"],
        ]
        for bypass_args in nopt_bypass_cases:
            bypass_run = subprocess.run(
                [str(NPM_SHIM), *bypass_args],
                cwd=empty_plain,
                env={**base_shim_env, "NPM_CONFIG_CACHE": str(poisoned_cache)},
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert bypass_run.returncode == 1, f"expected refusal for npm {bypass_args}: {bypass_run.stdout}"
            assert "shim refused" in bypass_run.stderr
            assert not foreign_marker.exists(), f"foreign tsc ran for npm {bypass_args}"
