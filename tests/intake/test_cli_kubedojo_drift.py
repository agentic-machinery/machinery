"""Tests for cli release watch (--baseline), kubedojo curriculum feed, and daily drift check."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from lu_machinery.control_plane import news_store
from lu_machinery.intake import cli_watch, drift, kubedojo, persist, triage
from lu_machinery.intake.http_safe import UnsafeFetchError
from lu_machinery.intake.triage import deterministic_triage


def test_cli_watch_daily_and_baseline_event_keys_for_all_tracked_clis() -> None:
    """Defect class: missing CLI release feed (agy/claude/codex/t3code) or non-deterministic baseline event_key format."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    urls: list[str] = []

    def fake_fetch(url: str, _headers: Any, _timeout: float, _max_bytes: int) -> bytes:
        urls.append(url)
        if "anomalyco/opencode" in url:
            return b'[{"tag_name":"v1.0.5","body":"New CLI features."}]'
        if "manifests/linux_amd64.json" in url:
            return json.dumps(
                {
                    "version": "1.5.0",
                    "published_at": "2026-12-18T10:00:00Z",
                    "release_notes": "Added background task improvements.",
                }
            ).encode("utf-8")
        if "anthropics/claude-code" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v2.2.0",
                        "html_url": "https://github.com/anthropics/claude-code/releases/tag/v2.2.0",
                        "published_at": "2026-12-18T12:00:00Z",
                        "body": "Security hardening for sandbox permissions.",
                    },
                    {
                        "tag_name": "v2.1.330",
                        "html_url": "https://github.com/anthropics/claude-code/releases/tag/v2.1.330",
                        "published_at": "2026-11-10T12:00:00Z",
                        "body": "Added structured hooks flag.",
                    },
                ]
            ).encode("utf-8")
        if "openai/codex" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "rust-v0.50.0",
                        "html_url": "https://github.com/openai/codex/releases/tag/rust-v0.50.0",
                        "published_at": "2026-12-17T08:00:00Z",
                        "body": "Improved workspace-write sandbox.",
                    }
                ]
            ).encode("utf-8")
        if "pingdotgg/t3code" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v0.9.4",
                        "html_url": "https://github.com/pingdotgg/t3code/releases/tag/v0.9.4",
                        "published_at": "2026-12-16T08:00:00Z",
                        "body": "Added multi-session pane.",
                    }
                ]
            ).encode("utf-8")
        raise AssertionError(f"Unexpected URL: {url}")

    installed = {"agy": "1.4.2", "claude": "2.1.320", "codex": "0.49.0", "t3code": "0.9.0"}

    daily = cli_watch.collect_cli_releases(fetcher=fake_fetch, installed_versions=installed, baseline=False, now=now)
    assert daily.status == "ok"
    assert "https://api.github.com/repos/anthropics/claude-code/releases?per_page=10" in urls
    assert "https://api.github.com/repos/openai/codex/releases?per_page=2" in urls
    assert "https://api.github.com/repos/pingdotgg/t3code/releases?per_page=10" in urls
    assert "cli:opencode:1.0.5" in {i.event_key for i in daily.items}
    daily_keys = {i.event_key for i in daily.items}
    assert {"cli:agy:1.5.0", "cli:claude:2.2.0", "cli:codex:0.50.0", "cli:t3code:0.9.4"} <= daily_keys

    base = cli_watch.collect_cli_releases(fetcher=fake_fetch, installed_versions=installed, baseline=True, now=now)
    assert base.status == "ok"
    base_keys = {i.event_key for i in base.items}
    assert base_keys == {
        "cli-baseline:agy:1.5.0",
        "cli-baseline:opencode:1.0.5",
        "cli-baseline:claude:2.2.0",
        "cli-baseline:codex:0.50.0",
        "cli-baseline:t3code:0.9.4",
    }
    claude_base = next(i for i in base.items if i.event_key == "cli-baseline:claude:2.2.0")
    assert "90-day" in claude_base.summary
    assert "2.1.330" in claude_base.summary


def test_new_watch_data_needs_no_code_or_additional_model_call(tmp_path: Path) -> None:
    """Defect class: release list, coverage or model budget hard-coded to the original tools."""
    config = tmp_path / "lu_machinery" / "config"
    config.mkdir(parents=True)
    pins = config / "stack_pins.yaml"
    pins.write_text(
        "pins:\n  - name: newtool\n    pinned: '1.0'\n    release_watch: {github: example/newtool}\n"
    )
    urls: list[str] = []

    def fetch(url: str, *_: Any) -> bytes:
        urls.append(url)
        return b'[{"tag_name":"v2.0", "body":"New feature."}]'

    result = cli_watch.collect_cli_releases(stack_pins_path=pins, installed_versions={}, fetcher=fetch)
    assert [item.event_key for item in result.items] == ["cli:newtool:2.0"]
    assert urls == ["https://api.github.com/repos/example/newtool/releases?per_page=10"]
    assert "pinned=1.0" in result.items[0].summary
    _, stats = triage.triage_items(result.items, llm_runner=lambda *_: pytest.fail("extra model call"))
    assert stats["triaged"] == 1

    pins.write_text("pins: [{name: bad, release_watch: {github: 'bad/slug?token=bad'}}]")
    bad = cli_watch.collect_cli_releases(stack_pins_path=pins, installed_versions={}, fetcher=fetch)
    assert bad.status == "error" and not bad.items and len(urls) == 1


