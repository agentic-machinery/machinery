"""Tests for GET /api/journal and the /journal dashboard page (JOURNAL-1124)."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import journal_router, runtime_router
from lu_machinery.api.config import MonitorProjects
from lu_machinery.api.route_contracts import contract_for_page, contract_for_route
from lu_machinery.orchestration.fleet_repos import FleetRepo, MonitorProject

_FIXTURE_REPOS = {
    "public": FleetRepo("public", "fixture/public", "learn-ukrainian", "public-monorepo", default=True),
    "machinery": FleetRepo("machinery", "fixture/machinery", "machinery", "public-machinery", visibility="public"),
    "infra-private": FleetRepo(
        "infra-private",
        "fixture/infra-private",
        "learn-ukrainian-infra-private",
        "private-infra",
        visibility="private",
    ),
}


def _sample_entry(
    entry_id: int,
    *,
    occurred_at: str = "2026-11-24T12:00:00Z",
    recorded_at: str = "2026-11-24T12:00:05Z",
    project: str = "machinery",
    entry_type: str = "landed",
    headline: str = "Shipped project journal API",
    body: str = "Added GET /api/journal and /journal page.\nPlain text only.",
    links: list[dict[str, str]] | None = None,
    author_seat: str = "claude-cto",
    source_key: str | None = None,
    source_item_id: str | None = None,
    corrects_id: int | None = None,
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "occurred_at": occurred_at,
        "recorded_at": recorded_at,
        "project": project,
        "type": entry_type,
        "headline": headline,
        "body": body,
        "links": links if links is not None else [{"label": "PR #1", "url": "https://github.com/fixture/machinery/pull/1"}],
        "author_seat": author_seat,
        "source_key": source_key,
        "source_item_id": source_item_id,
        "corrects_id": corrects_id,
    }


def _make_fake_cli(
    tmp_path: Path,
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    argv_log: Path | None = None,
    name: str = "fake-lu-driver-state",
) -> Path:
    """Create a test-owned executable fake driver-state CLI (Design Charter Rule 2)."""
    script = tmp_path / name
    log_snippet = (
        f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        if argv_log is not None
        else ""
    )
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"{log_snippet}"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({returncode})\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _build_client(*, client: tuple[str, int] = ("127.0.0.1", 50000), base_url: str = "http://127.0.0.1:8765") -> TestClient:
    app = FastAPI()
    app.include_router(journal_router.router, prefix="/api/journal")
    return TestClient(app, base_url=base_url, client=client)


def test_monitor_journal_selects_display_key_and_keeps_a_filtered_page_navigable(tmp_path, monkeypatch):
    """Hidden and private entries must never reappear through the picker, paging or raw query key."""
    from lu_machinery.api.monitor_context import fixture_context

    monitor = MonitorProjects(
        {"machinery": MonitorProject("nv", "North View", "#316abc", ("journal",), 0)},
        frozenset({"public"}), frozenset({"fixture/public"}), {"machinery": "fixture/machinery"}, {},
    )
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    monkeypatch.setattr(journal_router, "monitor_projects", lambda: monitor)
    confirmed = {("machinery", "fixture/machinery")}
    monkeypatch.setattr(journal_router, "confirmed_public_by_key", lambda _: frozenset(confirmed))
    argv = tmp_path / "argv.json"
    payload = {"schema": "journal.v1", "total": 7, "latest_id": 7, "entries": [
        _sample_entry(7, project="infra-private", headline="Private fixture entry"),
        _sample_entry(6, project="public", headline="Hidden fixture entry"),
        _sample_entry(5, project="machinery", headline="North View shipped"),
    ]}
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(payload), argv_log=argv)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client() as client:
        client.app.state.ctx = fixture_context(tmp_path)
        response = client.get("/api/journal?view=monitor&limit=3")
        body = response.json()
        assert body["total"] is None and body["coverage_partial"]
        assert body["next_offset"] == 3 and body["latest_id"] == 5
        assert [(row["project"], row["project_key"]) for row in body["entries"]] == [("nv", "nv")]
        assert [(row["key"], row["label"]) for row in body["projects"]] == [("nv", "North View"), ("fleet", "Fleet")]
        for text in ("Private fixture entry", "Hidden fixture entry", "learn-ukrainian", "infra-private"):
            assert text not in response.text
        assert client.get("/api/journal?view=monitor&project=public").status_code == 422
        assert client.get("/api/journal?view=monitor&project=nv").status_code == 200
        args = json.loads(argv.read_text(encoding="utf-8"))
        assert args[args.index("--project") + 1] == "machinery"

        default = client.get("/api/journal?limit=3").json()
        assert default["total"] == 7
        assert [row["project"] for row in default["entries"]] == ["infra-private", "public", "machinery"]
        assert "monitor" not in default

        # A fresh-looking cached Journal page must not survive the loss of public authority.
        confirmed.clear()
        confirmed.add(("machinery", "fixture/former-slug"))
        recently_private = client.get("/api/journal?view=monitor&limit=3").json()
        assert recently_private["entries"] == []
        assert [row["key"] for row in recently_private["projects"]] == ["fleet"]
        assert client.get("/api/journal?view=monitor&project=nv").status_code == 422
        # A selector refusal has no active slug, even beside prior positive visibility evidence.
        confirmed.add(("machinery", "fixture/machinery"))
        monitor.active_slugs.clear()
        assert client.get("/api/journal?view=monitor&project=nv").status_code == 422


def test_journal_route_and_page_contracts_registered() -> None:
    """Defect class: /api/journal or /journal missing from machine-readable route/page contracts."""
    route = contract_for_route("/api/journal", "http")
    assert route is not None
    assert route.pattern == "/api/journal"
    assert route.match == "exact"
    assert route.mutates is False
    assert route.response_schema_version == "journal.v1"

    page = contract_for_page("journal.html")
    assert page is not None
    assert page.url == "/journal"
    assert page.nav_label == "Journal"


def test_journal_available_with_entries_and_ordering_and_paging_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: CLI args dropped, ordering altered, or response envelope missing fields."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    argv_log = tmp_path / "argv.json"
    entries = [
        _sample_entry(
            42,
            occurred_at="2026-11-24T12:10:00Z",
            project="machinery",
            entry_type="decision",
            headline="Freeze journal.v1 contract",
            source_item_id="C-500",
        ),
        _sample_entry(
            41,
            occurred_at="2026-11-24T11:00:00Z",
            project="infra-private",
            entry_type="correction",
            headline="Clarify retention",
            corrects_id=39,
        ),
    ]
    cli_payload = {
        "schema": "journal.v1",
        "total": 5,
        "latest_id": 42,
        "entries": entries,
    }
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(cli_payload), argv_log=argv_log)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    since_utc = datetime.now(UTC).replace(hour=22, minute=0, second=0, microsecond=0) - timedelta(days=4)
    since_plus_two = since_utc.astimezone(timezone(timedelta(hours=2))).isoformat()
    since_z = since_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    with _build_client() as client:
        response = client.get(
            "/api/journal",
            params={
                "project": "machinery",
                "type": "decision",
                "since": since_plus_two,
                "after_id": "10",
                "limit": "2",
                "offset": "1",
            },
            headers={"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin"},
        )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-snapshot-state"] == "fresh"
    body = response.json()
    assert body["response_schema_version"] == "journal.v1"
    assert body["availability"] == "available"
    assert body["total"] == 5
    assert body["latest_id"] == 42
    assert body["limit"] == 2
    assert body["offset"] == 1
    assert body["next_offset"] == 3
    assert body["filters"] == {
        "project": "machinery",
        "type": "decision",
        "since": since_z,
        "after_id": 10,
    }
    assert body["projects"] == [
        {"key": "fleet", "label": "Fleet", "private": False},
        {"key": "public", "label": "learn-ukrainian", "private": False},
        {"key": "machinery", "label": "machinery", "private": False},
        {"key": "infra-private", "label": "learn-ukrainian-infra-private", "private": True},
    ]
    # Ordering preserved from CLI pass-through.
    assert [row["id"] for row in body["entries"]] == [42, 41]
    assert body["entries"][0]["source_item_id"] == "C-500"
    assert body["entries"][1]["corrects_id"] == 39

    recorded_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert recorded_argv == [
        "journal",
        "list",
        "--json",
        "--limit",
        "2",
        "--offset",
        "1",
        "--project",
        "machinery",
        "--type",
        "decision",
        "--since",
        since_z,
        "--after-id",
        "10",
    ]


def test_journal_empty_available_and_since_all_omits_since_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: empty available result misclassified as unavailable or since=all passes --since."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    argv_log = tmp_path / "argv.json"
    cli_payload = {"schema": "journal.v1", "total": 0, "latest_id": None, "entries": []}
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(cli_payload), argv_log=argv_log)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client() as client:
        response = client.get("/api/journal", params={"since": "all"})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["availability"] == "available"
    assert body["total"] == 0
    assert body["latest_id"] is None
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert body["next_offset"] is None
    assert body["filters"] == {"project": None, "type": None, "since": "all", "after_id": None}
    assert body["entries"] == []

    recorded_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--since" not in recorded_argv
    assert recorded_argv == ["journal", "list", "--json", "--limit", "50", "--offset", "0"]


@pytest.mark.parametrize(
    "env_mode",
    ["unset", "empty", "missing_file", "non_executable", "exit_1"],
)
def test_journal_cli_unavailable_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_mode: str
) -> None:
    """Defect class: missing/unconfigured/broken CLI reported as empty success instead of cli_unavailable."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    if env_mode == "unset":
        monkeypatch.delenv("LU_DRIVER_STATE_CLI", raising=False)
    elif env_mode == "empty":
        monkeypatch.setenv("LU_DRIVER_STATE_CLI", "")
    elif env_mode == "missing_file":
        monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(tmp_path / "does-not-exist"))
    elif env_mode == "non_executable":
        non_exec = tmp_path / "not-exec"
        non_exec.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        non_exec.chmod(0o600)
        monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(non_exec))
    elif env_mode == "exit_1":
        cli = _make_fake_cli(tmp_path, stderr="boom", returncode=1)
        monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client() as client:
        response = client.get("/api/journal")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-snapshot-state"] == "unavailable"
    body = response.json()
    assert body["response_schema_version"] == "journal.v1"
    assert body["availability"] == "cli_unavailable"
    assert body["total"] is None
    assert body["latest_id"] is None
    assert body["next_offset"] is None
    assert body["entries"] == []


