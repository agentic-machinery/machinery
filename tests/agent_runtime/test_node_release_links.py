"""Sealing a release hard-links its Node files to identical ones of installed releases."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest

from lu_machinery.agent_runtime.adapters import acpx

CLI = b"#!/usr/bin/env node\nconsole.log('one');\n"


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Install one release as docs/release.md does: npm's tree and cache first, then the seal."""
    (source := tmp_path / "package").mkdir()
    (source / "package.json").write_text('{"name":"tool","version":"1.0.0"}')
    (source / "cli.js").write_bytes(CLI)
    archive = tmp_path / "tool.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname="package")
    digest = hashlib.sha512(archive.read_bytes()).digest()
    name = digest.hex()
    cached = tmp_path / "npm/_cacache/content-v2/sha512" / name[:2] / name[2:4] / name[4:]
    cached.parent.mkdir(parents=True)
    archive.rename(cached)

    def run(release: str, location: str = "node_modules/tool") -> Path:
        prefix = tmp_path / ".releases" / release / "share/lu-machinery/node/1.0.0-lock"
        shutil.copytree(source, prefix / location)
        entry = {"version": "1.0.0", "integrity": "sha512-" + base64.b64encode(digest).decode()}
        (prefix / "package.json").write_text('{"dependencies":{}}')
        (prefix / "package-lock.json").write_text(json.dumps({"packages": {"": {}, location: entry}}))
        (prefix / ".nvmrc").write_text("22\n")
        for path in (prefix, *prefix.rglob("*")):
            path.chmod(0o755 if path.is_dir() else 0o644)
        monkeypatch.setattr(acpx, "_NODE_PREFIX", prefix)
        monkeypatch.setattr(acpx, "_NODE_CONTRACT", prefix)
        assert acpx.seal_node_dependencies(cache=tmp_path / "npm") == prefix
        return prefix

    return run


def _files(prefix: Path, location: str = "node_modules/tool") -> list[Path]:
    return [prefix / location / "cli.js", prefix / location / "package.json", *(prefix / "archives").iterdir()]


def _state(*release) -> list[tuple[int, int, bytes]]:
    return [(path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) for path in _files(*release)]


def test_linked_release_survives_the_removal_of_the_other(install, tmp_path, capsys):
    """Defects: files stored twice, the installed release altered, or a prune that breaks the release left."""
    before = _state(first := install("runtime/1.0.0-a"))
    assert "0 linked, 0 bytes saved, 3 own copies (no other installed release)" in capsys.readouterr().err
    second = install("product/1.0.0-a", "node_modules/moved")
    saved = sum(path.stat().st_size for path in _files(first))
    assert f"3 linked, {saved} bytes saved, 0 own copies\n" in capsys.readouterr().err
    assert _state(first) == before == _state(second, "node_modules/moved")
    shutil.rmtree(tmp_path / ".releases/runtime")
    assert acpx.validate_node_dependencies() == second


@pytest.mark.parametrize("links", [0, 1])
def test_interrupted_sharing_leaves_no_complete_release(install, tmp_path, monkeypatch, links):
    """Defects: a retry accepts a half-shared release, or writes into the installed one."""
    before = _state(first := install("runtime/1.0.0-a"))
    steps = iter([os.link] * links)  # then StopIteration, which no handler of the seal catches
    with monkeypatch.context() as patch, pytest.raises(StopIteration):
        patch.setattr(os, "link", lambda *args, **kwargs: next(steps)(*args, **kwargs))
        install("product/1.0.0-a")
    (acpx._NODE_PREFIX / ".archives/.sharing").touch()  # what a killed process leaves

    with pytest.raises(acpx.AcpxShadowRefusalError):
        acpx.prepare_node_dependencies()
    assert _state(acpx.seal_node_dependencies(cache=tmp_path / "npm")) == before == _state(first)


@pytest.mark.parametrize("defect", ["content", "mode", "writable", "owner", "symlink", "outside", "link-fails"])
def test_unsafe_or_different_source_leaves_an_own_copy(install, tmp_path, monkeypatch, capsys, defect):
    """Defects: a different or unsafe source is linked, or a failed link breaks the install."""
    source = _files(install("runtime/1.0.0-a"))[0]
    if defect == "content":
        source.write_bytes(CLI.replace(b"one", b"two"))
    elif defect in {"mode", "writable"}:
        source.chmod(0o755 if defect == "mode" else 0o646)
    elif defect == "owner":
        real = Path.lstat
        def foreign(path: Path) -> os.stat_result:
            info = real(path)
            return os.stat_result((*info[:4], info.st_uid + 1, *info[5:])) if path == source else info
        monkeypatch.setattr(Path, "lstat", foreign)
    elif defect == "symlink":
        source.rename(tmp_path / "outside.js")
        source.symlink_to(tmp_path / "outside.js")
    elif defect == "outside":
        (tmp_path / ".releases/runtime").rename(tmp_path / "elsewhere")
        (tmp_path / ".releases/runtime").symlink_to(tmp_path / "elsewhere")
    else:  # any OSError, here ENOENT
        monkeypatch.setattr(os, "link", lambda *_args, **_kwargs: os.stat(tmp_path / "missing"))
    capsys.readouterr()
    own = _files(install("product/1.0.0-a"))[0]

    assert own.read_bytes() == CLI and own.stat().st_nlink == 1
    linked = 0 if defect in {"outside", "link-fails"} else 2
    line = capsys.readouterr().err
    assert f": {linked} linked" in line and f"{3 - linked} own copies (" in line and line.count("\n") == 1
