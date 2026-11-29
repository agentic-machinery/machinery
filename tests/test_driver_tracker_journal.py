"""Public journal behavior, including the installed non-fleet project registry."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime

import pytest

from lu_machinery.control_plane import driver_tracker as ds
from tests.test_driver_tracker import tracker_db as tracker_db


@pytest.fixture(autouse=True)
def journal_environment(monkeypatch):
    monkeypatch.setenv("LU_INBOX_WORKER", "fixture-seat")
    monkeypatch.delenv("LU_DRIVER_STATE_DSN", raising=False)


def add(capsys, *options):
    assert (
        ds.main(
            [
                "journal",
                "add",
                "--project",
                "fleet",
                "--type",
                "note",
                "--headline",
                "Progress",
                "--body",
                "",
                *options,
            ]
        )
        == 0
    )
    out, err = capsys.readouterr()
    assert not err
    assert out == f"{int(out)}\n"
    return int(out)


def listing(capsys, *options):
    assert ds.main(["journal", "list", "--json", *options]) == 0
    out, err = capsys.readouterr()
    assert not err
    assert out.count("\n") == 1
    payload = json.loads(out)
    assert set(payload) == {"schema", "total", "latest_id", "entries"}
    assert payload["schema"] == "journal.v1"
    return payload


@pytest.mark.postgres
def test_journal_subprocess_returns_one_json_object_and_round_trips_fields(tracker_db, capsys):
    occurred_at = "2026-11-24T10:15:45.123456Z"
    ident = add(
        capsys,
        "--project",
        "machinery",
        "--type",
        "decision",
        "--headline",
        "Journal entry",
        "--body",
        "First line\nSecond line",
        "--link",
        "PR=https://example.test/pr?q=a=b",
        "--link",
        "Run=http://example.test/run",
        "--occurred-at",
        occurred_at,
        "--source-key",
        "cycle-1",
        "--source-item",
        "C-0001",
    )
    result = subprocess.run(
        [sys.executable, "-m", "lu_machinery.control_plane.driver_tracker", "journal", "list", "--json"],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.stderr == ""
    assert result.stdout.count("\n") == 1
    payload = json.loads(result.stdout)
    recorded_at = payload["entries"][0]["recorded_at"]
    assert recorded_at.endswith("Z")
    datetime.fromisoformat(recorded_at)
    assert payload == {
        "schema": "journal.v1",
        "total": 1,
        "latest_id": ident,
        "entries": [
            {
                "id": ident,
                "occurred_at": occurred_at,
                "recorded_at": recorded_at,
                "project": "machinery",
                "type": "decision",
                "headline": "Journal entry",
                "body": "First line\nSecond line",
                "links": [
                    {"label": "PR", "url": "https://example.test/pr?q=a=b"},
                    {"label": "Run", "url": "http://example.test/run"},
                ],
                "author_seat": "fixture-seat",
                "source_key": "cycle-1",
                "source_item_id": "C-0001",
                "corrects_id": None,
            }
        ],
    }


@pytest.mark.postgres
def test_journal_orders_ties_filters_and_pages_before_serializing(tracker_db, capsys):
    assert listing(capsys) == {
        "schema": "journal.v1",
        "total": 0,
        "latest_id": None,
        "entries": [],
    }
    day = "2026-11-24T10:00:00Z"
    first = add(capsys, "--occurred-at", day)
    second = add(capsys, "--occurred-at", day, "--project", "machinery", "--type", "landed")
    backfill = add(capsys, "--occurred-at", "2026-11-22T14:00:00Z", "--project", "machinery")
    assert first < second < backfill

    for options, expected in (
        ((), [second, first, backfill]),
        (("--project", "machinery"), [second, backfill]),
        (("--type", "note"), [first, backfill]),
        (("--project", "machinery", "--type", "note"), [backfill]),
        (("--since", "2026-11-24T12:00:00+02:00"), [second, first]),
        (("--after-id", str(second)), [backfill]),
        (("--after-id", str(backfill)), []),
    ):
        payload = listing(capsys, *options)
        assert [entry["id"] for entry in payload["entries"]] == expected
        assert payload["total"] == len(expected)
        assert payload["latest_id"] == max(expected, default=None)

    for offset, expected in ((0, [second]), (1, [first]), (2, [backfill]), (3, [])):
        page = listing(capsys, "--limit", "1", "--offset", str(offset))
        assert [entry["id"] for entry in page["entries"]] == expected
        assert (page["total"], page["latest_id"]) == (3, backfill)


@pytest.mark.postgres
def test_journal_retry_keeps_original_and_correction_appends(tracker_db, capsys):
    original = add(capsys, "--source-key", "same-event", "--body", "Original")
    assert add(capsys, "--source-key", "same-event", "--body", "Replay changed") == original
    correction = add(capsys, "--type", "correction", "--corrects", str(original))
    result = listing(capsys)
    assert (result["total"], result["latest_id"]) == (2, correction)
    by_id = {entry["id"]: entry for entry in result["entries"]}
    assert by_id[original]["body"] == "Original"
    assert by_id[original]["corrects_id"] is None
    assert by_id[original]["occurred_at"] == by_id[original]["recorded_at"]
    assert by_id[correction]["type"] == "correction"
    assert by_id[correction]["corrects_id"] == original


def refuse(capsys, argv, expected):
    try:
        code = ds.main(argv)
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    assert code == 2
    assert out == ""
    assert expected in err


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--project", "unregistered"], "repository key"),
        (["--type", "unknown"], "invalid choice"),
        (["--headline", ""], "--headline must"),
        (["--headline", "x" * 141], "--headline must"),
        (["--body", "x" * 2001], "--body must"),
        (["--link", "missing-equals"], "absolute HTTP(S) URL"),
        (["--link", "=https://example.test"], "absolute HTTP(S) URL"),
        (["--link", "unsafe=javascript:alert(1)"], "absolute HTTP(S) URL"),
        (["--link", "relative=https:///some/path"], "absolute HTTP(S) URL"),
        (["--link", "bad=https://example.test:bad"], "absolute HTTP(S) URL"),
        (["--link", "bad=https://example.test/\npath"], "absolute HTTP(S) URL"),
        (["--link", "label=https://example.test"] * 11, "at most 10"),
        (["--occurred-at", "2026-11-24T10:00:00"], "requires a UTC timestamp"),
        (["--occurred-at", "2026-11-24T10:00:00+01:00"], "requires a UTC timestamp"),
        (["--occurred-at", "2026-02-30T10:00:00Z"], "requires a UTC timestamp"),
        (["--source-item", "not-an-id"], "--source-item must"),
        (["--corrects", "1"], "requires --type correction"),
        (["--type", "correction", "--corrects", "0"], "positive bigint"),
        (["--type", "correction", "--corrects", str(2**63)], "positive bigint"),
    ],
)
def test_invalid_add_refuses_before_connecting(capsys, options, error):
    refuse(
        capsys,
        ["journal", "add", "--project", "fleet", "--type", "note", "--headline", "Test", "--body", "", *options],
        error,
    )


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--project", "unregistered"], "repository key"),
        (["--type", "unknown"], "invalid choice"),
        (["--since", "7d"], "--since requires"),
        (["--since", "2026-11-24T10:00:00"], "--since requires"),
        (["--since", "2026-11-24T10:00Z"], "--since requires"),
        (["--since", "2026-11-24T10:00:00+00:99"], "--since requires"),
        (["--limit", "0"], "--limit must"),
        (["--limit", "101"], "--limit must"),
        (["--limit", "1.5"], "invalid int value"),
        (["--offset", "-1"], "--offset must"),
        (["--offset", str(2**63)], "--offset must"),
        (["--after-id", "-1"], "--after-id must"),
        (["--after-id", str(2**63)], "--after-id must"),
    ],
)
def test_invalid_list_refuses_before_connecting(capsys, options, error):
    refuse(capsys, ["journal", "list", "--json", *options], error)


def test_missing_required_arguments_and_author_exit_two(monkeypatch, capsys):
    refuse(capsys, ["journal", "list"], "--json")
    refuse(capsys, ["journal", "add"], "--project")
    monkeypatch.delenv("LU_INBOX_WORKER")
    refuse(
        capsys,
        ["journal", "add", "--project", "fleet", "--type", "note", "--headline", "Test", "--body", ""],
        "set LU_INBOX_WORKER",
    )