def test_journal_db_unavailable_exit_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: CLI exit 3 (database unavailable) not mapped to db_unavailable with total=null."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    cli = _make_fake_cli(tmp_path, stderr="postgres connection refused", returncode=3)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client() as client:
        response = client.get("/api/journal")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-snapshot-state"] == "unavailable"
    body = response.json()
    assert body["availability"] == "db_unavailable"
    assert body["total"] is None
    assert body["latest_id"] is None
    assert body["next_offset"] is None
    assert body["entries"] == []


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "",
        "not json at all",
        json.dumps({"schema": "journal.v1", "total": 0, "latest_id": None, "entries": []})
        + "\n"
        + json.dumps({"schema": "journal.v1", "total": 0, "latest_id": None, "entries": []}),
        json.dumps({"schema": "journal.v1", "total": 0, "latest_id": None, "entries": []}) + "{}",
        json.dumps({"schema": "journal.v2", "total": 0, "latest_id": None, "entries": []}),
        json.dumps([1, 2, 3]),
        json.dumps({"schema": "journal.v1", "total": True, "latest_id": None, "entries": []}),
        json.dumps({"schema": "journal.v1", "total": -1, "latest_id": None, "entries": []}),
        json.dumps({"schema": "journal.v1", "total": 0, "latest_id": None, "entries": [_sample_entry(1)]}),
        json.dumps({"schema": "journal.v1", "total": 1, "latest_id": None, "entries": [_sample_entry(1)]}),
        json.dumps(
            {
                "schema": "journal.v1",
                "total": 1,
                "latest_id": 1,
                "entries": [_sample_entry(1, entry_type="unknown-type")],
            }
        ),
        json.dumps(
            {
                "schema": "journal.v1",
                "total": 1,
                "latest_id": 1,
                "entries": [_sample_entry(1, links=[{"label": "xss", "url": "javascript:alert(1)"}])],
            }
        ),
        '{"schema":"journal.v1","total":NaN,"latest_id":null,"entries":[]}',
        '{"schema":"journal.v1","total":1,"latest_id":1,"entries":[{"id":1,"occurred_at":"2026-11-24T12:00:00Z","recorded_at":"2026-11-24T12:00:05Z","project":"machinery","type":"note","headline":"ok","body":"bad \\ud800 surrogate","links":[],"author_seat":"claude-cto","source_key":null,"source_item_id":null,"corrects_id":null}]}',
        '{"schema":"journal.v1","total":1,"latest_id":1,"entries":[{"id":1,"occurred_at":"2026-11-24T12:00:00Z","recorded_at":"2026-11-24T12:00:05Z","project":"machinery","type":"note","headline":"bad \\udfff","body":"ok","links":[],"author_seat":"claude-cto","source_key":null,"source_item_id":null,"corrects_id":null}]}',
    ],
)
def test_journal_invalid_payload_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_stdout: str
) -> None:
    """Defect class: non-JSON, concatenated JSON docs, or wrong schema accepted instead of invalid_payload."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    cli = _make_fake_cli(tmp_path, stdout=bad_stdout, returncode=0)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client() as client:
        response = client.get("/api/journal")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-snapshot-state"] == "unavailable"
    body = response.json()
    assert body["availability"] == "invalid_payload"
    assert body["total"] is None
    assert body["latest_id"] is None
    assert body["next_offset"] is None
    assert body["entries"] == []


@pytest.mark.parametrize(
    "query_string",
    [
        "project=",
        "project=unknown-repo",
        "project=Fleet",
        "project=machinery&project=fleet",
        "type=",
        "type=merge",
        "type=LANDED",
        "type=note&type=decision",
        "since=",
        "since=90d",
        pytest.param(f"since={datetime.now(UTC).date().isoformat()}", id="since-date-only"),
        pytest.param(f"since={datetime.now(UTC).date().isoformat()}T12:00:00", id="since-naive-datetime"),
        "since=2026-02-30T12:00:00Z",
        "since=2026-11-24T12:00:00+25:00",
        "since=0001-01-01T00:00:00+01:00",
        "since=9999-12-31T23:59:59-01:00",
        "since=7d&since=24h",
        "after_id=",
        "after_id=-1",
        "after_id=abc",
        "after_id=1.5",
        "after_id=9999999999999999999999",
        "after_id=" + "9" * 4301,
        "limit=",
        "limit=0",
        "limit=-5",
        "limit=101",
        "limit=abc",
        "limit=" + "9" * 4301,
        "limit=10&limit=20",
        "offset=",
        "offset=-1",
        "offset=abc",
        "offset=3000000000",
        "offset=" + "9" * 4301,
    ],
)
def test_journal_invalid_params_return_422_no_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query_string: str
) -> None:
    """Defect class: invalid query parameters reach subprocess or return 200 instead of 422."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    monkeypatch.delenv("LU_DRIVER_STATE_CLI", raising=False)

    with _build_client() as client:
        response = client.get(f"/api/journal?{query_string}")

    assert response.status_code == 422, (query_string, response.text)
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("peer", "base_url", "headers"),
    [
        (("192.0.2.10", 50000), "http://127.0.0.1:8765", {}),
        (("testclient", 50000), "http://127.0.0.1:8765", {}),
        (("2001:db8::1", 50000), "http://127.0.0.1:8765", {}),
        (("127.0.0.1", 50000), "http://evil.example:8765", {}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Host": "127.0.0.1:99999"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Host": "bad host"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Host": "127.0.0.1:0"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Host": "[::1%lo]:8765"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://[::1%lo]:8765"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://[::1%25lo]:8765"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "https://evil.example"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "null"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": ""}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://localhost.evil.example"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://127.0.0.1:8765/path"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://127.0.0.1:8765?"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://127.0.0.1:8765#"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://user@localhost:8765"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "ftp://localhost:8765"}),
        (("127.0.0.1", 50000), "http://127.0.0.1:8765", {"Origin": "http://127.0.0.1:"}),
    ],
)
def test_journal_non_loopback_peer_or_origin_returns_403_no_store(
    monkeypatch: pytest.MonkeyPatch,
    peer: tuple[str, int],
    base_url: str,
    headers: dict[str, str],
) -> None:
    """Defect class: non-loopback peer, DNS-rebinding Host, or non-loopback Origin accesses journal."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    monkeypatch.delenv("LU_DRIVER_STATE_CLI", raising=False)

    with _build_client(client=peer, base_url=base_url) as client:
        # Even with an invalid param, access control must fail closed with 403 first.
        response = client.get("/api/journal?limit=999", headers=headers)

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"


def test_journal_missing_or_duplicate_host_or_origin_headers_return_403() -> None:
    """Defect class: missing/duplicate Host or Origin headers bypass loopback authority guard."""
    from starlette.requests import Request

    def make_request(headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "http",
                "path": "/api/journal",
                "query_string": b"",
                "headers": headers,
                "server": ("127.0.0.1", 8765),
                "client": ("127.0.0.1", 50000),
            }
        )

    assert journal_router.local_body_read_refusal_response is runtime_router.local_body_read_refusal_response
    assert runtime_router.local_body_read_access_refusal(make_request([])) == "invalid_host"
    assert (
        runtime_router.local_body_read_access_refusal(
            make_request([(b"host", b"127.0.0.1:8765"), (b"host", b"127.0.0.1:8765")])
        )
        == "invalid_host"
    )
    assert (
        runtime_router.local_body_read_access_refusal(
            make_request(
                [
                    (b"host", b"127.0.0.1:8765"),
                    (b"origin", b"http://127.0.0.1:8765"),
                    (b"origin", b"https://evil.example"),
                ]
            )
        )
        == "invalid_origin"
    )
    # Shared A2 guard enforces exact bound listener origin, Fetch Metadata, and no forwarding headers.
    assert (
        runtime_router.local_body_read_access_refusal(
            make_request([(b"host", b"127.0.0.1:8765"), (b"origin", b"http://localhost:8765")])
        )
        == "invalid_origin"
    )
    assert (
        runtime_router.local_body_read_access_refusal(
            make_request([(b"host", b"127.0.0.1:8765"), (b"sec-fetch-site", b"cross-site")])
        )
        == "cross_site_request"
    )
    assert (
        runtime_router.local_body_read_access_refusal(
            make_request([(b"host", b"127.0.0.1:8765"), (b"x-forwarded-for", b"127.0.0.1")])
        )
        == "forwarding_header_present"
    )
    assert (
        runtime_router.local_body_read_access_refusal(
            make_request(
                [
                    (b"host", b"127.0.0.1:8765"),
                    (b"origin", b"http://127.0.0.1:8765"),
                    (b"sec-fetch-site", b"same-origin"),
                ]
            )
        )
        is None
    )


def test_journal_loopback_ipv6_and_loopback_origins_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: valid loopback IPv6 peer or exact listener Origin falsely refused, or mismatched loopback Origin allowed."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    cli = _make_fake_cli(
        tmp_path,
        stdout=json.dumps({"schema": "journal.v1", "total": 0, "latest_id": None, "entries": []}),
    )
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client(client=("::1", 50000), base_url="http://[::1]:8765") as client:
        for headers in (
            {"Origin": "http://[::1]:8765", "Sec-Fetch-Site": "same-origin"},
            {"Sec-Fetch-Site": "none"},
            {},
        ):
            response = client.get("/api/journal", headers=headers)
            assert response.status_code == 200, headers
            assert response.headers["cache-control"] == "no-store"

        for mismatched_origin in ("http://127.0.0.1:8765", "http://localhost:8765"):
            refused = client.get("/api/journal", headers={"Origin": mismatched_origin})
            assert refused.status_code == 403, mismatched_origin
            assert refused.headers["cache-control"] == "no-store"
            assert refused.json() == {"detail": "Forbidden", "reason": "invalid_origin"}

        for extra_headers, expected_reason in (
            ({"Sec-Fetch-Site": "cross-site"}, "cross_site_request"),
            ({"Forwarded": "for=127.0.0.1"}, "forwarding_header_present"),
        ):
            refused = client.get("/api/journal", headers=extra_headers)
            assert refused.status_code == 403, extra_headers
            assert refused.headers["cache-control"] == "no-store"
            assert refused.json() == {"detail": "Forbidden", "reason": expected_reason}


def test_body_read_guard_accepts_loopback_alias_and_configured_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: the owner's page address (loopback alias or configured forwarded host) is refused."""
    from starlette.requests import Request

    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    cli_payload = {
        "schema": "journal.v1",
        "total": 1,
        "latest_id": 7,
        "entries": [_sample_entry(7, headline="Visible on owner address")],
    }
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(cli_payload))
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    # Default (unset or empty LU_MONITOR_ALLOWED_HOSTS): loopback aliases of the bound port pass.
    for env_value in (None, ""):
        if env_value is None:
            monkeypatch.delenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, raising=False)
        else:
            monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, env_value)
        with _build_client(client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8765") as client:
            for host in ("localhost:8765", "127.0.0.1:8765", "[::1]:8765"):
                for extra_headers in (
                    {"Host": host},
                    {"Host": host, "Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"},
                    {"Host": host, "Sec-Fetch-Site": "none"},
                ):
                    response = client.get("/api/journal", headers=extra_headers)
                    assert response.status_code == 200, (env_value, extra_headers, response.text)
                    assert response.headers["cache-control"] == "no-store"
                    assert response.json()["entries"][0]["id"] == 7

    # Port-80 loopback aliases omit :80 canonically.
    monkeypatch.delenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, raising=False)
    for host in (b"localhost", b"127.0.0.1", b"[::1]"):
        req = Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "http",
                "path": "/api/journal",
                "query_string": b"",
                "headers": [(b"host", host), (b"origin", b"http://" + host), (b"sec-fetch-site", b"same-origin")],
                "server": ("127.0.0.1", 80),
                "client": ("127.0.0.1", 50000),
            }
        )
        assert runtime_router.local_body_read_access_refusal(req) is None, host

    # Configured forwarded ports and custom hostnames via LU_MONITOR_ALLOWED_HOSTS pass with matching Origin.
    monkeypatch.setenv(
        runtime_router.MONITOR_ALLOWED_HOSTS_ENV,
        "localhost:18765, Monitor.Internal:8765, [fd00::1]:8765, portal.internal:80",
    )
    with _build_client(client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8765") as client:
        for host in ("localhost:18765", "monitor.internal:8765", "[fd00::1]:8765", "portal.internal"):
            response = client.get(
                "/api/journal",
                headers={"Host": host, "Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"},
            )
            assert response.status_code == 200, (host, response.text)
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["entries"][0]["id"] == 7


def test_body_read_guard_refuses_unlisted_host_and_mismatched_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: unlisted host, mismatched Origin, forwarding/cross-site bypass, or malformed allowlist config passes guard."""
    from starlette.requests import Request

    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    cli = _make_fake_cli(
        tmp_path,
        stdout=json.dumps({"schema": "journal.v1", "total": 1, "latest_id": 9, "entries": [_sample_entry(9)]}),
    )
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))
    monkeypatch.setenv(
        runtime_router.MONITOR_ALLOWED_HOSTS_ENV,
        "localhost:18765, monitor.internal:8765, portal.internal:80",
    )

    with _build_client(client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8765") as client:
        for bad_host in (
            "evil.example:8765",
            "localhost:8766",
            "127.0.0.1:18765",
            "portal.internal:80",
            "LOCALHOST:8765",
        ):
            resp = client.get("/api/journal", headers={"Host": bad_host})
            assert resp.status_code == 403, bad_host
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json() == {"detail": "Forbidden", "reason": "invalid_host"}

        for host, bad_origin in (
            ("localhost:8765", "http://127.0.0.1:8765"),
            ("localhost:18765", "http://localhost:8765"),
            ("localhost:18765", "https://localhost:18765"),
            ("monitor.internal:8765", "http://localhost:18765"),
            ("portal.internal", "http://portal.internal:80"),
        ):
            resp = client.get(
                "/api/journal",
                headers={"Host": host, "Origin": bad_origin, "Sec-Fetch-Site": "same-origin"},
            )
            assert resp.status_code == 403, (host, bad_origin)
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json() == {"detail": "Forbidden", "reason": "invalid_origin"}

        for extra_headers, expected_reason in (
            ({"Host": "localhost:18765", "X-Forwarded-Host": "localhost:18765"}, "forwarding_header_present"),
            ({"Host": "localhost:18765", "Forwarded": "for=127.0.0.1"}, "forwarding_header_present"),
            ({"Host": "localhost:18765", "Sec-Fetch-Site": "cross-site"}, "cross_site_request"),
            ({"Host": "monitor.internal:8765", "Sec-Fetch-Site": "same-site"}, "cross_site_request"),
        ):
            resp = client.get("/api/journal", headers=extra_headers)
            assert resp.status_code == 403, extra_headers
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json() == {"detail": "Forbidden", "reason": expected_reason}

    # Non-loopback peer and non-loopback listener remain refused even for a configured host.
    with _build_client(client=("198.51.100.7", 50000), base_url="http://127.0.0.1:8765") as remote_client:
        remote_resp = remote_client.get("/api/journal", headers={"Host": "monitor.internal:8765"})
        assert remote_resp.status_code == 403
        assert remote_resp.json() == {"detail": "Forbidden", "reason": "non_loopback_peer"}

    non_loopback_listener = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/api/journal",
            "query_string": b"",
            "headers": [(b"host", b"monitor.internal:8765")],
            "server": ("0.0.0.0", 8765),
            "client": ("127.0.0.1", 50000),
        }
    )
    assert runtime_router.local_body_read_access_refusal(non_loopback_listener) == "invalid_listener"

    # Malformed LU_MONITOR_ALLOWED_HOSTS fails closed with invalid_allowed_hosts_config.
    for bad_config in (
        "   ",
        ",",
        "localhost:18765,",
        "*",
        "*.example.com",
        "http://localhost:18765",
        "localhost:18765/path",
        "localhost:0",
        "localhost:65536",
        "localhost:08765",
        "localhost:",
        "::1",
        "[::1%lo]:8765",
        "127.0.0.999:8765",
        "127.1:8765",
        "0x7f000001:8765",
        "localhost:18765\nevil.example",
        "bad host:8765",
        "monitor.internal.:8765",
        "good.example:8765, *",
    ):
        monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, bad_config)
        with _build_client(client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8765") as client:
            resp = client.get("/api/journal", headers={"Host": "127.0.0.1:8765"})
            assert resp.status_code == 403, bad_config
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json() == {"detail": "Forbidden", "reason": "invalid_allowed_hosts_config"}


def test_journal_page_renders_plain_text_markers_and_unavailable_states() -> None:
    """Defect class: journal.html renders HTML from body, auto-moves last-seen, or shows 'no entries' when down."""
    dashboards = Path(journal_router.__file__).with_name("dashboards")
    page = (dashboards / "journal.html").read_text(encoding="utf-8")
    marker = '<script src="/machinery.js"></script>'
    after = page.split(marker, 1)[1]
    script = after.split("<script>", 1)[1].split("bindJournalControls();", 1)[0]

    payload = {
        "response_schema_version": "journal.v1",
        "availability": "available",
        "observed_at": "2026-11-24T12:30:00Z",
        "total": 3,
        "latest_id": 12,
        "limit": 50,
        "offset": 0,
        "next_offset": None,
        "filters": {"project": None, "type": None, "since": "7d", "after_id": None},
        "projects": [
            {"key": "fleet", "label": "Fleet", "private": False},
            {"key": "machinery", "label": "machinery", "private": False},
            {"key": "infra-private", "label": "learn-ukrainian-infra-private", "private": True},
        ],
        "entries": [
            _sample_entry(
                12,
                occurred_at="2026-11-24T12:20:00Z",
                project="machinery",
                entry_type="decision",
                headline="Adopt <script>alert(1)</script> headline",
                body="Line 1 <b>not html</b>\nLine 2 <img src=x onerror=alert(1)>",
                links=[
                    {"label": "Safe PR", "url": "https://github.com/fixture/machinery/pull/9"},
                    {"label": "Bad link", "url": "javascript:alert(1)"},
                ],
                author_seat="claude-cto",
            ),
            _sample_entry(
                11,
                occurred_at="2026-11-24T11:30:00Z",
                project="infra-private",
                entry_type="incident",
                headline="Pool quota paused",
                body="Paused Codex b until reset.",
                links=[],
                author_seat="claude-cto",
            ),
            _sample_entry(
                10,
                occurred_at="2026-11-24T09:00:00Z",
                project="fleet",
                entry_type="landed",
                headline="Previous cycle work",
                body="Earlier entry below divider.",
                links=[],
                author_seat="claude-cto",
            ),
        ],
    }

    node_code = (
        "const assert = require('node:assert/strict');\n"
        "const store = new Map();\n"
        "global.localStorage = {\n"
        "  getItem: k => store.has(k) ? store.get(k) : null,\n"
        "  setItem: (k, v) => { store.set(k, String(v)); },\n"
        "  removeItem: k => { store.delete(k); },\n"
        "};\n"
        "global.location = {search: '', pathname: '/journal'};\n"
        "global.document = {getElementById: () => null};\n"
        f"global.Machinery = require({json.dumps(str(dashboards / 'machinery.js'))});\n"
        + script
        + f"\nconst payload = {json.dumps(payload)};\n"
        r"""
// First visit: no last-seen key -> no divider, no is-new highlight, no "N new" chip.
const firstHtml = renderJournal(payload);
assert.doesNotMatch(firstHtml, /journal-divider/);
assert.doesNotMatch(firstHtml, /is-new/);
assert.doesNotMatch(renderChips({journal: payload}), /new/);
// Plain text body and escaped headline; unsafe javascript: link never rendered as <a>.
assert.match(firstHtml, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
assert.match(firstHtml, /&lt;b&gt;not html&lt;\/b&gt;/);
assert.doesNotMatch(firstHtml, /<script>alert/);
assert.doesNotMatch(firstHtml, /javascript:alert/);
assert.match(firstHtml, /href="https:\/\/github\.com\/fixture\/machinery\/pull\/9"/);
// Auto-refresh (re-rendering) never writes localStorage.
assert.equal(localStorage.getItem('machinery-journal-last-seen-id'), null);

// Seeded returning visit: lastSeenId = 10 -> 12 and 11 are new above Earlier divider; chip says "2 new".
localStorage.setItem('machinery-journal-last-seen-id', '10');
const returningHtml = renderJournal(payload);
assert.match(returningHtml, /data-entry-id="12"[\s\S]*journal-divider[\s\S]*Earlier[\s\S]*data-entry-id="10"/);
assert.equal((returningHtml.match(/class="journal-entry is-new"/g) || []).length, 2);
const returningChips = renderChips({journal: payload});
assert.match(returningChips, /<b>2<\/b> new/);
// Re-rendering still never moves localStorage.
assert.equal(localStorage.getItem('machinery-journal-last-seen-id'), '10');

// Mark caught up moves localStorage to 12 and clears markers & chip.
writeLastSeenId(highestEntryId(payload));
assert.equal(localStorage.getItem('machinery-journal-last-seen-id'), '12');
const caughtUpHtml = renderJournal(payload);
assert.doesNotMatch(caughtUpHtml, /journal-divider/);
assert.doesNotMatch(caughtUpHtml, /is-new/);
assert.doesNotMatch(renderChips({journal: payload}), /new/);

// Unavailable states show clear messages, never "No journal entries".
for (const state of ['cli_unavailable', 'db_unavailable', 'invalid_payload']) {
  const downHtml = renderJournal({...payload, availability: state, total: null, latest_id: null, entries: []});
  assert.match(downHtml, /Journal unavailable:/);
  assert.doesNotMatch(downHtml, /No journal entries/i);
}

// F2 regression: (a) filter change during an in-flight refresh aborts/supersedes the stale fetch;
// (b) Clear filters / same-URL reload during an in-flight fetch keeps it alive without erroring.
(async () => {
  const calls = [];
  let releaseSameUrl;
  global.fetch = (url, opts) => {
    calls.push(url);
    if (calls.length === 1) {
      return new Promise((resolve, reject) => {
        if (opts && opts.signal) {
          opts.signal.addEventListener('abort', () => reject(new Error('aborted')));
        }
      });
    }
    if (calls.length === 2) {
      return Promise.resolve({
        ok: true,
        status: 200,
        text: async () => JSON.stringify({...payload, filters: {project: null, type: 'decision', since: '7d', after_id: null}}),
        headers: {get: () => null},
      });
    }
    return new Promise((resolve, reject) => {
      if (opts && opts.signal) {
        opts.signal.addEventListener('abort', () => reject(new Error('aborted')));
      }
      releaseSameUrl = () => resolve({
        ok: true,
        status: 200,
        text: async () => JSON.stringify(payload),
        headers: {get: () => null},
      });
    });
  };
  global.location = {search: '', pathname: '/journal'};
  const firstLoad = runner.loadPanel(PANELS[0]);
  assert.deepEqual(calls, ['/api/journal?view=monitor']);
  assert.equal(activeRequestUrl, '/api/journal?view=monitor');
  // (a) Changing URL during in-flight fetch aborts and supersedes.
  global.location.search = '?type=decision';
  reloadForCurrentUrl();
  await firstLoad;
  assert.deepEqual(calls, ['/api/journal?view=monitor', '/api/journal?type=decision&view=monitor']);
  assert.equal(PANELS[0].ok, true);
  assert.equal(PANELS[0].readings[0].url, '/api/journal?type=decision&view=monitor');
  assert.equal(runner.latest.journal.filters.type, 'decision');

  // (b) Same-URL reload (e.g. Clear filters while unfiltered load is pending) must NOT abort.
  global.location.search = '';
  const sameUrlLoad = runner.loadPanel(PANELS[0]);
  assert.equal(calls.length, 3);
  assert.equal(activeRequestUrl, '/api/journal?view=monitor');
  reloadForCurrentUrl();
  assert.equal(activeController.signal.aborted, false);
  releaseSameUrl();
  await sameUrlLoad;
  assert.equal(PANELS[0].ok, true);
  assert.equal(calls.length, 3);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )
    subprocess.run(["node", "-e", node_code], check=True, timeout=15)


def _owner_waits_client(
    *, client: tuple[str, int] = ("127.0.0.1", 50000), base_url: str = "http://127.0.0.1:8765"
) -> TestClient:
    app = FastAPI()
    app.include_router(journal_router.owner_waits_router, prefix="/api/state/owner-waits/v1")
    return TestClient(app, base_url=base_url, client=client)


def _owner_wait_row(item_id: str, lane: str, since: str, blocks: list[str], **extra: Any) -> dict[str, Any]:
    return {"id": item_id, "lane": lane, "what": f"Decide {item_id}", "since": since, "blocks": blocks, "resolved_at": None, **extra}


def test_owner_waits_projection_withholds_private_refs_and_unlisted_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: public leakage - private-repo refs, status reasons or other unlisted CLI fields reach the feed."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    argv_log = tmp_path / "argv.json"
    payload = {
        "schema": "owner_wait.v1",
        "as_of": "2026-11-30T12:00:00Z",
        "items": [
            _owner_wait_row(
                "C-0010",
                "infra",
                "2026-11-30T09:00:00+00:00",
                ["infra-private#7", "unknown-repo#3", "machinery#1753", "C-0002"],
                reason="owner said ship it",
                statement_history=["private words"],
                source_ref="private-subject",
                owner="claude-cto",
            ),
            _owner_wait_row("C-0009", "curriculum", "2026-11-29T08:00:00Z", []),
        ],
        "reason": "top-level extra",
    }
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(payload), argv_log=argv_log)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _owner_waits_client() as client:
        response = client.get("/api/state/owner-waits/v1")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(argv_log.read_text(encoding="utf-8")) == ["owner-wait", "list", "--json"]
    body = response.json()
    assert set(body) == {"response_schema_version", "availability", "observed_at", "as_of", "total", "items"}
    assert body["availability"] == "available"
    assert body["total"] == 2
    # Every lane is kept, oldest first, whatever order the CLI used.
    assert [(row["id"], row["lane"]) for row in body["items"]] == [("C-0009", "curriculum"), ("C-0010", "infra")]
    newest = body["items"][1]
    assert set(newest) == {"id", "lane", "what", "since", "blocks", "links", "resolved_at"}
    assert newest["links"] == []
    assert newest["since"] == "2026-11-30T09:00:00Z"
    assert newest["blocks"] == {
        "items": ["C-0002"],
        "public": [{"repo": "machinery", "number": 1753, "url": "https://github.com/fixture/machinery/issues/1753"}],
        "private_count": 2,
    }
    assert "infra-private" not in response.text and "owner said" not in response.text
    assert "private words" not in response.text and "private-subject" not in response.text
    assert "top-level extra" not in response.text


def test_monitor_owner_waits_carry_only_confirmed_refs_and_keep_global_waits(tmp_path, monkeypatch):
    """A lane or historic repository spelling must not turn a global wait into project evidence."""
    from lu_machinery.api.monitor_context import fixture_context

    monitor = MonitorProjects(
        {"machinery": MonitorProject("mc", "Tooling", "#316abc", ("owner_waits",), 0)},
        frozenset({"public"}), frozenset({"fixture/public"}), {"machinery": "transfer-target/machinery"}, {},
    )
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    monkeypatch.setattr(journal_router, "monitor_projects", lambda: monitor)
    monkeypatch.setattr(journal_router, "confirmed_public_by_key",
                        lambda _: frozenset({("machinery", "transfer-target/machinery"), ("public", "fixture/public")}))
    payload = {
        "schema": "owner_wait.v1", "as_of": "2026-11-30T12:00:00Z",
        "items": [
            _owner_wait_row("C-0001", "machinery", "2026-11-30T08:18:00Z", []),
            {**_owner_wait_row("C-0002", "public", "2026-11-30T08:19:00Z", ["public#2"]),
             "what": "Hidden project title"},
            _owner_wait_row("C-0003", "infra", "2026-11-30T08:20:00Z", ["machinery#3"]),
        ],
    }
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(payload))
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))
    with _owner_waits_client() as client:
        client.app.state.ctx = fixture_context(tmp_path)
        url = "/api/state/owner-waits/v1"
        monitor_response = client.get(url + "?view=monitor")
        default = client.get(url).json()
    result = monitor_response.json()
    assert result["total"] == default["total"] == 3
    global_wait, hidden_wait, linked_wait = result["items"]
    assert global_wait["blocks"]["public"] == []
    assert hidden_wait["blocks"]["withheld_count"] == 1
    assert hidden_wait["lane"] == "Withheld" and hidden_wait["what"] == "Details withheld"
    assert "Hidden project title" not in monitor_response.text and "fixture/public" not in monitor_response.text
    assert linked_wait["blocks"]["public"][0]["project_key"] == "mc"
    assert linked_wait["blocks"]["public"][0]["url"] == "https://github.com/transfer-target/machinery/issues/3"
    assert default["items"][2]["blocks"]["public"][0]["url"] == "https://github.com/fixture/machinery/issues/3"
    assert result["covered_project_keys"] == ["mc"]


