"""Tests for deterministic OSV + CISA KEV advisory matching (AC-02)."""

from __future__ import annotations

import http.client
import json
import subprocess

import pytest

from lu_machinery.control_plane import news_store
from lu_machinery.security import advisory_match as am
from tests.control_plane.test_news_store import news_pg_dsn as news_pg_dsn


def _fake_fetcher(osv_by_pkg: dict[tuple[str, str, str], list[dict]], vulns: dict[str, dict], kev_cves: list[str]):
    def fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": [{"cveID": c} for c in kev_cves]}).encode("utf-8")
        if url == am.OSV_QUERYBATCH_URL:
            req = json.loads((body or b"{}").decode("utf-8"))
            results = []
            for q in req["queries"]:
                key = (q["package"]["ecosystem"], q["package"]["name"], q["version"])
                results.append({"vulns": osv_by_pkg.get(key, [])})
            return json.dumps({"results": results}).encode("utf-8")
        for vid, detail in vulns.items():
            if url.endswith(f"/{vid}"):
                return json.dumps(detail).encode("utf-8")
        raise am.FeedReadError("http_404")

    return fetch


def test_finds_planted_lockfile_and_kernel_vulns_and_stays_quiet_on_fixed(tmp_path):
    """Defect class: vulnerable lockfile/kernel versions missed, fixed versions falsely alerted, or KEV rank ignored."""
    repo_dir = tmp_path / "machinery"
    repo_dir.mkdir()
    (repo_dir / "uv.lock").write_text(
        'version = 1\n\n'
        '[[package]]\nname = "cryptography"\nversion = "41.0.1"\n\n'
        '[[package]]\nname = "requests"\nversion = "2.32.4"\n',
        encoding="utf-8",
    )
    (repo_dir / "package-lock.json").write_text(
        json.dumps({"packages": {"": {"version": "1.0.0"}, "node_modules/minimatch": {"version": "3.0.4"}}}),
        encoding="utf-8",
    )
    inv_path = tmp_path / "inventory.json"
    inv_path.write_text(
        json.dumps(
            {
                "project": "fleet",
                "os_ecosystem": "Ubuntu:26.04",
                "kernel": {"package": "linux", "release": "6.8.0-45-generic"},
                "packages": [
                    {"name": "openssl", "version": "3.0.13-0ubuntu3.1", "exposed": True},
                    {"name": "curl", "version": "8.5.0-2ubuntu10.6", "exposed": False},
                ],
            }
        ),
        encoding="utf-8",
    )

    pkgs, scanned, missing = am.collect_repo_lockfiles(repo_dirs={"machinery": repo_dir})
    assert scanned == ["machinery"]
    assert missing == []
    pkgs.extend(am.load_inventory_file(inv_path))

    vulns = {
        "GHSA-crypto-0001": {
            "id": "GHSA-crypto-0001",
            "aliases": ["CVE-2026-1111"],
            "summary": "Planted vulnerable PyPI package",
            "database_specific": {"severity": "HIGH"},
            "references": [{"url": "https://advisory.example/GHSA-crypto-0001"}],
            "affected": [
                {
                    "package": {"ecosystem": "PyPI", "name": "cryptography"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "41.0.0"}, {"fixed": "41.0.5"}]}],
                }
            ],
        },
        "GHSA-req-fixed": {
            "id": "GHSA-req-fixed",
            "aliases": ["CVE-2026-2222"],
            "summary": "Already fixed PyPI package",
            "database_specific": {"severity": "CRITICAL"},
            "affected": [
                {
                    "package": {"ecosystem": "PyPI", "name": "requests"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.32.4"}]}],
                }
            ],
        },
        "USN-7001-1": {
            "id": "USN-7001-1",
            "upstream": ["CVE-2026-3333"],
            "summary": "Planted kernel privilege escalation",
            "severity": [{"type": "Ubuntu", "score": "high"}],
            "references": [{"url": "https://ubuntu.example/CVE-2026-3333"}],
            "affected": [
                {
                    "package": {"ecosystem": "Ubuntu:26.04:LTS", "name": "linux"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "6.8.0-49.49"}]}],
                }
            ],
        },
        "USN-7002-1": {
            "id": "USN-7002-1",
            "upstream": ["CVE-2026-4444"],
            "summary": "Not affected curl advisory",
            "severity": [{"type": "Ubuntu", "score": "high"}],
            "affected": [
                {
                    "package": {"ecosystem": "Ubuntu:26.04", "name": "curl"},
                    "ecosystem_specific": {"ubuntu_status": "not-affected"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}]}],
                }
            ],
        },
        "GHSA-npm-kev": {
            "id": "GHSA-npm-kev",
            "aliases": ["CVE-2026-5555"],
            "summary": "Exploited npm advisory in CISA KEV",
            "database_specific": {"severity": "MEDIUM"},
            "affected": [
                {
                    "package": {"ecosystem": "npm", "name": "minimatch"},
                    "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "3.0.5"}]}],
                }
            ],
        },
    }
    osv_by_pkg = {
        ("PyPI", "cryptography", "41.0.1"): [{"id": "GHSA-crypto-0001"}],
        ("PyPI", "requests", "2.32.4"): [{"id": "GHSA-req-fixed"}],
        ("Ubuntu:26.04", "linux", "6.8.0-45"): [{"id": "USN-7001-1"}],
        ("Ubuntu:26.04", "curl", "8.5.0-2ubuntu10.6"): [{"id": "USN-7002-1"}],
        ("npm", "minimatch", "3.0.4"): [{"id": "GHSA-npm-kev"}],
    }
    report = am.run_match(
        packages=pkgs,
        fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=["CVE-2026-5555"]),
        scanned_repos=scanned,
    )
    assert report["status"] == "matches_found"
    assert report["feeds"]["osv"]["status"] == "ok"
    assert report["feeds"]["cisa_kev"]["status"] == "ok"
    by_key = {m["event_key"]: m for m in report["matches"]}
    assert set(by_key) == {"CVE-2026-1111", "CVE-2026-3333", "CVE-2026-5555"}
    # Fixed requests and not-affected curl stay quiet.
    assert "CVE-2026-2222" not in by_key
    assert "CVE-2026-4444" not in by_key
    # KEV match and High kernel match are urgent; non-exposed High PyPI match is daily.
    assert by_key["CVE-2026-5555"]["urgency"] == "urgent"
    assert by_key["CVE-2026-5555"]["in_kev"] is True
    assert by_key["CVE-2026-3333"]["urgency"] == "urgent"
    assert by_key["CVE-2026-1111"]["urgency"] == "daily"

    # Now verify fixed kernel version stays completely quiet.
    fixed_kernel = [am.PackageRecord("Ubuntu:26.04", "linux", "6.8.0-50.50", "fleet", "inventory:kernel", kernel=True)]
    fixed_report = am.run_match(
        packages=fixed_kernel,
        fetcher=_fake_fetcher({("Ubuntu:26.04", "linux", "6.8.0-50.50"): [{"id": "USN-7001-1"}]}, vulns, []),
    )
    assert fixed_report["status"] == "clean"
    assert fixed_report["matches"] == []


