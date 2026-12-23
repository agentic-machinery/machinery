"""Deterministic advisory matcher: OSV lockfiles + OS/kernel inventory ranked by CISA KEV."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import http.client
import json
import math
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from packaging.version import InvalidVersion, Version

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import repos_root
from lu_machinery.control_plane import news_store
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

MATCH_SCHEMA_VERSION = "advisory-match.v1"
OSV_QUERYBATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL_TEMPLATE = "https://api.osv.dev/v1/vulns/{vuln_id}"
CISA_KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
DEFAULT_OS_ECOSYSTEM = "Ubuntu:26.04"
_DEFAULT_TIMEOUT_S, _BATCH_SIZE, _JSON_MAX_DEPTH, _MAX_FEED_BYTES = 20.0, 500, 32, 20 * 1024 * 1024
_MAX_OSV_PAGES, _MAX_DETAIL_FETCHES, _DETAIL_WORKERS = 50, 5_000, 8

_CVE_RE = re.compile(r"^CVE-[0-9]{4}-[0-9]{4,}\Z", re.IGNORECASE)
_PREFIXED_CVE_RE = re.compile(r"^[A-Z][A-Z0-9_]*-(CVE-[0-9]{4}-[0-9]{4,})\Z", re.IGNORECASE)
_OS_NOTICE_RE = re.compile(r"^(?:USN|LSN|DSA|DLA)-[A-Za-z0-9._-]+\Z", re.IGNORECASE)
_MALICIOUS_ID_RE = re.compile(r"^MAL-[A-Za-z0-9._-]+\Z", re.IGNORECASE)
_BINARY_KERNEL_PREFIXES = ("linux-image", "linux-headers", "linux-modules")
_OS_ECOSYSTEM_PREFIXES = (
    "ubuntu", "debian", "alpine", "red hat", "almalinux", "rocky",
    "suse", "opensuse", "centos", "oracle", "wolfi", "chainguard", "photon",
)
_OS_SKIP_REASON = "tracker records not known to be exploited; covered by the automatic updates of the server"
_OS_SKIP_REASON_KEV_UNAVAILABLE = "tracker records not loaded; CISA KEV list unavailable so known exploitation is unknown"
_COMPACT_ADVISORY_KEYS = ("id", "aliases", "upstream", "severity", "summary", "references", "database_specific", "ecosystem_specific", "withdrawn")
_COMPACT_AFFECTED_KEYS = ("package", "ecosystem_specific", "database_specific", "severity", "versions", "ranges")
_REQ_PIN_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([A-Za-z0-9._+!-]+)")
_DEB_VER_RE = re.compile(r"^(?:([0-9]+):)?([A-Za-z0-9.+~:-]+?)(?:-([A-Za-z0-9.+~]+))?\Z")
_SEMVER_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\Z")
_KERNEL_RELEASE_RE = re.compile(r"^([0-9]+\.[0-9]+\.[0-9]+-[0-9]+)(?!\.[0-9])")
_KERNEL_FLAVOUR_RE = re.compile(r"^([0-9]+\.[0-9]+\.[0-9]+-[0-9]+)-([A-Za-z0-9._-]+)\Z")
_KERNEL_ABI_PREFIX_RE = re.compile(r"^(?:[0-9]+:)?([0-9]+\.[0-9]+\.[0-9]+-[0-9]+)")
_WALK_PRUNE_DIRS = frozenset({".git", "node_modules", ".venv", "venv", ".worktrees", "__pycache__", ".pytest_cache", "dist", "build"})
_SEVERITY_ORDER = {"unknown": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
_URGENCY_ORDER = {"dropped": 0, "weekly": 1, "daily": 2, "urgent": 3}
HttpFetcher = Callable[[str, bytes | None, float], bytes]


class FeedReadError(RuntimeError):
    """Typed failure reading an external advisory feed (never treated as clean)."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class PackageRecord:
    ecosystem: str
    name: str
    version: str
    project: str
    source_file: str
    exposed: bool = False
    kernel: bool = False
    abi_only: bool = False


def _default_http_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise FeedReadError("invalid_url")
    headers = {"Accept": "application/json", "User-Agent": "lu-machinery-advisory-match/1"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected
            if getattr(resp, "status", 200) != 200:
                raise FeedReadError(f"http_{resp.status}")
            data = bytes(resp.read(_MAX_FEED_BYTES + 1))
            if len(data) > _MAX_FEED_BYTES:
                raise FeedReadError("response_too_large")
            return data
    except urllib.error.HTTPError as exc:
        raise FeedReadError(f"http_{exc.code}") from None
    except urllib.error.URLError:
        raise FeedReadError("network_error") from None
    except http.client.HTTPException:
        raise FeedReadError("http_protocol_error") from None
    except TimeoutError:
        raise FeedReadError("timeout") from None
    except OSError:
        raise FeedReadError("io_error") from None


def _parse_json_bytes(raw: bytes) -> Any:
    try:
        return json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError, TypeError):
        raise FeedReadError("invalid_json") from None


def _compare_deb_part(left: str, right: str) -> int:
    def rank(ch: str) -> int:
        return -1 if ch == "~" else (ord(ch) if ch.isalpha() else ord(ch) + 256)

    i = j = 0
    ln, rn = len(left), len(right)
    while i < ln or j < rn:
        while (i < ln and not left[i].isdigit()) or (j < rn and not right[j].isdigit()):
            lc = rank(left[i]) if i < ln and not left[i].isdigit() else 0
            rc = rank(right[j]) if j < rn and not right[j].isdigit() else 0
            if lc != rc:
                return -1 if lc < rc else 1
            i += i < ln and not left[i].isdigit()
            j += j < rn and not right[j].isdigit()
        ls, rs = i, j
        while i < ln and left[i].isdigit():
            i += 1
        while j < rn and right[j].isdigit():
            j += 1
        lv, rv = int(left[ls:i] or "0"), int(right[rs:j] or "0")
        if lv != rv:
            return -1 if lv < rv else 1
    return 0


def compare_debian_versions(left: str, right: str) -> int | None:
    """Compare two Debian/Ubuntu versions per Debian Policy §5.6.12."""
    lm, rm = _DEB_VER_RE.fullmatch(left.strip()), _DEB_VER_RE.fullmatch(right.strip())
    if lm is None or rm is None:
        return None
    le, re_ = int(lm.group(1) or "0"), int(rm.group(1) or "0")
    if le != re_:
        return -1 if le < re_ else 1
    up = _compare_deb_part(lm.group(2), rm.group(2))
    return up if up != 0 else _compare_deb_part(lm.group(3) or "", rm.group(3) or "")


def _compare_semver(left: str, right: str) -> int | None:
    lm, rm = _SEMVER_RE.fullmatch(left.strip()), _SEMVER_RE.fullmatch(right.strip())
    if lm is None or rm is None:
        return None
    lt, rt = (int(lm.group(1)), int(lm.group(2)), int(lm.group(3))), (int(rm.group(1)), int(rm.group(2)), int(rm.group(3)))
    if lt != rt:
        return -1 if lt < rt else 1
    lp, rp = lm.group(4), rm.group(4)
    if lp == rp:
        return 0
    if lp is None or rp is None:
        return 1 if lp is None else -1
    for a, b in zip(lp.split("."), rp.split("."), strict=False):
        if a != b:
            if a.isdigit() and b.isdigit():
                return -1 if int(a) < int(b) else 1
            return (-1 if a.isdigit() else 1) if a.isdigit() != b.isdigit() else (-1 if a < b else 1)
    return -1 if len(lp.split(".")) < len(rp.split(".")) else 1


def compare_versions(ecosystem: str, left: str, right: str) -> int | None:
    eco = ecosystem.lower()
    if eco == "pypi":
        try:
            lv, rv = Version(left), Version(right)
        except InvalidVersion:
            return None
        return -1 if lv < rv else (1 if lv > rv else 0)
    if eco == "npm":
        return _compare_semver(left, right)
    if eco.startswith(("ubuntu", "debian")):
        return compare_debian_versions(left, right)
    cmp = _compare_semver(left, right)
    return cmp if cmp is not None else compare_debian_versions(left, right)