def test_owner_waits_outage_or_refusal_is_never_an_empty_feed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: false empty on outage - a failed, refused or malformed read looks like nothing is waiting."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    good = {"schema": "owner_wait.v1", "as_of": "2026-11-30T12:00:00Z", "items": []}
    bad_row = _owner_wait_row("C-0001", "infra", "2026-11-30T09:00:00Z", ["../etc#1"])
    cases = {
        "db_unavailable": _make_fake_cli(tmp_path, returncode=3, name="db-down"),
        "cli_unavailable": _make_fake_cli(tmp_path, returncode=2, name="old-cli"),
        "invalid_payload": _make_fake_cli(tmp_path, stdout=json.dumps({**good, "items": [bad_row]}), name="bad-row"),
    }
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(_make_fake_cli(tmp_path, stdout=json.dumps(good), name="empty")))
    with _owner_waits_client() as client:
        body = client.get("/api/state/owner-waits/v1").json()
        assert (body["availability"], body["total"], body["items"]) == ("available", 0, [])
        for expected, cli in cases.items():
            monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))
            body = client.get("/api/state/owner-waits/v1").json()
            assert (body["availability"], body["total"], body["items"]) == (expected, None, [])

    with _owner_waits_client(client=("203.0.113.9", 50000)) as client:
        refused = client.get("/api/state/owner-waits/v1")
    assert refused.status_code == 403
    assert refused.headers["cache-control"] == "no-store"
    assert "items" not in refused.json()