@pytest.mark.parametrize("failing_feed", ["osv", "cisa_kev"])
def test_unreadable_feed_reports_unknown_never_clean(failing_feed):
    """Defect class: network/HTTP failure on OSV or CISA KEV is silently reported as clean."""
    pkg = am.PackageRecord("PyPI", "cryptography", "41.0.5", "machinery", "uv.lock")

    def broken_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        if failing_feed == "osv" and url == am.OSV_QUERYBATCH_URL:
            raise am.FeedReadError("timeout")
        if failing_feed == "cisa_kev" and url == am.CISA_KEV_URL:
            raise am.FeedReadError("http_503")
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": []}).encode("utf-8")
        return json.dumps({"results": [{"vulns": []}]}).encode("utf-8")

    report = am.run_match(packages=[pkg], fetcher=broken_fetch)
    assert report["status"] == "unknown"
    assert report["status"] != "clean"
    assert report["feeds"][failing_feed]["status"] == "unknown"
    assert report["feeds"][failing_feed]["error"] in {"timeout", "http_503"}


def test_debian_version_comparison_handles_epochs_and_tilde():
    """Defect class: lexical comparison misorders Ubuntu epochs, multi-digit revisions, or tilde prereleases."""
    assert am.compare_debian_versions("6.8.0-45.45", "6.8.0-49.49") == -1
    assert am.compare_debian_versions("6.8.0-100.100", "6.8.0-49.49") == 1
    assert am.compare_debian_versions("1:9.6p1-3ubuntu13.4", "9.9p1-1") == 1
    assert am.compare_debian_versions("1.0~rc1-1", "1.0-1") == -1
    assert am.compare_debian_versions("3.0.13-0ubuntu3.1", "3.0.13-0ubuntu3.1") == 0
    assert am.compare_versions("generic", "1.2.3", "1.2.3") == 0


def test_dedup_across_ecosystems_and_write_matches_to_postgres(news_pg_dsn):
    """Defect class: same CVE across Ubuntu OSV and PyPI OSV creates duplicate rows or fails DB persistence."""
    pkgs = [
        am.PackageRecord("PyPI", "openssl-wrap", "1.0.0", "machinery", "uv.lock"),
        am.PackageRecord("Ubuntu:26.04", "openssl", "3.0.13-0ubuntu3.1", "fleet", "inventory", exposed=True),
    ]
    vulns = {
        "GHSA-shared-0001": {
            "id": "GHSA-shared-0001",
            "aliases": ["CVE-2026-7777"],
            "summary": "Shared TLS flaw in wrapper",
            "database_specific": {"severity": "HIGH"},
            "references": [{"url": "https://ghsa.example/GHSA-shared-0001"}],
            "affected": [{"package": {"ecosystem": "PyPI", "name": "openssl-wrap"}, "versions": ["1.0.0"]}],
        },
        "USN-7777-1": {
            "id": "USN-7777-1",
            "upstream": ["CVE-2026-7777"],
            "summary": "\x00\x07",  # Control-only summary must fall back cleanly, never crash.
            "severity": [{"type": "Ubuntu", "score": "high"}],
            "references": [{"url": "https://ubuntu.example/CVE-2026-7777"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "openssl"}, "versions": ["3.0.13-0ubuntu3.1"]}],
        },
    }
    osv_by_pkg = {
        ("PyPI", "openssl-wrap", "1.0.0"): [{"id": "GHSA-shared-0001"}],
        ("Ubuntu:26.04", "openssl", "3.0.13-0ubuntu3.1"): [{"id": "USN-7777-1"}],
    }
    report = am.run_match(packages=pkgs, fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=[]))
    assert report["status"] == "matches_found"
    assert len(report["matches"]) == 1
    match = report["matches"][0]
    assert match["event_key"] == "CVE-2026-7777"
    assert match["projects"] == ["machinery", "fleet"]
    assert match["urgency"] == "urgent"
    assert match["link"] == "https://ghsa.example/GHSA-shared-0001"
    assert match["extra_links"] == ["https://ubuntu.example/CVE-2026-7777"]

    stored = am.write_matches_to_store(report["matches"])
    assert len(stored) == 1
    assert stored[0]["created"] is True
    with news_store.connect() as conn:
        listed = news_store.list_news(conn, topic="security")
    assert listed["total"] == 1
    assert listed["entries"][0]["event_key"] == "CVE-2026-7777"
    assert listed["entries"][0]["projects"] == ["machinery", "fleet"]


def test_cli_exits_3_on_unreadable_feed_and_2_on_bad_inventory(tmp_path, monkeypatch, capsys):
    """Defect class: CLI exits 0 (clean) when a feed is unreadable or crashes on malformed inventory."""
    inv = tmp_path / "inv.json"
    inv.write_text(json.dumps({"packages": [{"name": "openssl", "version": "3.0.0"}]}), encoding="utf-8")
    monkeypatch.setattr(am, "_default_http_fetch", lambda *_a, **_kw: (_ for _ in ()).throw(am.FeedReadError("network_error")))
    code = am.main(["--no-repos", "--inventory", str(inv), "--json"])
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert json.loads(out)["status"] == "unknown"

    bad_inv = tmp_path / "bad.json"
    bad_inv.write_text('{"packages": "not-a-list"}', encoding="utf-8")
    assert am.main(["--no-repos", "--inventory", str(bad_inv)]) == 2
    _, bad_err = capsys.readouterr()
    assert "inventory packages" in bad_err