def test_fleet_versions_use_fresh_health_only_and_do_not_hide_an_unreadable_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: local version passed off as fleet parity, stale peer drift or repeated model use."""
    now = datetime(2026, 12, 19, 12, tzinfo=UTC)
    samples: list[dict[str, Any]] = []

    def sample(server: str, installed: str, age: int = 0) -> None:
        labels = {"server": server, "instance": "not-public-" + server, "job": "export"}
        samples.extend([
            {"metric": dict(labels, __name__="lu_cli_health_info", cli="codex", installed=installed),
             "value": [now.timestamp(), "1"]},
            {"metric": dict(labels, __name__="lu_cli_health_last_run_timestamp_seconds"),
             "value": [now.timestamp(), str(now.timestamp() - age)]},
        ])

    sample("server-1", "1.1.0")
    sample("server-2", "1.0.0")
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: samples, raising=False)
    monkeypatch.setattr(cli_watch.cli_health_check, "_probe_installed", lambda *_a, **_kw: pytest.fail("unexpected local probe"))

    def collect() -> Any:
        return cli_watch.collect_cli_releases(
            clis=["codex"], now=now, fetcher=lambda *_: b'[{"tag_name":"v1.2.0","body":"Fix."}]',
        )

    result = collect()
    assert len(result.items) == 2
    for item in result.items:
        assert "server-1=1.1.0" in item.summary and "server-2=1.0.0" in item.summary
        assert "not-public" not in item.summary
    drift = next(i for i in result.items if i.event_key != "cli:codex:1.2.0")
    assert "codex" in drift.title
    triage.triage_items([drift], llm_runner=lambda *_: pytest.fail("model called for a version difference"))
    assert [i.event_key for i in collect().items] == [i.event_key for i in result.items]

    del samples[2:]
    sample("server-2", "1.0.0", age=8 * 3600)
    stale = collect()
    assert len(stale.items) == 1 and "server-2=unknown" in stale.items[0].summary
    assert stale.status == "degraded"
    assert any("server-2" in err for err in stale.errors)
    del samples[2:]
    missing = collect()
    assert len(missing.items) == 1 and "server-2=unknown" in missing.items[0].summary
    assert missing.status == "degraded"
    assert any("server-2" in err for err in missing.errors)
    sample("server-2", "1.1.0")
    same = collect()
    assert len(same.items) == 1 and "server-2=1.1.0" in same.items[0].summary
    assert same.status == "ok" and same.errors == ()


def test_fleet_versions_follow_interval_setting_distinguish_instances_and_warn_on_unknown_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hardcoded 2h freshness drops 6h timer readings, unlabelled instances collide/leak addresses, or an all-unknown server column looks ok."""
    now = datetime(2026, 12, 29, 5, 30, tzinfo=UTC)
    pins_path = tmp_path / "stack_pins.yaml"
    pins_path.write_text(
        "cli_health_schedule:\n"
        "  interval_s: 21600\n"
        "  margin_s: 3600\n"
        "pins:\n"
        "  - name: agy\n"
        "    pinned: unknown\n"
        "    source: host\n"
        "    release_watch: {manifest: true, classify: true}\n"
        "    cli_health: {cli: agy, latest: {kind: url_json, url: 'https://example.invalid/manifest.json'}}\n"
        "  - name: claude-code\n"
        "    pinned: unknown\n"
        "    source: host\n"
        "    release_watch: {github: anthropics/claude-code, classify: true}\n"
        "    cli_health: {cli: claude}\n"
        "  - name: codex\n"
        "    pinned: '0.180.0'\n"
        "    source: repo\n"
        "    release_watch: {github: openai/codex, page_size: 2, classify: true}\n"
        "    cli_health: {cli: codex}\n"
        "  - name: opencode\n"
        "    pinned: unknown\n"
        "    source: host\n"
        "    release_watch: {github: anomalyco/opencode, page_size: 2}\n"
        "    cli_health: {cli: opencode}\n",
        encoding="utf-8",
    )

    def fake_fetch(url: str, *_: Any) -> bytes:
        if "manifest.json" in url:
            return b'{"version":"1.6.5","release_notes":"Minor update."}'
        if "anthropics/claude-code" in url:
            return b'[{"tag_name":"v2.1.358","body":"Fix."}]'
        if "openai/codex" in url:
            return b'[{"tag_name":"rust-v0.180.0","body":"Fix."}]'
        if "anomalyco/opencode" in url:
            return b'[{"tag_name":"v1.19.6","body":"Fix."}]'
        raise AssertionError(f"Unexpected URL: {url}")

    def node_samples(
        *, job: str, instance: str, versions: dict[str, str], age_s: int, extra: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        base: dict[str, Any] = {"job": job, "instance": instance, **(extra or {})}
        rows: list[dict[str, Any]] = [
            {
                "metric": {**base, "__name__": "lu_cli_health_info", "cli": cli, "installed": ver},
                "value": [now.timestamp(), "1"],
            }
            for cli, ver in versions.items()
        ]
        rows.append(
            {
                "metric": {**base, "__name__": "lu_cli_health_last_run_timestamp_seconds"},
                "value": [now.timestamp(), str(now.timestamp() - age_s)],
            }
        )
        return rows

    main_vers = {"agy": "1.6.5", "claude": "2.1.358", "codex": "0.180.0", "opencode": "1.19.6"}
    peer_vers = {"agy": "1.6.4", "claude": "2.1.358", "codex": "0.179.0", "opencode": "1.19.6"}
    secret_main = "10.99.0.10:9100"
    secret_peer = "10.99.0.20:9100"
    secret_host = "private-peer-node.internal"

    # 1. Six-hour reading + two unlabelled servers with different versions: both accepted, drift reported, addresses hidden.
    samples_6h = (
        node_samples(job="node", instance=secret_main, versions=main_vers, age_s=6 * 3600)
        + node_samples(
            job="node_remote", instance=secret_peer, versions=peer_vers, age_s=6 * 3600, extra={"host": secret_host},
        )
    )
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: samples_6h, raising=False)
    res_6h = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_6h.status == "ok"
    assert res_6h.errors == ()
    assert res_6h.metadata["clis"]["agy"]["installed_by_server"] == {"server-1": "1.6.5", "server-2": "1.6.4"}
    assert res_6h.metadata["clis"]["claude"]["installed_by_server"] == {"server-1": "2.1.358", "server-2": "2.1.358"}
    assert res_6h.metadata["clis"]["codex"]["installed_by_server"] == {"server-1": "0.180.0", "server-2": "0.179.0"}
    assert res_6h.metadata["clis"]["opencode"]["installed_by_server"] == {"server-1": "1.19.6", "server-2": "1.19.6"}
    # Pinned version shown where set; host-unpinned tools do not read as pinned=unknown.
    assert res_6h.metadata["clis"]["codex"]["pinned"] == "0.180.0"
    assert res_6h.metadata["clis"]["claude"]["pinned"] is None
    drift_sources = {i.source for i in res_6h.items if i.event_key.startswith("cli-drift:")}
    assert drift_sources == {"cli-watch:agy", "cli-watch:codex"}
    serialized = json.dumps([i.to_dict() for i in res_6h.items] + [res_6h.metadata, list(res_6h.errors)])
    for private_token in (secret_main, secret_peer, secret_host, "10.99.0"):
        assert private_token not in serialized
    codex_item = next(i for i in res_6h.items if i.event_key == "cli:codex:0.180.0")
    claude_item = next(i for i in res_6h.items if i.event_key == "cli:claude:2.1.358")
    assert "pinned=0.180.0" in codex_item.summary
    assert "pinned=unknown" not in claude_item.summary
    assert "unpinned" in claude_item.summary

    # 2. Eight-hour reading on server-1: stays unknown and warns (never ok).
    samples_8h = (
        node_samples(job="node", instance=secret_main, versions=main_vers, age_s=8 * 3600)
        + node_samples(job="node_remote", instance=secret_peer, versions=peer_vers, age_s=6 * 3600)
    )
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: samples_8h, raising=False)
    res_8h = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_8h.status == "degraded"
    assert any("stale" in err and "server-1" in err for err in res_8h.errors)
    assert all(meta["installed_by_server"]["server-1"] == "unknown" for meta in res_8h.metadata["clis"].values())
    assert res_8h.metadata["clis"]["codex"]["installed_by_server"]["server-2"] == "0.179.0"

    # 3. Missing second server: server-1 has real versions, server-2 stays unknown and warns (never ok).
    samples_one = node_samples(job="node", instance=secret_main, versions=main_vers, age_s=15_600)
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: samples_one, raising=False)
    res_missing = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_missing.status == "degraded"
    assert any("missing" in err and "server-2" in err for err in res_missing.errors)
    assert res_missing.metadata["clis"]["claude"]["installed_by_server"] == {"server-1": "2.1.358", "server-2": "unknown"}

    # 3b. Missing main server (only job="node_remote" present): peer stays in server-2 and warns missing server-1.
    samples_peer_only = node_samples(
        job="node_remote", instance=secret_peer, versions=peer_vers, age_s=15_600, extra={"host": secret_host},
    )
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: samples_peer_only, raising=False)
    res_peer_only = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_peer_only.status == "degraded"
    assert "cli_health_missing:server-1" in res_peer_only.errors
    assert res_peer_only.metadata["clis"]["codex"]["installed_by_server"] == {"server-1": "unknown", "server-2": "0.179.0"}

    # 4. Shortened setting in stack_pins.yaml controls freshness with no second number in code.
    pins_path.write_text(
        pins_path.read_text(encoding="utf-8").replace("interval_s: 21600\n  margin_s: 3600", "interval_s: 3600\n  margin_s: 600"),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: samples_6h, raising=False)
    res_custom = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_custom.status == "degraded"
    assert all(
        meta["installed_by_server"] == {"server-1": "unknown", "server-2": "unknown"}
        for meta in res_custom.metadata["clis"].values()
    )

    # 5. Prometheus query failure, missing timestamp, empty info, and explicit server conflict all warn and never read ok.
    pins_path.write_text(
        pins_path.read_text(encoding="utf-8").replace("interval_s: 3600\n  margin_s: 600", "interval_s: 21600\n  margin_s: 3600"),
        encoding="utf-8",
    )

    def fail_prom(_: str) -> list[dict[str, Any]]:
        raise OSError("connection refused")

    monkeypatch.setattr(cli_watch, "_prometheus_vector", fail_prom, raising=False)
    res_down = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_down.status == "degraded"
    assert "cli_health_unavailable:prometheus" in res_down.errors
    assert all(
        meta["installed_by_server"] == {"server-1": "unknown", "server-2": "unknown"}
        for meta in res_down.metadata["clis"].values()
    )

    # Fresh timestamp with zero lu_cli_health_info rows for watched CLIs warns as empty.
    empty_ts = [
        {"metric": {"job": "node", "instance": secret_main, "__name__": "lu_cli_health_last_run_timestamp_seconds"},
         "value": [now.timestamp(), str(now.timestamp() - 60)]},
        {"metric": {"job": "node_remote", "instance": secret_peer, "__name__": "lu_cli_health_last_run_timestamp_seconds"},
         "value": [now.timestamp(), str(now.timestamp() - 60)]},
    ]
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: empty_ts, raising=False)
    res_empty = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_empty.status == "degraded"
    assert "cli_health_empty:server-1" in res_empty.errors
    assert "cli_health_empty:server-2" in res_empty.errors

    # Two distinct scrape targets claiming the same explicit server label conflict -> unknown + warning.
    conflict_samples = (
        node_samples(job="node", instance=secret_main, versions=main_vers, age_s=60, extra={"server": "server-1"})
        + node_samples(job="node_remote", instance=secret_peer, versions=peer_vers, age_s=60, extra={"server": "server-1"})
    )
    monkeypatch.setattr(cli_watch, "_prometheus_vector", lambda _: conflict_samples, raising=False)
    res_conflict = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_conflict.status == "degraded"
    assert "cli_health_conflict:server-1" in res_conflict.errors
    assert res_conflict.metadata["clis"]["codex"]["installed_by_server"]["server-1"] == "unknown"

    # Invalid schedule fails closed.
    pins_path.write_text(
        pins_path.read_text(encoding="utf-8").replace("interval_s: 21600", "interval_s: 0"),
        encoding="utf-8",
    )
    res_bad = cli_watch.collect_cli_releases(stack_pins_path=pins_path, now=now, fetcher=fake_fetch)
    assert res_bad.status == "error"
    assert "invalid_release_watch" in res_bad.errors