def test_owner_waits_api_exposes_validated_links_and_redacts_hidden_or_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: Monitor API drops valid owner-wait links, leaks hidden-project links, or accepts unsafe schemes."""
    from lu_machinery.api.monitor_context import fixture_context

    monitor = MonitorProjects(
        {"machinery": MonitorProject("mc", "Tooling", "#316abc", ("owner_waits",), 0)},
        frozenset({"public"}),
        frozenset({"fixture/public"}),
        {"machinery": "fixture/machinery"},
        {},
    )
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    monkeypatch.setattr(journal_router, "monitor_projects", lambda: monitor)
    monkeypatch.setattr(
        journal_router,
        "confirmed_public_by_key",
        lambda _: frozenset({("machinery", "fixture/machinery"), ("public", "fixture/public")}),
    )

    payload = {
        "schema": "owner_wait.v1",
        "as_of": "2026-12-18T12:00:00Z",
        "items": [
            _owner_wait_row(
                "C-0001",
                "machinery",
                "2026-12-18T11:00:00Z",
                ["machinery#2939"],
                links=[
                    {"label": "PR #2939", "url": "https://github.com/fixture/machinery/pull/2939"},
                    {"label": "Projects", "url": "/projects"},
                    {"label": "Report", "url": "/files/reports/My%20Report.html"},
                    {"label": "Hidden leak", "url": "https://github.com/fixture/public/pull/9"},
                ],
            ),
            _owner_wait_row(
                "C-0002",
                "public",
                "2026-12-18T11:05:00Z",
                ["public#2"],
                links=[{"label": "Hidden page", "url": "https://example.test/secret"}],
            ),
        ],
    }
    cli = _make_fake_cli(tmp_path, stdout=json.dumps(payload), name="links-ok")
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _owner_waits_client() as client:
        client.app.state.ctx = fixture_context(tmp_path)
        default_resp = client.get("/api/state/owner-waits/v1")
        monitor_resp = client.get("/api/state/owner-waits/v1?view=monitor")

    assert default_resp.status_code == 200
    assert default_resp.json()["items"][0]["links"] == [
        {"label": "PR #2939", "url": "https://github.com/fixture/machinery/pull/2939"},
        {"label": "Projects", "url": "/projects"},
        {"label": "Report", "url": "/files/reports/My%20Report.html"},
        {"label": "Hidden leak", "url": "https://github.com/fixture/public/pull/9"},
    ]
    assert monitor_resp.status_code == 200
    mon_items = monitor_resp.json()["items"]
    # Hidden-repo GitHub link is filtered; withheld item redacts all links.
    assert mon_items[0]["links"] == [
        {"label": "PR #2939", "url": "https://github.com/fixture/machinery/pull/2939"},
        {"label": "Projects", "url": "/projects"},
        {"label": "Report", "url": "/files/reports/My%20Report.html"},
    ]
    assert mon_items[1]["lane"] == "Withheld"
    assert mon_items[1]["links"] == []
    assert "fixture/public" not in monitor_resp.text and "example.test/secret" not in monitor_resp.text

    # Any unsafe link scheme or host path fails the read closed as invalid_payload.
    for idx, bad_url in enumerate((
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "//evil.example/x",
        "/../etc/passwd",
        "/home/ops/secret",
        "https://alice@example.test/x",
    )):
        bad_payload = {
            "schema": "owner_wait.v1",
            "as_of": "2026-12-18T12:00:00Z",
            "items": [
                _owner_wait_row(
                    "C-0001", "infra", "2026-12-18T11:00:00Z", [],
                    links=[{"label": "Bad", "url": bad_url}],
                )
            ],
        }
        bad_cli = _make_fake_cli(tmp_path, stdout=json.dumps(bad_payload), name=f"bad-link-{idx}")
        monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(bad_cli))
        with _owner_waits_client() as client:
            body = client.get("/api/state/owner-waits/v1").json()
        assert (body["availability"], body["total"], body["items"]) == ("invalid_payload", None, [])


def test_owner_waits_dashboard_renders_clickable_links_via_dom_without_xss() -> None:
    """Defect class: XSS injection through owner-wait links/labels, missing clickable DOM nodes/rel attributes, or one bad link hiding all asks."""
    import re

    dashboards = Path(journal_router.__file__).with_name("dashboards")
    css = (dashboards / "machinery.css").read_text(encoding="utf-8")
    assert ".owner-wait-link" in css
    # F4: Assert 44 px phone touch target specifically on .owner-wait-link inside the <=640px media block.
    assert re.search(
        r"@media\s*\(max-width:\s*640px\)\s*\{[\s\S]*?\.owner-wait-link\s*\{[^}]*min-height:\s*44px",
        css,
    )

    node_code = (
        "const assert = require('node:assert/strict');\n"
        f"const M = require({json.dumps(str(dashboards / 'machinery.js'))});\n"
        r"""