def test_real_ubuntu_upstream_cvss_vector_and_unknown_exposed_ranking():
    """Defect class: live OSV Ubuntu upstream/word severity, CVSS vectors, or unknown exposed severity misranked as dropped."""
    pkgs = [
        am.PackageRecord("Ubuntu:26.04", "linux", "6.8.0-45", "fleet", "inventory:kernel", kernel=True, abi_only=True),
        am.PackageRecord("PyPI", "pysec-pkg", "1.0.0", "machinery", "uv.lock"),
        am.PackageRecord("Ubuntu:26.04", "openssl", "3.0.13-0ubuntu3.1", "fleet", "inventory", exposed=True),
        am.PackageRecord("Ubuntu:26.04", "nginx", "1.24.0-2ubuntu7", "fleet", "inventory", exposed=True),
    ]
    vulns = {
        "UBUNTU-CVE-2024-53104": {
            "id": "UBUNTU-CVE-2024-53104",
            "upstream": ["CVE-2024-53104"],
            "summary": "Linux kernel UVC out-of-bounds write",
            "severity": [{"type": "Ubuntu", "score": "high"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "6.8.0-55.57"}]}]}],
        },
        "PYSEC-2024-60": {
            "id": "PYSEC-2024-60",
            "aliases": ["CVE-2024-6000"],
            "summary": "CVSS v3 vector only",
            "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
            "affected": [{"package": {"ecosystem": "PyPI", "name": "pysec-pkg"}, "versions": ["1.0.0"]}],
        },
        "USN-7009-1": {
            "id": "USN-7009-1",
            "upstream": ["CVE-2025-9999"],
            "summary": "Exposed package without severity",
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "openssl"}, "versions": ["3.0.13-0ubuntu3.1"]}],
        },
        "USN-7000-1": {
            "id": "USN-7000-1",
            "upstream": ["CVE-2025-1111", "CVE-2025-2222"],
            "summary": "Multi-CVE notice with one KEV CVE",
            "severity": [{"type": "Ubuntu", "score": "medium"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "nginx"}, "versions": ["1.24.0-2ubuntu7"]}],
        },
    }
    osv_by_pkg = {
        ("Ubuntu:26.04", "linux", "6.8.0-45"): [{"id": "UBUNTU-CVE-2024-53104"}],
        ("PyPI", "pysec-pkg", "1.0.0"): [{"id": "PYSEC-2024-60"}],
        ("Ubuntu:26.04", "openssl", "3.0.13-0ubuntu3.1"): [{"id": "USN-7009-1"}],
        ("Ubuntu:26.04", "nginx", "1.24.0-2ubuntu7"): [{"id": "USN-7000-1"}],
    }
    report = am.run_match(
        packages=pkgs,
        fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=["CVE-2024-53104", "CVE-2025-2222"]),
    )
    by_key = {m["event_key"]: m for m in report["matches"]}
    assert by_key["CVE-2024-53104"]["in_kev"] is True
    assert by_key["CVE-2024-53104"]["severity"] == "high"
    assert by_key["CVE-2024-53104"]["urgency"] == "urgent"
    assert by_key["CVE-2024-6000"]["severity"] == "critical"
    assert by_key["CVE-2024-6000"]["urgency"] == "daily"
    assert by_key["CVE-2025-9999"]["severity"] == "unknown"
    assert by_key["CVE-2025-9999"]["urgency"] == "daily"
    assert by_key["USN-7000-1"]["in_kev"] is True
    assert by_key["USN-7000-1"]["urgency"] == "urgent"


def test_osv_pagination_follows_next_page_token_and_fails_closed_on_cap():
    """Defect class: OSV next_page_token ignored so empty first page reports clean or truncated results hide vulns."""
    pkg = am.PackageRecord("Ubuntu:26.04", "linux", "6.8.0-45", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    vuln = {
        "id": "USN-7004-1",
        "upstream": ["CVE-2024-53104"],
        "severity": [{"type": "Ubuntu", "score": "high"}],
        "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "6.8.0-55.57"}]}]}],
    }

    def paged_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": []}).encode("utf-8")
        if url == am.OSV_QUERYBATCH_URL:
            q = json.loads((body or b"{}").decode("utf-8"))["queries"][0]
            if q.get("page_token") is None:
                return json.dumps({"results": [{"next_page_token": "page-2"}]}).encode("utf-8")
            assert q["page_token"] == "page-2"
            return json.dumps({"results": [{"vulns": [{"id": "USN-7004-1"}]}]}).encode("utf-8")
        return json.dumps(vuln).encode("utf-8")

    report = am.run_match(packages=[pkg], fetcher=paged_fetch)
    assert report["status"] == "matches_found"
    assert [m["event_key"] for m in report["matches"]] == ["CVE-2024-53104"]

    def endless_pages(url: str, body: bytes | None, timeout: float) -> bytes:
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": []}).encode("utf-8")
        return json.dumps({"results": [{"next_page_token": "forever"}]}).encode("utf-8")

    capped = am.run_match(packages=[pkg], fetcher=endless_pages, max_pages=2)
    assert capped["status"] == "unknown"
    assert capped["feeds"]["osv"]["error"] == "pagination_limit_exceeded"


def test_autodropped_match_escalates_when_cve_enters_kev_but_judged_drop_stays(news_pg_dsn):
    """Defect class: auto-dropped match stored as disposition=dropped cannot escalate when CVE later enters CISA KEV."""
    pkg = am.PackageRecord("PyPI", "minor-lib", "1.0.0", "machinery", "uv.lock")
    vulns = {
        "GHSA-escalate-1": {
            "id": "GHSA-escalate-1",
            "aliases": ["CVE-2026-8888"],
            "summary": "Medium internal flaw that later enters KEV",
            "database_specific": {"severity": "MEDIUM"},
            "affected": [{"package": {"ecosystem": "PyPI", "name": "minor-lib"}, "versions": ["1.0.0"]}],
        }
    }
    osv_by_pkg = {("PyPI", "minor-lib", "1.0.0"): [{"id": "GHSA-escalate-1"}]}

    run1 = am.run_match(packages=[pkg], fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=[]))
    assert run1["matches"][0]["urgency"] == "dropped"
    am.write_matches_to_store(run1["matches"])

    with news_store.connect() as conn:
        row1 = news_store.list_news(conn, topic="security")["entries"][0]
    assert row1["urgency"] == "dropped"
    assert row1["disposition"] == "pending"
    assert row1["judged_by"] is None

    run2 = am.run_match(packages=[pkg], fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=["CVE-2026-8888"]))
    assert run2["matches"][0]["urgency"] == "urgent"
    am.write_matches_to_store(run2["matches"])

    with news_store.connect() as conn:
        row2 = news_store.list_news(conn, topic="security")["entries"][0]
    assert row2["urgency"] == "urgent"

    # Explicit human/judge drop must still be preserved on repeat ingest (N2).
    with news_store.connect() as conn:
        news_store.judge_news(conn, item_id=row2["id"], urgency="dropped", disposition="dropped", judged_by="judge")
    am.write_matches_to_store(run2["matches"])
    with news_store.connect() as conn:
        row3 = news_store.list_news(conn, topic="security")["entries"][0]
    assert row3["urgency"] == "dropped"
    assert row3["disposition"] == "dropped"