def _abi_norm(version: str, *, abi_only: bool) -> str:
    if not abi_only:
        return version
    match = _KERNEL_ABI_PREFIX_RE.match(version.strip())
    return match.group(1) if match else version


def _range_contains(
    ecosystem: str, version: str, events: Sequence[Mapping[str, Any]], *, abi_only: bool = False
) -> bool:
    affected = False
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if "introduced" in event:
            intro = str(event["introduced"])
            cmp = 0 if intro == "0" else compare_versions(ecosystem, version, _abi_norm(intro, abi_only=abi_only))
            if cmp is not None and cmp >= 0:
                affected = True
        elif "fixed" in event or "limit" in event:
            bound = str(event["fixed"] if "fixed" in event else event["limit"])
            cmp = compare_versions(ecosystem, version, _abi_norm(bound, abi_only=abi_only))
            if cmp is not None and cmp >= 0:
                affected = False
        elif "last_affected" in event:
            cmp = compare_versions(ecosystem, version, _abi_norm(str(event["last_affected"]), abi_only=abi_only))
            if cmp is not None and cmp > 0:
                affected = False
    return affected


def _affected_entry_matches_pkg(entry: Mapping[str, Any], pkg: PackageRecord) -> bool:
    pkg_info = entry.get("package")
    if not isinstance(pkg_info, Mapping):
        return False
    p_eco = pkg.ecosystem.lower()
    a_eco = str(pkg_info.get("ecosystem") or "").lower()
    a_raw = str(pkg_info.get("name") or "")
    if not a_eco or not a_raw:
        return False
    if not (p_eco == a_eco or p_eco.startswith(f"{a_eco}:") or a_eco.startswith(f"{p_eco}:")):
        return False
    p_name = re.sub(r"[-_.]+", "-", pkg.name).lower() if p_eco == "pypi" else pkg.name.lower()
    a_name = re.sub(r"[-_.]+", "-", a_raw).lower() if p_eco == "pypi" else a_raw.lower()
    return a_name == p_name


def advisory_affects_package(advisory: Mapping[str, Any], pkg: PackageRecord) -> bool:
    """Verify whether an OSV advisory affects pkg (False on fixed or not-affected versions)."""
    if advisory.get("_affected_filtered_empty"):
        return False
    if isinstance(advisory.get("withdrawn"), str) and advisory["withdrawn"].strip():
        return False
    affected_list = advisory.get("affected")
    if not isinstance(affected_list, list) or not affected_list:
        return True
    for entry in affected_list:
        if not isinstance(entry, Mapping) or not _affected_entry_matches_pkg(entry, pkg):
            continue
        eco_spec = entry.get("ecosystem_specific")
        if isinstance(eco_spec, Mapping) and str(eco_spec.get("status") or eco_spec.get("ubuntu_status") or "").lower() in {"not-affected", "not_affected", "dne", "ignored"}:
            continue
        versions = entry.get("versions")
        if isinstance(versions, list) and pkg.version in [str(v) for v in versions]:
            return True
        for rng in entry.get("ranges") or ():
            if (
                isinstance(rng, Mapping)
                and str(rng.get("type") or "").strip().upper() != "GIT"
                and isinstance(rng.get("events"), list)
                and _range_contains(pkg.ecosystem, pkg.version, rng["events"], abi_only=pkg.abi_only)
            ):
                return True
    return False


def _fixed_version(advisory: Mapping[str, Any], pkg: PackageRecord) -> str | None:
    """The lowest release above pkg's version that the advisory names as fixed, or None."""
    best: str | None = None
    for entry in advisory.get("affected") or ():
        if not isinstance(entry, Mapping) or not _affected_entry_matches_pkg(entry, pkg):
            continue
        for rng in entry.get("ranges") or ():
            if not isinstance(rng, Mapping) or str(rng.get("type") or "").strip().upper() == "GIT":
                continue
            for event in rng.get("events") or ():
                fixed = event.get("fixed") if isinstance(event, Mapping) else None
                if (isinstance(fixed, str) and compare_versions(pkg.ecosystem, pkg.version, fixed) == -1
                        and (best is None or compare_versions(pkg.ecosystem, fixed, best) == -1)):
                    best = fixed
    return best


def parse_uv_lock(path: Path, project: str, *, source_file: str | None = None) -> list[PackageRecord]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    label = source_file or path.name
    return [
        PackageRecord("PyPI", pkg["name"], pkg["version"], project, label)
        for pkg in data.get("package", [])
        if isinstance(pkg, Mapping) and isinstance(pkg.get("name"), str) and pkg["name"] and isinstance(pkg.get("version"), str) and pkg["version"]
    ]


def parse_requirements_lock(path: Path, project: str, *, source_file: str | None = None) -> list[PackageRecord]:
    out: list[PackageRecord] = []
    label = source_file or path.name
    for line in path.read_text(encoding="utf-8").splitlines():
        if match := _REQ_PIN_RE.match(line.split("#", 1)[0].strip()):
            out.append(PackageRecord("PyPI", match.group(1), match.group(2), project, label))
    return out


def parse_package_lock(path: Path, project: str, *, source_file: str | None = None) -> list[PackageRecord]:
    data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(data, Mapping):
        raise ValueError("package-lock.json must be a JSON object")
    label = source_file or path.name
    seen: dict[tuple[str, str], PackageRecord] = {}
    if isinstance(data.get("packages"), Mapping):
        for pkg_path, meta in data["packages"].items():
            if not pkg_path or not isinstance(meta, Mapping) or not isinstance(meta.get("version"), str) or not meta["version"]:
                continue
            name = meta.get("name") if isinstance(meta.get("name"), str) and meta["name"] else str(pkg_path).rsplit("node_modules/", 1)[-1] if "node_modules/" in str(pkg_path) else ""
            if name:
                seen[(name, meta["version"])] = PackageRecord("npm", name, meta["version"], project, label)
    elif isinstance(data.get("dependencies"), Mapping):
        levels = [data["dependencies"]]  # version 1 nests a package's own dependencies below it
        for level in levels:
            for name, meta in level.items():
                if isinstance(meta, Mapping) and isinstance(meta.get("version"), str):
                    seen[(str(name), meta["version"])] = PackageRecord("npm", str(name), meta["version"], project, label)
                if isinstance(meta, Mapping) and isinstance(meta.get("dependencies"), Mapping):
                    levels.append(meta["dependencies"])
    return list(seen.values())


def _discover_repo_lockfiles(repo_path: Path, project_key: str) -> list[tuple[str, Path]]:
    lock_names = ("uv.lock", "requirements.lock", "package-lock.json")
    found: dict[str, Path] = {}
    if (repo_path / ".git").exists():
        patterns = [*lock_names, *(f"*/{name}" for name in lock_names)]
        try:
            proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                ["git", "-C", str(repo_path), "ls-files", "-z", "--", *patterns],
                capture_output=True, timeout=15, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"git ls-files timed out for {project_key}") from None
        if proc.returncode != 0:
            raise ValueError(f"git ls-files failed for {project_key}")
        for raw_rel in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
            if not raw_rel:
                continue
            lock_path = repo_path / raw_rel
            if lock_path.is_file() and lock_path.name in lock_names:
                found[Path(raw_rel).as_posix()] = lock_path
    else:
        for dirpath, dirnames, filenames in os.walk(repo_path):
            dirnames[:] = sorted(d for d in dirnames if d not in _WALK_PRUNE_DIRS and not d.startswith("."))
            for fname in filenames:
                if fname in lock_names:
                    lock_path = Path(dirpath) / fname
                    found[lock_path.relative_to(repo_path).as_posix()] = lock_path
    return sorted(found.items())


def collect_repo_lockfiles(
    *, repo_dirs: Mapping[str, Path] | None = None, repos_root_dir: Path | None = None
) -> tuple[list[PackageRecord], list[str], list[str]]:
    """Collect packages from root and nested lockfiles across registered repositories."""
    if repo_dirs is not None:
        targets = [(k, Path(v)) for k, v in repo_dirs.items()]
    else:
        try:
            fleet = load_fleet_repos()
        except FleetRepoError as exc:
            raise ValueError(f"fleet_repos unreadable: {exc}") from exc
        base = repos_root_dir if repos_root_dir is not None else repos_root()
        targets = [(r.key, base / r.local_name) for r in fleet.values()]
    parsers = {"uv.lock": parse_uv_lock, "requirements.lock": parse_requirements_lock, "package-lock.json": parse_package_lock}
    records: list[PackageRecord] = []
    scanned, missing = [], []
    for project_key, repo_path in targets:
        if not repo_path.is_dir():
            missing.append(project_key)
            continue
        lockfiles = _discover_repo_lockfiles(repo_path, project_key)
        for rel_posix, lock_path in lockfiles:
            records.extend(parsers[lock_path.name](lock_path, project_key, source_file=rel_posix))
        if lockfiles:
            scanned.append(project_key)
    return records, scanned, missing


