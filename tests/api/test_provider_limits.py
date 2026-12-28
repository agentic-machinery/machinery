"""The daily limits of the watched provider models, through the collector's job, the route and the page (#3948)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from starlette.requests import Request

from lu_machinery.api import ai_accounts, provider_limits
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY
from lu_machinery.api.snapshot_collector import SnapshotCollector
from lu_machinery.api.snapshot_store import (
    SNAPSHOT_SPECS_BY_KEY,
    SnapshotRecord,
    SnapshotStoreReader,
    build_snapshot_response,
    compute_etag,
    snapshot_db_path,
)
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer import loader, schemas
from lu_machinery.fleet import account_watch

_ROUTE = "/api/provider-limits/v1"
_QUOTA = "generativelanguage.googleapis.com/quota/"
_MINUTE, _DAY = f"{_QUOTA}generate_requests_per_model/usage", f"{_QUOTA}generate_requests_per_model_per_day/usage"
_PROJECTS = {"a": "fixture-project-one", "b": "fixture-project-two"}
_EMAIL = "reader@fixture-project-one.example"
_PRO, _PRO_METER = "gemini-2.5-pro-preview-tts", "gemini-2.5-pro-tts"
_NOON = datetime(2030, 1, 15, 20, 0, tzinfo=UTC)  # noon Pacific


@pytest.fixture(scope="module")
def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _series(meter: str, model: str, points: list[tuple[datetime, int]], limit_name: str = "PerDay", **labels: str) -> dict[str, Any]:
    return {
        "metric": {"type": meter, "labels": {"model": model, "limit_name": limit_name, **labels}},
        "points": [{"interval": {"endTime": at.isoformat()}, "value": {"int64Value": str(count)}} for at, count in points],
    }


class Meter:
    """The provider's meter: the series of each project, or an exception to raise for it."""

    def __init__(self) -> None:
        self.series: dict[str, Any] = {project: [] for project in _PROJECTS.values()}
        self.meters = [_MINUTE, _DAY, f"{_QUOTA}generate_content_paid_tier_input_token_count/usage"]
        self.neighbours: list[dict[str, Any]] = []
        self.extra: dict[str, Any] = {}
        self.tokens: list[str] = []
        self.asked: list[str] = []

    def answer(self, host: str, path: str, params: dict[str, str], headers: dict[str, str], _deadline: float) -> dict[str, Any]:
        assert host == "monitoring.googleapis.com"
        self.tokens.append(headers["Authorization"].removeprefix("Bearer "))
        project, kind = re.fullmatch(r"/v3/projects/([^/]+)/(\w+)", path).groups()
        series = self.series[project]
        if isinstance(series, Exception):
            raise series
        if kind == "metricDescriptors":
            return {"metricDescriptors": [{"type": name, "labels": [{"key": "model"}]} for name in self.meters]}
        meter = re.search(r'metric\.type = "([^"]+)"', params["filter"])[1]
        self.asked.append(meter)
        # The project in the address also shows its neighbours' series, unless the filter names a project.
        named = re.match(r'project = "([^"]+)" AND ', params["filter"])
        seen = series + self.neighbours if named is None else self.series[named[1]]
        models = re.findall(r'"([^"]+)"', params["filter"].split("one_of(")[1])
        return {"timeSeries": [row for row in seen if row["metric"]["type"] == meter
                               and row["metric"]["labels"]["model"] in models], **self.extra}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signing_key: rsa.RSAPrivateKey):
    pem = signing_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    key = {"type": "service_account", "client_email": _EMAIL, "private_key": pem, "private_key_id": "fixture-key-id"}
    for name, env, value in (("key.json", provider_limits.KEY_FILE_ENV, key),
                             ("projects.json", provider_limits.PROJECTS_FILE_ENV, _PROJECTS)):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        monkeypatch.setenv(env, str(path))
    meter, notices = Meter(), []
    monkeypatch.setattr(ai_accounts, "_get_report", meter.answer)
    monkeypatch.setattr(account_watch, "_default_notify", lambda *notice: notices.append(notice) or True)
    ctx = fixture_context(tmp_path).with_roots(dashboards_dir=machinery_path("api/dashboards"))
    return ctx, meter, notices