def test_kernel_uname_release_fixed_abi_stays_quiet(tmp_path):
    """Defect class: fixed kernel supplied via uname -r release string is falsely flagged against upload suffix."""
    vuln = {
        "id": "UBUNTU-CVE-2024-53104",
        "upstream": ["CVE-2024-53104"],
        "severity": [{"type": "Ubuntu", "score": "high"}],
        "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "6.8.0-55.57"}]}]}],
    }
    inv_fixed = tmp_path / "fixed.json"
    inv_fixed.write_text(json.dumps({"os_ecosystem": "Ubuntu:26.04", "kernel": "6.8.0-55-generic"}), encoding="utf-8")
    fixed_pkgs = am.load_inventory_file(inv_fixed)
    assert fixed_pkgs[0].abi_only is True
    assert am.advisory_affects_package(vuln, fixed_pkgs[0]) is False

    inv_vuln = tmp_path / "vuln.json"
    inv_vuln.write_text(json.dumps({"os_ecosystem": "Ubuntu:26.04", "kernel": {"release": "6.8.0-45-generic"}}), encoding="utf-8")
    assert am.advisory_affects_package(vuln, am.load_inventory_file(inv_vuln)[0]) is True

    inv_exact = tmp_path / "exact.json"
    inv_exact.write_text(json.dumps({"os_ecosystem": "Ubuntu:26.04", "kernel": {"version": "6.8.0-55.56"}}), encoding="utf-8")
    exact_pkgs = am.load_inventory_file(inv_exact)
    assert exact_pkgs[0].abi_only is False
    assert am.advisory_affects_package(vuln, exact_pkgs[0]) is True