// Minimal DOM-tree stub that forbids assigning innerHTML on lead/list once mounted,
// proving owner-wait content and links are constructed strictly via DOM nodes.
class TextNode {
  constructor(text) { this.nodeType = 3; this.textContent = String(text); }
}
class Element {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.id = '';
    this.className = '';
    this.attributes = {};
    this.dataset = {};
    this.children = [];
    this.hidden = false;
    this._text = '';
    this._forbidInnerHtml = false;
  }
  get textContent() {
    return this.children.length ? this.children.map(c => c.textContent).join('') : this._text;
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v);
  }
  set innerHTML(v) {
    if (this._forbidInnerHtml) throw new Error(`Unsafe innerHTML assignment on ${this.className || this.tagName}`);
    this._rawInnerHtml = String(v);
  }
  get innerHTML() { return this._rawInnerHtml || ''; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return Object.hasOwn(this.attributes, k) ? this.attributes[k] : null; }
  appendChild(node) { this.children.push(node); return node; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ''; }
  contains() { return false; }
  hasAttribute(k) { return Object.hasOwn(this.attributes, k); }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      if (node.nodeType !== 1) return;
      if ((sel === 'a' && node.tagName === 'A')
        || (sel === 'a.owner-wait-link' && node.tagName === 'A' && node.className.split(/\s+/).includes('owner-wait-link'))
        || (sel === '[data-wait-since]' && Object.hasOwn(node.attributes, 'data-wait-since'))
        || (sel === 'li' && node.tagName === 'LI')) out.push(node);
      for (const ch of node.children) walk(ch);
    };
    walk(this);
    return out;
  }
}