def test_fleet_prefix_does_not_cut_a_verified_line_in_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: adding the versions to a full baseline clips the last quote in news."""
    for i in range(3):
        (tmp_path / (str(i) + "x" * 102 + ".py")).write_text("codex --session-flag")
    monkeypatch.setattr(cli_watch, "machinery_root", lambda: tmp_path)
    lines = [(c + " --session-flag ").ljust(320, c) for c in "ab"]
    row = {"tag_name": "v1." + "1" * 256, "body": "\n".join([*lines, "last line"])}
    result = cli_watch.collect_cli_releases(
        clis=["codex"], baseline=True, installed_versions={"codex": "1.0." + "1" * 58},
        fetcher=lambda *_: json.dumps([row]).encode(),
    )
    item, = result.items
    stored = persist._summary_with_verdict(item, deterministic_triage(item))
    assert "server-2=unknown" in stored and "truncated" in stored
    assert all(line in stored for line in lines)


def test_codex_oversized_release_list_does_not_hide_stable_versions_behind_alphas() -> None:
    """Defect class: the asset list exceeds the cap or a prerelease-only first page loses stable notes."""
    rows = [{"tag_name": "alpha", "prerelease": True}] * 4 + [
        {"tag_name": "rust-v0.179.0", "body": "sandbox fix"},
        {"tag_name": "rust-v0.178.0", "body": "older notes"},
        {"tag_name": "rust-v0.177.0", "draft": True},
    ]

    def fetch(url: str, _headers: Any, _timeout: float, cap: int) -> bytes:
        query = parse_qs(urlsplit(url).query)
        size = int(query["per_page"][0])
        start = (int(query.get("page", ["1"])[0]) - 1) * size
        assert cap == 128 and start < len(rows)
        data = json.dumps(rows[start:start + size]).encode()
        if len(data) > cap:
            raise UnsafeFetchError("response_too_large")
        return data

    for baseline in (False, True):
        result = cli_watch.collect_cli_releases(
            clis=["codex"], fetcher=fetch, installed_versions={}, max_bytes=128, baseline=baseline,
        )
        assert result.status == "ok"
        assert result.metadata["clis"]["codex"]["latest"] == "0.179.0"
        assert "sandbox fix" in result.items[0].summary
        assert "older notes" in result.items[-1].summary


def test_codex_all_prerelease_window_uses_bounded_latest_stable_lookup() -> None:
    """Defect class: a burst of alphas leaves latest unknown or causes unbounded pagination."""
    calls = []

    def fetch(url: str, _headers: Any, _timeout: float, _cap: int) -> bytes:
        calls.append(url)
        assert len(calls) <= 6
        if url.endswith("/releases/latest"):
            return b'{"tag_name":"rust-v0.179.0"}'
        return b'[{"prerelease":true},{"prerelease":true}]'

    result = cli_watch.collect_cli_releases(clis=["codex"], fetcher=fetch, installed_versions={})
    assert [item.event_key for item in result.items] == ["cli:codex:0.179.0"]


def test_kubedojo_collector_discovers_repo_projects_and_emits_valid_news_projects(tmp_path: Path) -> None:
    """Defect class: KubeDojo releases fail news_store project validation or miss K8s/CKA curriculum updates."""
    kd_repo = tmp_path / "kube-dojo"
    docs_dir = kd_repo / "src" / "content" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "radar.md").write_text("# Release Radar\nCovers Kubernetes 1.37, Cilium, and Helm.\n", encoding="utf-8")

    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def fake_fetch(url: str, _headers: Any, _timeout: float, _max_bytes: int) -> bytes:
        if "kubestronaut" in url:
            return b"<html><p>Kubestronaut</p></html>"
        if not url.startswith("https://api.github.com/"):
            return b"<rss><channel/></rss>"
        if "kubernetes/kubernetes" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v1.38.0",
                        "html_url": "https://github.com/kubernetes/kubernetes/releases/tag/v1.38.0",
                        "published_at": "2026-12-15T00:00:00Z",
                        "body": "Kubernetes 1.38 GA with Ingress v1beta1 removal.",
                    }
                ]
            ).encode("utf-8")
        if "cncf/curriculum" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v2026.12",
                        "html_url": "https://github.com/cncf/curriculum/releases/tag/v2026.12",
                        "published_at": "2026-12-18T00:00:00Z",
                        "body": "CKA and CKS exam version updated to Kubernetes 1.38.",
                    }
                ]
            ).encode("utf-8")
        if "cilium/cilium" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v1.18.1",
                        "html_url": "https://github.com/cilium/cilium/releases/tag/v1.18.1",
                        "published_at": "2026-12-17T00:00:00Z",
                        "body": "Patch release.",
                    }
                ]
            ).encode("utf-8")
        return b"[]"

    res = kubedojo.collect_kubedojo(fetcher=fake_fetch, kubedojo_repo=kd_repo, now=now)
    assert res.status == "ok"
    assert "cilium" in res.metadata["watched_slugs"]
    assert "helm" in res.metadata["watched_slugs"]
    by_key = {i.event_key: i for i in res.items}
    assert "kubedojo:kubernetes:1.38.0" in by_key
    assert "kubedojo:cncf-curriculum:2026.12" in by_key
    for item in res.items:
        assert item.topic == "kubedojo"
        # Must pass real news_store.validate_projects (installed fleet_repos.yaml key).
        assert news_store.validate_projects(item.projects) == ["kube-dojo"]


def test_kubedojo_missing_announcements_and_unrelated_news_do_not_pollute_daily_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: release-only coverage, stale/duplicate news, leaked tokens or indiscriminate graduation alerts."""
    monkeypatch.setenv("GH_TOKEN", "test")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("Cilium networking")
    feeds = {
        "https://kubernetes.io/feed.xml": [
            "Kubernetes v1.38: The Lotus of the Heart", "Scheduling the removal of kube-proxy IPVS",
            "Kubernetes contributor spotlight", "Kubernetes Community Days",
        ],
        "https://www.cncf.io/announcements/feed/": [
            "CNCF announces Cilium graduation", "CNCF graduates Helm", "CNCF welcomes new members",
            "CNCF announces Cilium graduation", "CNCF launches Certified Kubernetes Network Engineer certification",
        ],
        "https://training.linuxfoundation.org/feed/": [
            "CKA exam update", "CKAD exam changes", "CKS exam changes", "KCNA curriculum update",
            "KCSA exam revised", "New Kubernetes curriculum", "Save on CKA certification exams",
            "New embedded Linux course", "How I passed the CKA exam",
        ],
    }

    def fetch(url: str, headers: Any, _timeout: float, _cap: int) -> bytes:
        if url.startswith("https://api.github.com/"):
            return b"[]"
        assert "Authorization" not in headers
        if "kubestronaut" in url:
            return b"<html><p>Kubestronaut</p></html>"
        titles = feeds[url]
        items = "".join(
            f"<item><title>{title}</title><link>{url}{titles.index(title)}</link>"
            "<pubDate>Sat, 19 Dec 2026 10:00:00 GMT</pubDate></item>"
            for title in titles
        )
        return (
            f"<rss><channel>{items}<item><title>CKA exam changes</title><link>{url}old</link>"
            "<pubDate>Thu, 01 Jan 2026 10:00:00 GMT</pubDate></item></channel></rss>"
        ).encode()

    result = kubedojo.collect_kubedojo(fetcher=fetch, kubedojo_repo=tmp_path, now=datetime(2026, 12, 20, tzinfo=UTC))
    assert result.status == "ok"
    expected = [url + str(i) for url, indexes in zip(feeds, [[0, 1], [0, 4], range(6)], strict=True) for i in indexes]
    assert sorted(i.link for i in result.items) == sorted(expected)
    assert len({news_store.validate_event_key(i.event_key) for i in result.items}) == len(expected)
    assert all(i.projects == ("kube-dojo",) and i.topic == "kubedojo" for i in result.items)


