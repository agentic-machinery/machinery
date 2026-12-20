"""``GET /api/ops/v1/incidents``: open journal incidents from the SRE watch's snapshot (infra #2275)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import ops_router
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.ops_router import router

ROUTE = "/api/ops/v1/incidents"


def _stamp(delta: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) - delta).isoformat(timespec="seconds").replace("+00:00", "Z")


def _incident(ident: str = "inc-00b68d872076", **changes) -> dict:
    row = {
        "id": ident, "server": "server-1", "unit": "lu-stale-pr-watch.service", "owner": "claude-infra",
        "area": "sre-timers",
        "count": 3, "first_seen": _stamp(timedelta(hours=2)), "last_seen": _stamp(timedelta(minutes=5)),
        "reopened": False, "alerted": True,
    }
    row.update(changes)
    return row


def _snapshot(*rows: dict, **changes) -> dict:
    data = {
        "schema": "lu-journal-incidents.v1", "observed_at": _stamp(timedelta(minutes=2)), "ok": True,
        "read_to": _stamp(timedelta(minutes=4)), "suppressed_last_run": 0, "open": list(rows),
        "closed": [{**_incident("inc-aaaaaaaaaaaa"), "closed_at": _stamp(), "fixes": ["https://example.invalid/pr/1"]}],
    }
    data.update(changes)
    return data


@pytest.fixture
def env(tmp_path: Path):
    ctx = fixture_context(tmp_path)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(router, prefix="/api/ops")
    path = ctx.roots.batch_state_dir / "journal-incidents" / "latest.json"

    def write(value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    return TestClient(app), write


def test_open_incidents_are_served_oldest_first_with_count_owner_and_age(env) -> None:
    """Defect class: an open incident is missing, or its count, owner or age is wrong or unordered."""
    client, write = env
    newer = _incident("inc-111111111111", first_seen=_stamp(timedelta(minutes=30)), count=1, owner="claude-cto")
    write(_snapshot(newer, _incident()))
    response = client.get(ROUTE)
    assert response.status_code == 200
    payload = response.json()
    assert (payload["status"], payload["reason_code"], payload["open_count"]) == ("ok", None, 2)
    assert payload["schema"] == "ops-journal-incidents.v1"
    assert [row["id"] for row in payload["incidents"]] == ["inc-00b68d872076", "inc-111111111111"]
    oldest = payload["incidents"][0]
    assert (oldest["server"], oldest["unit"], oldest["owner"], oldest["area"], oldest["count"]) == (
        "server-1", "lu-stale-pr-watch.service", "claude-infra", "sre-timers", 3)
    assert abs(oldest["age_s"] - 7200) < 60
    assert (oldest["reopened"], oldest["alerted"]) == (False, True)
    assert response.headers["X-Snapshot-State"] == "fresh"


def test_unlisted_fields_and_closed_incidents_never_leave_the_server(env) -> None:
    """Defect class: the route echoes a host name, a log sample, a path or a fix URL from the snapshot."""
    client, write = env
    stray = {"host": "host.fixture.invalid", "sample": "Traceback: /fixture-private/home/config"}
    write(_snapshot(_incident(unit="host.fixture.invalid", owner="Owner With Spaces", server="vps", **stray)))
    body = client.get(ROUTE).text
    for leaked in ("host.fixture.invalid", "fixture-private", "Traceback", "example.invalid", "inc-aaaaaaaaaaaa", "vps"):
        assert leaked not in body
    row = json.loads(body)["incidents"][0]
    assert (row["server"], row["unit"], row["owner"]) == (None, None, None)
    assert "host" not in row and "sample" not in row


@pytest.mark.parametrize("unit", ["home-ops-machinery.mount", "srv.example.service", "a:b.service"])
def test_unit_names_that_encode_paths_or_hosts_are_withheld(env, unit: str) -> None:
    """Defect class: a mount unit (a filesystem path) or a dotted host-like unit name is served."""
    client, write = env
    write(_snapshot(_incident(unit=unit)))
    assert client.get(ROUTE).json()["incidents"][0]["unit"] is None


def test_missing_snapshot_is_unknown_not_an_empty_list(env) -> None:
    """Defect class: no snapshot reads as "no incidents"."""
    client, _ = env
    response = client.get(ROUTE)
    payload = response.json()
    assert (payload["status"], payload["reason_code"], payload["open_count"]) == ("unknown", "snapshot_missing", None)
    assert response.headers["X-Snapshot-State"] == "unavailable"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("{", "snapshot_invalid"),
        ([], "schema_mismatch"),
        ({**_snapshot(), "schema": "lu-journal-incidents.v2"}, "schema_mismatch"),
        ({**_snapshot(), "ok": "yes"}, "snapshot_invalid"),
        ({**_snapshot(), "open": {}}, "snapshot_invalid"),
        ({**_snapshot(), "observed_at": "yesterday"}, "snapshot_invalid"),
        (_snapshot(_incident(id="inc-XYZ")), "snapshot_invalid"),
        (_snapshot(_incident(count=0)), "snapshot_invalid"),
        (_snapshot(_incident(count=True)), "snapshot_invalid"),
        (_snapshot(_incident(first_seen="soon")), "snapshot_invalid"),
        (_snapshot(_incident(last_seen=_stamp(timedelta(days=1)))), "snapshot_invalid"),
        (_snapshot(_incident(), _incident()), "snapshot_invalid"),
        (_snapshot(_incident("inc-111111111111"), _incident(reopened="no")), "snapshot_invalid"),
        (_snapshot(_incident("inc-111111111111"), _incident(alerted=1)), "snapshot_invalid"),
        (_snapshot({k: v for k, v in _incident().items() if k != "alerted"}), "snapshot_invalid"),
        # A repeated member hides its first value: here the incident behind an empty list.
        # Both texts hold the current time, so they need a fixed id: pytest-xdist workers must collect the same names.
        pytest.param(json.dumps(_snapshot(_incident()))[:-1] + ', "open": []}', "snapshot_invalid", id="repeated-member"),
        pytest.param(json.dumps(_snapshot())[:-1] + ', "suppressed_last_run": NaN}', "snapshot_invalid", id="nan-constant"),
    ],
)
def test_malformed_snapshot_is_unknown_with_no_partial_rows(env, content, reason: str) -> None:
    """Defect class: a malformed snapshot or row yields a partial list that reads as complete."""
    client, write = env
    write(content)
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["reason_code"], payload["incidents"], payload["open_count"]) == (
        "unknown", reason, [], None)


def test_oversized_snapshot_is_refused(env, monkeypatch) -> None:
    """Defect class: an unbounded snapshot is read into memory and served."""
    client, write = env
    monkeypatch.setattr(ops_router, "_INCIDENTS_MAX_BYTES", 64)
    write(_snapshot(_incident()))
    assert client.get(ROUTE).json()["reason_code"] == "snapshot_invalid"


def test_incomplete_run_is_unknown_but_keeps_the_incidents_it_holds(env) -> None:
    """Defect class: a writer that could not read every journal is shown as a complete "ok" reading."""
    client, write = env
    write(_snapshot(_incident(), ok=False))
    response = client.get(ROUTE)
    payload = response.json()
    assert (payload["status"], payload["reason_code"], payload["open_count"]) == ("unknown", "incomplete_run", 1)
    assert response.headers["X-Snapshot-State"] == "unavailable"


def test_snapshot_past_the_writer_bound_is_stale(env) -> None:
    """Defect class: a snapshot the watch stopped refreshing still reads as current."""
    client, write = env
    write(_snapshot(_incident(), observed_at=_stamp(timedelta(minutes=31))))
    response = client.get(ROUTE)
    payload = response.json()
    assert (payload["status"], payload["reason_code"], payload["open_count"]) == ("stale", "snapshot_stale", 1)
    assert response.headers["X-Snapshot-State"] == "stale"


def test_mixed_timestamp_precision_sorts_by_instant(env) -> None:
    """Defect class: sorting the normalised text puts ``…:00.5Z`` before the earlier ``…:00Z``."""
    client, write = env
    whole = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
    later = _incident("inc-000000000000", first_seen=whole.isoformat().replace("+00:00", ".5Z"))
    earlier = _incident("inc-ffffffffffff", first_seen=whole.isoformat().replace("+00:00", "Z"))
    write(_snapshot(later, earlier))
    assert [row["id"] for row in client.get(ROUTE).json()["incidents"]] == ["inc-ffffffffffff", "inc-000000000000"]


def test_no_open_incidents_is_ok_and_empty(env) -> None:
    client, write = env
    write(_snapshot(read_to=None))
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["open_count"], payload["incidents"], payload["read_to"]) == ("ok", 0, [], None)