def _rows(ctx: Any, now: datetime) -> dict[tuple[str, str], dict[str, Any]]:
    return {(row["account"], row["model"]): row for row in provider_limits.payload(ctx, now)["limits"]}


def test_route_lists_every_watched_model_and_only_a_successful_reading_makes_a_zero(world) -> None:
    """Defect class: an unused model is missing, or a model without a reading is shown as zero use."""
    ctx, meter, _ = world
    client = TestClient(create_app(ctx, product=EMPTY))
    before = client.get(_ROUTE).json()["limits"]
    assert len(before) == 10
    assert {(row["state"], row["reason"], row["used_today"], row["left"]) for row in before} == {
        ("unknown", "not_read_yet", None, None)}
    assert not meter.tokens  # a page request never reads the meter

    meter.series[_PROJECTS["b"]] = OSError("private provider failure")
    provider_limits.refresh(ctx, datetime.now(UTC))
    after = client.get(_ROUTE).json()["limits"]
    assert len(after) == 10
    assert {(row["used_today"], row["left"] == row["limit"]) for row in after if row["account"] == "a"} == {(0, True)}
    assert {(row["state"], row["reason"], row["used_today"]) for row in after if row["account"] == "b"} == {
        ("unknown", "provider_error", None)}


def test_use_is_todays_requests_of_a_model_under_its_meter_name_counted_once(world) -> None:
    """Defect class: yesterday's points, a second limit on the same requests or the shorter meter name spoil the count."""
    ctx, meter, _ = world
    midnight = datetime(2030, 1, 15, 8, 0, tzinfo=UTC)
    today = [(midnight + timedelta(minutes=1), 3), (_NOON, 4)]
    meter.series[_PROJECTS["a"]] = [
        _series(_DAY, _PRO_METER, [(midnight - timedelta(minutes=1), 40), (midnight, 5), *today], method="one"),
        _series(_DAY, _PRO_METER, [(_NOON, 2)], method="two"),
        _series(_DAY, _PRO_METER, today, limit_name="PerMinute"),
        _series(_MINUTE, _PRO_METER, today),
    ]
    provider_limits.refresh(ctx, _NOON)
    row = _rows(ctx, _NOON)["a", _PRO]
    assert (row["used_today"], row["left"], row["limit"], row["state"]) == (9, 41, 50, "ok")
    assert _rows(ctx, _NOON)["b", _PRO]["used_today"] == 0
    assert set(meter.asked) == {_MINUTE, _DAY}  # tokens are not requests


def test_use_of_another_project_in_the_same_metrics_scope_is_not_counted(world) -> None:
    """Defect class: the project in the address also shows other projects, and their requests are added."""
    ctx, meter, _ = world
    meter.series[_PROJECTS["a"]] = [_series(_DAY, _PRO_METER, [(_NOON, 4)])]
    meter.neighbours = [_series(_DAY, _PRO_METER, [(_NOON, 9)])]
    provider_limits.refresh(ctx, _NOON)
    assert _rows(ctx, _NOON)["a", _PRO]["used_today"] == 4