def test_kubestronaut_requirement_missing_from_rss_reaches_high_triage_separately_from_commit() -> None:
    """Defect class: a new certification prerequisite is buried in a commit or repeated for each FAQ answer."""
    # Recorded excerpts from the two official program pages, 2026-12-20.
    faq = "https://www.cncf.io/training/kubestronaut/kubestronaut-faq/"
    golden = "https://training.linuxfoundation.org/certification/golden-kubestronaut-bundle/"
    notice = (
        b'<p class="wp-block-paragraph"><em>Starting February 15, 2027, CKNE will be added to the '
        b'Kubestronaut eligibility requirement.</em></p>'
    )

    def fetch(url: str, headers: Any, _timeout: float, _cap: int) -> bytes:
        if url == "https://api.github.com/repos/cncf/curriculum/commits?per_page=5":
            return b'[{"sha":"abc123","commit":{"message":"add CKNE and CNPE"}}]'
        if urlsplit(url).hostname == "api.github.com":
            return b"[]"
        assert "Authorization" not in headers
        if url == faq:
            return b"<html>" + notice * 2 + b"</html>"
        if url == golden:
            return (
                b"<html><p><em><strong>NOTE: </strong>Starting <strong>February 15, 2027</strong>, the Certified "
                b"Kubernetes Network Engineer (CKNE) certification will be required to earn Golden Kubestronaut "
                b"status.</em></p></html>"
            )
        return b"<rss><channel/></rss>"

    result = kubedojo.collect_kubedojo(fetcher=fetch)
    assert result.status == "ok"
    assert len({item.event_key for item in result.items}) == len(result.items) == 3
    notices = [item for item in result.items if item.link in (faq, golden)]
    assert len(notices) == 2
    for item in notices:
        assert "CKNE" in item.title and "February 15, 2027" in item.summary
        assert deterministic_triage(item).impact == "HIGH"


