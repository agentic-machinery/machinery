"""Deterministic advisory matcher: OSV lockfiles + OS/kernel inventory ranked by CISA KEV."""

from __future__ import annotations

import argparse
import contextlib
import json
import re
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

_CVE_RE = re.compile(r"^CVE-[0-9]{4}-[0-9]{4,}\Z", re.IGNORECASE)
_REQ_PIN_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([A-Za-z0-9._+!-]+)")
_DEB_VER_RE = re.compile(r"^(?:([0-9]+):)?([A-Za-z0-9.+~:-]+?)(?:-([A-Za-z0-9.+~]+))?\Z")
_SEMVER_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\Z")
_KERNEL_RELEASE_RE = re.compile(r"^([0-9]+\.[0-9]+\.[0-9]+-[0-9]+)")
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
    is_kernel: bool = False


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


def _range_contains(ecosystem: str, version: str, events: Sequence[Mapping[str, Any]]) -> bool:
    affected = False
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if "introduced" in event:
            intro = str(event["introduced"])
            cmp = 0 if intro == "0" else compare_versions(ecosystem, version, intro)
            if cmp is not None and cmp >= 0:
                affected = True
        elif "fixed" in event:
            cmp = compare_versions(ecosystem, version, str(event["fixed"]))
            if cmp is not None and cmp >= 0:
                affected = False
        elif "last_affected" in event:
            cmp = compare_versions(ecosystem, version, str(event["last_affected"]))
            if cmp is not None and cmp > 0:
                affected = False
    return affected


def advisory_affects_package(advisory: Mapping[str, Any], pkg: PackageRecord) -> bool:
    """Verify whether an OSV advisory affects pkg (False on fixed or not-affected versions)."""
    affected_list = advisory.get("affected")
    if not isinstance(affected_list, list) or not affected_list:
        return True
    p_eco = pkg.ecosystem.lower()
    p_name = re.sub(r"[-_.]+", "-", pkg.name).lower() if p_eco == "pypi" else pkg.name.lower()
    for entry in affected_list:
        pkg_info = entry.get("package") if isinstance(entry, Mapping) else None
        if not isinstance(pkg_info, Mapping):
            continue
        a_eco = str(pkg_info.get("ecosystem") or "").lower()
        a_raw = str(pkg_info.get("name") or "")
        if not a_eco or not a_raw:
            continue
        if not (p_eco == a_eco or p_eco.startswith(f"{a_eco}:") or a_eco.startswith(f"{p_eco}:")):
            continue
        a_name = re.sub(r"[-_.]+", "-", a_raw).lower() if p_eco == "pypi" else a_raw.lower()
        if a_name != p_name:
            continue
        eco_spec = entry.get("ecosystem_specific")
        if isinstance(eco_spec, Mapping) and str(eco_spec.get("status") or eco_spec.get("ubuntu_status") or "").lower() in {"not-affected", "not_affected", "dne", "ignored"}:
            continue
        versions = entry.get("versions")
        if isinstance(versions, list) and pkg.version in [str(v) for v in versions]:
            return True
        for rng in entry.get("ranges") or ():
            if isinstance(rng, Mapping) and isinstance(rng.get("events"), list) and _range_contains(pkg.ecosystem, pkg.version, rng["events"]):
                return True
    return False


def parse_uv_lock(path: Path, project: str) -> list[PackageRecord]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return [
        PackageRecord("PyPI", pkg["name"], pkg["version"], project, path.name)
        for pkg in data.get("package", [])
        if isinstance(pkg, Mapping) and isinstance(pkg.get("name"), str) and pkg["name"] and isinstance(pkg.get("version"), str) and pkg["version"]
    ]


