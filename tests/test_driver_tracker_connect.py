"""Recorded-call regressions for DSN option loss, timeout bypass, and disclosure."""

import traceback
from urllib.parse import quote

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from lu_machinery.control_plane import driver_tracker as ds

TIMEOUT_OPTIONS = (
    "-c statement_timeout=10000 -c lock_timeout=5000 "
    "-c transaction_timeout=10000 -c idle_in_transaction_session_timeout=10000 -c timezone=UTC"
)


@pytest.fixture
def recorded_connect(monkeypatch):
    monkeypatch.delenv("PGOPTIONS", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    calls = []
    connection = object()

    def record(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return connection

    monkeypatch.setattr(psycopg, "connect", record)
    return calls, connection


def test_connect_refuses_shadowed_libpq_startup_options(monkeypatch, recorded_connect, capsys):
    calls, connection = recorded_connect
    for dsn, env in (
        ("dbname=sentinel_db", {"PGOPTIONS": "-c role=sentinel_role"}),
        ("dbname=sentinel_db", {"PGSERVICE": "sentinel_service"}),
        ("postgresql:///sentinel_db?service=sentinel_service", {}),
    ):
        with monkeypatch.context() as inputs:
            inputs.setenv("LU_DRIVER_STATE_DSN", dsn)
            for key, value in env.items():
                inputs.setenv(key, value)
            assert ds.main(["list"]) == 2
            assert "DRIVER_STATE_AMBIENT_OPTIONS_REFUSED" in capsys.readouterr().err
            assert calls == []

    monkeypatch.setenv("PGOPTIONS", "-c role=sentinel_role")
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", make_conninfo(service="sentinel_service", options=""))
    assert ds.connect() is connection
    assert calls[0][1]["options"] == TIMEOUT_OPTIONS


@pytest.mark.parametrize("uri", [False, True], ids=["keyword", "uri"])
@pytest.mark.parametrize("options_first", [False, True], ids=["options-last", "options-first"])
@pytest.mark.parametrize("role_first", [False, True], ids=["role-last", "role-first"])
def test_connect_preserves_role_and_other_options_in_either_key_order(
    monkeypatch, recorded_connect, uri, options_first, role_first
):
    options = (
        "-c role=sentinel_role -c application_name=sentinel_app"
        if role_first
        else "-c application_name=sentinel_app -c role=sentinel_role"
    )
    if uri:
        keys = [f"options={quote(options, safe='')}", "application_name=sentinel_client"]
        dsn = "postgresql:///sentinel_db?" + "&".join(keys if options_first else keys[::-1])
    else:
        keys = [make_conninfo(options=options), "dbname=sentinel_db"]
        dsn = " ".join(keys if options_first else keys[::-1])
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", dsn)
    calls, connection = recorded_connect

    assert ds.connect() is connection
    assert len(calls) == 1
    passed_dsn, kwargs = calls[0]
    assert kwargs["row_factory"] is dict_row
    assert kwargs["connect_timeout"] == 3
    effective = conninfo_to_dict(passed_dsn, **{key: value for key, value in kwargs.items() if key != "row_factory"})
    assert effective["dbname"] == "sentinel_db"
    assert effective["options"] == options + " " + TIMEOUT_OPTIONS
    if uri:
        assert effective["application_name"] == "sentinel_client"


@pytest.mark.parametrize("dsn", [None, "", " ", "dbname=sentinel_db", "postgresql:///sentinel_db"])
def test_connect_without_options_keeps_existing_arguments(monkeypatch, recorded_connect, dsn):
    if dsn is None:
        monkeypatch.delenv("LU_DRIVER_STATE_DSN", raising=False)
    else:
        monkeypatch.setenv("LU_DRIVER_STATE_DSN", dsn)
    calls, connection = recorded_connect
    if dsn is None or not dsn.strip():
        with pytest.raises(ValueError, match=r"^DRIVER_STATE_DSN_UNSET:"):
            ds.connect()
        assert calls == []
        return
    assert ds.connect() is connection
    assert calls == [
        (
            dsn,
            {"connect_timeout": 3, "row_factory": dict_row, "options": TIMEOUT_OPTIONS},
        )
    ]


@pytest.mark.parametrize("options", ["", " \t\n"])
def test_connect_empty_options_retains_all_safety_settings(monkeypatch, recorded_connect, options):
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", make_conninfo(dbname="sentinel_db", options=options))
    calls, _ = recorded_connect
    ds.connect()
    passed_dsn, kwargs = calls[0]
    assert conninfo_to_dict(passed_dsn, options=kwargs["options"])["options"] == TIMEOUT_OPTIONS


@pytest.mark.parametrize(
    "setting",
    [
        "statement_timeout",
        "lock_timeout",
        "transaction_timeout",
        "idle_in_transaction_session_timeout",
    ],
)
@pytest.mark.parametrize("value", ["0", "1"])
@pytest.mark.parametrize("prefix", ["-c ", "-c", "--"])
def test_connect_safety_timeouts_win_conflicting_dsn_settings(monkeypatch, recorded_connect, setting, value, prefix):
    options = f"{prefix}{setting}={value} -c role=sentinel_role"
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", make_conninfo(dbname="sentinel_db", options=options))
    calls, _ = recorded_connect
    ds.connect()
    passed_dsn, kwargs = calls[0]
    assert conninfo_to_dict(passed_dsn, options=kwargs["options"])["options"] == (options + " " + TIMEOUT_OPTIONS)


@pytest.mark.parametrize(
    "options",
    [
        r"-c application_name=sentinel\ app -c role=sentinel_role",
        r"-c application_name=sentinel\\app -c role=sentinel_role",
        "-c application_name='sentinel' -c role=sentinel_role",
        "-c search_path= --role=sentinel_role",
    ],
)
def test_connect_preserves_libpq_escaping_and_empty_setting_values(monkeypatch, recorded_connect, options):
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", make_conninfo(dbname="sentinel_db", options=options))
    calls, _ = recorded_connect
    ds.connect()
    passed_dsn, kwargs = calls[0]
    assert conninfo_to_dict(passed_dsn, options=kwargs["options"])["options"] == (options + " " + TIMEOUT_OPTIONS)


@pytest.mark.parametrize(
    "options",
    [
        "-c",
        "-c sentinel_private",
        "--sentinel_private",
        "-c =sentinel_private",
        "sentinel_private=value",
        "-c role=sentinel_private\\",
        "-c role=sentinel_private -c",
        "-c role=sentinel_private --",
        "-c application_name=sentinel private",
    ],
)
def test_connect_malformed_options_fail_before_driver_call_without_disclosure(
    monkeypatch, recorded_connect, capsys, options
):
    dsn = make_conninfo(dbname="sentinel_db", password="sentinel_password", options=options)
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", dsn)
    calls, _ = recorded_connect
    with pytest.raises(ValueError, match=r"^invalid driver-state connection options$") as caught:
        ds.connect()
    rendered = "".join(traceback.format_exception(caught.value))
    assert "sentinel_private" not in rendered
    assert "sentinel_password" not in rendered
    assert dsn not in rendered
    assert calls == []
    assert ds.main(["list"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (
        "driver-state: invalid or refused input (invalid driver-state connection options); "
        "see --help; continue other work\n"
    )
    assert calls == []


@pytest.mark.parametrize(
    "dsn",
    [
        "dbname=sentinel_db options='sentinel_private",
        "dbname=sentinel_db sentinel_private=value",
        "postgresql:///sentinel_db?options=%XXsentinel_private",
    ],
)
def test_connect_malformed_conninfo_redacts_parser_errors(monkeypatch, recorded_connect, dsn):
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", dsn)
    calls, _ = recorded_connect
    with pytest.raises(ValueError, match=r"^invalid driver-state connection options$") as caught:
        ds.connect()
    assert "sentinel_private" not in "".join(traceback.format_exception(caught.value))
    assert calls == []