def _parse_kernel_release(raw_rel: str, *, explicit_package: str | None) -> tuple[str, str, bool]:
    if explicit_package is not None:
        if explicit_package.lower().startswith(_BINARY_KERNEL_PREFIXES):
            raise ValueError(
                f"inventory kernel package {explicit_package!r} is a binary package; use the OS source package name (e.g. 'linux' or 'linux-aws')"
            )
        m = _KERNEL_RELEASE_RE.match(raw_rel)
        return explicit_package, (m.group(1) if m else raw_rel), (m is not None)
    if fm := _KERNEL_FLAVOUR_RE.fullmatch(raw_rel):
        if fm.group(2).lower() != "generic":
            raise ValueError(
                f"inventory kernel release {raw_rel!r} has non-generic flavour {fm.group(2)!r}; pass an object with explicit OS source 'package' (e.g. 'linux-{fm.group(2)}')"
            )
        return "linux", fm.group(1), True
    m = _KERNEL_RELEASE_RE.match(raw_rel)
    return "linux", (m.group(1) if m else raw_rel), (m is not None)


def load_inventory_file(path: Path) -> list[PackageRecord]:
    """Load an OS/package/kernel inventory JSON file."""
    raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(raw, Mapping):
        raise ValueError("inventory file must be a JSON object")
    default_project, default_eco = str(raw.get("project") or "fleet"), str(raw.get("os_ecosystem") or DEFAULT_OS_ECOSYSTEM)
    records: list[PackageRecord] = []
    kernel = raw.get("kernel")
    if isinstance(kernel, str) and kernel.strip():
        k_pkg, k_ver, k_abi_only = _parse_kernel_release(kernel.strip(), explicit_package=None)
        records.append(PackageRecord(default_eco, k_pkg, k_ver, default_project, "inventory:kernel", kernel=True, abi_only=k_abi_only))
    elif isinstance(kernel, Mapping):
        explicit_pkg = str(kernel["package"]).strip() if isinstance(kernel.get("package"), str) and kernel["package"].strip() else None
        k_ver = str(kernel.get("version") or "").strip()
        k_abi_only = False
        if k_ver:
            k_pkg = explicit_pkg or "linux"
            if k_pkg.lower().startswith(_BINARY_KERNEL_PREFIXES):
                raise ValueError(
                    f"inventory kernel package {k_pkg!r} is a binary package; use the OS source package name (e.g. 'linux' or 'linux-aws')"
                )
        elif isinstance(kernel.get("release"), str) and kernel["release"].strip():
            k_pkg, k_ver, k_abi_only = _parse_kernel_release(kernel["release"].strip(), explicit_package=explicit_pkg)
        else:
            raise ValueError("inventory kernel entry requires version or release")
        records.append(PackageRecord(str(kernel.get("ecosystem") or default_eco), k_pkg, k_ver, default_project, "inventory:kernel", kernel=True, abi_only=k_abi_only))
    pkgs = raw.get("packages") or []
    if not isinstance(pkgs, list):
        raise ValueError("inventory packages must be a list")
    for item in pkgs:
        if not isinstance(item, Mapping) or not str(item.get("name") or "").strip() or not str(item.get("version") or "").strip():
            raise ValueError("each inventory package requires name and version")
        eco = str(item.get("ecosystem") or default_eco)
        name = str(item["name"]).strip()
        if eco.strip().lower() not in {"pypi", "npm"} and name.lower().startswith(_BINARY_KERNEL_PREFIXES):
            raise ValueError(
                f"inventory package {name!r} is a binary kernel package; use the OS source package name (e.g. 'linux' or 'linux-aws') or the 'kernel' field"
            )
        records.append(PackageRecord(
            eco, name, str(item["version"]).strip(),
            str(item.get("project") or default_project), "inventory",
            exposed=bool(item.get("exposed", False)),
            kernel=bool(item.get("is_kernel", False)) or name == "linux",
        ))
    return records


def _score_to_severity(score: float, *, allow_critical: bool = True) -> str:
    if allow_critical and score >= 9.0:
        return "critical"
    if score >= 7.0:
        return "high"
    if score >= 4.0:
        return "medium"
    return "low" if score > 0.0 else "unknown"


def _parse_severity_word(raw: object) -> str:
    if not isinstance(raw, str):
        return "unknown"
    word = raw.strip().lower()
    if word in {"critical", "high", "low"}:
        return word
    if word in {"medium", "moderate"}:
        return "medium"
    if word in {"negligible", "unimportant", "informational", "info"}:
        return "low"
    return "unknown"


def _cvss3_base_score(vector: str) -> float | None:
    if not vector.startswith(("CVSS:3.0/", "CVSS:3.1/")):
        return None
    metrics: dict[str, str] = {}
    for part in vector.split("/")[1:]:
        k, sep, v = part.partition(":")
        if sep:
            metrics[k] = v
    scope = metrics.get("S")
    if scope not in {"U", "C"}:
        return None
    av = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.20}.get(metrics.get("AV", ""))
    ac = {"L": 0.77, "H": 0.44}.get(metrics.get("AC", ""))
    pr = ({"N": 0.85, "L": 0.62, "H": 0.27} if scope == "U" else {"N": 0.85, "L": 0.68, "H": 0.50}).get(metrics.get("PR", ""))
    ui = {"N": 0.85, "R": 0.62}.get(metrics.get("UI", ""))
    c = {"N": 0.0, "L": 0.22, "H": 0.56}.get(metrics.get("C", ""))
    i = {"N": 0.0, "L": 0.22, "H": 0.56}.get(metrics.get("I", ""))
    a = {"N": 0.0, "L": 0.22, "H": 0.56}.get(metrics.get("A", ""))
    if None in (av, ac, pr, ui, c, i, a):
        return None
    assert av is not None and ac is not None and pr is not None and ui is not None and c is not None and i is not None and a is not None
    iss = 1.0 - ((1.0 - c) * (1.0 - i) * (1.0 - a))
    impact = 6.42 * iss if scope == "U" else (7.52 * (iss - 0.029) - 3.25 * ((iss - 0.02) ** 15))
    if impact <= 0.0:
        return 0.0
    exploit = 8.22 * av * ac * pr * ui
    raw = min(impact + exploit, 10.0) if scope == "U" else min(1.08 * (impact + exploit), 10.0)
    return math.ceil(round(raw * 100000) / 10000) / 10.0


def _cvss2_base_score(vector: str) -> float | None:
    metrics: dict[str, str] = {}
    for part in vector.strip("()").split("/"):
        k, sep, v = part.partition(":")
        if sep:
            metrics[k] = v
    av = {"L": 0.395, "A": 0.646, "N": 1.0}.get(metrics.get("AV", ""))
    ac = {"H": 0.35, "M": 0.61, "L": 0.71}.get(metrics.get("AC", ""))
    au = {"M": 0.45, "S": 0.56, "N": 0.704}.get(metrics.get("Au", ""))
    c = {"N": 0.0, "P": 0.275, "C": 0.660}.get(metrics.get("C", ""))
    i = {"N": 0.0, "P": 0.275, "C": 0.660}.get(metrics.get("I", ""))
    a = {"N": 0.0, "P": 0.275, "C": 0.660}.get(metrics.get("A", ""))
    if None in (av, ac, au, c, i, a):
        return None
    assert av is not None and ac is not None and au is not None and c is not None and i is not None and a is not None
    impact = 10.41 * (1.0 - (1.0 - c) * (1.0 - i) * (1.0 - a))
    if impact <= 0.0:
        return 0.0
    exploit = 20.0 * av * ac * au
    return max(0.0, min(10.0, round(((0.6 * impact) + (0.4 * exploit) - 1.5) * 1.176, 1)))