def test_kubedojo_bad_xml_is_isolated_and_does_not_discard_valid_atom_exam_update() -> None:
    """Defect class: XXE, size violations or invalid feed formats are accepted or poison sibling feeds."""
    def fetch(url: str, _headers: Any, _timeout: float, cap: int) -> bytes:
        if url == "https://kubernetes.io/feed.xml":
            return b"<!DOCTYPE rss><rss/>"
        if url == "https://www.cncf.io/announcements/feed/":
            return b"<rss/>" + b" " * cap
        if url == "https://training.linuxfoundation.org/feed/":
            return (
                b'<feed><entry><title>Certification news</title><link href="https://training.linuxfoundation.org/blog/cka/"/>'
                b'<summary>CKA exam objectives have changed</summary><updated>2026-12-19T10:00:00Z</updated></entry></feed>'
            )
        return b"[]"

    result = kubedojo.collect_kubedojo(
        fetcher=fetch, slugs=list(kubedojo.ANNOUNCEMENT_FEEDS), max_bytes=256, now=datetime(2026, 12, 20, tzinfo=UTC),
    )
    assert result.status == "degraded"
    assert {e.split(":")[-1] for e in result.errors} == {"dtd_or_entity_disallowed", "xml_too_large"}
    assert len(result.items) == 1 and result.items[0].urgency == "urgent"


