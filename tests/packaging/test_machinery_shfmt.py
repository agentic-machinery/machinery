"""Verification for the standalone shfmt wheel without compiler or network access."""

import base64
import csv
import hashlib
import io
import platform
import runpy
import stat
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

from tests.helpers.wheel import install_release

BUILDER = Path(__file__).resolve().parents[2] / "packaging/machinery-shfmt/build_wheels.py"
BINARY = b"test executable payload\n"
NOTICES = {"shfmt/LICENSE": b"upstream license text\n", "go/LICENSE": b"toolchain license text\n"}
EXPECTED = {
    "linux/amd64": ("manylinux_2_17_x86_64.manylinux2014_x86_64", "musllinux_1_2_x86_64"),
    "linux/arm64": ("manylinux_2_17_aarch64.manylinux2014_aarch64", "musllinux_1_2_aarch64"),
    "darwin/amd64": ("macosx_12_0_x86_64",),
    "darwin/arm64": ("macosx_12_0_arm64",),
}


@pytest.mark.parametrize("target,tags", EXPECTED.items())
def test_wheel_bytes_and_metadata_are_reproducible_across_build_directories(tmp_path, target, tags):
    pack = runpy.run_path(str(BUILDER))["pack_wheels"]
    first = pack(target, BINARY, NOTICES, tmp_path / "first")
    second = pack(target, BINARY, dict(reversed(list(NOTICES.items()))), tmp_path / "second")
    assert [wheel.name for wheel in first] == [f"machinery_shfmt-3.15.0-py3-none-{tag}.whl" for tag in tags]
    assert [wheel.read_bytes() for wheel in first] == [wheel.read_bytes() for wheel in second]

    for wheel, tag in zip(first, tags, strict=True):
        info = "machinery_shfmt-3.15.0.dist-info"
        with ZipFile(wheel) as archive:
            assert archive.namelist() == sorted(archive.namelist())
            assert {entry.date_time for entry in archive.infolist()} == {(2026, 12, 1, 14, 16, 14)}
            assert archive.read("machinery_shfmt/bin/shfmt") == BINARY
            assert {
                entry.filename for entry in archive.infolist() if stat.S_IMODE(entry.external_attr >> 16) == 0o755
            } == {"machinery_shfmt/bin/shfmt"}
            assert archive.read(f"{info}/WHEEL").decode().splitlines() == [
                "Wheel-Version: 1.0",
                "Root-Is-Purelib: false",
                *(f"Tag: py3-none-{part}" for part in tag.split(".")),
                "",
            ]
            assert archive.read(f"{info}/licenses/shfmt/LICENSE") == NOTICES["shfmt/LICENSE"]
            assert "License-File: shfmt/LICENSE" in archive.read(f"{info}/METADATA").decode().splitlines()
            records = list(csv.reader(io.StringIO(archive.read(f"{info}/RECORD").decode())))
            assert sorted(name for name, _, _ in records) == archive.namelist()
            for name, digest, size in records:
                if name == f"{info}/RECORD":
                    assert not digest and not size
                else:
                    algorithm, encoded = digest.split("=", 1)
                    payload = archive.read(name)
                    assert algorithm == "sha256"
                    assert base64.urlsafe_b64decode(f"{encoded}=") == hashlib.sha256(payload).digest()
                    assert int(size) == len(payload)


def test_unsupported_target_cannot_emit_a_wheel(tmp_path):
    pack = runpy.run_path(str(BUILDER))["pack_wheels"]
    output = tmp_path / "wheels"
    with pytest.raises(ValueError, match="unsupported shfmt target"):
        pack("linux/386", BINARY, NOTICES, output)
    assert not output.exists()


def test_installed_shfmt_path_ignores_competing_executable_on_path(tmp_path):
    arch = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[platform.machine()]
    pack = runpy.run_path(str(BUILDER))["pack_wheels"]
    wheel = pack(f"{sys.platform}/{arch}", BINARY, NOTICES, tmp_path / "wheels")[0]
    executable = install_release(wheel, tmp_path / "venv")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    competitor = fake_bin / "shfmt"
    competitor.write_bytes(b"#!/bin/sh\nexit 1\n")
    competitor.chmod(0o755)
    result = subprocess.run(
        [
            executable, "-I", "-c",
            "import hashlib, shutil, sysconfig; from pathlib import Path; "
            "import machinery_shfmt as shfmt; "
            "assert shutil.which('shfmt'); path = shfmt.shfmt_path(); "
            "assert path == Path(sysconfig.get_path('platlib')) / 'machinery_shfmt' / 'bin' / 'shfmt'; "
            "assert hashlib.sha256(path.read_bytes()).hexdigest() == shfmt.SHFMT_SHA256; "
            "assert shfmt.SHFMT_VERSION == '3.15.0'; "
            "assert shfmt.SHFMT_COMMIT == '967d10da4ad3279b595dfe8cb514839b2c443314'",
        ],
        env={"PATH": str(fake_bin)}, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