# Official FIRST.org CVSS v4.0 MacroVector lookup table and scoring constants (BSD-2-Clause, FIRST.org / Red Hat).
_CVSS4_LOOKUP: dict[str, float] = {
    "000000": 10.0, "000001": 9.9, "000010": 9.8, "000011": 9.5, "000020": 9.5, "000021": 9.2,
    "000100": 10.0, "000101": 9.6, "000110": 9.3, "000111": 8.7, "000120": 9.1, "000121": 8.1,
    "000200": 9.3, "000201": 9.0, "000210": 8.9, "000211": 8.0, "000220": 8.1, "000221": 6.8,
    "001000": 9.8, "001001": 9.5, "001010": 9.5, "001011": 9.2, "001020": 9.0, "001021": 8.4,
    "001100": 9.3, "001101": 9.2, "001110": 8.9, "001111": 8.1, "001120": 8.1, "001121": 6.5,
    "001200": 8.8, "001201": 8.0, "001210": 7.8, "001211": 7.0, "001220": 6.9, "001221": 4.8,
    "002001": 9.2, "002011": 8.2, "002021": 7.2, "002101": 7.9, "002111": 6.9, "002121": 5.0,
    "002201": 6.9, "002211": 5.5, "002221": 2.7,
    "010000": 9.9, "010001": 9.7, "010010": 9.5, "010011": 9.2, "010020": 9.2, "010021": 8.5,
    "010100": 9.5, "010101": 9.1, "010110": 9.0, "010111": 8.3, "010120": 8.4, "010121": 7.1,
    "010200": 9.2, "010201": 8.1, "010210": 8.2, "010211": 7.1, "010220": 7.2, "010221": 5.3,
    "011000": 9.5, "011001": 9.3, "011010": 9.2, "011011": 8.5, "011020": 8.5, "011021": 7.3,
    "011100": 9.2, "011101": 8.2, "011110": 8.0, "011111": 7.2, "011120": 7.0, "011121": 5.9,
    "011200": 8.4, "011201": 7.0, "011210": 7.1, "011211": 5.2, "011220": 5.0, "011221": 3.0,
    "012001": 8.6, "012011": 7.5, "012021": 5.2, "012101": 7.1, "012111": 5.2, "012121": 2.9,
    "012201": 6.3, "012211": 2.9, "012221": 1.7,
    "100000": 9.8, "100001": 9.5, "100010": 9.4, "100011": 8.7, "100020": 9.1, "100021": 8.1,
    "100100": 9.4, "100101": 8.9, "100110": 8.6, "100111": 7.4, "100120": 7.7, "100121": 6.4,
    "100200": 8.7, "100201": 7.5, "100210": 7.4, "100211": 6.3, "100220": 6.3, "100221": 4.9,
    "101000": 9.4, "101001": 8.9, "101010": 8.8, "101011": 7.7, "101020": 7.6, "101021": 6.7,
    "101100": 8.6, "101101": 7.6, "101110": 7.4, "101111": 5.8, "101120": 5.9, "101121": 5.0,
    "101200": 7.2, "101201": 5.7, "101210": 5.7, "101211": 5.2, "101220": 5.2, "101221": 2.5,
    "102001": 8.3, "102011": 7.0, "102021": 5.4, "102101": 6.5, "102111": 5.8, "102121": 2.6,
    "102201": 5.3, "102211": 2.1, "102221": 1.3,
    "110000": 9.5, "110001": 9.0, "110010": 8.8, "110011": 7.6, "110020": 7.6, "110021": 7.0,
    "110100": 9.0, "110101": 7.7, "110110": 7.5, "110111": 6.2, "110120": 6.1, "110121": 5.3,
    "110200": 7.7, "110201": 6.6, "110210": 6.8, "110211": 5.9, "110220": 5.2, "110221": 3.0,
    "111000": 8.9, "111001": 7.8, "111010": 7.6, "111011": 6.7, "111020": 6.2, "111021": 5.8,
    "111100": 7.4, "111101": 5.9, "111110": 5.7, "111111": 5.7, "111120": 4.7, "111121": 2.3,
    "111200": 6.1, "111201": 5.2, "111210": 5.7, "111211": 2.9, "111220": 2.4, "111221": 1.6,
    "112001": 7.1, "112011": 5.9, "112021": 3.0, "112101": 5.8, "112111": 2.6, "112121": 1.5,
    "112201": 2.3, "112211": 1.3, "112221": 0.6,
    "200000": 9.3, "200001": 8.7, "200010": 8.6, "200011": 7.2, "200020": 7.5, "200021": 5.8,
    "200100": 8.6, "200101": 7.4, "200110": 7.4, "200111": 6.1, "200120": 5.6, "200121": 3.4,
    "200200": 7.0, "200201": 5.4, "200210": 5.2, "200211": 4.0, "200220": 4.0, "200221": 2.2,
    "201000": 8.5, "201001": 7.5, "201010": 7.4, "201011": 5.5, "201020": 6.2, "201021": 5.1,
    "201100": 7.2, "201101": 5.7, "201110": 5.5, "201111": 4.1, "201120": 4.6, "201121": 1.9,
    "201200": 5.3, "201201": 3.6, "201210": 3.4, "201211": 1.9, "201220": 1.9, "201221": 0.8,
    "202001": 6.4, "202011": 5.1, "202021": 2.0, "202101": 4.7, "202111": 2.1, "202121": 1.1,
    "202201": 2.4, "202211": 0.9, "202221": 0.4,
    "210000": 8.8, "210001": 7.5, "210010": 7.3, "210011": 5.3, "210020": 6.0, "210021": 5.0,
    "210100": 7.3, "210101": 5.5, "210110": 5.9, "210111": 4.0, "210120": 4.1, "210121": 2.0,
    "210200": 5.4, "210201": 4.3, "210210": 4.5, "210211": 2.2, "210220": 2.0, "210221": 1.1,
    "211000": 7.5, "211001": 5.5, "211010": 5.8, "211011": 4.5, "211020": 4.0, "211021": 2.1,
    "211100": 6.1, "211101": 5.1, "211110": 4.8, "211111": 1.8, "211120": 2.0, "211121": 0.9,
    "211200": 4.6, "211201": 1.8, "211210": 1.7, "211211": 0.7, "211220": 0.8, "211221": 0.2,
    "212001": 5.3, "212011": 2.4, "212021": 1.4, "212101": 2.4, "212111": 1.2, "212121": 0.5,
    "212201": 1.0, "212211": 0.3, "212221": 0.1,
}
_CVSS4_LEVELS: dict[str, dict[str, float]] = {
    "AV": {"N": 0.0, "A": 0.1, "L": 0.2, "P": 0.3}, "PR": {"N": 0.0, "L": 0.1, "H": 0.2}, "UI": {"N": 0.0, "P": 0.1, "A": 0.2},
    "AC": {"L": 0.0, "H": 0.1}, "AT": {"N": 0.0, "P": 0.1},
    "VC": {"H": 0.0, "L": 0.1, "N": 0.2}, "VI": {"H": 0.0, "L": 0.1, "N": 0.2}, "VA": {"H": 0.0, "L": 0.1, "N": 0.2},
    "SC": {"H": 0.1, "L": 0.2, "N": 0.3}, "SI": {"S": 0.0, "H": 0.1, "L": 0.2, "N": 0.3}, "SA": {"S": 0.0, "H": 0.1, "L": 0.2, "N": 0.3},
    "CR": {"H": 0.0, "M": 0.1, "L": 0.2}, "IR": {"H": 0.0, "M": 0.1, "L": 0.2}, "AR": {"H": 0.0, "M": 0.1, "L": 0.2},
}
_CVSS4_MAX_SEVERITY_EQ1 = {0: 1, 1: 4, 2: 5}
_CVSS4_MAX_SEVERITY_EQ2 = {0: 1, 1: 2}
_CVSS4_MAX_SEVERITY_EQ36 = {(0, 0): 7, (0, 1): 6, (1, 0): 8, (1, 1): 8, (2, 1): 10}
_CVSS4_MAX_SEVERITY_EQ4 = {0: 6, 1: 5, 2: 4}
_CVSS4_MAX_EQ1: dict[int, tuple[dict[str, str], ...]] = {
    0: ({"AV": "N", "PR": "N", "UI": "N"},),
    1: ({"AV": "A", "PR": "N", "UI": "N"}, {"AV": "N", "PR": "L", "UI": "N"}, {"AV": "N", "PR": "N", "UI": "P"}),
    2: ({"AV": "P", "PR": "N", "UI": "N"}, {"AV": "A", "PR": "L", "UI": "P"}),
}
_CVSS4_MAX_EQ2: dict[int, tuple[dict[str, str], ...]] = {
    0: ({"AC": "L", "AT": "N"},),
    1: ({"AC": "H", "AT": "N"}, {"AC": "L", "AT": "P"}),
}
_CVSS4_MAX_EQ36: dict[tuple[int, int], tuple[dict[str, str], ...]] = {
    (0, 0): ({"VC": "H", "VI": "H", "VA": "H", "CR": "H", "IR": "H", "AR": "H"},),
    (0, 1): ({"VC": "H", "VI": "H", "VA": "L", "CR": "M", "IR": "M", "AR": "H"}, {"VC": "H", "VI": "H", "VA": "H", "CR": "M", "IR": "M", "AR": "M"}),
    (1, 0): ({"VC": "L", "VI": "H", "VA": "H", "CR": "H", "IR": "H", "AR": "H"}, {"VC": "H", "VI": "L", "VA": "H", "CR": "H", "IR": "H", "AR": "H"}),
    (1, 1): (
        {"VC": "L", "VI": "H", "VA": "L", "CR": "H", "IR": "M", "AR": "H"},
        {"VC": "L", "VI": "H", "VA": "H", "CR": "H", "IR": "M", "AR": "M"},
        {"VC": "H", "VI": "L", "VA": "H", "CR": "M", "IR": "H", "AR": "M"},
        {"VC": "H", "VI": "L", "VA": "L", "CR": "M", "IR": "H", "AR": "H"},
        {"VC": "L", "VI": "L", "VA": "H", "CR": "H", "IR": "H", "AR": "M"},
    ),
    (2, 1): ({"VC": "L", "VI": "L", "VA": "L", "CR": "H", "IR": "H", "AR": "H"},),
}
_CVSS4_MAX_EQ4: dict[int, tuple[dict[str, str], ...]] = {
    0: ({"SC": "H", "SI": "S", "SA": "S"},),
    1: ({"SC": "H", "SI": "H", "SA": "H"},),
    2: ({"SC": "L", "SI": "L", "SA": "L"},),
}