def parse_requirements_lock(path: Path, project: str) -> list[PackageRecord]:
    out: list[PackageRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if match := _REQ_PIN_RE.match(line.split("#", 1)[0].strip()):
            out.append(PackageRecord("PyPI", match.group(1), match.group(2), project, path.name))
    return out


def parse_package_lock(path: Path, project: str) -> list[PackageRecord]:
    data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(data, Mapping):
        raise ValueError("package-lock.json must be a JSON object")
    seen: dict[tuple[str, str], PackageRecord] = {}
    if isinstance(data.get("packages"), Mapping):
        for pkg_path, meta in data["packages"].items():
            if not pkg_path or not isinstance(meta, Mapping) or not isinstance(meta.get("version"), str) or not meta["version"]:
                continue
            name = meta.get("name") if isinstance(meta.get("name"), str) and meta["name"] else str(pkg_path).rsplit("node_modules/", 1)[-1] if "node_modules/" in str(pkg_path) else ""
            if name:
                seen[(name, meta["version"])] = PackageRecord("npm", name, meta["version"], project, path.name)
    elif isinstance(data.get("dependencies"), Mapping):
        for name, meta in data["dependencies"].items():
            if isinstance(meta, Mapping) and isinstance(meta.get("version"), str):
                seen[(str(name), meta["version"])] = PackageRecord("npm", str(name), meta["version"], project, path.name)
    return list(seen.values())


def collect_repo_lockfiles(
    *, repo_dirs: Mapping[str, Path] | None = None, repos_root_dir: Path | None = None
) -> tuple[list[PackageRecord], list[str], list[str]]:
    """Collect packages from lockfiles across registered repositories."""
    if repo_dirs is not None:
        targets = [(k, Path(v)) for k, v in repo_dirs.items()]
    else:
        try:
            fleet = load_fleet_repos()
        except FleetRepoError as exc:
            raise ValueError(f"fleet_repos unreadable: {exc}") from exc
        base = repos_root_dir if repos_root_dir is not None else repos_root()
        targets = [(r.key, base / r.local_name) for r in fleet.values()]
    records: list[PackageRecord] = []
    scanned, missing = [], []
    for project_key, repo_path in targets:
        if not repo_path.is_dir():
            missing.append(project_key)
            continue
        found = False
        for fname, fn in (("uv.lock", parse_uv_lock), ("requirements.lock", parse_requirements_lock), ("package-lock.json", parse_package_lock)):
            if (lock_path := repo_path / fname).is_file():
                records.extend(fn(lock_path, project_key))
                found = True
        if found:
            scanned.append(project_key)
    return records, scanned, missing


def load_inventory_file(path: Path) -> list[PackageRecord]:
    """Load an OS/package/kernel inventory JSON file."""
    raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(raw, Mapping):
        raise ValueError("inventory file must be a JSON object")
    default_project, default_eco = str(raw.get("project") or "fleet"), str(raw.get("os_ecosystem") or DEFAULT_OS_ECOSYSTEM)
    records: list[PackageRecord] = []
    kernel = raw.get("kernel")
    if isinstance(kernel, str) and kernel.strip():
        m = _KERNEL_RELEASE_RE.match(kernel.strip())
        records.append(PackageRecord(default_eco, "linux", m.group(1) if m else kernel.strip(), default_project, "inventory:kernel", is_kernel=True))
    elif isinstance(kernel, Mapping):
        k_pkg = str(kernel.get("package") or "linux").strip()
        k_ver = str(kernel.get("version") or "").strip()
        if not k_ver and isinstance(kernel.get("release"), str):
            m = _KERNEL_RELEASE_RE.match(kernel["release"].strip())
            k_ver = m.group(1) if m else kernel["release"].strip()
        if not k_pkg or not k_ver:
            raise ValueError("inventory kernel entry requires version or release")
        records.append(PackageRecord(str(kernel.get("ecosystem") or default_eco), k_pkg, k_ver, default_project, "inventory:kernel", is_kernel=True))
    pkgs = raw.get("packages") or []
    if not isinstance(pkgs, list):
        raise ValueError("inventory packages must be a list")
    for item in pkgs:
        if not isinstance(item, Mapping) or not str(item.get("name") or "").strip() or not str(item.get("version") or "").strip():
            raise ValueError("each inventory package requires name and version")
        name = str(item["name"]).strip()
        records.append(PackageRecord(
            str(item.get("ecosystem") or default_eco), name, str(item["version"]).strip(),
            str(item.get("project") or default_project), "inventory",
            exposed=bool(item.get("exposed", False)),
            is_kernel=bool(item.get("is_kernel", False)) or name == "linux" or name.startswith("linux-image"),
        ))
    return records


def _extract_severity(advisory: Mapping[str, Any]) -> str:
    for box_key in ("database_specific", "ecosystem_specific"):
        box = advisory.get(box_key)
        if isinstance(box, Mapping):
            raw = str(box.get("severity") or box.get("ubuntu_priority") or "").lower()
            if raw in {"critical", "high", "low"}:
                return raw
            if raw in {"medium", "moderate"}:
                return "medium"
            if raw == "negligible":
                return "low"
    for entry in advisory.get("severity") or ():
        if isinstance(entry, Mapping) and isinstance(entry.get("score"), (int, float)):
            num = float(entry["score"])
            return "critical" if num >= 9.0 else ("high" if num >= 7.0 else ("medium" if num >= 4.0 else ("low" if num > 0 else "unknown")))
    return "unknown"


def _fetch_cisa_kev(fetcher: HttpFetcher, url: str, timeout: float) -> set[str]:
    payload = _parse_json_bytes(fetcher(url, None, timeout))
    if not isinstance(payload, Mapping) or not isinstance(payload.get("vulnerabilities"), list):
        raise FeedReadError("invalid_schema")
    return {
        row["cveID"].strip().upper()
        for row in payload["vulnerabilities"]
        if isinstance(row, Mapping) and isinstance(row.get("cveID"), str) and _CVE_RE.fullmatch(row["cveID"].strip())
    }


def _fetch_osv_matches(
    packages: Sequence[PackageRecord], fetcher: HttpFetcher, querybatch_url: str, vuln_url_template: str, timeout: float
) -> list[tuple[PackageRecord, dict[str, Any]]]:
    raw_hits: list[tuple[PackageRecord, dict[str, Any]]] = []
    detail_cache: dict[str, dict[str, Any]] = {}
    for start in range(0, len(packages), _BATCH_SIZE):
        chunk = packages[start : start + _BATCH_SIZE]
        body = json.dumps({"queries": [{"package": {"name": p.name, "ecosystem": p.ecosystem}, "version": p.version} for p in chunk]}).encode("utf-8")
        payload = _parse_json_bytes(fetcher(querybatch_url, body, timeout))
        results = payload.get("results") if isinstance(payload, Mapping) else None
        if not isinstance(results, list) or len(results) != len(chunk):
            raise FeedReadError("invalid_schema")
        for pkg, res in zip(chunk, results, strict=True):
            if not isinstance(res, Mapping):
                raise FeedReadError("invalid_schema")
            for stub in res.get("vulns") or ():
                if not isinstance(stub, Mapping) or not isinstance(stub.get("id"), str) or not stub["id"].strip():
                    continue
                adv_id = stub["id"].strip()
                if "affected" in stub or "summary" in stub or "severity" in stub:
                    detail_cache[adv_id] = dict(stub)
                elif adv_id not in detail_cache:
                    detail = _parse_json_bytes(fetcher(vuln_url_template.format(vuln_id=quote(adv_id, safe="")), None, timeout))
                    if not isinstance(detail, Mapping):
                        raise FeedReadError("invalid_schema")
                    detail_cache[adv_id] = dict(detail)
                raw_hits.append((pkg, detail_cache[adv_id]))
    return raw_hits


def run_match(
    *,
    packages: Sequence[PackageRecord],
    fetcher: HttpFetcher | None = None,
    osv_querybatch_url: str = OSV_QUERYBATCH_URL,
    osv_vuln_url_template: str = OSV_VULN_URL_TEMPLATE,
    cisa_kev_url: str = CISA_KEV_URL,
    timeout: float = _DEFAULT_TIMEOUT_S,
    scanned_repos: Sequence[str] = (),
    missing_repos: Sequence[str] = (),
) -> dict[str, Any]:
    """Run deterministic OSV + CISA KEV matching; unreadable feeds report status='unknown'."""
    active_fetcher = _default_http_fetch if fetcher is None else fetcher
    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    feeds: dict[str, dict[str, Any]] = {"osv": {"status": "unknown", "error": None}, "cisa_kev": {"status": "unknown", "error": None}}
    kev_set: set[str] = set()
    try:
        kev_set = _fetch_cisa_kev(active_fetcher, cisa_kev_url, timeout)
        feeds["cisa_kev"] = {"status": "ok", "error": None, "count": len(kev_set)}
    except FeedReadError as exc:
        feeds["cisa_kev"] = {"status": "unknown", "error": exc.category}
    hits: list[tuple[PackageRecord, dict[str, Any]]] = []
    try:
        hits = _fetch_osv_matches(packages, active_fetcher, osv_querybatch_url, osv_vuln_url_template, timeout)
        feeds["osv"] = {"status": "ok", "error": None}
    except FeedReadError as exc:
        feeds["osv"] = {"status": "unknown", "error": exc.category}

    by_event: dict[str, dict[str, Any]] = {}
    for pkg, adv in hits:
        if not advisory_affects_package(adv, pkg):
            continue
        adv_id = str(adv.get("id") or "").strip()
        if not adv_id:
            continue
        aliases = [str(a).strip() for a in (adv.get("aliases") or ()) if isinstance(a, str) and a.strip()]
        cves = sorted({a.upper() for a in (adv_id, *aliases) if _CVE_RE.fullmatch(a)})
        candidate_key = cves[0] if len(cves) == 1 else adv_id
        event_key = re.sub(r"[^A-Za-z0-9._:/-]+", "-", candidate_key).strip("-")[:200] or "advisory"
        severity = _extract_severity(adv)
        in_kev = any(c in kev_set for c in cves) or adv_id.upper() in kev_set
        urgency = "urgent" if (in_kev or (severity in {"critical", "high"} and (pkg.exposed or pkg.is_kernel))) else (
            "daily" if (severity in {"critical", "high"} or (severity == "medium" and pkg.exposed)) else "dropped"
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
        pkg_hit = {"ecosystem": pkg.ecosystem, "name": pkg.name, "version": pkg.version, "project": pkg.project, "source_file": pkg.source_file, "is_kernel": pkg.is_kernel}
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
    status = (
        "unknown"
        if any(f["status"] != "ok" for f in feeds.values()) or (not packages and bool(missing_repos))
        else ("matches_found" if matches else "clean")
    )
    return {
        "schema": MATCH_SCHEMA_VERSION, "observed_at": observed_at, "status": status, "feeds": feeds,
        "checked_packages": len(packages), "scanned_repos": list(scanned_repos), "missing_repos": list(missing_repos), "matches": matches,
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
                summary=str(item.get("summary") or ""), disposition="dropped" if item["urgency"] == "dropped" else "pending",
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
    parser.add_argument("--inventory", type=Path, help="JSON file with OS packages and kernel version")
    parser.add_argument("--repos-root", type=Path, help="Root directory containing fleet repository checkouts")
    parser.add_argument("--repo-dir", action="append", type=_parse_repo_dir, default=[], help="Explicit KEY=PATH repo")
    parser.add_argument("--no-repos", action="store_true", help="Skip scanning fleet repository lockfiles")
    parser.add_argument("--write-db", action="store_true", help="Store matches in driver_state.news_items")
    parser.add_argument("--json", action="store_true", help="Emit advisory-match.v1 JSON")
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
        report = run_match(packages=packages, timeout=args.timeout, scanned_repos=scanned, missing_repos=missing)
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