def test_kubedojo_handles_repo_without_releases_via_commits_fallback() -> None:
    """Defect class: repos with no GitHub Releases (e.g. cncf/curriculum returning [] or 404) crash or drop updates (F6)."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def fake_fetch(url: str, _headers: Any, _timeout: float, _max_bytes: int) -> bytes:
        if "cncf/curriculum/releases" in url:
            raise UnsafeFetchError("http_404")
        if "cncf/curriculum/commits" in url:
            return json.dumps(
                [
                    {
                        "sha": "abcdef1234567890",
                        "html_url": "https://github.com/cncf/curriculum/commit/abcdef1234567890",
                        "commit": {
                            "message": "Update CKA curriculum objectives for Kubernetes 1.38",
                            "committer": {"date": "2026-12-18T12:00:00Z"},
                        },
                    }
                ]
            ).encode("utf-8")
        if "helm/helm/releases" in url or "helm/helm/commits" in url:
            return b"[]"
        raise AssertionError(f"Unexpected URL: {url}")

    res = kubedojo.collect_kubedojo(
        fetcher=fake_fetch,
        slugs=("cncf-curriculum", "helm"),
        now=now,
    )
    assert res.status == "ok"
    assert res.errors == ()
    assert [i.event_key for i in res.items] == ["kubedojo:cncf-curriculum:commit-abcdef1234"]
    assert res.items[0].urgency == "urgent"
    assert res.metadata["matched_by_slug"]["helm"] == 0


def test_drift_collector_honors_a1_held_prs_and_surfaces_real_monitor_alerts_and_journal_drift() -> None:
    """Defect class: drift collector reads nonexistent Monitor/journal fields (F5) or A1 held PRs trigger stale-PR alerts."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    # Real /api/orient?lean=true payload shape from lu_machinery/api/main.py.
    orient_payload = {
        "generated_at": "2026-12-19T12:00:00Z",
        "git": {
            "branch": "main",
            "head": "765a9e591",
            "ahead_of_origin": 2,
            "primary_checkout_dirty": True,
            "primary_checkout": {
                "role": "primary",
                "head_sha": "765a9e59148f",
                "dirty_count": 3,
            },
            "cwd_role": "primary",
        },
        "health": {
            "api": True,
            "mcp_sources": True,
            "git_core_bare_ok": False,
            "primary_integrity_ok": True,
            "venv_integrity_ok": True,
            "tmp_usability_ok": True,
            "backup_last_run": {"status": "failed", "exit_status": 1},
        },
        "runtime": {
            "agents": ["claude", "codex", "agy"],
            "headroom": {"claude": True, "codex": False},
            "unreadable": {"files": 1, "lines": 2, "records": 3},
        },
    }
    # Real /api/ops/v1/alerts payload shape from lu_machinery/api/ops_router.py.
    alerts_payload = {
        "status": "ok",
        "reason_code": None,
        "observed_at": "2026-12-19T12:00:00Z",
        "heartbeat": True,
        "stale_after_s": 120.0,
        "alerts": [
            {
                "alertname": "StateRootDiskHigh",
                "title": "State disk high",
                "meaning": "State volume above threshold",
                "next_step": "Check disk",
                "subject": None,
                "severity": "critical",
                "starts_at": "2026-12-19T10:00:00Z",
            }
        ],
    }
    # Real lu-driver-state journal list payload shape from lu_machinery/control_plane/driver_tracker.py (no status column).
    journal_entries = [
        {
            "id": 42,
            "occurred_at": "2026-12-18T10:00:00Z",
            "recorded_at": "2026-12-18T10:01:00Z",
            "project": "machinery",
            "type": "incident",
            "headline": "Runner disk full during CI sweep",
            "body": "Cleaned up worktrees.",
            "links": [],
            "author_seat": "infra",
            "source_key": None,
            "source_item_id": None,
            "corrects_id": None,
        },
        {
            "id": 43,
            "occurred_at": "2026-12-18T12:00:00Z",
            "recorded_at": "2026-12-18T12:01:00Z",
            "project": "machinery",
            "type": "landed",
            "headline": "Routine PR landed",
            "body": "",
            "links": [],
            "author_seat": "claude-cto",
            "source_key": None,
            "source_item_id": None,
            "corrects_id": None,
        },
    ]

    def fake_gh(args: Any) -> Any:
        if args[:2] == ["pr", "list"] and "--state" in args and "open" in args:
            return [
                # All four A1 held PRs are old (>10d) and MUST be ignored.
                {"number": 13700, "title": "A1 hold 1", "updatedAt": "2026-12-01T00:00:00Z"},
                {"number": 13688, "title": "A1 hold 2", "updatedAt": "2026-12-01T00:00:00Z"},
                {"number": 13693, "title": "A1 hold 3", "updatedAt": "2026-12-01T00:00:00Z"},
                {"number": 13696, "title": "A1 hold 4", "updatedAt": "2026-12-01T00:00:00Z"},
                # One non-held stale PR MUST be reported.
                {"number": 9999, "title": "Unheld stale PR", "updatedAt": "2026-12-10T00:00:00Z"},
            ]
        if args[:2] == ["pr", "list"] and "merged" in args:
            return [{"number": 3018, "title": "Merged today", "mergedAt": "2026-12-19T05:00:00Z"}]
        if args[0] == "api" and "milestones" in args[1]:
            return [{"title": "M-December", "due_on": "2026-12-15T00:00:00Z", "open_issues": 3}]
        return []

    res = drift.collect_drift(
        monitor_reader=lambda: orient_payload,
        alerts_reader=lambda: alerts_payload,
        journal_reader=lambda _since: journal_entries,
        gh_runner=fake_gh,
        tracked_repos=(("public", "learn-ukrainian/learn-ukrainian.github.io"),),
        now=now,
    )
    assert res.status == "ok"
    by_key = {i.event_key: i for i in res.items}
    assert {
        "drift:20261219:primary-git-dirty",
        "drift:20261219:primary-git-branch-drift",
        "drift:20261219:monitor-health-degraded",
        "drift:20261219:runtime-usage-unreadable",
        "drift:20261219:monitor-open-alerts",
        "drift:20261219:journal-incidents",
        "drift:20261219:stale-prs-public",
        "drift:20261219:overdue-milestone-public",
    } <= set(by_key.keys())

    assert "3 dirty path(s)" in by_key["drift:20261219:primary-git-dirty"].summary
    assert "git_core_bare_ok" in by_key["drift:20261219:monitor-health-degraded"].summary
    assert "backup_last_run=failed" in by_key["drift:20261219:monitor-health-degraded"].summary
    assert by_key["drift:20261219:monitor-health-degraded"].urgency == "urgent"
    assert "StateRootDiskHigh" in by_key["drift:20261219:monitor-open-alerts"].summary
    assert by_key["drift:20261219:monitor-open-alerts"].urgency == "urgent"
    assert "Runner disk full" in by_key["drift:20261219:journal-incidents"].summary

    stale_item = by_key["drift:20261219:stale-prs-public"]
    assert "#9999" in stale_item.summary
    for held in ("13700", "13688", "13693", "13696"):
        assert held not in stale_item.summary
    assert len(res.metadata["held_prs_ignored"]) == 4
    assert all(i.topic == "servers" for i in res.items)


