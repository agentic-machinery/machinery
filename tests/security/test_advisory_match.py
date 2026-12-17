"""Tests for deterministic OSV + CISA KEV advisory matching (AC-02)."""

from __future__ import annotations

import json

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
            "aliases": ["CVE-2026-3333"],
            "summary": "Planted kernel privilege escalation",
            "ecosystem_specific": {"ubuntu_priority": "high"},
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
            "aliases": ["CVE-2026-4444"],
            "summary": "Not affected curl advisory",
            "ecosystem_specific": {"ubuntu_priority": "high"},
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
    fixed_kernel = [am.PackageRecord("Ubuntu:26.04", "linux", "6.8.0-50.50", "fleet", "inventory:kernel", is_kernel=True)]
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
            "aliases": ["CVE-2026-7777"],
            "summary": "\x00\x07",  # Control-only summary must fall back cleanly, never crash.
            "ecosystem_specific": {"ubuntu_priority": "high"},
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