const lead = new Element('div'); lead.className = 'owner-waits-lead'; lead._forbidInnerHtml = true;
const stateEl = new Element('p'); stateEl.className = 'owner-waits-state';
const ageEl = new Element('p'); ageEl.className = 'owner-waits-age';
const liveEl = new Element('p'); liveEl.setAttribute('role', 'status');
const summaryEl = new Element('summary');
const listEl = new Element('ol'); listEl._forbidInnerHtml = true;
const detailsEl = new Element('details'); detailsEl.id = 'owner-waits-list';
detailsEl.querySelector = sel => sel === 'summary' ? summaryEl : sel === 'ol' ? listEl : null;

let mountedSection = null;
const main = {
  firstChild: null,
  insertBefore(sec) { mountedSection = sec; },
};

globalThis.location = {hash: ''};
globalThis.document = {
  body: {hasAttribute: name => name === 'data-monitor-home'},
  querySelector: sel => sel === 'main' ? main : null,
  getElementById: () => null,
  createElement: tag => {
    const el = new Element(tag);
    if (tag === 'section') {
      el.querySelector = sel => ({
        '.owner-waits-lead': lead,
        '.owner-waits-state': stateEl,
        '.owner-waits-age': ageEl,
        '[role=status]': liveEl,
        'details': detailsEl,
        '.owner-waits-link': null,
      })[sel] ?? null;
      el.querySelectorAll = sel => [...lead.querySelectorAll(sel), ...listEl.querySelectorAll(sel)];
    }
    return el;
  },
  createTextNode: txt => new TextNode(txt),
};

const now = Date.parse('2026-12-18T12:00:00Z');
const item = {
  id: 'C-2939',
  lane: 'machinery',
  what: 'Review <script>alert(1)</script> PR #2939',
  since: '2026-12-18T11:30:00Z',
  blocks: {items: [], public: [{repo: 'machinery', number: 2939, url: 'https://github.com/agentic-machinery/machinery/issues/2939'}], private_count: 0},
  links: [
    {label: 'PR <b>#2939</b>', url: 'https://github.com/agentic-machinery/machinery/pull/2939'},
    {label: 'Projects page', url: '/projects'},
    {label: 'My Report', url: '/files/reports/My%20Report.html'},
  ],
  resolved_at: null,
};
const otherItem = {
  id: 'C-2940',
  lane: 'cto',
  what: 'Choose the release date',
  since: '2026-12-18T11:35:00Z',
  blocks: {items: [], public: [], private_count: 0},
  links: [],
  resolved_at: null,
};

// F1: Encoded spaces in Monitor-relative paths must be accepted across browser validation.
assert.deepEqual(M.safeOwnerWaitHref('/files/reports/My%20Report.html'), {
  href: '/files/reports/My%20Report.html', external: false,
});

// Reject unsafe schemes in safeOwnerWaitHref; an individual unrenderable link must NOT invalidate unrelated asks.
for (const bad of ['javascript:alert(1)', 'data:text/html,<h1>x</h1>', '//evil.test/x', '/home/ops/x', '/../etc/passwd']) {
  assert.equal(M.safeOwnerWaitHref(bad), null, `must reject ${bad}`);
  const mixedReading = {
    data: {
      response_schema_version: 'owner_waits.v1', availability: 'available',
      as_of: '2026-12-18T11:59:50Z', total: 2,
      items: [{...item, links: [{label: 'Bad', url: bad}, {label: 'Projects', url: '/projects'}]}, otherItem],
    },
    state: 'fresh', receivedAt: now, ageHeader: '0', boundHeader: '60',
    dateHeader: new Date(now).toUTCString(),
  };
  const parsedMixed = M.ownerWaitReading(mixedReading);
  assert.equal(parsedMixed.state, undefined);
  assert.equal(parsedMixed.items.length, 2);
}

// Structurally non-array links field still marks the reading invalid.
assert.equal(M.ownerWaitReading({
  data: {
    response_schema_version: 'owner_waits.v1', availability: 'available',
    as_of: '2026-12-18T11:59:50Z', total: 1,
    items: [{...item, links: 'not-an-array'}],
  },
  state: 'fresh', receivedAt: now, ageHeader: '0', boundHeader: '60',
  dateHeader: new Date(now).toUTCString(),
}).state, 'invalid');

// Direct DOM builder drops unsafe URLs even if passed directly.
const hostileNodes = M.buildOwnerWaitNodes({
  ...item,
  links: [
    {label: 'Evil JS', url: 'javascript:alert(1)'},
    {label: 'Safe', url: 'https://example.test/page'},
  ],
}, true, false);
const hostileWrap = new Element('div');
for (const n of hostileNodes) hostileWrap.appendChild(n);
const safeAnchors = hostileWrap.querySelectorAll('a.owner-wait-link');
assert.equal(safeAnchors.length, 1);
assert.equal(safeAnchors[0].getAttribute('href'), 'https://example.test/page');
assert.equal(safeAnchors[0].getAttribute('rel'), 'noopener noreferrer');
assert.equal(safeAnchors[0].getAttribute('target'), '_blank');

