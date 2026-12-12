"""Build and package the pinned shfmt release for one native target."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

PACKAGE = "machinery_shfmt"
SHFMT_VERSION = "3.15.0"
SHFMT_COMMIT = "967d10da4ad3279b595dfe8cb514839b2c443314"
MODULE = "mvdan.cc/sh/v3"
MODULE_SUM = "h1:qGePM7p8RUmyazU6Gi9meJgKEahtiYny1/+3mTyUmsA="
GO_MOD_SUM = "h1:aw88YuG4RsL9nGYgFX6kUamy1LoPBE6nS8enb4agjRI="
SOURCE_DATE_EPOCH = 1796134575  # UTC committer time of SHFMT_COMMIT

PLATFORMS = {
    "linux/amd64": ("manylinux_2_17_x86_64.manylinux2014_x86_64", "musllinux_1_2_x86_64"),
    "linux/arm64": ("manylinux_2_17_aarch64.manylinux2014_aarch64", "musllinux_1_2_aarch64"),
    "darwin/amd64": ("macosx_12_0_x86_64",),
    "darwin/arm64": ("macosx_12_0_arm64",),
}


def pack_wheels(target: str, binary: bytes, notices: dict[str, bytes], output: Path) -> list[Path]:
    """Write the wheel variants for a built executable."""
    if target not in PLATFORMS:
        raise ValueError(f"unsupported shfmt target: {target}")
    output.mkdir(parents=True, exist_ok=True)
    stem = f"{PACKAGE}-{SHFMT_VERSION}"
    info = f"{stem}.dist-info"
    binary_path = f"{PACKAGE}/bin/shfmt"
    record_path = f"{info}/RECORD"
    stamp = datetime.fromtimestamp(SOURCE_DATE_EPOCH, UTC)
    timestamp = (stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second)
    metadata = (
        "Metadata-Version: 2.4\n"
        "Name: machinery-shfmt\n"
        f"Version: {SHFMT_VERSION}\n"
        "Summary: The shfmt shell parser and formatter packaged for Machinery\n"
        "Project-URL: Upstream, https://github.com/mvdan/sh\n"
        + "".join(f"License-File: {name}\n" for name in sorted(notices))
        + "\n"
    )
    constants = {
        "SHFMT_VERSION": SHFMT_VERSION,
        "SHFMT_COMMIT": SHFMT_COMMIT,
        "SHFMT_SHA256": hashlib.sha256(binary).hexdigest(),
    }
    files = {
        f"{PACKAGE}/__init__.py": (Path(__file__).parent / PACKAGE / "__init__.py").read_bytes(),
        f"{PACKAGE}/_binary.py": "".join(f"{name} = {value!r}\n" for name, value in constants.items()).encode(),
        binary_path: binary,
        f"{info}/METADATA": metadata.encode(),
        **{f"{info}/licenses/{name}": contents for name, contents in notices.items()},
    }
    if any(any(character in name for character in ',"\r\n') for name in files):
        raise ValueError("a shfmt wheel member name contains a RECORD delimiter")
    wheels = []
    for platform in PLATFORMS[target]:
        files[f"{info}/WHEEL"] = (
            "Wheel-Version: 1.0\n"
            "Root-Is-Purelib: false\n"
            + "".join(f"Tag: py3-none-{tag}\n" for tag in platform.split("."))
            + "\n"
        ).encode()
        records = []
        for name, contents in sorted(files.items()):
            digest = base64.urlsafe_b64encode(hashlib.sha256(contents).digest()).decode().rstrip("=")
            records.append(f"{name},sha256={digest},{len(contents)}\n")
        records.append(f"{record_path},,\n")

        wheel = output / f"{stem}-py3-none-{platform}.whl"
        with ZipFile(wheel, "x", compression=ZIP_STORED) as archive:
            for name, contents in sorted({**files, record_path: "".join(records).encode()}.items()):
                entry = ZipInfo(name, timestamp)
                entry.create_system = 3  # Unix file modes, independent of the build host.
                mode = 0o755 if name == binary_path else 0o644
                entry.external_attr = (stat.S_IFREG | mode) << 16
                archive.writestr(entry, contents)
        wheels.append(wheel)
    return wheels


def build_wheels(go: Path, target: str, output: Path, work: Path) -> list[Path]:
    goos, goarch = target.split("/")
    env = {
        **os.environ,
        "CGO_ENABLED": "0",
        "GOAMD64": "v1",
        "GOARM64": "v8.0",
        "GOARCH": goarch,
        "GOCACHE": str(work / "gocache"),
        "GOENV": "off",
        "GOEXPERIMENT": "",
        "GOFLAGS": "",
        "GOMODCACHE": str(work / "modcache"),
        "GONOPROXY": "",
        "GONOSUMDB": "",
        "GOOS": goos,
        "GOPATH": str(work / "gopath"),
        "GOPRIVATE": "",
        "GOPROXY": "https://proxy.golang.org",
        "GOROOT": str(go.parent.parent),
        "GOSUMDB": "sum.golang.org",
        "GOTOOLCHAIN": "local",
        "GOWORK": "off",
    }
    env.pop("GOBIN", None)

    def run_go(*args: str, cwd: Path = work) -> str:
        return subprocess.check_output(["go", *args], executable=go, env=env, cwd=cwd, text=True, timeout=420)

    def go_json(*args: str) -> dict:
        result = json.loads(run_go(*args))
        if not isinstance(result, dict):
            raise ValueError(f"expected a Go JSON object from {' '.join(args[:2])}")
        return result

    host = run_go("env", "GOHOSTOS", "GOHOSTARCH").splitlines()
    if host != [goos, goarch]:
        raise ValueError(f"shfmt target {target} requires a native runner, found {'/'.join(host)}")

    version = f"v{SHFMT_VERSION}"
    source = go_json("mod", "download", "-json", f"{MODULE}@{version}")
    origin = source.get("Origin")
    commit = origin.get("Hash") if isinstance(origin, dict) else None
    if (source.get("Sum"), source.get("GoModSum"), commit) != (
        MODULE_SUM, GO_MOD_SUM, SHFMT_COMMIT,
    ):
        raise ValueError(f"Go module provenance mismatch for {MODULE}@{version}")
    run_go("install", "-trimpath", "-buildvcs=false", "-ldflags=-s -w", f"{MODULE}/cmd/shfmt@{version}")
    run_go("mod", "verify", cwd=Path(source["Dir"]))

    binary = work / "gopath" / "bin" / "shfmt"
    build = go_json("version", "-m", "-json", str(binary))
    go_root = go.parent.parent
    notices = {f"go/{name}": (go_root / name).read_bytes() for name in ("LICENSE", "PATENTS")}
    notices["shfmt/LICENSE"] = (Path(source["Dir"]) / "LICENSE").read_bytes()
    for dep in build.get("Deps", []):
        module = dep["Path"]
        download = go_json("mod", "download", "-json", f"{module}@{dep['Version']}")
        if download.get("Sum") != dep["Sum"]:
            raise ValueError(f"Go module digest mismatch for linked dependency {module}")
        module_dir = Path(download["Dir"])
        notices[f"{module}/LICENSE"] = (module_dir / "LICENSE").read_bytes()
        if (module_dir / "PATENTS").is_file():
            notices[f"{module}/PATENTS"] = (module_dir / "PATENTS").read_bytes()

    return pack_wheels(target, binary.read_bytes(), notices, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go", type=Path, required=True, help="Path to the verified native Go executable")
    parser.add_argument("--target", choices=PLATFORMS, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="shfmt-build-") as temporary:
        try:
            wheels = build_wheels(args.go.absolute(), args.target, args.output, Path(temporary).resolve())
        except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
            parser.exit(1, f"shfmt build failed: {error}\n")
    for wheel in wheels:
        print(f"{hashlib.sha256(wheel.read_bytes()).hexdigest()}  {wheel}")


if __name__ == "__main__":
    main()