def test_nested_lockfiles_discovered_and_requirements_extras_parsed(tmp_path):
    """Defect class: nested tracked lockfiles (e.g. site/package-lock.json) or requirements extras silently skipped."""
    repo = tmp_path / "learn-ukrainian"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=15)
    (repo / "uv.lock").write_text('version = 1\n[[package]]\nname = "httpx"\nversion = "0.27.0"\n', encoding="utf-8")
    (repo / "site").mkdir()
    (repo / "site" / "package-lock.json").write_text(
        json.dumps({"packages": {"": {"version": "1.0.0"}, "node_modules/vite": {"version": "5.2.0"}}}),
        encoding="utf-8",
    )
    (repo / "api").mkdir()
    (repo / "api" / "requirements.lock").write_text("uvicorn[standard]==0.30.0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "uv.lock", "site/package-lock.json", "api/requirements.lock"], check=True, timeout=15)
    # Untracked lockfile inside node_modules must be ignored.
    (repo / "site" / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "site" / "node_modules" / "pkg" / "package-lock.json").write_text(
        json.dumps({"packages": {"node_modules/ignored": {"version": "0.0.1"}}}),
        encoding="utf-8",
    )

    pkgs, scanned, missing = am.collect_repo_lockfiles(repo_dirs={"learn-ukrainian": repo})
    assert scanned == ["learn-ukrainian"]
    assert missing == []
    by_name = {p.name: p for p in pkgs}
    assert by_name["httpx"].source_file == "uv.lock"
    assert by_name["vite"].source_file == "site/package-lock.json"
    assert by_name["uvicorn"].version == "0.30.0"
    assert by_name["uvicorn"].source_file == "api/requirements.lock"
    assert "ignored" not in by_name


def test_malformed_osv_stub_and_incomplete_read_report_unknown(monkeypatch):
    """Defect class: malformed OSV stub skipped as clean or http.client.IncompleteRead escapes as unhandled crash."""
    pkg = am.PackageRecord("PyPI", "requests", "2.32.4", "machinery", "uv.lock")

    def malformed_stub(url: str, body: bytes | None, timeout: float) -> bytes:
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": []}).encode("utf-8")
        return json.dumps({"results": [{"vulns": [{"modified": "2026-01-01T00:00:00Z"}]}]}).encode("utf-8")

    bad_report = am.run_match(packages=[pkg], fetcher=malformed_stub)
    assert bad_report["status"] == "unknown"
    assert bad_report["feeds"]["osv"]["error"] == "invalid_schema"

    def truncated_urlopen(*_a, **_kw):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(am.urllib.request, "urlopen", truncated_urlopen)
    trunc_report = am.run_match(packages=[pkg])
    assert trunc_report["status"] == "unknown"
    assert trunc_report["feeds"]["osv"]["error"] == "http_protocol_error"
    assert trunc_report["feeds"]["cisa_kev"]["error"] == "http_protocol_error"


def test_os_unexploited_tracker_stubs_are_counted_not_loaded_and_never_clean():
    """Defect class: thousands of unexploited OS tracker stubs either blow detail limits or get reported as clean."""
    kernel_pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-48", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    pypi_pkg = am.PackageRecord("PyPI", "urllib3", "2.0.0", "machinery", "uv.lock")
    loaded_urls: list[str] = []

    def paged_tracker_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": [{"cveID": "CVE-2021-9999"}]}).encode("utf-8")
        if url == am.OSV_QUERYBATCH_URL:
            req = json.loads((body or b"{}").decode("utf-8"))
            results = []
            for q in req["queries"]:
                if q["package"]["ecosystem"] == "PyPI":
                    results.append({"vulns": [{"id": "GHSA-pypi-old", "modified": "2020-01-01T00:00:00Z"}]})
                    continue
                page = int(q.get("page_token") or "0")
                base = page * 1000
                count = 1000 if page < 9 else 300
                stubs = [{"id": f"UBUNTU-CVE-2020-{base + i:05d}", "modified": "2026-12-15T00:00:00Z"} for i in range(count)]
                entry: dict[str, object] = {"vulns": stubs}
                if page < 9:
                    entry["next_page_token"] = str(page + 1)
                results.append(entry)
            return json.dumps({"results": results}).encode("utf-8")
        loaded_urls.append(url)
        if url.endswith("/GHSA-pypi-old"):
            return json.dumps({
                "id": "GHSA-pypi-old",
                "aliases": ["CVE-2020-8888"],
                "summary": "Fixed PyPI advisory",
                "database_specific": {"severity": "HIGH"},
                "affected": [{"package": {"ecosystem": "PyPI", "name": "urllib3"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.0.0"}]}]}],
            }).encode("utf-8")
        raise AssertionError(f"unexploited tracker record must not be loaded: {url}")

    report = am.run_match(packages=[kernel_pkg, pypi_pkg], fetcher=paged_tracker_fetch)
    # Lockfile PyPI advisory is loaded completely; all 9,300 OS tracker stubs are skipped without HTTP detail fetches.
    assert loaded_urls == [am.OSV_VULN_URL_TEMPLATE.format(vuln_id="GHSA-pypi-old")]
    assert report["matches"] == []
    assert report["status"] == "filtered_no_matches"
    assert report["status"] != "clean"
    assert report["os_advisory_summary"] == {
        "total_identifiers": 9300,
        "loaded_identifiers": 0,
        "skipped_identifiers": 9300,
        "skipped_reason": am._OS_SKIP_REASON,
        "kev_checked": True,
    }
    assert len(report["os_packages"]) == 1
    assert report["os_packages"][0]["status"] == "filtered_no_matches"
    assert report["os_packages"][0]["total_identifiers"] == 9300
    assert report["os_packages"][0]["loaded_identifiers"] == 0
    assert report["os_packages"][0]["skipped_identifiers"] == 9300
    assert report["os_packages"][0]["skipped_reason"] == am._OS_SKIP_REASON


def test_os_loads_exploited_tracker_and_all_distro_notices_regardless_of_age():
    """Defect class: old exploited tracker CVE or old unapplied USN/LSN/DSA/DLA notice is skipped instead of matched."""
    ubuntu_kernel = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-10", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    debian_pkg = am.PackageRecord("Debian:12", "openssl", "3.0.11-1~deb12u1", "fleet", "inventory", exposed=True)
    loaded_ids: list[str] = []

    vulns = {
        "UBUNTU-CVE-2021-3156": {
            "id": "UBUNTU-CVE-2021-3156",
            "upstream": ["CVE-2021-3156"],
            "summary": "Old exploited kernel CVE on CISA KEV",
            "severity": [{"type": "Ubuntu", "score": "low"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-48.48"}]}]}],
        },
        "USN-8370-1": {
            "id": "USN-8370-1",
            "upstream": ["CVE-2024-10001", "CVE-2024-10002"],
            "summary": "Old unapplied Ubuntu kernel notice",
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-20.20"}]}]}],
        },
        "LSN-0121-1": {
            "id": "LSN-0121-1",
            "upstream": ["CVE-2024-10003"],
            "summary": "Recent Ubuntu livepatch notice",
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-48.48"}]}]}],
        },
        "DSA-5600-1": {
            "id": "DSA-5600-1",
            "upstream": ["CVE-2024-20001"],
            "summary": "Old unapplied Debian security advisory",
            "affected": [{"package": {"ecosystem": "Debian:12", "name": "openssl"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "3.0.11-1~deb12u2"}]}]}],
        },
        "DLA-3700-1": {
            "id": "DLA-3700-1",
            "upstream": ["CVE-2024-20002"],
            "summary": "Already fixed Debian LTS advisory",
            "affected": [{"package": {"ecosystem": "Debian:12", "name": "openssl"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "3.0.11-1~deb12u1"}]}]}],
        },
    }
    osv_by_pkg = {
        ("Ubuntu:26.04", "linux", "7.0.0-10"): [
            {"id": "UBUNTU-CVE-2021-3156", "modified": "2022-01-01T00:00:00Z"},
            {"id": "UBUNTU-CVE-2026-00001", "modified": "2026-12-17T00:00:00Z"},
            {"id": "USN-8370-1", "modified": "2025-01-01T00:00:00Z"},
            {"id": "LSN-0121-1", "modified": "2026-12-16T00:00:00Z"},
        ],
        ("Debian:12", "openssl", "3.0.11-1~deb12u1"): [
            {"id": "DEBIAN-CVE-2026-00002", "modified": "2026-12-17T00:00:00Z"},
            {"id": "DSA-5600-1", "modified": "2024-06-01T00:00:00Z"},
            {"id": "DLA-3700-1", "modified": "2024-05-01T00:00:00Z"},
        ],
    }

    base_fetch = _fake_fetcher(osv_by_pkg, vulns, kev_cves=["CVE-2021-3156"])

    def tracking_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        if url.startswith("https://api.osv.dev/v1/vulns/"):
            loaded_ids.append(url.rsplit("/", 1)[-1])
        return base_fetch(url, body, timeout)

    report = am.run_match(packages=[ubuntu_kernel, debian_pkg], fetcher=tracking_fetch)
    assert report["status"] == "matches_found"
    assert set(loaded_ids) == {"UBUNTU-CVE-2021-3156", "USN-8370-1", "LSN-0121-1", "DSA-5600-1", "DLA-3700-1"}
    by_key = {m["event_key"]: m for m in report["matches"]}
    assert set(by_key) == {"CVE-2021-3156", "USN-8370-1", "CVE-2024-10003", "CVE-2024-20001"}
    assert by_key["CVE-2021-3156"]["in_kev"] is True
    assert by_key["CVE-2021-3156"]["urgency"] == "urgent"
    assert by_key["USN-8370-1"]["urgency"] == "daily"
    assert by_key["CVE-2024-10003"]["urgency"] == "daily"
    assert by_key["CVE-2024-20001"]["urgency"] == "daily"
    assert report["os_advisory_summary"]["total_identifiers"] == 7
    assert report["os_advisory_summary"]["loaded_identifiers"] == 5
    assert report["os_advisory_summary"]["skipped_identifiers"] == 2


def test_cisa_kev_unreadable_marks_os_package_unknown_while_showing_notices(tmp_path, monkeypatch, capsys):
    """Defect class: unreadable CISA KEV either hides published OS notices or falsely marks OS packages clean."""
    inv = tmp_path / "inv.json"
    inv.write_text(json.dumps({"os_ecosystem": "Ubuntu:26.04", "kernel": "7.0.0-10-generic"}), encoding="utf-8")
    usn = {
        "id": "USN-9766-1",
        "upstream": ["CVE-2026-1111", "CVE-2026-2222"],
        "summary": "Linux kernel security update",
        "affected": [{"package": {"ecosystem": "Ubuntu:26.04:LTS", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-48.48"}]}]}],
    }

    def kev_403_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        if url == am.CISA_KEV_URL:
            raise am.FeedReadError("http_403")
        if url == am.OSV_QUERYBATCH_URL:
            return json.dumps({
                "results": [{"vulns": [{"id": "USN-9766-1"}, {"id": "UBUNTU-CVE-2021-3156"}, {"id": "UBUNTU-CVE-2026-00001"}]}]
            }).encode("utf-8")
        if url.endswith("/USN-9766-1"):
            return json.dumps(usn).encode("utf-8")
        raise AssertionError(f"tracker record must not be loaded when KEV is unreadable: {url}")

    monkeypatch.setattr(am, "_default_http_fetch", kev_403_fetch)
    code = am.main(["--no-repos", "--inventory", str(inv), "--json"])
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    report = json.loads(out)
    assert report["status"] == "unknown"
    assert report["feeds"]["cisa_kev"] == {"status": "unknown", "error": "http_403"}
    assert report["feeds"]["osv"]["status"] == "ok"
    assert [m["event_key"] for m in report["matches"]] == ["USN-9766-1"]
    assert report["os_packages"][0]["status"] == "unknown"
    assert report["os_packages"][0]["kev_checked"] is False
    assert report["os_packages"][0]["total_identifiers"] == 3
    assert report["os_packages"][0]["loaded_identifiers"] == 1
    assert report["os_packages"][0]["skipped_identifiers"] == 2
    assert "CISA KEV" in report["os_packages"][0]["skipped_reason"]


def test_hard_limits_fail_closed_for_detail_count_and_http_response_bytes(monkeypatch):
    """Defect class: exceeding detail fetch count or HTTP byte cap silently truncates or OOMs instead of failing closed."""
    pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-10", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    capped = am.run_match(
        packages=[pkg],
        fetcher=lambda u, b, t: json.dumps({"vulnerabilities": []}).encode("utf-8")
        if u == am.CISA_KEV_URL
        else json.dumps({"results": [{"vulns": [{"id": f"USN-{9000 + i}-1"} for i in range(6)]}]}).encode("utf-8"),
        max_detail_fetches=5,
    )
    assert capped["status"] == "unknown"
    assert capped["feeds"]["osv"]["error"] == "detail_fetch_limit_exceeded"

    class _OversizedResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, n: int = -1) -> bytes:
            return b"x" * (n if n > 0 else 1024)

    monkeypatch.setattr(am, "_MAX_FEED_BYTES", 64)
    monkeypatch.setattr(am.urllib.request, "urlopen", lambda *_a, **_kw: _OversizedResp())
    with pytest.raises(am.FeedReadError, match="response_too_large"):
        am._default_http_fetch("https://api.osv.dev/v1/vulns/USN-1-1", None, 5.0)
    oversized_report = am.run_match(packages=[pkg])
    assert oversized_report["status"] == "unknown"
    assert oversized_report["feeds"]["osv"]["error"] == "response_too_large"
    assert oversized_report["feeds"]["cisa_kev"]["error"] == "response_too_large"


def test_compact_advisory_empty_filtered_affected_stays_not_affected():
    """Defect class: stripping unrelated affected entries collapses to empty list and triggers empty-affected True branch."""
    pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-10", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    vulns = {
        "USN-9999-1": {
            "id": "USN-9999-1",
            "upstream": ["CVE-2026-9999"],
            "summary": "Only affects Ubuntu 24.04",
            "details": "x" * 10_000,
            "affected": [
                {
                    "package": {"ecosystem": "Ubuntu:24.04:LTS", "name": "linux"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "6.8.0-99.99"}]}],
                }
            ],
        }
    }
    report = am.run_match(
        packages=[pkg],
        fetcher=_fake_fetcher({("Ubuntu:26.04", "linux", "7.0.0-10"): [{"id": "USN-9999-1"}]}, vulns, []),
    )
    assert report["status"] == "clean"
    assert report["matches"] == []


def test_ubuntu_priority_takes_precedence_over_higher_cvss_but_kev_still_urgent():
    """Defect class: upstream CVSS vector inflates Ubuntu low-priority kernel advisories to urgent noise."""
    pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-48", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    vulns = {
        "USN-7033-1": {
            "id": "USN-7033-1",
            "upstream": ["CVE-2023-33053"],
            "severity": [
                {"type": "Ubuntu", "score": "low"},
                {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"},
            ],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-50.50"}]}]}],
        },
        "USN-7099-1": {
            "id": "USN-7099-1",
            "upstream": ["CVE-2026-9901"],
            "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-50.50"}]}]}],
        },
    }
    osv_by_pkg = {("Ubuntu:26.04", "linux", "7.0.0-48"): [{"id": "USN-7033-1"}, {"id": "USN-7099-1"}]}

    no_kev = am.run_match(packages=[pkg], fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=[]))
    by_key = {m["event_key"]: m for m in no_kev["matches"]}
    assert by_key["CVE-2023-33053"]["severity"] == "low"
    assert by_key["CVE-2023-33053"]["urgency"] == "dropped"
    assert by_key["CVE-2026-9901"]["severity"] == "critical"
    assert by_key["CVE-2026-9901"]["urgency"] == "urgent"

    with_kev = am.run_match(packages=[pkg], fetcher=_fake_fetcher(osv_by_pkg, vulns, kev_cves=["CVE-2023-33053"]))
    by_key_kev = {m["event_key"]: m for m in with_kev["matches"]}
    assert by_key_kev["CVE-2023-33053"]["in_kev"] is True
    assert by_key_kev["CVE-2023-33053"]["urgency"] == "urgent"