def test_a_project_number_is_not_quoted_in_the_filter(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the filter takes a project number for a project's name and matches nothing."""
    ctx, _, _ = world
    filters: list[str] = []

    def answer(_host: str, path: str, params: dict[str, str], _headers: dict[str, str], _deadline: float) -> dict[str, Any]:
        filters.append(params["filter"])
        return {"metricDescriptors": [{"type": _DAY, "labels": [{"key": "model"}]}]} if path.endswith("metricDescriptors") else {}

    monkeypatch.setattr(ai_accounts, "_get_report", answer)
    Path(os.environ[provider_limits.PROJECTS_FILE_ENV]).write_text(json.dumps({"a": "123456789012", "b": "fixture-project-two"}))
    provider_limits.refresh(ctx, _NOON)
    assert [text.split(" AND ")[0] for text in filters] == [
        "project = 123456789012"] * 2 + ['project = "fixture-project-two"'] * 2


def test_used_up_when_the_provider_counted_the_whole_limit_or_more(world) -> None:
    """Defect class: a count above the limit gives negative room."""
    ctx, meter, _ = world
    meter.series[_PROJECTS["a"]] = [_series(_DAY, _PRO_METER, [(_NOON, 53)])]
    provider_limits.refresh(ctx, _NOON)
    row = _rows(ctx, _NOON)["a", _PRO]
    assert (row["left"], row["state"]) == (0, "used_up")


@pytest.mark.parametrize("fault", ["no_meters", "unreachable", "executionErrors"])
def test_an_incomplete_answer_is_unknown(world, fault: str) -> None:
    """Defect class: a successful answer that lacks part of the meter counts as zero use."""
    ctx, meter, _ = world
    if fault == "no_meters":
        meter.meters = []
    else:
        meter.extra = {fault: ["part"]}
    provider_limits.refresh(ctx, _NOON)
    assert {row["reason"] for row in _rows(ctx, _NOON).values()} == {"provider_error"}


@pytest.mark.parametrize(
    ("moment", "start", "end"),
    [
        # winter: 08:00 UTC
        ("2030-01-15T07:59:59", "2030-01-14T08:00", "2030-01-15T08:00"),
        ("2030-01-15T08:00:00", "2030-01-15T08:00", "2030-01-16T08:00"),
        # summer: 07:00 UTC
        ("2030-07-15T06:59:59", "2030-07-14T07:00", "2030-07-15T07:00"),
        ("2030-07-15T07:00:00", "2030-07-15T07:00", "2030-07-16T07:00"),
        # the days on which the clocks change have 23 and 25 hours
        ("2030-03-10T20:00:00", "2030-03-10T08:00", "2030-03-11T07:00"),
        ("2030-11-03T20:00:00", "2030-11-03T07:00", "2030-11-04T08:00"),
    ],
)
def test_day_changes_at_midnight_pacific_time(moment: str, start: str, end: str) -> None:
    """Defect class: a fixed UTC offset moves the day by an hour for half the year."""
    utc = [datetime.fromisoformat(value).replace(tzinfo=UTC) for value in (moment, start, end)]
    assert provider_limits.provider_day(utc[0]) == (utc[1], utc[2])


def test_yesterdays_reading_is_not_todays_use_and_is_replaced_at_once(world) -> None:
    """Defect class: after midnight the page still shows yesterday's use as today's."""
    ctx, meter, _ = world
    midnight = datetime(2030, 1, 16, 8, 0, tzinfo=UTC)
    meter.series[_PROJECTS["a"]] = [_series(_DAY, _PRO_METER, [(_NOON, 50)])]
    provider_limits.refresh_if_due(ctx, midnight - timedelta(seconds=30))
    after = midnight + timedelta(seconds=30)
    assert _rows(ctx, after)["a", _PRO]["reason"] == "new_day"
    provider_limits.refresh_if_due(ctx, after)  # one minute after the last reading, long before the next is due
    assert _rows(ctx, after)["a", _PRO]["used_today"] == 0


def test_a_clock_set_back_withdraws_the_reading_and_reads_again(world) -> None:
    """Defect class: a reading of tomorrow looks like today's, and no new one runs until the clock caught up."""
    ctx, meter, _ = world
    midnight = datetime(2030, 1, 16, 8, 0, tzinfo=UTC)
    provider_limits.refresh_if_due(ctx, midnight + timedelta(seconds=30))
    before = midnight - timedelta(seconds=10)
    assert {(row["state"], row["reason"]) for row in _rows(ctx, before).values()} == {("unknown", "clock_changed")}
    meter.series[_PROJECTS["a"]] = [_series(_DAY, _PRO_METER, [(_NOON, 50)])]
    meter.series[_PROJECTS["b"]] = OSError()
    provider_limits.refresh_if_due(ctx, before)
    rows = _rows(ctx, before)
    assert rows["a", _PRO]["state"] == "used_up"
    assert (rows["b", _PRO]["state"], rows["b", _PRO]["used_today"]) == ("unknown", None)


@pytest.mark.parametrize("replacement", ["read", "refused"])
def test_a_changed_meter_name_never_shows_the_count_of_the_old_one(world, monkeypatch: pytest.MonkeyPatch, replacement: str) -> None:
    """Defect class: a corrected meter name keeps the count of the wrong meter, for minutes or after a failed reading."""
    ctx, meter, _ = world
    meter.series[_PROJECTS["a"]] = [_series(_DAY, _PRO_METER, [(_NOON, 13)]), _series(_DAY, "corrected", [(_NOON, 2)])]
    provider_limits.refresh_if_due(ctx, _NOON)
    config = provider_limits.settings()
    models = [{**row, "meter_name": "corrected"} if row["model"] == _PRO else row for row in config["models"]]
    monkeypatch.setattr(provider_limits, "settings", lambda: {**config, "models": models})
    soon = _NOON + timedelta(minutes=1)
    assert _rows(ctx, soon)["a", _PRO]["state"] == "unknown"
    if replacement == "refused":
        meter.series[_PROJECTS["a"]] = OSError()
    provider_limits.refresh_if_due(ctx, soon)  # long before the next reading is due
    assert _rows(ctx, soon)["a", _PRO]["used_today"] == (2 if replacement == "read" else None)


def test_a_failed_reading_does_not_keep_the_count_of_another_project(world) -> None:
    """Defect class: a corrected project keeps the count of the wrong one when its first reading fails."""
    ctx, _, _ = world
    provider_limits.refresh(ctx, _NOON)
    Path(os.environ[provider_limits.PROJECTS_FILE_ENV]).write_text(json.dumps({**_PROJECTS, "a": "Not A Project"}))
    provider_limits.refresh(ctx, _NOON)
    rows = _rows(ctx, _NOON)
    assert (rows["a", _PRO]["used_today"], rows["b", _PRO]["used_today"]) == (None, 0)


def test_a_failed_reading_keeps_the_last_one_until_it_is_stale(world) -> None:
    """Defect class: one failed request hides a good number, or an old number stays for hours."""
    ctx, meter, _ = world
    meter.series[_PROJECTS["a"]] = [_series(_DAY, _PRO_METER, [(_NOON, 7)])]
    provider_limits.refresh_if_due(ctx, _NOON)
    meter.series[_PROJECTS["a"]] = OSError()
    later = _NOON + timedelta(minutes=10)
    provider_limits.refresh_if_due(ctx, later)
    row = _rows(ctx, later)["a", _PRO]
    assert (row["used_today"], row["age_s"]) == (7, 600)
    row = _rows(ctx, _NOON + timedelta(hours=1))["a", _PRO]
    assert (row["state"], row["reason"], row["used_today"]) == ("unknown", "provider_error", None)


def test_missing_or_loose_access_is_unknown_and_sends_nothing(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: absent access crashes the job, or a key that others can read is used."""
    ctx, meter, _ = world
    key_file = Path(os.environ[provider_limits.KEY_FILE_ENV])
    key_file.chmod(0o644)
    provider_limits.refresh(ctx, _NOON)
    assert {row["reason"] for row in _rows(ctx, _NOON).values()} == {"access_unreadable"}
    monkeypatch.delenv(provider_limits.KEY_FILE_ENV)
    provider_limits.refresh(ctx, _NOON)
    assert {row["reason"] for row in _rows(ctx, _NOON).values()} == {"not_configured"}
    assert not meter.tokens


def test_requests_carry_a_token_the_service_account_signed_for_the_meter_only(world, signing_key) -> None:
    """Defect class: a token for another service, without its key ID or without an end."""
    ctx, meter, _ = world
    provider_limits.refresh(ctx, datetime.now(UTC))
    claims = jwt.decode(meter.tokens[0], signing_key.public_key(), algorithms=["RS256"],
                        audience="https://monitoring.googleapis.com/")
    assert claims["iss"] == claims["sub"] == _EMAIL and claims["exp"] - claims["iat"] <= 3600
    assert jwt.get_unverified_header(meter.tokens[0])["kid"] == "fixture-key-id"


def test_no_project_address_or_key_reaches_the_route_the_log_or_the_notice(world, caplog: pytest.LogCaptureFixture) -> None:
    """Defect class: a provider error or a private file name carries a private value into public output."""
    ctx, meter, notices = world
    late = datetime(2030, 1, 16, 6, 0, tzinfo=UTC)
    meter.series[_PROJECTS["b"]] = ValueError(f"denied for {_PROJECTS['b']} {_EMAIL}")
    with caplog.at_level(logging.DEBUG):
        provider_limits.refresh_if_due(ctx, late)
    assert notices and "account b not read" in caplog.text
    public = json.dumps(provider_limits.payload(ctx, late)) + caplog.text + json.dumps(notices)
    for private in (*_PROJECTS.values(), _EMAIL, "fixture-key-id", "PRIVATE KEY", "key.json", *meter.tokens):
        assert private not in public


def test_one_notice_in_the_last_three_hours_names_the_models_with_room(world) -> None:
    """Defect class: a notice too early, one every ten minutes, or one for a model that is nearly used up."""
    ctx, meter, notices = world
    end = datetime(2030, 1, 16, 8, 0, tzinfo=UTC)
    meter.series[_PROJECTS["a"]] = [
        _series(_DAY, _PRO_METER, [(_NOON, 40)]),  # 10 of 50 left: 20 percent, not more
        _series(_DAY, "gemini-3.1-flash-tts", [(_NOON, 79)]),  # 21 of 100
    ]
    meter.series[_PROJECTS["b"]] = OSError()
    provider_limits.refresh_if_due(ctx, end - timedelta(hours=3, minutes=1))
    assert notices == []
    for minutes in (170, 160, 150):
        provider_limits.refresh_if_due(ctx, end - timedelta(minutes=minutes))
    [(recipient, body, key)] = notices
    assert recipient == "claude-cto"
    assert "gemini-3.1-flash-tts-preview: 21 of 100 left" in body and _PRO not in body
    assert "Not known: Gemini account b" in body

    provider_limits.refresh_if_due(ctx, end + timedelta(hours=22))
    assert len(notices) == 2 and notices[1][2] != key


def test_a_refused_notice_is_tried_again_with_the_same_key(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a notice is lost to one failure, or a retry can reach the coordinator twice."""
    ctx, _, _ = world
    keys: list[str] = []
    monkeypatch.setattr(account_watch, "_default_notify", lambda _to, _body, key: keys.append(key) or len(keys) > 1)
    late = datetime(2030, 1, 16, 6, 0, tzinfo=UTC)
    for minutes in (0, 10, 20):
        provider_limits.refresh_if_due(ctx, late + timedelta(minutes=minutes))
    assert len(keys) == 2 and len(set(keys)) == 1


@pytest.mark.parametrize("why", ["switched_off", "all_used", "all_unknown"])
def test_no_notice_without_room_that_waits(world, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    """Defect class: a notice although nothing waits, nothing is left or nothing is known."""
    ctx, meter, notices = world
    config = provider_limits.settings()
    if why == "switched_off":
        config = {**config, "notice": {**config["notice"], "enabled": False}}
        monkeypatch.setattr(provider_limits, "settings", lambda: config)
    for project in _PROJECTS.values():
        if why == "all_used":
            meter.series[project] = [_series(_DAY, row["meter_name"], [(_NOON, 100)]) for row in config["models"]]
        elif why == "all_unknown":
            meter.series[project] = OSError()
    provider_limits.refresh_if_due(ctx, datetime(2030, 1, 16, 6, 0, tzinfo=UTC))
    assert notices == []


def test_collector_job_reads_the_meter_and_stores_the_row(world) -> None:
    """Defect class: no job reads the meter, so the stored row stays unknown for ever."""
    ctx, _, _ = world
    spec = SNAPSHOT_SPECS_BY_KEY["provider-limits:v1"]
    collector = SnapshotCollector(ctx, db_path=snapshot_db_path(ctx), specs=(spec,), include_metrics=False)

    async def collect() -> None:
        await collector._run_prep_wave(spec.wave, {spec.key})
        await asyncio.gather(*collector._bg_tasks)
        assert await collector.collect_one(spec)

    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    try:
        collector.writer.open()
        asyncio.run(collect())
        record = reader.read_snapshot(spec.key)
        assert record is not None
        assert {row["used_today"] for row in json.loads(record.body)["limits"]} == {0}
    finally:
        reader.close()
        collector.close()


@pytest.mark.parametrize(
    ("names", "field"),
    [
        ([], "models"),
        ([("x", "y"), ("y", "z")], "models[1].model"),
        ([("x", "x1"), ("x", "x2")], "models[1].model"),
        ([("x", "same"), ("y", "same")], "models[1].meter_name"),
        ([(f"m{number}", f"n{number}") for number in range(51)], "models"),
        ([(f"m{number}", f"n{number}") for number in range(50)], None),
        ([("x", "x"), ("y", "y1")], None),
    ],
)
def test_settings_refuse_models_that_the_meter_cannot_tell_apart(names: list[tuple[str, str]], field: str | None) -> None:
    """Defect class: a shared name credits one model with another's requests, or the filter is empty or too long."""
    models = [{"model": model, "meter_name": meter, "requests_per_day": 1, "limit_read_on": "2026-12-27"} for model, meter in names]
    path = Path("provider_limits.yaml")
    config = {**provider_limits.settings(), "models": models}
    if field is None:
        schemas._validate_provider_limits(config, path)
        return
    with pytest.raises(loader.ConfigOverrideError) as refused:
        schemas._validate_provider_limits(config, path)
    assert refused.value.key_path == field


@pytest.mark.parametrize("fault", ["cold_malformed", "warm_untrusted"])
def test_a_refused_override_stops_only_its_own_job(world, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """Defect class: settings that cannot be loaded abort the whole wave, so other snapshots miss their refresh."""
    ctx, _, _ = world
    specs = tuple(SNAPSHOT_SPECS_BY_KEY[key] for key in ("provider-limits:v1", "ai-accounts:v1"))
    collector = SnapshotCollector(ctx, db_path=snapshot_db_path(ctx), specs=specs, include_metrics=False)
    ran: list[str] = []
    monkeypatch.setattr(ai_accounts, "_read_local", lambda _ctx: ran.append("ai-accounts") or {})
    directory = Path(os.environ[provider_limits.KEY_FILE_ENV]).parent / "overrides"
    directory.mkdir(mode=0o700)
    override = directory / "provider_limits.yaml"
    monkeypatch.setenv(loader.CONFIG_DIR_ENV, str(directory))
    loader.clear_runtime_cache(override.name)
    if fault == "warm_untrusted":
        override.write_text("refresh_s: 700\n")
        override.chmod(0o600)
        assert provider_limits.settings()["refresh_s"] == 700
        override.chmod(0o666)
    else:
        override.write_text("models: []\n")
        override.chmod(0o600)
    with pytest.raises(loader.ConfigLayerError):
        provider_limits.settings()

    async def collect() -> None:
        await collector._run_prep_wave(1, {spec.key for spec in specs})
        await asyncio.gather(*collector._bg_tasks)

    try:
        collector.writer.open()
        asyncio.run(collect())
        assert ran == ["ai-accounts"]
    finally:
        loader.clear_runtime_cache(override.name)
        collector.close()


@pytest.mark.parametrize(("moment", "reason"), [("next_day", "new_day"), ("too_old", "stale_reading"), ("set_back", "clock_changed")])
def test_a_stored_answer_withdraws_its_numbers_when_it_is_served(world, moment: str, reason: str) -> None:
    """Defect class: the stored answer of yesterday, or an old one, is served as today's room."""
    ctx, _, _ = world
    read_at = datetime(2030, 1, 16, 7, 59, 30, tzinfo=UTC) if moment == "next_day" else _NOON
    spec = SNAPSHOT_SPECS_BY_KEY["provider-limits:v1"]
    provider_limits.refresh(ctx, read_at)
    body = json.dumps(provider_limits.payload(ctx, read_at)).encode()
    record = SnapshotRecord(
        key=spec.key, schema_version=1, status_code=200, content_type="application/json", body=body,
        etag=compute_etag(body), collected_at=read_at.timestamp(), observed_at=None, stale_after_s=spec.stale_after_s,
        unavailable=False, headers={}, payload_bytes=len(body), collect_ms=1.0)
    request = Request({"type": "http", "method": "GET", "path": _ROUTE, "headers": [], "query_string": b""})

    def served(at: datetime) -> tuple[Any, dict[str, Any]]:
        response = build_snapshot_response(request, spec, record, now=at.timestamp())
        return response, json.loads(response.body)

    response, answer = served(read_at + timedelta(seconds=20))
    assert {(row["used_today"], row["age_s"]) for row in answer["limits"]} == {(0, 20)}
    later = {"next_day": timedelta(seconds=35), "too_old": timedelta(minutes=26), "set_back": timedelta(seconds=-5)}[moment]
    changed, answer = served(read_at + later)
    assert {(row["state"], row["reason"], row["used_today"], row["left"]) for row in answer["limits"]} == {
        ("unknown", reason, None, None)}
    end = "2030-01-17T08:00:00Z" if moment == "next_day" else "2030-01-16T08:00:00Z"
    assert {answer["next_day_at"], *(row["next_day_at"] for row in answer["limits"])} == {end}
    assert changed.headers["ETag"] != response.headers["ETag"] and changed.headers["X-Snapshot-State"] == "stale"


def test_page_shows_zero_use_and_withdraws_a_number_that_is_too_old_or_from_yesterday(world, tmp_path: Path) -> None:
    """Defect class: a page left open shows yesterday's room, or shows an unknown number as zero."""
    ctx, meter, _ = world
    meter.series[_PROJECTS["b"]] = OSError()
    provider_limits.refresh(ctx, _NOON)
    page = machinery_path("api/dashboards/subscriptions.html").read_text(encoding="utf-8")
    script = page.rsplit("<script>", 1)[1].split("\nconst PANELS = [", 1)[0]
    program = tmp_path / "page.cjs"
    program.write_text(
        "const assert = require('node:assert/strict');\n"
        f"const Machinery = require({json.dumps(str(machinery_path('api/dashboards/machinery.js')))});\n"
        + script
        + f"\nconst data = {json.dumps(provider_limits.payload(ctx, _NOON))}, noon = Date.parse(data.generated_at);\n"
        + r"""
const rows = (now, change = {}) => [...renderVoiceLimits({...data, ...change}, now).matchAll(/<tr><td[\s\S]*?<\/tr>/g)]
  .map(match => [...match[0].matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map(cell => cell[1]));
const [a, b] = ["Gemini account a", "Gemini account b"].map(name => rows(noon).filter(row => row[1] === name));
assert.equal(a.length, 5);
assert.equal(b.length, 5);
assert.ok(a.every(row => row[2] === "0" && row[5] === "OK"));
assert.ok(b.every(row => row[2] === "unknown" && row[3] === "unknown" && row[5].startsWith("Unknown: ")));
assert.ok(rows(noon + (data.stale_after_s + 1) * 1000).every(row => row[2] === "unknown"));
assert.ok(rows(Date.parse(data.next_day_at), {stale_after_s: 1e9}).every(row => row[2] === "unknown"));
""", encoding="utf-8")
    result = subprocess.run(["node", str(program)], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr
