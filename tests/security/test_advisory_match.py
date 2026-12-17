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
        "UBUNTU-CVE-2026-3333": {
            "id": "UBUNTU-CVE-2026-3333",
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
        "UBUNTU-CVE-2026-4444": {
            "id": "UBUNTU-CVE-2026-4444",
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
        ("Ubuntu:26.04", "linux", "6.8.0-45"): [{"id": "UBUNTU-CVE-2026-3333"}],
        ("Ubuntu:26.04", "curl", "8.5.0-2ubuntu10.6"): [{"id": "UBUNTU-CVE-2026-4444"}],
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
        fetcher=_fake_fetcher({("Ubuntu:26.04", "linux", "6.8.0-50.50"): [{"id": "UBUNTU-CVE-2026-3333"}]}, vulns, []),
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
        "UBUNTU-CVE-2026-7777": {
            "id": "UBUNTU-CVE-2026-7777",
            "upstream": ["CVE-2026-7777"],
            "summary": "\x00\x07",  # Control-only summary must fall back cleanly, never crash.
            "severity": [{"type": "Ubuntu", "score": "high"}],
            "references": [{"url": "https://ubuntu.example/CVE-2026-7777"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "openssl"}, "versions": ["3.0.13-0ubuntu3.1"]}],
        },
    }
    osv_by_pkg = {
        ("PyPI", "openssl-wrap", "1.0.0"): [{"id": "GHSA-shared-0001"}],
        ("Ubuntu:26.04", "openssl", "3.0.13-0ubuntu3.1"): [{"id": "UBUNTU-CVE-2026-7777"}],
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
        "UBUNTU-CVE-2025-9999": {
            "id": "UBUNTU-CVE-2025-9999",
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
        ("Ubuntu:26.04", "openssl", "3.0.13-0ubuntu3.1"): [{"id": "UBUNTU-CVE-2025-9999"}],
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
        "id": "UBUNTU-CVE-2024-53104",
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
            return json.dumps({"results": [{"vulns": [{"id": "UBUNTU-CVE-2024-53104"}]}]}).encode("utf-8")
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
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "uv.lock").write_text('version = 1\n[[package]]\nname = "httpx"\nversion = "0.27.0"\n', encoding="utf-8")
    (repo / "site").mkdir()
    (repo / "site" / "package-lock.json").write_text(
        json.dumps({"packages": {"": {"version": "1.0.0"}, "node_modules/vite": {"version": "5.2.0"}}}),
        encoding="utf-8",
    )
    (repo / "api").mkdir()
    (repo / "api" / "requirements.lock").write_text("uvicorn[standard]==0.30.0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "uv.lock", "site/package-lock.json", "api/requirements.lock"], check=True)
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


def test_large_kernel_advisory_volume_switches_to_paginated_query_over_9300_ids():
    """Defect class: >5,000 Ubuntu kernel advisories trip detail_fetch_limit_exceeded and return unknown with 0 matches."""
    assert am._MAX_DETAIL_FETCHES >= 25_000
    pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-10", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    vuln_calls: list[str] = []
    query_pages = 0

    def large_kernel_fetch(url: str, body: bytes | None, timeout: float) -> bytes:
        nonlocal query_pages
        if url == am.CISA_KEV_URL:
            return json.dumps({"vulnerabilities": [{"cveID": "CVE-2026-9500"}]}).encode("utf-8")
        if url == am.OSV_QUERYBATCH_URL:
            stubs = [{"id": f"UBUNTU-CVE-2020-{i:05d}"} for i in range(1000)]
            return json.dumps({"results": [{"vulns": stubs, "next_page_token": "batch-p2"}]}).encode("utf-8")
        if url == am.OSV_QUERY_URL:
            req = json.loads((body or b"{}").decode("utf-8"))
            page_idx = int(req.get("page_token") or "0")
            query_pages += 1
            base = page_idx * 950
            # Emit 9,500 full advisory records across 10 pages: 9,498 fixed, 2 active on 7.0.0-10.
            vulns = [
                {
                    "id": f"UBUNTU-CVE-2020-{base + j:05d}",
                    "upstream": [f"CVE-2020-{base + j:05d}"],
                    "severity": [{"type": "Ubuntu", "score": "low"}],
                    "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "6.8.0-1.1"}]}]}],
                }
                for j in range(950)
            ]
            if page_idx == 9:
                vulns[-1] = {
                    "id": "UBUNTU-CVE-2026-9500",
                    "upstream": ["CVE-2026-9500"],
                    "severity": [{"type": "Ubuntu", "score": "high"}],
                    "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-48.48"}]}]}],
                }
                return json.dumps({"vulns": vulns}).encode("utf-8")
            return json.dumps({"vulns": vulns, "next_page_token": str(page_idx + 1)}).encode("utf-8")
        vuln_calls.append(url)
        raise AssertionError(f"unexpected per-advisory detail fetch: {url}")

    report = am.run_match(packages=[pkg], fetcher=large_kernel_fetch)
    assert report["status"] == "matches_found"
    assert query_pages == 10
    assert vuln_calls == []
    assert [m["event_key"] for m in report["matches"]] == ["CVE-2026-9500"]
    assert report["matches"][0]["urgency"] == "urgent"
    assert report["matches"][0]["in_kev"] is True

    # Exceeding max_detail_fetches when /v1/query is disabled still fails closed as unknown.
    capped = am.run_match(
        packages=[pkg],
        fetcher=lambda u, b, t: json.dumps({"vulnerabilities": []}).encode("utf-8")
        if u == am.CISA_KEV_URL
        else json.dumps({"results": [{"vulns": [{"id": f"GHSA-{i}"} for i in range(6)]}]}).encode("utf-8"),
        osv_query_url=None,
        max_detail_fetches=5,
    )
    assert capped["status"] == "unknown"
    assert capped["feeds"]["osv"]["error"] == "detail_fetch_limit_exceeded"


def test_ubuntu_priority_takes_precedence_over_higher_cvss_but_kev_still_urgent():
    """Defect class: upstream CVSS vector inflates Ubuntu low-priority kernel advisories to urgent noise."""
    pkg = am.PackageRecord("Ubuntu:26.04", "linux", "7.0.0-48", "fleet", "inventory:kernel", kernel=True, abi_only=True)
    vulns = {
        "UBUNTU-CVE-2023-33053": {
            "id": "UBUNTU-CVE-2023-33053",
            "upstream": ["CVE-2023-33053"],
            "severity": [
                {"type": "Ubuntu", "score": "low"},
                {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"},
            ],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-50.50"}]}]}],
        },
        "UBUNTU-CVE-2026-9901": {
            "id": "UBUNTU-CVE-2026-9901",
            "upstream": ["CVE-2026-9901"],
            "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
            "affected": [{"package": {"ecosystem": "Ubuntu:26.04", "name": "linux"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "7.0.0-50.50"}]}]}],
        },
    }
    osv_by_pkg = {("Ubuntu:26.04", "linux", "7.0.0-48"): [{"id": "UBUNTU-CVE-2023-33053"}, {"id": "UBUNTU-CVE-2026-9901"}]}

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