def test_real_usn_cves_map_severity_and_unknown_dsa_notice_ranking():
    """Defect class: live USN affected[].database_specific.cves_map priority or unknown-severity DSA notice is misranked as dropped."""
    exposed_ssh = am.PackageRecord("Ubuntu:24.04", "openssh", "1:9.6p1-3ubuntu13", "fleet", "inventory", exposed=True)
    internal_ssh = am.PackageRecord("Ubuntu:24.04", "openssh", "1:9.6p1-3ubuntu13", "fleet", "inventory", exposed=False)
    kernel_pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-10", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    internal_deb = am.PackageRecord("Debian:12", "php-phpseclib", "3.0.19-1", "fleet", "inventory", exposed=False)

    vulns = {
        "USN-6859-1": {
            "id": "USN-6859-1",
            "upstream": ["CVE-2024-6387"],
            "summary": "OpenSSH vulnerability",
            "affected": [
                {
                    "package": {"ecosystem": "Ubuntu:24.04:LTS", "name": "openssh"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1:9.6p1-3ubuntu13.3"}]}],
                    "database_specific": {
                        "cves_map": {
                            "ecosystem": "Ubuntu:24.04:LTS",
                            "cves": [
                                {
                                    "id": "CVE-2024-6387",
                                    "severity": [
                                        {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:H/A:H"},
                                        {"type": "Ubuntu", "score": "high"},
                                    ],
                                }
                            ],
                        }
                    },
                }
            ],
        },
        "USN-9766-1": {
            "id": "USN-9766-1",
            "upstream": ["CVE-2026-99270", "CVE-2026-99271"],
            "summary": "Linux kernel vulnerabilities",
            "affected": [
                {
                    "package": {"ecosystem": "Ubuntu:26.04:LTS", "name": "linux"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-48.48"}]}],
                    "database_specific": {
                        "cves_map": {
                            "ecosystem": "Ubuntu:26.04:LTS",
                            "cves": [
                                {
                                    "id": "CVE-2026-99270",
                                    "severity": [{"type": "Ubuntu", "score": "high"}],
                                },
                                {
                                    "id": "CVE-2026-99271",
                                    "severity": [
                                        {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"},
                                        {"type": "Ubuntu", "score": "low"},
                                    ],
                                },
                            ],
                        }
                    },
                }
            ],
        },
        "USN-7050-1": {
            "id": "USN-7050-1",
            "upstream": ["CVE-2026-5050"],
            "summary": "Low-priority Ubuntu notice with higher upstream CVSS",
            "affected": [
                {
                    "package": {"ecosystem": "Ubuntu:26.04:LTS", "name": "linux"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-48.48"}]}],
                    "database_specific": {
                        "cves_map": {
                            "ecosystem": "Ubuntu:26.04:LTS",
                            "cves": [
                                {
                                    "id": "CVE-2026-5050",
                                    "severity": [
                                        {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"},
                                        {"type": "Ubuntu", "score": "low"},
                                    ],
                                }
                            ],
                        }
                    },
                }
            ],
        },
        "DSA-5600-1": {
            "id": "DSA-5600-1",
            "upstream": ["CVE-2024-27354"],
            "summary": "Debian advisory with no severity field",
            "affected": [
                {
                    "package": {"ecosystem": "Debian:12", "name": "php-phpseclib"},
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "3.0.19-1+deb12u1"}]}],
                }
            ],
        },
    }
    osv_by_pkg = {
        ("Ubuntu:24.04", "openssh", "1:9.6p1-3ubuntu13"): [{"id": "USN-6859-1"}],
        ("Ubuntu:26.04", "linux", "7.0.0-10"): [{"id": "USN-9766-1"}, {"id": "USN-7050-1"}],
        ("Debian:12", "php-phpseclib", "3.0.19-1"): [{"id": "DSA-5600-1"}],
    }

    exposed_report = am.run_match(packages=[exposed_ssh, kernel_pkg, internal_deb], fetcher=_fake_fetcher(osv_by_pkg, vulns, []))
    by_key = {m["event_key"]: m for m in exposed_report["matches"]}
    assert by_key["CVE-2024-6387"]["severity"] == "high"
    assert by_key["CVE-2024-6387"]["urgency"] == "urgent"
    assert by_key["USN-9766-1"]["severity"] == "high"
    assert by_key["USN-9766-1"]["urgency"] == "urgent"
    # Explicit Ubuntu low priority in cves_map must still take precedence over higher CVSS.
    assert by_key["CVE-2026-5050"]["severity"] == "low"
    assert by_key["CVE-2026-5050"]["urgency"] == "dropped"
    # Unknown-severity published Debian DSA on an ordinary package ranks daily, not dropped.
    assert by_key["CVE-2024-27354"]["severity"] == "unknown"
    assert by_key["CVE-2024-27354"]["urgency"] == "daily"

    internal_report = am.run_match(packages=[internal_ssh], fetcher=_fake_fetcher(osv_by_pkg, vulns, []))
    assert internal_report["matches"][0]["severity"] == "high"
    assert internal_report["matches"][0]["urgency"] == "daily"


def test_cvss4_only_pysec_advisory_scores_accurately():
    """Defect class: CVSS v4.0-only PYSEC advisory without CVSS v3 or database_specific severity falls to unknown/dropped."""
    pkg = am.PackageRecord("PyPI", "cryptography", "41.0.1", "machinery", "uv.lock")
    vulns = {
        "PYSEC-2026-3553": {
            "id": "PYSEC-2026-3553",
            "aliases": ["CVE-2026-69249"],
            "summary": "Exponential certificate path-building DoS",
            "severity": [{"type": "CVSS_V4", "score": "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:H/SC:N/SI:N/SA:N"}],
            "affected": [{"package": {"ecosystem": "PyPI", "name": "cryptography"}, "versions": ["41.0.1"]}],
        },
        "PYSEC-2026-3554": {
            "id": "PYSEC-2026-3554",
            "aliases": ["CVE-2026-69248"],
            "summary": "Wildcard DNS SAN escape from permittedSubtrees",
            "severity": [{"type": "CVSS_V4", "score": "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:L/VI:H/VA:N/SC:N/SI:N/SA:N/E:P"}],
            "affected": [{"package": {"ecosystem": "PyPI", "name": "cryptography"}, "versions": ["41.0.1"]}],
        },
    }
    osv_by_pkg = {("PyPI", "cryptography", "41.0.1"): [{"id": "PYSEC-2026-3553"}, {"id": "PYSEC-2026-3554"}]}
    report = am.run_match(packages=[pkg], fetcher=_fake_fetcher(osv_by_pkg, vulns, []))
    by_key = {m["event_key"]: m for m in report["matches"]}
    assert by_key["CVE-2026-69249"]["severity"] == "high"
    assert by_key["CVE-2026-69249"]["urgency"] == "daily"
    assert by_key["CVE-2026-69248"]["severity"] == "medium"
    assert by_key["CVE-2026-69248"]["urgency"] == "dropped"


def test_malicious_package_and_unknown_lockfile_severity_never_dropped():
    """Defect class: OSV MAL-* malware or unscored lockfile advisory is ranked dropped, or withdrawn advisory fires falsely."""
    pkgs = [
        am.PackageRecord("npm", "@ctrl/tinycolor", "4.1.1", "site", "package-lock.json"),
        am.PackageRecord("npm", "debug", "4.4.2", "site", "package-lock.json"),
        am.PackageRecord("PyPI", "unscored-lib", "1.0.0", "machinery", "uv.lock"),
        am.PackageRecord("PyPI", "withdrawn-lib", "1.0.0", "machinery", "uv.lock"),
    ]
    vulns = {
        "MAL-2025-47141": {
            "id": "MAL-2025-47141",
            "aliases": ["GHSA-qjqf-7j6f-82c4"],
            "summary": "Malicious code in @ctrl/tinycolor (npm)",
            "affected": [
                {
                    "package": {"ecosystem": "npm", "name": "@ctrl/tinycolor"},
                    "ranges": [{"type": "SEMVER", "events": [{"introduced": "4.1.1"}, {"last_affected": "4.1.2"}]}],
                    "versions": ["4.1.1", "4.1.2"],
                }
            ],
        },
        "GHSA-4x49-vf9v-38px": {
            "id": "GHSA-4x49-vf9v-38px",
            "aliases": ["CVE-2025-59144", "MAL-2025-46974"],
            "summary": "debug package compromised with malware",
            "database_specific": {"severity": "HIGH"},
            "affected": [{"package": {"ecosystem": "npm", "name": "debug"}, "versions": ["4.4.2"]}],
        },
        "PYSEC-2026-9999": {
            "id": "PYSEC-2026-9999",
            "aliases": ["CVE-2026-99991"],
            "summary": "Advisory without severity score yet",
            "affected": [{"package": {"ecosystem": "PyPI", "name": "unscored-lib"}, "versions": ["1.0.0"]}],
        },
        "PYSEC-2026-9998": {
            "id": "PYSEC-2026-9998",
            "aliases": ["CVE-2026-99992"],
            "withdrawn": "2026-10-01T00:00:00Z",
            "summary": "Withdrawn false positive",
            "database_specific": {"severity": "HIGH"},
            "affected": [{"package": {"ecosystem": "PyPI", "name": "withdrawn-lib"}, "versions": ["1.0.0"]}],
        },
    }
    osv_by_pkg = {
        ("npm", "@ctrl/tinycolor", "4.1.1"): [{"id": "MAL-2025-47141"}],
        ("npm", "debug", "4.4.2"): [{"id": "GHSA-4x49-vf9v-38px"}],
        ("PyPI", "unscored-lib", "1.0.0"): [{"id": "PYSEC-2026-9999"}],
        ("PyPI", "withdrawn-lib", "1.0.0"): [{"id": "PYSEC-2026-9998"}],
    }
    report = am.run_match(packages=pkgs, fetcher=_fake_fetcher(osv_by_pkg, vulns, []))
    assert [m["event_key"] for m in report["matches"]] == ["CVE-2025-59144", "MAL-2025-47141", "CVE-2026-99991"]
    by_key = {m["event_key"]: m for m in report["matches"]}
    assert by_key["MAL-2025-47141"]["severity"] == "critical"
    assert by_key["MAL-2025-47141"]["urgency"] == "urgent"
    assert by_key["CVE-2025-59144"]["severity"] == "critical"
    assert by_key["CVE-2025-59144"]["urgency"] == "urgent"
    assert by_key["CVE-2026-99991"]["severity"] == "unknown"
    assert by_key["CVE-2026-99991"]["urgency"] == "daily"
    assert "CVE-2026-99992" not in by_key


def test_inventory_rejects_binary_kernel_and_non_generic_flavour_and_reports_no_records(tmp_path):
    """Defect class: binary OS package names or non-generic kernel flavours silently report clean instead of failing or flagging no_records."""
    bin_inv = tmp_path / "binary-kernel.json"
    bin_inv.write_text(
        json.dumps({"os_ecosystem": "Ubuntu:24.04", "packages": [{"name": "linux-image-6.8.0-31-generic", "version": "6.8.0-31.31"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="binary kernel package"):
        am.load_inventory_file(bin_inv)

    flavour_inv = tmp_path / "aws-kernel-str.json"
    flavour_inv.write_text(json.dumps({"os_ecosystem": "Ubuntu:24.04", "kernel": "6.8.0-1008-aws"}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-generic flavour"):
        am.load_inventory_file(flavour_inv)

    flavour_obj_no_pkg = tmp_path / "aws-kernel-obj-nopkg.json"
    flavour_obj_no_pkg.write_text(json.dumps({"os_ecosystem": "Ubuntu:24.04", "kernel": {"release": "6.8.0-1008-aws"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-generic flavour"):
        am.load_inventory_file(flavour_obj_no_pkg)

    flavour_obj_ok = tmp_path / "aws-kernel-obj-ok.json"
    flavour_obj_ok.write_text(
        json.dumps({"os_ecosystem": "Ubuntu:24.04", "kernel": {"package": "linux-aws", "release": "6.8.0-1008-aws"}}),
        encoding="utf-8",
    )
    loaded_aws = am.load_inventory_file(flavour_obj_ok)
    assert loaded_aws[0].name == "linux-aws"
    assert loaded_aws[0].version == "6.8.0-1008"
    assert loaded_aws[0].abi_only is True

    # Binary non-kernel OS package name returning 0 OSV records must report no_records, never clean.
    binary_ssh = am.PackageRecord("Ubuntu:24.04", "openssh-server", "1:9.6p1-3ubuntu13", "fleet", "inventory", exposed=True)
    report = am.run_match(packages=[binary_ssh], fetcher=_fake_fetcher({}, {}, []))
    assert report["status"] == "no_records"
    assert report["status"] != "clean"
    assert report["os_packages"][0]["status"] == "no_records"
    assert report["os_packages"][0]["total_identifiers"] == 0


def test_git_ls_files_timeout_exits_2_and_git_ranges_ignored_for_fixed_versions(tmp_path, monkeypatch, capsys):
    """Defect class: git ls-files timeout escapes main() as traceback or GIT commit range overrides fixed ECOSYSTEM range."""
    repo = tmp_path / "proj"
    (repo / ".git").mkdir(parents=True)

    def _timeout_run(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=15)

    monkeypatch.setattr(am.subprocess, "run", _timeout_run)
    code = am.main(["--repo-dir", f"proj={repo}"])
    _, err = capsys.readouterr()
    assert code == 2
    assert "git ls-files timed out" in err

    pkg = am.PackageRecord("PyPI", "example-lib", "2.0.0", "machinery", "uv.lock")
    adv = {
        "id": "GHSA-git-range-1",
        "affected": [
            {
                "package": {"ecosystem": "PyPI", "name": "example-lib"},
                "ranges": [
                    {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1.5.0"}]},
                    {"type": "GIT", "events": [{"introduced": "0"}, {"fixed": "deadbeef1234567890"}]},
                ],
            }
        ],
    }
    assert am.advisory_affects_package(adv, pkg) is False


def test_version_1_package_lock_reads_nested_dependencies(tmp_path) -> None:
    """Defect class: a package locked only below another one is never sent to OSV and reads as clean."""
    lock = tmp_path / "package-lock.json"
    lock.write_text(json.dumps({"lockfileVersion": 1, "dependencies": {
        "htmlparser2": {"version": "9.0.0", "dependencies": {"domutils": {"version": "3.2.2"}}},
    }}), encoding="utf-8")
    found = am.parse_package_lock(lock, "demo")
    assert [(row.name, row.version) for row in found] == [("htmlparser2", "9.0.0"), ("domutils", "3.2.2")]