def _cvss4_score(vector: str) -> float | None:
    """Compute official FIRST.org CVSS v4.0 score from a CVSS:4.0 vector string."""
    if not vector.startswith("CVSS:4.0/"):
        return None
    raw: dict[str, str] = {}
    for part in vector.split("/")[1:]:
        k, sep, v = part.partition(":")
        if sep:
            raw[k] = v
    required = ("AV", "AC", "AT", "PR", "UI", "VC", "VI", "VA", "SC", "SI", "SA")
    if any(k not in raw for k in required):
        return None

    def eff(metric: str) -> str:
        if metric == "E":
            v = raw.get("E", "X")
            return "A" if v == "X" else v
        if metric in {"CR", "IR", "AR"}:
            v = raw.get(metric, "X")
            return "H" if v == "X" else v
        mod = raw.get(f"M{metric}", "X")
        if mod != "X":
            return mod
        return raw.get(metric, "X")

    vals = {k: eff(k) for k in ("AV", "AC", "AT", "PR", "UI", "VC", "VI", "VA", "SC", "SI", "SA", "CR", "IR", "AR", "E")}
    if any(vals[k] not in _CVSS4_LEVELS[k] for k in _CVSS4_LEVELS) or vals["E"] not in {"A", "P", "U"}:
        return None
    if all(vals[k] == "N" for k in ("VC", "VI", "VA", "SC", "SI", "SA")):
        return 0.0

    av, pr, ui, ac, at = vals["AV"], vals["PR"], vals["UI"], vals["AC"], vals["AT"]
    vc, vi, va, sc, si, sa = vals["VC"], vals["VI"], vals["VA"], vals["SC"], vals["SI"], vals["SA"]
    cr, ir, ar, exploit = vals["CR"], vals["IR"], vals["AR"], vals["E"]

    eq1 = 0 if (av == "N" and pr == "N" and ui == "N") else (1 if ("N" in (av, pr, ui) and av != "P") else 2)
    eq2 = 0 if (ac == "L" and at == "N") else 1
    eq3 = 0 if (vc == "H" and vi == "H") else (1 if "H" in (vc, vi, va) else 2)
    eq4 = 0 if (raw.get("MSI") == "S" or raw.get("MSA") == "S") else (1 if "H" in (sc, si, sa) else 2)
    eq5 = {"A": 0, "P": 1, "U": 2}[exploit]
    eq6 = 0 if ((cr == "H" and vc == "H") or (ir == "H" and vi == "H") or (ar == "H" and va == "H")) else 1

    macro = f"{eq1}{eq2}{eq3}{eq4}{eq5}{eq6}"
    base = _CVSS4_LOOKUP.get(macro)
    if base is None:
        return None

    low1 = _CVSS4_LOOKUP.get(f"{eq1 + 1}{eq2}{eq3}{eq4}{eq5}{eq6}")
    low2 = _CVSS4_LOOKUP.get(f"{eq1}{eq2 + 1}{eq3}{eq4}{eq5}{eq6}")
    if eq3 == 0 and eq6 == 0:
        l_left = _CVSS4_LOOKUP.get(f"{eq1}{eq2}0{eq4}{eq5}1")
        l_right = _CVSS4_LOOKUP.get(f"{eq1}{eq2}1{eq4}{eq5}0")
        low36 = l_left if (l_left is not None and (l_right is None or l_left > l_right)) else l_right
    elif eq3 == 1 and eq6 == 0:
        low36 = _CVSS4_LOOKUP.get(f"{eq1}{eq2}1{eq4}{eq5}1")
    elif eq6 == 1 and eq3 in {0, 1}:
        low36 = _CVSS4_LOOKUP.get(f"{eq1}{eq2}{eq3 + 1}{eq4}{eq5}1")
    else:
        low36 = None
    low4 = _CVSS4_LOOKUP.get(f"{eq1}{eq2}{eq3}{eq4 + 1}{eq5}{eq6}")
    low5 = _CVSS4_LOOKUP.get(f"{eq1}{eq2}{eq3}{eq4}{eq5 + 1}{eq6}")

    def pick_distance(candidates: tuple[dict[str, str], ...]) -> float:
        for cand in candidates:
            dists = [_CVSS4_LEVELS[k][vals[k]] - _CVSS4_LEVELS[k][v] for k, v in cand.items()]
            if all(d >= -1e-12 for d in dists):
                return sum(dists)
        return 0.0

    d1 = pick_distance(_CVSS4_MAX_EQ1[eq1])
    d2 = pick_distance(_CVSS4_MAX_EQ2[eq2])
    d36 = pick_distance(_CVSS4_MAX_EQ36[(eq3, eq6)])
    d4 = pick_distance(_CVSS4_MAX_EQ4[eq4])

    total_norm = 0.0
    n_lower = 0
    for low_score, dist, max_steps in (
        (low1, d1, _CVSS4_MAX_SEVERITY_EQ1[eq1]),
        (low2, d2, _CVSS4_MAX_SEVERITY_EQ2[eq2]),
        (low36, d36, _CVSS4_MAX_SEVERITY_EQ36[(eq3, eq6)]),
        (low4, d4, _CVSS4_MAX_SEVERITY_EQ4[eq4]),
        (low5, 0.0, 1),
    ):
        if low_score is not None:
            n_lower += 1
            total_norm += (base - low_score) * (dist / (max_steps * 0.1))

    mean_dist = (total_norm / n_lower) if n_lower else 0.0
    score = max(0.0, min(10.0, base - mean_dist))
    return math.floor((score + 1e-6) * 10.0 + 0.5) / 10.0


def _parse_severity_entry(entry: Mapping[str, Any]) -> str:
    score = entry.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return _score_to_severity(float(score))
    if isinstance(score, str):
        text = score.strip()
        if (word := _parse_severity_word(text)) != "unknown":
            return word
        if (v4 := _cvss4_score(text)) is not None:
            return _score_to_severity(v4)
        if (v3 := _cvss3_base_score(text)) is not None:
            return _score_to_severity(v3)
        if (v2 := _cvss2_base_score(text)) is not None:
            return _score_to_severity(v2, allow_critical=False)
        try:
            return _score_to_severity(float(text))
        except ValueError:
            return "unknown"
    return "unknown"


def _iter_cves_map_severities(container: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    db_box = container.get("database_specific")
    if not isinstance(db_box, Mapping):
        return []
    cves_map = db_box.get("cves_map")
    if not isinstance(cves_map, Mapping):
        return []
    entries: list[Mapping[str, Any]] = []
    for cve_item in cves_map.get("cves") or ():
        if isinstance(cve_item, Mapping):
            for sev in cve_item.get("severity") or ():
                if isinstance(sev, Mapping):
                    entries.append(sev)
    return entries


def _extract_severity(advisory: Mapping[str, Any], pkg: PackageRecord | None = None) -> str:
    if pkg is not None and pkg.ecosystem.lower().startswith("ubuntu"):
        ubuntu_best = "unknown"

        def consider_ubuntu(candidate: str) -> None:
            nonlocal ubuntu_best
            if _SEVERITY_ORDER.get(candidate, 0) > _SEVERITY_ORDER[ubuntu_best]:
                ubuntu_best = candidate

        def scan_ubuntu(container: Mapping[str, Any]) -> None:
            eco_box = container.get("ecosystem_specific")
            if isinstance(eco_box, Mapping):
                consider_ubuntu(_parse_severity_word(eco_box.get("ubuntu_priority")))
            for entry in (*(container.get("severity") or ()), *_iter_cves_map_severities(container)):
                if isinstance(entry, Mapping) and str(entry.get("type") or "").strip().lower() == "ubuntu":
                    consider_ubuntu(_parse_severity_word(entry.get("score")))

        scan_ubuntu(advisory)
        for aff in advisory.get("affected") or ():
            if isinstance(aff, Mapping) and _affected_entry_matches_pkg(aff, pkg):
                scan_ubuntu(aff)
        if ubuntu_best != "unknown":
            return ubuntu_best

    best = "unknown"

    def consider(candidate: str) -> None:
        nonlocal best
        if _SEVERITY_ORDER.get(candidate, 0) > _SEVERITY_ORDER[best]:
            best = candidate

    def scan_container(container: Mapping[str, Any]) -> None:
        for box_key in ("database_specific", "ecosystem_specific"):
            box = container.get(box_key)
            if isinstance(box, Mapping):
                consider(_parse_severity_word(box.get("severity") or box.get("ubuntu_priority")))
        for entry in (*(container.get("severity") or ()), *_iter_cves_map_severities(container)):
            if isinstance(entry, Mapping):
                consider(_parse_severity_entry(entry))

    scan_container(advisory)
    for aff in advisory.get("affected") or ():
        if isinstance(aff, Mapping) and (pkg is None or _affected_entry_matches_pkg(aff, pkg)):
            scan_container(aff)
    return best


def _is_malicious_advisory(adv_id: str, adv: Mapping[str, Any]) -> bool:
    candidates: list[str] = [adv_id]
    for key in ("aliases", "upstream"):
        for item in adv.get(key) or ():
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    return any(_MALICIOUS_ID_RE.fullmatch(cand) is not None for cand in candidates)


def _extract_cves(adv_id: str, adv: Mapping[str, Any]) -> list[str]:
    candidates: list[str] = [adv_id]
    for key in ("aliases", "upstream"):
        for item in adv.get(key) or ():
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    found: set[str] = set()
    for raw in candidates:
        if _CVE_RE.fullmatch(raw):
            found.add(raw.upper())
        elif m := _PREFIXED_CVE_RE.fullmatch(raw):
            found.add(m.group(1).upper())
    return sorted(found)


def _fetch_cisa_kev(fetcher: HttpFetcher, url: str, timeout: float) -> set[str]:
    payload = _parse_json_bytes(fetcher(url, None, timeout))
    if not isinstance(payload, Mapping) or not isinstance(payload.get("vulnerabilities"), list):
        raise FeedReadError("invalid_schema")
    return {
        row["cveID"].strip().upper()
        for row in payload["vulnerabilities"]
        if isinstance(row, Mapping) and isinstance(row.get("cveID"), str) and _CVE_RE.fullmatch(row["cveID"].strip())
    }


def _is_os_package(pkg: PackageRecord) -> bool:
    eco = pkg.ecosystem.strip().lower()
    if eco.startswith(_OS_ECOSYSTEM_PREFIXES):
        return True
    return pkg.kernel or (pkg.source_file in {"inventory", "inventory:kernel"} and eco not in {"pypi", "npm"})


def _stub_cve_id(adv_id: str) -> str | None:
    raw = adv_id.strip()
    if _CVE_RE.fullmatch(raw):
        return raw.upper()
    if match := _PREFIXED_CVE_RE.fullmatch(raw):
        return match.group(1).upper()
    return None


def _should_load_os_stub(adv_id: str, kev_set: set[str], *, kev_available: bool) -> bool:
    if _OS_NOTICE_RE.fullmatch(adv_id):
        return True
    if not kev_available:
        return False
    if adv_id.upper() in kev_set:
        return True
    stub_cve = _stub_cve_id(adv_id)
    return stub_cve is not None and stub_cve in kev_set


def _compact_advisory(detail: Mapping[str, Any], target_pkgs: Sequence[PackageRecord]) -> dict[str, Any]:
    """Retain only fields and matching affected entries needed for matching and ranking."""
    compact: dict[str, Any] = {k: detail[k] for k in _COMPACT_ADVISORY_KEYS if k in detail}
    raw_affected = detail.get("affected")
    if isinstance(raw_affected, list) and raw_affected:
        filtered = [
            {k: entry[k] for k in _COMPACT_AFFECTED_KEYS if k in entry}
            for entry in raw_affected
            if isinstance(entry, Mapping) and any(_affected_entry_matches_pkg(entry, pkg) for pkg in target_pkgs)
        ]
        compact["affected"] = filtered
        if not filtered:
            compact["_affected_filtered_empty"] = True
    return compact


@dataclass(frozen=True)
class _OsPackageFilterStats:
    total_identifiers: int
    loaded_identifiers: int
    skipped_identifiers: int


def _fetch_osv_matches(
    packages: Sequence[PackageRecord],
    fetcher: HttpFetcher,
    querybatch_url: str,
    vuln_url_template: str,
    timeout: float,
    *,
    kev_set: set[str],
    kev_available: bool,
    max_pages: int = _MAX_OSV_PAGES,
    max_detail_fetches: int = _MAX_DETAIL_FETCHES,
) -> tuple[list[tuple[PackageRecord, dict[str, Any]]], dict[tuple[str, str, str], _OsPackageFilterStats]]:
    by_pkg_key: dict[tuple[str, str, str], list[PackageRecord]] = {}
    for pkg in packages:
        by_pkg_key.setdefault((pkg.ecosystem, pkg.name, pkg.version), []).append(pkg)
    key_is_os = {key: all(_is_os_package(p) for p in pkgs) for key, pkgs in by_pkg_key.items()}
    pending: list[tuple[tuple[str, str, str], str | None]] = [(key, None) for key in by_pkg_key]
    detail_cache: dict[str, dict[str, Any]] = {}
    key_all_ids: dict[tuple[str, str, str], list[str]] = {key: [] for key in by_pkg_key}
    seen_per_key: dict[tuple[str, str, str], set[str]] = {key: set() for key in by_pkg_key}

    page_round = 0
    while pending:
        page_round += 1
        if page_round > max_pages:
            raise FeedReadError("pagination_limit_exceeded")
        next_pending: list[tuple[tuple[str, str, str], str | None]] = []
        for start in range(0, len(pending), _BATCH_SIZE):
            chunk = pending[start : start + _BATCH_SIZE]
            queries: list[dict[str, Any]] = []
            for (eco, name, ver), token in chunk:
                q: dict[str, Any] = {"package": {"name": name, "ecosystem": eco}, "version": ver}
                if token is not None:
                    q["page_token"] = token
                queries.append(q)
            payload = _parse_json_bytes(fetcher(querybatch_url, json.dumps({"queries": queries}).encode("utf-8"), timeout))
            results = payload.get("results") if isinstance(payload, Mapping) else None
            if not isinstance(results, list) or len(results) != len(chunk):
                raise FeedReadError("invalid_schema")
            for (key, _), res in zip(chunk, results, strict=True):
                if not isinstance(res, Mapping):
                    raise FeedReadError("invalid_schema")
                vulns = res.get("vulns")
                if vulns is not None and not isinstance(vulns, list):
                    raise FeedReadError("invalid_schema")
                for stub in vulns or ():
                    if not isinstance(stub, Mapping) or not isinstance(stub.get("id"), str) or not stub["id"].strip():
                        raise FeedReadError("invalid_schema")
                    adv_id = stub["id"].strip()
                    if "affected" in stub or "summary" in stub or "severity" in stub:
                        detail_cache[adv_id] = _compact_advisory(stub, packages)
                    if adv_id not in seen_per_key[key]:
                        seen_per_key[key].add(adv_id)
                        key_all_ids[key].append(adv_id)
                if "next_page_token" in res and res["next_page_token"] is not None:
                    raw_tok = res["next_page_token"]
                    if not isinstance(raw_tok, str) or not raw_tok.strip():
                        raise FeedReadError("invalid_schema")
                    next_pending.append((key, raw_tok.strip()))
        pending = next_pending

    key_load_ids: dict[tuple[str, str, str], list[str]] = {}
    os_stats: dict[tuple[str, str, str], _OsPackageFilterStats] = {}
    for key, all_ids in key_all_ids.items():
        if key_is_os[key]:
            load_ids = [adv_id for adv_id in all_ids if _should_load_os_stub(adv_id, kev_set, kev_available=kev_available)]
            key_load_ids[key] = load_ids
            os_stats[key] = _OsPackageFilterStats(
                total_identifiers=len(all_ids),
                loaded_identifiers=len(load_ids),
                skipped_identifiers=len(all_ids) - len(load_ids),
            )
        else:
            key_load_ids[key] = all_ids

    missing_ids: list[str] = []
    missing_seen: set[str] = set()
    for adv_list in key_load_ids.values():
        for adv_id in adv_list:
            if adv_id not in detail_cache and adv_id not in missing_seen:
                missing_seen.add(adv_id)
                missing_ids.append(adv_id)

    if len(missing_ids) > max_detail_fetches:
        raise FeedReadError("detail_fetch_limit_exceeded")

    def _load_detail(adv_id: str) -> tuple[str, dict[str, Any]]:
        detail = _parse_json_bytes(fetcher(vuln_url_template.format(vuln_id=quote(adv_id, safe="")), None, timeout))
        if not isinstance(detail, Mapping):
            raise FeedReadError("invalid_schema")
        return adv_id, _compact_advisory(detail, packages)

    if missing_ids:
        if fetcher is _default_http_fetch and len(missing_ids) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(_DETAIL_WORKERS, len(missing_ids))) as pool:
                for adv_id, detail in pool.map(_load_detail, missing_ids):
                    detail_cache[adv_id] = detail
        else:
            for adv_id in missing_ids:
                _, detail_cache[adv_id] = _load_detail(adv_id)

    hits = [
        (pkg, detail_cache[adv_id])
        for key, pkgs in by_pkg_key.items()
        for adv_id in key_load_ids[key]
        for pkg in pkgs
    ]
    return hits, os_stats


def run_match(
    *,
    packages: Sequence[PackageRecord],
    fetcher: HttpFetcher | None = None,
    kev_fetcher: HttpFetcher | None = None,
    osv_querybatch_url: str = OSV_QUERYBATCH_URL,
    osv_vuln_url_template: str = OSV_VULN_URL_TEMPLATE,
    cisa_kev_url: str = CISA_KEV_URL,
    timeout: float = _DEFAULT_TIMEOUT_S,
    scanned_repos: Sequence[str] = (),
    missing_repos: Sequence[str] = (),
    max_pages: int = _MAX_OSV_PAGES,
    max_detail_fetches: int = _MAX_DETAIL_FETCHES,
) -> dict[str, Any]:
    """Run deterministic OSV + CISA KEV matching; unreadable feeds report status='unknown'."""
    active_fetcher = _default_http_fetch if fetcher is None else fetcher
    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    feeds: dict[str, dict[str, Any]] = {"osv": {"status": "unknown", "error": None}, "cisa_kev": {"status": "unknown", "error": None}}
    kev_set: set[str] = set()
    kev_available = False
    try:
        kev_set = _fetch_cisa_kev(kev_fetcher or active_fetcher, cisa_kev_url, timeout)
        kev_available = True
        feeds["cisa_kev"] = {"status": "ok", "error": None, "count": len(kev_set)}
    except FeedReadError as exc:
        feeds["cisa_kev"] = {"status": "unknown", "error": exc.category}
    hits: list[tuple[PackageRecord, dict[str, Any]]] = []
    os_stats: dict[tuple[str, str, str], _OsPackageFilterStats] = {}
    try:
        hits, os_stats = _fetch_osv_matches(
            packages, active_fetcher, osv_querybatch_url, osv_vuln_url_template, timeout,
            kev_set=kev_set, kev_available=kev_available, max_pages=max_pages, max_detail_fetches=max_detail_fetches,
        )
        feeds["osv"] = {"status": "ok", "error": None}
    except FeedReadError as exc:
        feeds["osv"] = {"status": "unknown", "error": exc.category}

    by_event: dict[str, dict[str, Any]] = {}
    matched_pkg_keys: set[tuple[str, str, str]] = set()
    for pkg, adv in hits:
        if not advisory_affects_package(adv, pkg):
            continue
        adv_id = str(adv.get("id") or "").strip()
        if not adv_id:
            continue
        matched_pkg_keys.add((pkg.ecosystem, pkg.name, pkg.version))
        cves = _extract_cves(adv_id, adv)
        candidate_key = cves[0] if len(cves) == 1 else adv_id
        event_key = re.sub(r"[^A-Za-z0-9._:/-]+", "-", candidate_key).strip("-")[:200] or "advisory"
        is_malicious = _is_malicious_advisory(adv_id, adv)
        severity = "critical" if is_malicious else _extract_severity(adv, pkg)
        in_kev = any(c in kev_set for c in cves) or adv_id.upper() in kev_set
        urgency = "urgent" if (in_kev or is_malicious or (severity in {"critical", "high"} and (pkg.exposed or pkg.kernel))) else (
            "daily" if (
                severity in {"critical", "high", "unknown"}
                or (severity == "medium" and (pkg.exposed or pkg.kernel))
            ) else "dropped"
        )
        urls: list[str] = []
        for ref in adv.get("references") or ():
            if isinstance(ref, Mapping) and isinstance(ref.get("url"), str):
                with contextlib.suppress(ValueError):
                    urls.append(news_store.validate_http_url(ref["url"]))
        primary_link = urls[0] if urls else f"https://osv.dev/vulnerability/{quote(adv_id, safe='-.')}"
        extra_links = news_store._merge_extra_links(primary_link, (), urls[1:])
        raw_adv_summary = news_store.sanitize_plain_text(
            str(adv.get("summary") or "")[: news_store.MAX_TITLE_LEN],
            field="title", max_len=news_store.MAX_TITLE_LEN, allow_empty=True,
        )
        fallback_title = news_store.sanitize_plain_text(
            f"{adv_id}: {pkg.name} {pkg.version}"[: news_store.MAX_TITLE_LEN],
            field="title", max_len=news_store.MAX_TITLE_LEN,
        )
        title = raw_adv_summary or fallback_title
        summary = news_store.sanitize_plain_text(
            f"{pkg.ecosystem} {pkg.name}=={pkg.version} ({pkg.source_file}): {title}"[: news_store.MAX_SUMMARY_LEN],
            field="summary", max_len=news_store.MAX_SUMMARY_LEN, allow_empty=True,
        )
        pkg_hit = {"ecosystem": pkg.ecosystem, "name": pkg.name, "version": pkg.version, "project": pkg.project, "source_file": pkg.source_file, "is_kernel": pkg.kernel, "fixed_version": _fixed_version(adv, pkg)}
        if (existing := by_event.get(event_key)) is None:
            by_event[event_key] = {
                "event_key": event_key, "advisory_ids": [adv_id], "cves": cves, "title": title,
                "link": primary_link, "extra_links": extra_links, "source": "osv", "topic": "security",
                "projects": [pkg.project], "severity": severity, "in_kev": in_kev, "urgency": urgency,
                "summary": summary, "packages": [pkg_hit],
            }
        else:
            if adv_id not in existing["advisory_ids"]:
                existing["advisory_ids"].append(adv_id)
            existing["cves"] = sorted(set(existing["cves"]) | set(cves))
            existing["extra_links"] = news_store._merge_extra_links(existing["link"], existing["extra_links"], [primary_link, *extra_links])
            if pkg.project not in existing["projects"]:
                existing["projects"].append(pkg.project)
            if _SEVERITY_ORDER[severity] > _SEVERITY_ORDER[existing["severity"]]:
                existing["severity"] = severity
            existing["in_kev"] = existing["in_kev"] or in_kev
            if _URGENCY_ORDER[urgency] > _URGENCY_ORDER[existing["urgency"]]:
                existing["urgency"] = urgency
            if pkg_hit not in existing["packages"]:
                existing["packages"].append(pkg_hit)

    matches = sorted(
        by_event.values(),
        key=lambda m: (-_URGENCY_ORDER[m["urgency"]], -int(m["in_kev"]), -_SEVERITY_ORDER[m["severity"]], m["event_key"]),
    )
    osv_ok = feeds["osv"]["status"] == "ok"
    skip_reason = _OS_SKIP_REASON if kev_available else _OS_SKIP_REASON_KEV_UNAVAILABLE
    os_packages: list[dict[str, Any]] = []
    seen_os_pkg: set[tuple[str, str, str, str]] = set()
    for pkg in packages:
        if not _is_os_package(pkg):
            continue
        dedup_key = (pkg.ecosystem, pkg.name, pkg.version, pkg.project)
        if dedup_key in seen_os_pkg:
            continue
        seen_os_pkg.add(dedup_key)
        key = (pkg.ecosystem, pkg.name, pkg.version)
        stat = os_stats.get(key)
        total_ids = stat.total_identifiers if stat is not None else None
        loaded_ids = stat.loaded_identifiers if stat is not None else None
        skipped_ids = stat.skipped_identifiers if stat is not None else None
        if not osv_ok or not kev_available:
            pkg_status = "unknown"
        elif key in matched_pkg_keys:
            pkg_status = "matches_found"
        elif skipped_ids and skipped_ids > 0:
            pkg_status = "filtered_no_matches"
        elif total_ids == 0:
            pkg_status = "no_records"
        else:
            pkg_status = "clean"
        os_packages.append({
            "ecosystem": pkg.ecosystem,
            "name": pkg.name,
            "version": pkg.version,
            "project": pkg.project,
            "is_kernel": pkg.kernel,
            "status": pkg_status,
            "kev_checked": kev_available,
            "total_identifiers": total_ids,
            "loaded_identifiers": loaded_ids,
            "skipped_identifiers": skipped_ids,
            "skipped_reason": skip_reason if (skipped_ids and skipped_ids > 0) else None,
        })
    total_os_skipped = sum(stat.skipped_identifiers for stat in os_stats.values())
    total_os_loaded = sum(stat.loaded_identifiers for stat in os_stats.values())
    total_os_ids = sum(stat.total_identifiers for stat in os_stats.values())
    os_summary = {
        "total_identifiers": total_os_ids if osv_ok else None,
        "loaded_identifiers": total_os_loaded if osv_ok else None,
        "skipped_identifiers": total_os_skipped if osv_ok else None,
        "skipped_reason": skip_reason if (osv_ok and total_os_skipped > 0) else None,
        "kev_checked": kev_available,
    }
    has_os_no_records = any(p["status"] == "no_records" for p in os_packages)
    status = (
        "unknown"
        if any(f["status"] != "ok" for f in feeds.values()) or (not packages and bool(missing_repos))
        else (
            "matches_found"
            if matches
            else (
                "filtered_no_matches"
                if total_os_skipped > 0
                else ("no_records" if has_os_no_records else "clean")
            )
        )
    )
    return {
        "schema": MATCH_SCHEMA_VERSION, "observed_at": observed_at, "status": status, "feeds": feeds,
        "checked_packages": len(packages), "scanned_repos": list(scanned_repos), "missing_repos": list(missing_repos),
        "os_advisory_summary": os_summary, "os_packages": os_packages, "matches": matches,
    }