// Mount in external mode and feed a valid reading: lead + list must build DOM nodes with zero innerHTML.
const savedNow = Date.now;
const savedInterval = globalThis.setInterval;
Date.now = () => now;
globalThis.setInterval = () => 1;
try {
  M.mountOwnerWaits(async () => ({}), {external: true});
  M.updateOwnerWaitsFromBrief({
    data: {
      response_schema_version: 'owner_waits.v1', availability: 'available',
      as_of: '2026-12-18T11:59:50Z', total: 2,
      items: [{...item, links: [...item.links, {label: 'Dropped', url: 'javascript:alert(1)'}]}, otherItem],
    },
    state: 'fresh', receivedAt: now, ageHeader: '0', boundHeader: '60',
    dateHeader: new Date(now).toUTCString(),
  });

  const leadLinks = lead.querySelectorAll('a.owner-wait-link');
  assert.equal(leadLinks.length, 3);
  assert.equal(leadLinks[0].getAttribute('href'), 'https://github.com/agentic-machinery/machinery/pull/2939');
  assert.equal(leadLinks[0].getAttribute('rel'), 'noopener noreferrer');
  assert.equal(leadLinks[0].getAttribute('target'), '_blank');
  assert.equal(leadLinks[0].textContent, 'PR <b>#2939</b>');
  assert.equal(leadLinks[1].getAttribute('href'), '/projects');
  assert.equal(leadLinks[1].getAttribute('rel'), null);
  assert.equal(leadLinks[1].getAttribute('target'), null);
  assert.equal(leadLinks[2].getAttribute('href'), '/files/reports/My%20Report.html');

  const listLinks = listEl.querySelectorAll('a.owner-wait-link');
  assert.equal(listLinks.length, 3);
  assert.equal(listLinks[0].getAttribute('href'), 'https://github.com/agentic-machinery/machinery/pull/2939');
  assert.equal(listLinks[1].getAttribute('href'), '/projects');
  assert.equal(listLinks[2].getAttribute('href'), '/files/reports/My%20Report.html');
  assert.match(listEl.textContent, /Choose the release date/);

  // HTML string fallback also escapes hostile labels and includes rel="noopener noreferrer".
  const html = M.renderOwnerWait({
    ...item,
    links: [
      ...item.links,
      {label: 'Bad', url: 'javascript:alert(1)'},
    ],
  }, true);
  assert.doesNotMatch(html, /javascript:|<script>|<b>#2939/);
  assert.match(html, /rel="noopener noreferrer"/);
  assert.match(html, /PR &lt;b&gt;#2939&lt;\/b&gt;/);
  assert.match(html, /href="\/projects"/);
} finally {
  Date.now = savedNow;
  globalThis.setInterval = savedInterval;
}
"""
    )
    subprocess.run(["node", "-e", node_code], check=True, timeout=15)


def test_owner_waits_section_escapes_text_and_keeps_states_distinct() -> None:
    """Defect class: HTML injection or an incomplete, stale or invalid read masquerading as fresh."""
    dashboards = Path(journal_router.__file__).with_name("dashboards")
    item = {
        "id": "C-0003",
        "lane": "<i>infra</i>",
        "what": "Approve <img src=x onerror=alert(1)>",
        "since": "2026-11-30T08:18:00Z",
        "blocks": {
            "items": ["C-0002"],
            "public": [
                {"repo": "machinery", "number": 12, "url": "https://github.com/fixture/machinery/issues/12"},
                {"repo": "x", "number": 1, "url": "javascript:alert(1)"},
            ],
            "private_count": 2,
        },
        "resolved_at": None,
    }
    node_code = (
        "const assert = require('node:assert/strict');\n"
        f"const M = require({json.dumps(str(dashboards / 'machinery.js'))});\n"
        f"const item = {json.dumps(item)};\n"
        r"""
const now = Date.parse('2026-11-30T09:00:00Z');
const data = {response_schema_version: 'owner_waits.v1', availability: 'available',
  as_of: '2026-11-30T08:59:40Z', total: 1, items: [item]};
const makeReading = (overrides = {}) =>
  ({data, state: 'fresh', receivedAt: now, ageHeader: '2', boundHeader: '60',
    dateHeader: new Date(now).toUTCString(), ...overrides});
const sample = M.ownerWaitReading(makeReading());
assert.deepEqual(M.ownerWaitClocks(sample, now), {state: 'fresh', sourceAge: 20});
for (const offset of [-120_000, 120_000]) {
  const skew = M.ownerWaitReading(makeReading({receivedAt: now + offset}));
  assert.deepEqual(M.ownerWaitClocks(skew, now + offset), {state: 'fresh', sourceAge: 20});
  assert.equal(M.ownerWaitClocks(skew, now + offset + 41_000).state, 'source-stale');
}
const withinDateSecond = M.ownerWaitReading(makeReading({data: {...data, as_of: '2026-11-30T09:00:00.500Z'}}));
assert.deepEqual(M.ownerWaitClocks(withinDateSecond, now), {state: 'fresh', sourceAge: 0});
assert.equal(M.ownerWaitClocks(sample, now + 41_000).state, 'source-stale');
const cached = M.ownerWaitReading(makeReading({
  receivedAt: now + 41_000, dateHeader: new Date(now + 41_000).toUTCString(), ageHeader: '0',
}));
assert.deepEqual(M.ownerWaitClocks(cached, now + 41_000), {state: 'source-stale', sourceAge: 61});
const httpOld = M.ownerWaitReading(makeReading({ageHeader: '50'}));
assert.deepEqual(M.ownerWaitClocks(httpOld, now + 11_000), {state: 'snapshot-stale', sourceAge: 31});
const empty = M.ownerWaitReading(makeReading({data: {...data, total: 0, items: []}}));
assert.deepEqual(empty.items, []);
assert.equal(M.ownerWaitClocks(empty, now).state, 'fresh');
for (const malformed of [
  {...data, items: []},
  {...data, as_of: '2026-02-31T08:59:40Z'},
  {...data, as_of: '2026-11-30T09:00:06Z'},
  {...data, items: [{...item, since: '2026-11-30T08:59:41Z'}]},
  {...data, items: [{...item, resolved_at: data.as_of}]},
]) assert.equal(M.ownerWaitReading(makeReading({data: malformed})).state, 'invalid');
for (const dateHeader of [null, 'unavailable']) {
  assert.equal(M.ownerWaitReading(makeReading({dateHeader})).state, 'invalid');
}
for (const invalid of [{ageHeader: ''}, {boundHeader: '0'}, {state: null}]) {
  const sample = M.ownerWaitReading(makeReading(invalid));
  assert.equal(M.ownerWaitClocks(sample, now).state, 'invalid');
}
assert.equal(M.ownerWaitReading(makeReading({state: 'unavailable', data: null})).state, 'unavailable');
const html = M.renderOwnerWait(item, true);
assert.doesNotMatch(html, /<img|<i>|javascript:/);
assert.match(html, /Approve &lt;img src=x onerror=alert\(1\)&gt;/);
assert.match(html, /since 2026-11-30 08:18Z/);
assert.match(html, /Blocks<\/b> · C-0002, <a href="https:\/\/github\.com\/fixture\/machinery\/issues\/12">machinery#12<\/a>, x#1, 2 private/);
"""
    )
    subprocess.run(["node", "-e", node_code], check=True, timeout=15)


def test_owner_waits_accepts_cached_http_date_lag_without_understating_expiry_age() -> None:
    """Defect class: Uvicorn cached HTTP Date header lags as_of causing false invalid banner or understated expiry age."""
    dashboards = Path(journal_router.__file__).with_name("dashboards")
    node_code = (
        "const assert = require('node:assert/strict');\n"
        f"const M = require({json.dumps(str(dashboards / 'machinery.js'))});\n"
        r"""
const dateMs = Date.parse('2026-12-15T11:03:01Z');
const item = {
  id: 'C-11101', lane: 'cto', what: 'Choose an option',
  since: '2026-12-15T09:27:17Z', blocks: {items: [], public: [], private_count: 0}, resolved_at: null,
};
const make = (asOf, overrides = {}) => ({
  data: {response_schema_version: 'owner_waits.v1', availability: 'available', as_of: asOf, total: 1, items: [item]},
  state: 'fresh', receivedAt: dateMs, ageHeader: '0', boundHeader: '60',
  dateHeader: new Date(dateMs).toUTCString(), ...overrides,
});
// Observed live failure: Date 11:03:01, as_of 11:03:02.830 (+1.83 s). Must accept with non-negative age.
const lagged = M.ownerWaitReading(make('2026-12-15T11:03:02.830Z'));
assert.equal(lagged.state, undefined);
assert.deepEqual(M.ownerWaitClocks(lagged, dateMs), {state: 'fresh', sourceAge: 0});
// Age must never be understated near the 60 s expiry bound: at +58 s and +60 s elapsed it is source-stale.
assert.equal(M.ownerWaitClocks(lagged, dateMs + 58_000).state, 'source-stale');
assert.equal(M.ownerWaitClocks(lagged, dateMs + 60_000).state, 'source-stale');
assert.equal(M.ownerWaitClocks(lagged, dateMs + 60_000).sourceAge, 60);
// Near-expiry reading whose Date could have lagged up to the skew bound must not slip past expiry.
const nearExpiry = M.ownerWaitReading(make('2026-12-15T11:02:04Z'));
assert.equal(M.ownerWaitClocks(nearExpiry, dateMs).state, 'source-stale');
// Boundary at +5 s is accepted and expires once 60 s elapse; > 5 s in the future is refused.
const atEdge = M.ownerWaitReading(make('2026-12-15T11:03:06.000Z'));
assert.deepEqual(M.ownerWaitClocks(atEdge, dateMs), {state: 'fresh', sourceAge: 0});
assert.equal(M.ownerWaitClocks(atEdge, dateMs + 60_001).state, 'source-stale');
assert.equal(M.ownerWaitReading(make('2026-12-15T11:03:06.001Z')).state, 'invalid');
assert.equal(M.ownerWaitReading(make('2026-12-15T11:03:11.000Z')).state, 'invalid');
"""
    )
    subprocess.run(["node", "-e", node_code], check=True, timeout=15)


def test_owner_waits_and_journal_cache_available_responses_without_caching_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: repeated CLI subprocess spawn on warm owner-waits and journal reads, or caching unavailable errors / stale CLI swaps."""
    from lu_machinery.api import state_helpers

    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    clock = [5000.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: clock[0])
    journal_router._JOURNAL_HTTP_CACHE.clear()

    counter_file = tmp_path / "calls.txt"
    cli_path = tmp_path / "counting-cli"
    cli_path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        f"p = pathlib.Path({str(counter_file)!r})\n"
        "p.write_text((p.read_text() if p.exists() else '') + ' '.join(sys.argv[1:3]) + '\\n')\n"
        "if sys.argv[1:3] == ['owner-wait', 'list']:\n"
        "    print(json.dumps({'schema': 'owner_wait.v1', 'as_of': '2026-12-09T12:00:00Z', 'items': []}))\n"
        "else:\n"
        "    print(json.dumps({'schema': 'journal.v1', 'total': 0, 'latest_id': None, 'entries': []}))\n",
        encoding="utf-8",
    )
    cli_path.chmod(0o755)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli_path))

    with _owner_waits_client() as ow_client, _build_client() as j_client:
        r1 = ow_client.get("/api/state/owner-waits/v1")
        clock[0] += 4.0
        r2 = ow_client.get("/api/state/owner-waits/v1")
        assert r1.status_code == 200 and r2.status_code == 200
        assert float(r2.headers["x-snapshot-age-s"]) == pytest.approx(4.0)

        j1 = j_client.get("/api/journal")
        clock[0] += 3.0
        j2 = j_client.get("/api/journal")
        assert j1.status_code == 200 and j2.status_code == 200
        assert float(j2.headers["x-snapshot-age-s"]) == pytest.approx(3.0)

        assert counter_file.read_text().splitlines() == ["owner-wait list", "journal list"]

        # Advancing past TTL invalidates both routes.
        clock[0] += max(journal_router.OWNER_WAITS_HTTP_TTL_S, journal_router.JOURNAL_HTTP_TTL_S) + 1.0
        assert ow_client.get("/api/state/owner-waits/v1").status_code == 200
        assert j_client.get("/api/journal").status_code == 200
        assert len(counter_file.read_text().splitlines()) == 4

        # Failures must never be cached; switching to a failing CLI returns db_unavailable immediately.
        failing_cli = _make_fake_cli(tmp_path, returncode=3, name="failing-db")
        monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(failing_cli))
        assert ow_client.get("/api/state/owner-waits/v1").json()["availability"] == "db_unavailable"
        assert j_client.get("/api/journal").json()["availability"] == "db_unavailable"