def test_default_journal_reader_paginates_all_entries_past_default_50_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: 7-day journal list truncates at default 50 entries and misses incidents past offset 50/100 (R2-3)."""
    monkeypatch.setattr(drift, "resolve_safe_executable", lambda name: "/usr/bin/lu-driver-state" if name else None)

    all_entries = [
        {
            "id": i + 1,
            "type": "incident" if i == 115 else "landed",
            "project": "machinery",
            "headline": f"Entry #{i + 1}",
        }
        for i in range(119)
    ]
    calls: list[list[str]] = []

    def fake_run(executable: str, args: Any, *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        args_list = list(args)
        calls.append(args_list)
        limit = int(args_list[args_list.index("--limit") + 1])
        offset = int(args_list[args_list.index("--offset") + 1])
        page = all_entries[offset : offset + limit]
        payload = {"schema": "journal.v1", "total": len(all_entries), "entries": page}
        return subprocess.CompletedProcess([executable, *args_list], 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(drift, "run_checked_command", fake_run)

    since = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    entries = drift._default_journal_reader(since)
    assert entries is not None
    assert len(entries) == 119
    assert len(calls) == 2
    assert calls[0] == [
        "journal",
        "list",
        "--json",
        "--since",
        "2026-12-12T12:00:00Z",
        "--limit",
        "100",
        "--offset",
        "0",
    ]
    assert calls[1] == [
        "journal",
        "list",
        "--json",
        "--since",
        "2026-12-12T12:00:00Z",
        "--limit",
        "100",
        "--offset",
        "100",
    ]
    # Incident past row 100 MUST be preserved.
    incidents = [e for e in entries if e["type"] == "incident"]
    assert [e["id"] for e in incidents] == [116]