def write_matches_to_store(matches: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Persist matched advisories into driver_state.news_items via news_store."""
    written: list[dict[str, Any]] = []
    with news_store.connect() as conn:
        for item in matches:
            res = news_store.add_news(
                conn, event_key=str(item["event_key"]), title=str(item["title"]), link=str(item["link"]),
                extra_links=list(item.get("extra_links") or ()), source=str(item.get("source") or "osv"),
                topic="security", projects=list(item["projects"]), urgency=str(item["urgency"]),
                summary=str(item.get("summary") or ""), disposition="pending",
            )
            written.append({"event_key": item["event_key"], "id": res["item"]["id"], "created": res["created"]})
    return written


def _parse_repo_dir(raw: str) -> tuple[str, Path]:
    key, sep, path_s = raw.partition("=")
    if not sep or not key.strip() or not path_s.strip():
        raise argparse.ArgumentTypeError("--repo-dir must be KEY=PATH")
    return key.strip(), Path(path_s.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Match repository lockfiles and OS/kernel inventory against OSV and CISA KEV.",
        epilog="Example:\n  .venv/bin/python -m lu_machinery.security.advisory_match --inventory inventory.json --json\n\n"
        "Outputs: advisory-match.v1 JSON on stdout. Exit codes: 0 feeds readable, 2 invalid input, 3 feed unknown.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--inventory", type=Path, help="JSON file with OS source package names (e.g. openssh, openssl) and kernel version/release")
    parser.add_argument("--repos-root", type=Path, help="Root directory containing fleet repository checkouts")
    parser.add_argument("--repo-dir", action="append", type=_parse_repo_dir, default=[], help="Explicit KEY=PATH repo")
    parser.add_argument("--no-repos", action="store_true", help="Skip scanning fleet repository lockfiles")
    parser.add_argument("--write-db", action="store_true", help="Store matches in driver_state.news_items")
    parser.add_argument("--json", action="store_true", help="Emit advisory-match.v1 JSON")
    parser.add_argument("--cisa-kev-url", default=CISA_KEV_URL, help="Override CISA KEV JSON feed URL")
    parser.add_argument("--timeout", type=float, default=_DEFAULT_TIMEOUT_S, help="Feed HTTP timeout in seconds")
    args = parser.parse_args(argv)
    try:
        packages: list[PackageRecord] = []
        scanned: list[str] = []
        missing: list[str] = []
        if not args.no_repos:
            repo_pkgs, scanned, missing = collect_repo_lockfiles(
                repo_dirs=dict(args.repo_dir) if args.repo_dir else None, repos_root_dir=args.repos_root
            )
            packages.extend(repo_pkgs)
        if args.inventory is not None:
            packages.extend(load_inventory_file(args.inventory))
        report = run_match(
            packages=packages, cisa_kev_url=args.cisa_kev_url, timeout=args.timeout, scanned_repos=scanned, missing_repos=missing
        )
        if args.write_db and report["matches"] and report["status"] != "unknown":
            try:
                import psycopg
            except ModuleNotFoundError as exc:
                if exc.name != "psycopg":
                    raise
                print("advisory-match: NEWS_STORE_POSTGRES_EXTRA_REQUIRED: install lu-machinery[postgres]", file=sys.stderr)
                return 2
            try:
                report["stored"] = write_matches_to_store(report["matches"])
            except psycopg.Error as exc:
                print(f"advisory-match: database operation failed (SQLSTATE {exc.sqlstate or 'unavailable'})", file=sys.stderr)
                return 3
        print(json.dumps(report, sort_keys=True))
        return 3 if report["status"] == "unknown" else 0
    except (ValueError, OSError, tomllib.TOMLDecodeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"advisory-match: invalid or unreadable input ({detail})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