def test_journal_api_excludes_compact_recall_by_default_and_supports_explicit_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: default /api/journal surfaces 'Claude compact recall' telemetry noise or breaks explicit telemetry queries."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    journal_router._JOURNAL_HTTP_CACHE.clear()
    argv_log = tmp_path / "argv.json"
    mixed_entries = [
        _sample_entry(
            30,
            project="fleet",
            entry_type="compact_recall",
            headline="Claude compact recall",
            body='{"event":"ev2","status":"PASS","telemetry_kind":"compact_recall"}',
            source_key="claude-compact:ev2:result",
            links=[],
        ),
        _sample_entry(
            29,
            project="fleet",
            entry_type="note",
            headline="Claude compact recall",
            body='{"event":"ev1","status":"PASS"}',
            source_key="claude-compact:ev1:result",
            links=[],
        ),
        _sample_entry(
            28,
            project="machinery",
            entry_type="landed",
            headline="Human-visible release fix",
            body="Clean human entry.",
        ),
    ]
    cli = _make_fake_cli(
        tmp_path,
        stdout=json.dumps({"schema": "journal.v1", "total": 3, "latest_id": 30, "entries": mixed_entries}),
        argv_log=argv_log,
    )
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))

    with _build_client() as client:
        # Defense-in-depth: even if an older CLI returns mixed rows on default query, router hides compact recall rows.
        default_resp = client.get("/api/journal?since=all")
        assert default_resp.status_code == 200
        default_body = default_resp.json()
        assert default_body["availability"] == "available"
        assert [e["id"] for e in default_body["entries"]] == [28]
        assert default_body["total"] == 1
        assert default_body["latest_id"] == 28
        assert "--include-telemetry" not in json.loads(argv_log.read_text(encoding="utf-8"))

        # Explicit ?include_telemetry=true forwards --include-telemetry and returns all rows (without hitting default cache).
        inc_resp = client.get("/api/journal?since=all&include_telemetry=true")
        assert inc_resp.status_code == 200
        inc_body = inc_resp.json()
        assert [e["id"] for e in inc_body["entries"]] == [30, 29, 28]
        assert inc_body["total"] == 3
        assert inc_body["filters"]["include_telemetry"] is True
        assert "--include-telemetry" in json.loads(argv_log.read_text(encoding="utf-8"))

        # Explicit ?type=compact_recall forwards --type compact_recall and returns telemetry rows.
        recall_resp = client.get("/api/journal?since=all&type=compact_recall")
        assert recall_resp.status_code == 200
        recall_body = recall_resp.json()
        assert [e["id"] for e in recall_body["entries"]] == [30, 29, 28]
        recorded = json.loads(argv_log.read_text(encoding="utf-8"))
        assert recorded[recorded.index("--type") + 1] == "compact_recall"

        # Invalid include_telemetry parameter fails closed with 422.
        assert client.get("/api/journal?include_telemetry=maybe").status_code == 422
        assert client.get("/api/journal?include_telemetry=true&include_telemetry=false").status_code == 422


def test_journal_router_filtering_preserves_raw_cli_paging_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: router-side compact-recall filtering shortens next_offset and repeats rows or ends paging early."""
    monkeypatch.setattr(journal_router, "load_fleet_repos", lambda: _FIXTURE_REPOS)
    journal_router._JOURNAL_HTTP_CACHE.clear()

    # Mixed page: older CLI returns 3 raw rows out of 5 total (2 recall + 1 human).
    # next_offset must advance by raw CLI page size (3), not filtered count (1).
    mixed_page = [
        _sample_entry(50, project="fleet", entry_type="compact_recall", headline="Claude compact recall", source_key="claude-compact:a:result", links=[]),
        _sample_entry(49, project="fleet", entry_type="note", headline="Claude compact recall", source_key="claude-compact:b:result", links=[]),
        _sample_entry(48, project="machinery", entry_type="landed", headline="Human entry"),
    ]
    cli_mixed = _make_fake_cli(
        tmp_path,
        stdout=json.dumps({"schema": "journal.v1", "total": 5, "latest_id": 50, "entries": mixed_page}),
        name="cli-mixed",
    )
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli_mixed))
    with _build_client() as client:
        resp = client.get("/api/journal?since=all&limit=3&offset=0")
        assert resp.status_code == 200
        body = resp.json()
        assert [e["id"] for e in body["entries"]] == [48]
        assert body["next_offset"] == 3

    # Recall-only page: older CLI returns 2 raw recall rows out of 5 total at offset 0.
    # Filtered entries is empty, yet next_offset must advance to 2 rather than ending paging at None.
    journal_router._JOURNAL_HTTP_CACHE.clear()
    recall_only_page = mixed_page[:2]
    cli_recall_only = _make_fake_cli(
        tmp_path,
        stdout=json.dumps({"schema": "journal.v1", "total": 5, "latest_id": 50, "entries": recall_only_page}),
        name="cli-recall-only",
    )
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli_recall_only))
    with _build_client() as client:
        resp2 = client.get("/api/journal?since=all&limit=2&offset=0")
        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["entries"] == []
        assert body2["next_offset"] == 2
