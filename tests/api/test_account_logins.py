"""Sign-in rows publish status and expiry only, and never read a failure as signed in."""

from __future__ import annotations

import json
import smtplib
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.api import account_logins, runtime_router
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import placement
from lu_machinery.fleet_comms import notify
from lu_machinery.ops import cto_service


def _completed(stdout: bytes = b"", returncode: int = 0) -> tuple[int, bytes]:
    return returncode, stdout


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    monkeypatch.setattr(account_logins.Path, "home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    monkeypatch.setattr(account_logins, "_cli", lambda name: f"/opt/{name}")
    monkeypatch.setattr(account_logins, "_selected_claude", lambda label: (tmp_path / ".claude", "acct-secret-uuid", None))
    monkeypatch.setattr(account_logins, "_open_claude_directory", lambda path: nullcontext(1))
    monkeypatch.setattr(account_logins, "_refuse_claude_launch", lambda *args: {})
    monkeypatch.setattr(account_logins, "ensure_scratch_root", lambda: tmp_path)
    return tmp_path


def test_claude_signed_out_exit_one_is_valid_but_other_failures_stay_unknown(probe_env, monkeypatch):
    """Claude's valid loggedIn=false exit 1 must not be mistaken for a broken sign-in probe."""
    monkeypatch.setattr(account_logins, "_run", lambda *a, **k: _completed(b'{"loggedIn":false}', returncode=1))
    row = account_logins._claude_row("a")
    assert row["logged_in"] is False and "error" not in row
    for stdout, returncode in ((b'{"loggedIn":false}', 2), (b'{"loggedIn":true}', 1),
                               (b'{"loggedIn":0}', 1), (b'not json', 1)):
        monkeypatch.setattr(account_logins, "_run", lambda *a, out=stdout, rc=returncode, **k: _completed(out, rc))
        assert account_logins._claude_row("a")["logged_in"] is None


def test_claude_row_publishes_no_identity_and_unreadable_is_unknown(probe_env, monkeypatch):
    """Defect class: an email, org or account id leaks; an unreadable status reads as signed in."""
    status = {
        "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max",
        "loginExpiresAt": "2030-01-02T03:04:05.678Z", "email": "person@example.invalid",
        "orgId": "org-secret-id", "orgName": "Private Org", "accountUuid": "acct-secret-uuid",
        "configDirectory": str(probe_env / ".claude"),
    }
    monkeypatch.setattr(account_logins, "_run", lambda *a, **k: _completed(json.dumps(status).encode()))
    row = account_logins._claude_row("a")
    assert row == {"account": "Claude a", "provider": "claude", "logged_in": True, "authMethod": "claude.ai",
                   "subscriptionType": "max", "expires_at": "2030-01-02T03:04:05Z"}
    published = json.dumps(row)
    for private in ("person@example.invalid", "org-secret-id", "Private Org", "acct-secret-uuid", "/private"):
        assert private not in published

    for stdout in (b"not json", b"[]", json.dumps({"loggedIn": "yes"}).encode()):
        monkeypatch.setattr(account_logins, "_run", lambda *a, out=stdout, **k: _completed(out))
        unreadable = account_logins._claude_row("a")
        assert unreadable["logged_in"] is None and unreadable["error"] == "unreadable_status"
    # A failed probe is unknown even when its stdout claims a sign-in.
    monkeypatch.setattr(account_logins, "_run", lambda *a, **k: _completed(b'{"loggedIn": true}', returncode=2))
    assert account_logins._claude_row("a")["logged_in"] is None
    for key, wrong in (("authMethod", "api_key_helper"), ("apiProvider", "other"),
                       ("accountUuid", "other-account"), ("configDirectory", "/other")):
        monkeypatch.setattr(account_logins, "_run", lambda *a, **k: _completed(json.dumps({**status, key: wrong}).encode()))
        assert account_logins._claude_row("a")["logged_in"] is None

    def refuse(*args):
        raise account_logins.ClaudeAccountRefused("claude_account_binding_is_default")

    monkeypatch.setattr(account_logins, "_refuse_claude_launch", refuse)
    monkeypatch.setattr(account_logins, "_run", lambda *a, **k: pytest.fail("refused account launched"))
    assert account_logins._claude_row("b")["error"] == "claude_account_binding_is_default"
    monkeypatch.setattr(account_logins, "_refuse_claude_launch", lambda *args: {})

    def isolated_probe(argv, env, cwd, **kwargs):
        assert argv[1:3] == ["--setting-sources", "project,local"]
        assert env["HOME"] == str(cwd) and cwd != probe_env
        assert env["CLAUDE_CONFIG_DIR"] == str(probe_env / ".claude")
        return _completed(json.dumps(status).encode())

    monkeypatch.setattr(account_logins, "_run", isolated_probe)
    # A normal default account has no second global config inside its login directory.
    assert not (probe_env / ".claude/.claude.json").exists()
    monkeypatch.setattr(account_logins, "_open_claude_directory", lambda *a: pytest.fail("default got labelled gate"))
    monkeypatch.setattr(account_logins, "_refuse_claude_launch", lambda *a: pytest.fail("default got labelled gate"))
    assert account_logins._claude_row("a")["logged_in"] is True
    monkeypatch.setattr(account_logins, "_run", lambda *a, **k: None)
    assert account_logins._claude_row("a")["logged_in"] is None


def test_codex_row_follows_the_provider_and_shows_the_real_end(monkeypatch):
    """Defect class: an ended or refused login reads as signed in, a failed check as signed out, or its end is lost."""
    end = "2030-01-02T03:04:05Z"
    for code, logged_in in ((None, True), ("codex_account_login_expired", False), ("codex_account_login_rejected", False),
                            ("codex_account_not_logged_in", False), ("codex_account_login_unverified", None),
                            ("codex_account_unbound", None), ("codex_account_renewal_unknown", True),
                            ("codex_account_renewal_refused", True), ("codex_account_renewal_failed", True),
                            ("codex_account_renewal_late", True)):
        row = account_logins._codex_row({"account": "b-sub", "ends_at": end, "code": code})
        shown = runtime_router._public_logins({"accounts": [row]}, {})["accounts"][0]
        assert shown == {"account": "Codex b", "provider": "codex", "logged_in": logged_in, "expires_at": end,
                         "expiry_reported": True, "reason_code": code}


REJECTED, UNANSWERED = "codex_account_login_rejected", "codex_account_login_unverified"
END = "2030-01-02T03:04:05Z"


def _login(code=None, since=None, account="b-sub", ends_at=END):
    return {"account": account, "ends_at": ends_at, "code": code, "since": since}


@pytest.fixture
def fleet(monkeypatch, tmp_path):
    """Whole refreshes with invented answers: ``logins`` are main's by account, ``servers`` those of each server or
    ``None``, ``sent`` what Fleet Comms took, ``run(minutes)`` a refresh that much later."""
    state = SimpleNamespace(logins={"sub": [_login(account="sub")], "b-sub": [_login()]}, servers={}, sent=[], interpreters=[], takes=True, now=1.8e9)

    def answers(server, timeout):
        if state.servers[server] is None:
            raise placement.HandsUnreachable("peer")
        return state.servers[server]

    def publish(argv, **options):
        if state.takes:
            state.interpreters.append(argv[0])
            state.sent.append((argv[argv.index("--idempotency-key") + 1], options["input"]))
        return SimpleNamespace(returncode=0 if state.takes else 1)

    def run(minutes=10):
        state.now += minutes * 60
        account_logins._refresh()
        return len(state.sent)

    monkeypatch.setattr(account_logins, "login_report", lambda label: state.logins[label])
    state.logins.update({label: [_login(account=label)] for label in ("a", "b")})
    monkeypatch.setattr(account_logins, "claude_login_report", lambda label: state.logins[label])
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {"account": f"Claude {label}"})
    monkeypatch.setattr(account_logins, "_selected_claude", lambda label: label)
    state.native, state.asked = {}, []

    def native(name, command, settings, read_login):
        state.asked.append(name)
        return {"account": name, "logged_in": True, **state.native.get(name, {})}

    monkeypatch.setattr(account_logins, "_native_row", native)
    monkeypatch.setattr(account_logins, "agy_login_home", lambda label: Path("/home-of", label))
    monkeypatch.setattr(account_logins.user_config, "absent", lambda path: False)
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: SimpleNamespace(
        servers=state.servers, hands=lambda server: SimpleNamespace(logins=lambda *, timeout: answers(server, timeout))))
    monkeypatch.setattr(account_logins, "subprocess", SimpleNamespace(run=publish, SubprocessError=OSError))
    state.is_service = account_logins._is_service
    monkeypatch.setattr(account_logins, "_is_service", lambda: True)
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
    monkeypatch.setattr(cto_service, "load_host_context", lambda **kwargs: SimpleNamespace(
        cto=SimpleNamespace(config_dir=tmp_path, starter=tmp_path / "starter")))
    (tmp_path / "claude-account").write_text("a\n")
    (tmp_path / "cto-provider").write_text("claude\n")
    state.config = tmp_path
    for key in (notify.SMTP_HOST_ENV, notify.SMTP_FROM_ENV, notify.SMTP_TO_ENV, notify.SMTP_USER_ENV, notify.SMTP_PASS_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(smtplib, "SMTP", lambda *args, **kwargs: pytest.fail("unexpected SMTP"))
    monkeypatch.delenv("LEARN_UKRAINIAN_PYTHON", raising=False)
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    monkeypatch.setattr(account_logins, "time", SimpleNamespace(time=lambda: state.now, monotonic=time.monotonic))
    for name, empty in (("_snapshot", None), ("_snapshot_at", 0.0), ("_problems", {}), ("_had", set()), ("_unsent", []),
                        ("_told_ends", set()), ("_grok_checked_at", 0.0), ("_grok_cached", None)):
        monkeypatch.setattr(account_logins, name, empty)
    state.run = run
    state.shown = lambda: [(row["server"], row["account"], row["logged_in"], row.get("expires_at"), row["reason_code"])
                           for row in runtime_router._public_logins(account_logins._snapshot, {})["servers"]]
    return state


@pytest.fixture
def mail(fleet, monkeypatch):
    sent = []

    class SMTP:
        def __init__(self, host, port, *, timeout):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *args):
            if fleet.disconnect:
                raise smtplib.SMTPServerDisconnected("private detail")

        def starttls(self, *, context):
            pass

        def send_message(self, message):
            sent.append(message)
            if fleet.lost_reply:
                raise smtplib.SMTPServerDisconnected("private detail")
            if fleet.refuse:
                raise smtplib.SMTPRecipientsRefused({"owner@example.invalid": (550, b"private detail")})
            return {}

    fleet.refuse = fleet.disconnect = fleet.lost_reply = False
    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    monkeypatch.setenv(notify.SMTP_HOST_ENV, "smtp.example.invalid")
    monkeypatch.setenv(notify.SMTP_FROM_ENV, "sender@example.invalid")
    monkeypatch.setenv(notify.SMTP_TO_ENV, "owner@example.invalid")
    return sent


def _restart_collector():
    account_logins._problems.clear()
    account_logins._had.clear()
    account_logins._told_ends.clear()
    account_logins._unsent.clear()
    account_logins._snapshot = None
    account_logins._grok_checked_at = 0.0
    account_logins._grok_cached = None


def test_rejected_seat_login_reaches_owner_and_inbox_only_on_the_selected_server(fleet, mail):
    """A rejected login leaves the seat unable to read its own warning. A sibling and peer remain inbox-only."""
    (fleet.config / "claude-account").write_text("b\n")
    failure = "claude_account_login_rejected"
    for label in ("a", "b"):
        fleet.logins[label] = [_login(failure, int(fleet.now), label)]
    fleet.servers["peer-x"] = fleet.logins["b"]
    started = _end_in(fleet, 0)
    assert fleet.run() == 3
    fleet.run()
    assert len(mail) == 1
    body = mail[0].get_content()
    assert all(value in body for value in ("Claude b", "main", started, "sign in again"))
    assert all(value not in body for value in ("@", "/", failure, "peer-x", "Claude a"))
    assert "Claude b" in mail[0]["Subject"]


def test_missing_seat_login_survives_restart_and_a_new_loss_is_mailed(fleet, mail):
    """A missing file has no timestamp. A restart must not create another loss or suppress a later one."""
    fleet.logins["a"] = [_login("claude_account_binding_missing", account="a", ends_at=None)]
    fleet.run()
    _restart_collector()
    fleet.run()
    assert len(mail) == 1 and "Claude a" in mail[0].get_content()
    assert len({key for key, _ in fleet.sent}) == 1  # Fleet Comms accepts each key once
    fleet.logins["a"] = [_login(account="a")]
    fleet.run()
    fleet.logins["a"] = [_login("claude_account_credentials_missing", account="a", ends_at=None)]
    fleet.run()
    assert len(mail) == 2


def _select_codex(fleet, monkeypatch):
    (fleet.config / "cto-provider").write_text("codex\n")
    monkeypatch.setattr(cto_service, "cto_start_policy", lambda _: {"CODEX_ENABLED": "1", "CODEX_ACCOUNT": "b-sub"})


@pytest.mark.parametrize("code", [
    "claude_account_credentials_invalid", "claude_account_credentials_not_private",
    "claude_account_credentials_oversized", "claude_account_credentials_unavailable",
    "claude_account_binding_invalid", "claude_account_binding_not_private",
    "codex_account_login_unreadable", "codex_account_home_unavailable", "codex_account_home_not_private",
    "codex_account_binding_invalid", "codex_account_binding_not_private",
])
def test_unusable_selected_login_reaches_owner(fleet, mail, monkeypatch, code):
    """Damaged or exposed login files can stop the seat before it reads the inbox."""
    codex = code.startswith("codex")
    if codex:
        _select_codex(fleet, monkeypatch)
        fleet.logins["sub"] = [_login(REJECTED, account="sub")]
    label = "b-sub" if codex else "a"
    fleet.logins[label] = [_login(code, account=label, ends_at=None)]
    fleet.run()
    fleet.run()
    assert len(mail) == 1 and ("Codex b" if codex else "Claude a") in mail[0]["Subject"]
    assert "sign in again" in mail[0].get_content()


def test_silent_codex_probe_cannot_hide_a_known_end_or_rejection(fleet, mail, monkeypatch):
    """A missing provider response must not hide a local expiry or a separate rejection."""
    _select_codex(fleet, monkeypatch)
    end = _end_in(fleet, 24)
    silent = _login(UNANSWERED, ends_at=end)
    fleet.logins["b-sub"] = [silent]
    fleet.run()
    fleet.run(22 * 60)
    assert len(mail) == 2 and all(end in message.get_content() for message in mail)
    fleet.logins["b-sub"] = [_login(REJECTED, 7, ends_at=end), silent]
    fleet.run()
    assert len(mail) == 3 and "sign in again" in mail[-1].get_content()


def test_codex_without_an_end_keeps_the_earlier_reminder(fleet, mail, monkeypatch):
    """A lost login file cannot erase the reminder when the same end comes back."""
    _select_codex(fleet, monkeypatch)
    end = _end_in(fleet, 24)
    for row in (_login(ends_at=end), _login("codex_account_login_unreadable", ends_at=None), _login(ends_at=end)):
        fleet.logins["b-sub"] = [row]
        fleet.run()
    assert sum(end in message.get_content() for message in mail) == 1


def test_a_working_login_with_a_late_renewal_ends_an_undated_loss(fleet, mail, monkeypatch):
    """A renewal warning proves the file is back. A second loss must reach both channels."""
    _select_codex(fleet, monkeypatch)
    missing = _login("codex_account_not_logged_in", ends_at=None)
    late = _login("codex_account_renewal_late", 7)
    for row in (missing, late, missing):
        fleet.logins["b-sub"] = [row]
        fleet.run()
    assert sum("sign in again" in message.get_content() for message in mail) == 2
    assert len({key for key, _ in fleet.sent}) == 3


def test_renewal_problem_preserves_the_sign_in_reminder(fleet, mail, monkeypatch):
    """The eight-hour access end must not erase the earlier reminder for the same sign-in end."""
    end = _end_in(fleet, 24)
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {"logged_in": True, "expires_at": end})
    fleet.run()
    fleet.logins["a"] = [_login("claude_account_renewal_late", 7, "a", _end_in(fleet, 1))]
    fleet.run()
    _restart_collector()
    fleet.logins["a"] = [_login(account="a")]
    fleet.run()
    assert sum(end in message.get_content() for message in mail) == 1
    assert any("eight-hour access" in message.get_content() for message in mail)


@pytest.mark.parametrize("hours", [24, 2])
def test_owner_gets_each_expiry_stage_once_across_restart(fleet, mail, hours, monkeypatch):
    """A known end must reach the owner at each boundary, including the later stage after a restart."""
    end = _end_in(fleet, 25)
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {"logged_in": True, "expires_at": end})
    fleet.run(0)
    assert not mail
    fleet.run(60)
    if hours == 2:
        _restart_collector()
        fleet.run(22 * 60)
    assert len(mail) == (1 if hours == 24 else 2)
    body = mail[-1].get_content()
    assert all(value in body for value in ("Claude a", "main", end, f"{hours} hours", "sign in"))
    assert any(f"{hours} hours" in message for _, message in fleet.sent)
    _restart_collector()
    fleet.run()
    assert len(mail) == (1 if hours == 24 else 2)


@pytest.mark.parametrize("configured", [True, False])
def test_mail_failure_is_visible_on_signed_out_page_until_delivery(fleet, mail, monkeypatch, configured):
    """An SMTP refusal or absent configuration must remain visible through the real public projection and page."""
    fleet.logins["a"] = [_login("claude_account_credentials_missing", account="a", ends_at=None)]
    fleet.refuse = True
    if not configured:
        monkeypatch.delenv(notify.SMTP_TO_ENV)
    assert fleet.run() == 1
    logins = runtime_router._public_logins({"state": "ok", **account_logins._snapshot}, {})
    assert "private detail" not in json.dumps(logins) and "example.invalid" not in json.dumps(logins)
    script = """
const page = require(process.argv[1]);
const logins = JSON.parse(process.argv[2]);
for (const subs of [{providers: []}, null]) {
  const chips = page.subscriptionChips(subs, logins).join("");
  if (!chips.includes("Claude a") || !chips.includes("main")) throw Error("missing account or server");
  process.stdout.write(chips);
}
"""
    shown = subprocess.run(["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")), json.dumps(logins)],
                           capture_output=True, text=True, timeout=15, check=True).stdout
    assert shown.count("Owner email") == 2
    assert shown.count("refused" if configured else "not configured") == 2
    assert len(mail) == int(configured)
    fleet.refuse = False
    monkeypatch.setenv(notify.SMTP_TO_ENV, "owner@example.invalid")
    assert fleet.run() == 1
    assert len(mail) == int(configured) + 1
    assert not any(row.get("owner_email_error") for row in account_logins._snapshot["accounts"])


def test_unreadable_selection_covers_both_claude_logins_but_not_codex_or_silence(fleet, mail):
    """An unreadable selection cannot leave the CTO unprotected or turn a probe outage into a sign-in failure."""
    (fleet.config / "claude-account").write_text("invalid")
    for label in ("a", "b"):
        fleet.logins[label] = [_login("claude_account_credentials_missing", account=label, ends_at=None)]
    fleet.logins["b-sub"] = [_login(REJECTED)]
    fleet.run()
    assert len(mail) == 2 and all("Claude" in message["Subject"] for message in mail)
    fleet.logins["a"] = [_login("probe_failed", account="a", ends_at=None)]
    fleet.run(40)
    fleet.logins["a"] = [_login("claude_account_credentials_missing", account="a", ends_at=None)]
    fleet.run()
    assert len(mail) == 2


@pytest.mark.parametrize("lost_reply", [False, True])
def test_lost_smtp_reply_does_not_replay_mail_after_restart(fleet, mail, lost_reply):
    """A lost DATA reply is unconfirmed. A lost QUIT reply leaves the earlier acceptance intact."""
    fleet.lost_reply = lost_reply
    fleet.disconnect = not lost_reply
    fleet.logins["a"] = [_login("claude_account_login_rejected", 7, "a")]
    fleet.run()
    _restart_collector()
    fleet.run()
    assert len(mail) == 1
    row = next(row for row in account_logins._snapshot["accounts"] if row["account"] == "Claude a")
    assert row.get("owner_email_error") == ("unconfirmed" if lost_reply else None)


def test_mail_failures_do_not_depend_on_the_inbox_and_scanner_errors_stop_egress(fleet, mail, monkeypatch):
    """A broken inbox cannot silence the mail, and a failed scanner must never forward the alert."""
    fleet.logins["a"] = [_login("claude_account_login_rejected", 7, "a")]
    fleet.takes = False
    with monkeypatch.context() as scanner:
        scanner.setattr(notify, "scan_text", lambda *args, **kwargs: [object()])
        fleet.run()
        assert not mail
        assert any(row.get("owner_email_error") for row in account_logins._snapshot["accounts"])
    fleet.run()
    assert len(mail) == 1 and not fleet.sent
    fleet.takes = True
    fleet.run()
    assert len(mail) == len(fleet.sent) == 1


def test_one_broken_login_is_one_message_that_names_account_and_server(fleet):
    """Defect class: a broken login on main or on a server that cannot send stays silent, or floods the inbox."""
    fleet.servers.update({"peer-w": [_login(account="sub"), _login()], "peer-x": [_login(account="sub"), _login(REJECTED, 7)]})
    assert [fleet.run() for _ in range(2)] == [1, 1]
    assert all(part in fleet.sent[0][1] for part in ("Codex b on server peer-x", REJECTED, END))
    fleet.logins["sub"] = [_login("codex_account_login_expired", 8, "sub")]
    assert [fleet.run() for _ in range(2)] == [2, 2] and "Codex a on server main" in fleet.sent[1][1]
    account_logins._problems.clear()  # the Monitor starts again
    fleet.run()
    assert len({key for key, _ in fleet.sent}) == 2  # Fleet Comms takes a key once


@pytest.mark.parametrize(("again", "sent"), [
    ([_login(REJECTED, 9)], 2),  # it worked in between, and only the server saw that
    ([_login(REJECTED, None)], 1),  # the answer could not be kept, so its time is unknown
    ([_login("codex_account_login_expired", 7)], 2)])
def test_another_break_is_another_message(fleet, again, sent):
    """Defect class: the second break of a login is taken for the first one, or one break for two."""
    fleet.servers["peer-x"] = [_login(REJECTED, 7)]
    fleet.run()
    fleet.servers["peer-x"] = again
    assert fleet.run() == sent and len({key for key, _ in fleet.sent}) == sent


def test_a_login_that_goes_missing_twice_is_two_messages(fleet):
    """Defect class: without a file there is nothing that tells two losses apart, so the second one is silent."""
    for losses in (1, 2):
        fleet.logins["b-sub"] = [_login("codex_account_not_logged_in", ends_at=None)]
        assert [fleet.run() for _ in range(2)] == [losses, losses]
        fleet.logins["b-sub"] = [_login()]
        fleet.run()
    assert len({key for key, _ in fleet.sent}) == 2


@pytest.mark.parametrize("known", [True, False])
def test_only_a_long_outage_is_a_message(fleet, known):
    """Defect class: a short outage of a check or of a server is an alarm, or a long one stays silent because its clock
    starts again at every question."""
    fleet.servers["peer-w"] = [_login()]
    fleet.run()
    for sent in (1, 2):
        fleet.servers["peer-w"] = [_login(UNANSWERED, int(fleet.now) + 60 if known else None)]
        assert [fleet.run(minutes) for minutes in (1, 28, 3, 20)] == [sent - 1, sent - 1, sent, sent]
        fleet.servers["peer-w"] = [_login()]
        fleet.run()
    for sent in (3, 4):
        fleet.servers["peer-w"] = None
        assert [fleet.run(minutes) for minutes in (1, 28, 3, 20)] == [sent - 1, sent - 1, sent, sent]
        assert "server peer-w" in fleet.sent[-1][1] and "codex_account_server_silent" in fleet.sent[-1][1]
        fleet.servers["peer-w"] = [_login()]
        fleet.run()
    assert len({key for key, _ in fleet.sent}) == 4


def test_a_silent_server_does_not_end_what_it_said_before(fleet):
    """Defect class: a server without an answer looks repaired, so its broken login is told again after it is back."""
    for answer in ([_login("codex_account_not_logged_in")], None, [_login("codex_account_not_logged_in")]):
        fleet.servers["peer-w"] = answer
        assert fleet.run() == 1


def test_an_unanswered_question_does_not_end_a_loss(fleet):
    """Defect class (PR 3609 round 1): one login that gives no answer looks repaired, so its loss is told a second time, or
    the clock of its silence starts again when the reason of the silence changes."""
    lost, silent = {"logged_in": False}, {"logged_in": None, "error": "probe_failed"}
    for answer in (lost, silent, lost, silent, lost):
        fleet.native["AGY b"] = answer
        assert fleet.run() == 1
    fleet.native.clear()  # an answer that the login works does end it
    assert fleet.run() == 1
    fleet.native["AGY b"] = silent
    assert fleet.run() == 1
    fleet.native["AGY b"] = {**silent, "error": "unreadable_status"}
    assert [fleet.run(minutes) for minutes in (28, 3, 10)] == [1, 2, 2] and "unreadable_status" in fleet.sent[1][1]
    fleet.native["AGY b"] = lost
    assert fleet.run() == 3


def test_only_the_installed_service_sends_a_message(fleet, monkeypatch):
    """Defect class (#3609 on main): a test, a sweep of the routes or a Monitor from a checkout tells the owner about its
    own empty logins, or starts a process that is forbidden there; or the service itself sends nothing any more."""
    def run_as(name, packages):
        monkeypatch.setitem(sys.modules, "__main__", SimpleNamespace(__spec__=name and SimpleNamespace(name=name)))
        monkeypatch.setattr(account_logins, "sysconfig", SimpleNamespace(get_path=lambda kind: str(packages)))
        account_logins._problems.clear()
        return fleet.run()

    monkeypatch.setattr(account_logins, "_is_service", fleet.is_service)
    fleet.logins["b-sub"] = [_login(REJECTED, 7)]
    here = Path(account_logins.__file__).parents[2]
    for other in ("pytest.__main__", None, "lu_machinery.api.main"):
        assert run_as(other, here) == 0
    assert run_as(account_logins._SERVICE, here / "elsewhere") == 0
    assert account_logins._unsent == []
    assert run_as(account_logins._SERVICE, here) == 1


def test_a_message_is_sent_with_the_configured_interpreter(fleet, monkeypatch, tmp_path):
    """Defect class: the Monitor sends with its own interpreter, which Fleet Comms refuses, and no alarm ever arrives."""
    python = tmp_path / "python"
    python.symlink_to(sys.executable)
    monkeypatch.setenv("LU_PYTHON", str(python))
    fleet.logins["b-sub"] = [_login(REJECTED, 7)]
    assert fleet.run() == 1 and fleet.interpreters == [str(python)]
    monkeypatch.setenv("LU_PYTHON", str(tmp_path / "gone"))
    fleet.logins["b-sub"] = [_login(REJECTED, 9)]
    assert fleet.run() == 1 and len(account_logins._unsent) == 1  # kept for the next refresh


def test_the_service_is_started_by_the_name_that_may_send(monkeypatch):
    """Defect class: the collector gets another name, and no alarm about a sign-in is ever sent again."""
    from lu_machinery.api import snapshot_collector

    started = []
    monkeypatch.setattr(snapshot_collector.subprocess, "Popen", lambda argv, **options: started.append(argv))
    snapshot_collector.CollectorSubprocess._spawn(SimpleNamespace(db_path=Path("snapshots.sqlite3")))
    [argv] = started
    assert argv[argv.index("-m") + 1] == account_logins._SERVICE


def test_a_message_that_was_not_taken_is_sent_later(fleet):
    """Defect class: one failed message, and nobody ever hears of the broken login, above all if it works again soon."""
    fleet.takes, fleet.logins["b-sub"] = False, [_login(REJECTED, 7)]
    fleet.run()
    fleet.logins["b-sub"], fleet.takes = [_login()], True
    assert [fleet.run() for _ in range(2)] == [1, 1] and REJECTED in fleet.sent[0][1]


def test_a_missing_account_is_a_problem_only_where_it_was(fleet):
    """Defect class: a server that never had an account raises an alarm and shows it, or one that lost it does neither."""
    gone = [_login("codex_account_unbound", ends_at=None)]
    fleet.servers.update({"peer-w": gone, "peer-x": [_login()]})
    fleet.logins["b-sub"] = [_login("codex_account_binding_missing", ends_at=None)]
    assert fleet.run() == 0 and [row[0] for row in fleet.shown()] == ["peer-x"]
    fleet.servers["peer-x"] = gone
    assert fleet.run() == 1 and "Codex b on server peer-x" in fleet.sent[0][1]
    assert fleet.shown() == [("peer-x", "Codex b", None, None, "codex_account_unbound")]


def test_the_page_shows_every_server_with_its_own_state(fleet):
    """Defect class: the page shows main's login for every server, hides a server that went silent, lets a lesser problem
    cover a graver one, or publishes an unsafe server name."""
    assert account_logins.needed_sign_ins() is None  # nobody has asked yet
    silent = [("peer-w", name, None, None, "codex_account_server_silent") for name in ("Codex a", "Codex b")]
    fleet.servers["peer-w"] = None  # and it never answered since the Monitor started
    fleet.run()
    assert fleet.shown() == silent
    fleet.servers.update({"peer-w": [_login(account="sub"), _login(REJECTED, 7), _login(UNANSWERED, 8)],
                          "10.0.0.7": [_login("codex_account_renewal_late", 7)]})
    fleet.logins["sub"] = [_login(REJECTED, 7, "sub"), _login(UNANSWERED, 8, "sub")]
    fleet.run()
    [main] = [row for row in account_logins._snapshot["accounts"] if row["account"] == "Codex a"]
    assert (main["logged_in"], main["error"]) == (False, REJECTED)
    assert fleet.shown() == [("peer-w", "Codex a", True, END, None), ("peer-w", "Codex b", False, END, REJECTED),
                             ("another server", "Codex b", True, END, "codex_account_renewal_late")]
    fleet.servers.update({"peer-w": None, "10.0.0.7": [_login()]})
    fleet.run()
    assert fleet.shown() == [*silent, ("another server", "Codex b", True, END, None)]


def test_only_what_a_person_repairs_is_a_needed_sign_in(fleet):
    """Defect class: a repaired login stays on the Monitor's first line, or a fault that repairs itself gets there."""
    needed = {REJECTED: 1, "codex_account_login_expired": 1, "codex_account_not_logged_in": 1, "codex_account_renewal_unknown": 1,
              "codex_account_renewal_refused": 1, None: 0, UNANSWERED: 0, "codex_account_renewal_failed": 0,
              "codex_account_renewal_late": 0}
    for code, count in needed.items():
        fleet.servers["peer-x"], fleet.logins["sub"] = [_login(code, 7)], [_login(code, 7, "sub")]
        fleet.run()
        asked_at, rows = account_logins.needed_sign_ins()
        assert [(row["server"], row["account"]) for row in rows] == [("main", "Codex a"), ("peer-x", "Codex b")] * count
        assert abs((datetime.now(UTC) - asked_at).total_seconds()) < 60
    fleet.logins["sub"] = [_login(account="sub")]
    fleet.servers["peer-x"] = [_login(UNANSWERED, 8), _login("codex_account_renewal_unknown", 9)]  # one outage hides nothing
    fleet.run()
    [row] = account_logins.needed_sign_ins()[1]
    assert (row["server"], row["error"], row["logged_in"]) == ("peer-x", "codex_account_renewal_unknown", True)
    assert fleet.shown()[0][2:] == (None, END, UNANSWERED)


GEMINI_OUT = "agy_account_login_rejected"


@pytest.mark.parametrize("label", ["a", "b"])
def test_a_lost_gemini_login_is_one_message_per_account_and_server(fleet, label):
    """Defect class (#2942): only the default Gemini account of main is asked and nobody hears that it is signed out,
    account b or the second server has no row, or one loss is told at every refresh."""
    account = {"a": "AGY", "b": "AGY b"}[label]
    good = [_login(account=f"agy:{name}", ends_at=None) for name in ("a", "b")]
    fleet.servers["peer-x"] = good
    assert fleet.run() == 0 and fleet.asked.count(account) == 1
    assert [row[1:3] for row in fleet.shown()] == [("AGY", True), ("AGY b", True)]
    fleet.servers["peer-x"] = [_login(GEMINI_OUT if row["account"] == f"agy:{label}" else None, None, row["account"], None)
                               for row in good]
    fleet.native[account] = {"logged_in": False}
    assert [fleet.run() for _ in range(3)] == [2, 2, 2]
    assert sorted(message.split(":")[0] for _, message in fleet.sent) == [f"{account} on server {name}" for name in ("main", "peer-x")]
    assert ("peer-x", account, False, None, GEMINI_OUT) in fleet.shown()
    [row] = [row for row in account_logins._snapshot["accounts"] if row["account"] == account]
    assert row["logged_in"] is False and {row["account"] for row in account_logins.needed_sign_ins()[1]} == {account}
    fleet.native.clear()  # signed in again, and lost again: that is another incident
    assert fleet.run() == 2
    fleet.native[account] = {"logged_in": False}
    assert fleet.run() == 3


def test_a_gemini_account_without_an_answer_is_unknown_and_only_a_long_silence_is_told(fleet):
    """Defect class: an unanswered question reads as signed in or signed out, or one short outage is an alarm."""
    fleet.native["AGY b"] = {"logged_in": None, "error": "probe_failed"}
    assert [fleet.run(minutes) for minutes in (1, 28)] == [0, 0]
    [row] = [row for row in account_logins._snapshot["accounts"] if row["account"] == "AGY b"]
    assert row["logged_in"] is None and account_logins.needed_sign_ins()[1] == []
    assert fleet.run(3) == 1 and "AGY b on server main" in fleet.sent[0][1] and "probe_failed" in fleet.sent[0][1]


def test_the_page_shows_account_b_of_gemini_its_own_sign_in(fleet):
    """Defect class: account b's quota rows say that nobody reads their sign-in, show the one of account a, or hide the
    second server's when main has no such account."""
    fleet.native["AGY b"] = {"logged_in": False}
    fleet.servers["peer-x"] = [_login(account="agy:a", ends_at=None), _login(account="agy:b", ends_at=None)]
    fleet.run()
    script = """
const assert = require("node:assert/strict"), Machinery = require(process.argv[1]);
const logins = JSON.parse(process.argv[2]), shown = account => String(Machinery.signInCell(account, logins));
for (const quota of ["Gemini", "Claude/GPT"]) {
  assert.match(shown(`AGY ${quota}`), /main · signed in.*peer-x · signed in/);
  assert.match(shown(`AGY b ${quota}`), /main · SIGNED OUT.*peer-x · signed in/);
}
logins.accounts = [];
assert.match(shown("AGY b Gemini"), /^((?!main).)*peer-x · signed in/);
"""
    logins = runtime_router._public_logins({"state": "ok", **account_logins._snapshot}, {})
    result = subprocess.run(["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")), json.dumps(logins)],
                            capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr


def test_an_account_that_main_never_had_has_no_row_and_a_lost_one_is_told(fleet, monkeypatch):
    """Defect class: a fleet with one Gemini account reports the other one as broken, or nobody hears that an account's
    binding is gone."""
    def home(label):
        if label == "b":
            raise account_logins.AgyAccountRefused("agy_account_binding_missing")
        return Path("/home-of", label)

    bound = account_logins.agy_login_home
    monkeypatch.setattr(account_logins, "agy_login_home", home)
    assert fleet.run() == 0 and "AGY b" not in {row["account"] for row in account_logins._snapshot["accounts"]}
    monkeypatch.setattr(account_logins, "agy_login_home", bound)
    assert fleet.run() == 0 and "AGY b" in {row["account"] for row in account_logins._snapshot["accounts"]}
    monkeypatch.setattr(account_logins, "agy_login_home", home)
    assert fleet.run() == 1 and "AGY b on server main" in fleet.sent[0][1]


def test_each_gemini_account_is_asked_on_its_own_home(monkeypatch, tmp_path):
    """Defect class: account b's row shows the login of account a, or the reverse."""
    monkeypatch.setattr(account_logins, "_cli", lambda name: f"/opt/{name}")
    monkeypatch.setattr(account_logins, "ensure_scratch_root", lambda: tmp_path)
    monkeypatch.setattr(account_logins, "agy_login_home", lambda label: tmp_path / label)
    signed_out = {str(tmp_path / "b")}
    monkeypatch.setattr(account_logins, "_run", lambda argv, env, cwd, *, with_stderr: (
        (1, b"Error: Please sign in to view account usage.") if env["HOME"] in signed_out else
        (0, b'{"status":"SUCCESS","command":{"data":{"groups":[{"name":"Gemini","buckets":[]}]}}}')))
    assert [row["code"] for label in ("agy:a", "agy:b") for row in account_logins._agy_logins(label)] == [None, GEMINI_OUT]


@pytest.fixture
def claude_home(monkeypatch, tmp_path):
    """A real login of the default Claude account. ``asked`` counts each question to the provider about whose it is."""
    from lu_machinery.agent_runtime import attempt_boundary
    from lu_machinery.api import claude_account_usage

    person, organization = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    state = SimpleNamespace(asked=[], home=tmp_path / ".claude")
    state.home.mkdir(mode=0o700)
    credentials = state.home / ".credentials.json"

    def write(token):
        credentials.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": token * 30, "refreshToken": "r" * 30, "expiresAt": int((time.time() + 8 * 3600) * 1000),
            "scopes": ["user:inference"], "subscriptionType": "max"}}))
        credentials.chmod(0o600)

    write("t")
    (tmp_path / ".claude.json").write_text(json.dumps(
        {"oauthAccount": {"accountUuid": person, "organizationUuid": organization}}))
    (tmp_path / ".claude.json").chmod(0o600)

    def owner(*args, **options):
        state.asked.append(args)
        return person, {"uuid": organization, "organization_type": "claude_max"}

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(attempt_boundary, "_claude_selected_identity", owner)
    # The checked opener refuses every home below a shared temporary directory.
    monkeypatch.setattr(attempt_boundary, "_open_claude_directory", claude_account_usage._open_default_directory)
    monkeypatch.setattr(attempt_boundary, "refuse_claude_machine_policy", lambda: None)
    monkeypatch.setattr(attempt_boundary, "_refuse_profile_store", lambda env: None)
    monkeypatch.setattr(claude_account_usage, "_prove_owner", owner)
    monkeypatch.setattr(account_logins, "_cli", lambda name: f"/opt/{name}")
    monkeypatch.setattr(account_logins, "ensure_scratch_root", lambda: tmp_path)
    state.write = write
    state.status = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "accountUuid": person,
                               "configDirectory": str(state.home), "loginExpiresAt": END}).encode()
    monkeypatch.setattr(account_logins, "_run", lambda *args, **options: _completed(state.status))
    return state


def test_one_refresh_asks_once_whose_claude_login_it_is(claude_home, monkeypatch):
    """Defect class (PR 3609 round 1): the renewal check and the status check each ask the provider, so an outage between
    them makes a login unknown that was just accepted; or the answer about one login is used for its successor."""
    good = {"account": "a", "ends_at": END, "code": None, "since": None}
    assert account_logins._claude_logins("a") == [good] and len(claude_home.asked) == 1

    def replaced(*args, **options):
        claude_home.write("n")
        return _completed(claude_home.status)

    monkeypatch.setattr(account_logins, "_run", replaced)
    [row] = account_logins._claude_logins("a")
    assert (row["code"], row["ends_at"]) == ("claude_account_identity_unavailable", None)


def test_a_server_answers_for_everything_a_placed_run_signs_in_with(fleet, monkeypatch):
    """Defect class: a kind of sign-in that placed runs use is missing in the server's answer, one that never answers
    holds up or removes the others, or main's end for a Claude sign-in (weeks) differs from the server's (hours)."""
    from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS
    from lu_machinery.dispatcher import hands_ssh

    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {"logged_in": True, "expires_at": "2031-01-02T03:04:05Z"})
    monkeypatch.setattr(account_logins, "login_report", lambda label: (_ for _ in ()).throw(RuntimeError) if label == "sub" else [_login()])
    rows = {row["account"]: row for row in account_logins.placed_logins()}
    assert set(rows) == {"a", "b", "sub", "b-sub", *(f"agy:{label}" for label in AGY_ACCOUNT_LABELS)}
    assert rows["a"]["ends_at"] == "2031-01-02T03:04:05Z" and rows["sub"]["code"] == UNANSWERED
    assert all(hands_ssh._is_login_row(row) for row in rows.values())


def test_an_old_reading_is_unknown(fleet, monkeypatch):
    """Defect class: the refreshes stopped, and the page goes on to say "signed in"."""
    fleet.servers["peer-w"] = [_login()]
    fleet.run()
    shown = account_logins.logins_snapshot()
    assert {row["logged_in"] for row in shown["accounts"] + shown["servers"] if row["account"] != "Grok"} == {True}
    assert next(row for row in shown["accounts"] if row["account"] == "Grok")["error"] == "not_checked"
    old = datetime.fromtimestamp(time.time() - account_logins._OLD_S - 1, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(account_logins, "_snapshot", {**account_logins._snapshot, "read_at": old, "servers_read_at": old})
    shown = account_logins.logins_snapshot()
    assert {(row["logged_in"], row["error"], row["expires_at"]) for row in shown["accounts"] + shown["servers"]} == {
        (None, "reading_too_old", None)}


def test_a_stored_answer_that_nobody_renews_becomes_unknown(fleet):
    """Defect class (PR 3609 round 1): the collector stopped, and its stored copy goes on to say "signed in", or the state
    of the other servers counts as new because main's own was read later."""
    from starlette.requests import Request

    from lu_machinery.api import snapshot_store

    fleet.servers["peer-x"] = [_login(account="agy:b", ends_at=None)]
    fleet.run()
    read = 1.8e9

    def stamp(at):
        return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def served(age, **changed):
        answer = {**runtime_router._public_logins(
            {"state": "ok", **account_logins._snapshot, "read_at": stamp(read), "servers_read_at": stamp(read)}, {}), **changed}
        body = json.dumps({key: value for key, value in answer.items() if value is not None}).encode()
        record = snapshot_store.SnapshotRecord(
            key="runtime:logins", schema_version=1, status_code=200, content_type="application/json", headers={}, body=body,
            etag=snapshot_store.compute_etag(body), collected_at=read, observed_at=read, stale_after_s=1500.0,
            unavailable=False, payload_bytes=len(body), collect_ms=1.0)
        response = snapshot_store.build_snapshot_response(
            Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}),
            snapshot_store.SNAPSHOT_SPECS_BY_KEY["runtime:logins"], record, now=read + age)
        data = json.loads(response.body)
        assert response.headers["etag"] == snapshot_store.compute_etag(response.body)
        return [{(row["logged_in"], row["reason_code"]) for row in data[kind]} for kind in ("accounts", "servers")]

    good, good_with_grok, old = {(True, None)}, {(True, None), (None, "not_checked")}, {(None, "reading_too_old")}
    assert served(account_logins._OLD_S - 1) == [good_with_grok, good]
    assert served(account_logins._OLD_S + 1) == [old, old]
    assert served(60, servers_read_at=stamp(read - account_logins._OLD_S)) == [good_with_grok, old]
    assert served(account_logins._OLD_S + 1, servers_read_at=None) == [old, old]  # stored by an older Monitor


def test_grok_sign_in_skips_cli_while_closed_and_asks_at_most_hourly_when_open(fleet, monkeypatch, tmp_path):
    """Defect class (#3980): _grok_logins calls `grok models` while closed or more than once an hour when open."""
    from lu_machinery.api import state_router, subscription_usage, subscriptions

    cache = tmp_path / "codexbar.json"
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache))
    monkeypatch.setattr(subscription_usage, "get_provider_usage_data", lambda *_a, **_k: None)
    monkeypatch.setattr(account_logins, "grok_is_open", lambda: False)
    # Closed without a usage reading: no CLI call, no alarm, served as not_checked (non-problem).
    assert fleet.run() == 0 and fleet.asked.count("Grok") == 0
    pub = runtime_router._public_logins({"state": "ok", **account_logins._snapshot}, {})
    grok = next(row for row in pub["accounts"] if row["account"] == "Grok")
    assert (grok["logged_in"], grok["reason_code"]) == (None, "not_checked")
    pace_si = state_router._pace_sign_in("Grok bot", grok, "ok", datetime.now(UTC))
    assert (pace_si["status"], pace_si["problem"], pace_si["reason"]) == ("not_checked", False, "not_checked")
    # Closed with a fresh usage cache reading: reports signed in without running `grok models`.
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    cache.write_text(json.dumps({"written_at": now_iso, "pools": {"Grok+Cursor": {
        "read_at": now_iso, "usage": {"usage": {"primary": {"usedPercent": 20.0, "resetsAt": now_iso, "windowMinutes": 10080}}}}}}))
    assert fleet.run() == 0 and fleet.asked.count("Grok") == 0
    assert next(r for r in account_logins._snapshot["accounts"] if r["account"] == "Grok")["logged_in"] is True
    # Open: asks `grok models` once, then caches for a full hour across 10-minute refreshes (even on error).
    mono = [1000.0]
    monkeypatch.setattr(account_logins, "grok_is_open", lambda: True)
    monkeypatch.setattr(account_logins, "time", SimpleNamespace(time=lambda: fleet.now, monotonic=lambda: mono[0]))
    fleet.native["Grok"] = {"logged_in": None, "error": "probe_failed"}
    for _ in range(5):
        fleet.run()
        mono[0] += 600.0
    assert fleet.asked.count("Grok") == 1
    mono[0] = 1000.0 + account_logins.GROK_TTL_S
    fleet.native["Grok"] = {"logged_in": False}
    fleet.run()
    assert fleet.asked.count("Grok") == 2
    from lu_machinery.api import orient_steering
    _, brief_items = orient_steering._brief_sign_ins(
        SimpleNamespace(account_logins=account_logins, sanitize=SimpleNamespace(opaque_host_id=lambda _s: True)), datetime.now(UTC))
    assert any("Grok" in item["title"] for item in brief_items)
    monkeypatch.setattr(account_logins, "grok_is_open", lambda: False)
    assert not any(row["account"] == "Grok" for row in account_logins.needed_sign_ins()[1])


def test_a_stale_pace_copy_names_no_sign_in_state():
    """Defect class (PR 3609 round 1): the pace view stopped, and its rows go on to say "signed in"."""
    from lu_machinery.api import snapshot_store

    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY["state:pace:v1"]
    body = json.dumps({"accounts": [{"account": "AGY b", "sign_in": {"status": "signed_in", "logged_in": True}}]}).encode()
    record = SimpleNamespace(body=body, etag="x", collected_at=0.0, stale_after_s=spec.stale_after_s, unavailable=False)
    aged, _, stale = snapshot_store._apply_dynamic_aging(spec, record, spec.stale_after_s + 1, {}, spec.stale_after_s + 1)
    [row] = json.loads(aged)["accounts"]
    assert stale and (row["sign_in"]["status"], row["sign_in"]["logged_in"]) == ("unknown", None)


def test_the_page_has_a_row_for_a_sign_in_that_only_the_second_server_has(monkeypatch):
    """Defect class (PR 3609 round 1): main has no Gemini account b, so the page hides that the second server lost it; or
    an account that has its own rows gets another one."""
    from lu_machinery.api import state_router, subscriptions

    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)

    script = """
const fs = require("fs");
globalThis.Machinery = require(process.argv[1]);
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const reading = {ageHeader: "0", receivedAt: Date.now()};
console.log(Machinery.renderPaceTable(input, reading, Date.now()));
"""
    logins = {"state": "ok", "accounts": [{"account": "AGY", "logged_in": True}], "servers": [
        {"server": "peer-x", "account": name, "logged_in": name == "AGY"} for name in ("AGY", "AGY b")]}
    account = {"account": "AGY Gemini", "reading": {}, "plan": {}}

    def render(include_peer):
        accounts = [account]
        if include_peer:
            accounts.append({"account": "AGY b Gemini", "reading": {}, "plan": {}})
        pace = state_router.build_pace_snapshot(
            snapshot={"providers": [{"provider": "agy", "accounts": accounts}]},
            pool_states={}, logins=logins,
        )
        page = subprocess.run(
            ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js"))],
            input=json.dumps(pace),
            capture_output=True, text=True, check=True, timeout=15).stdout
        head_cells = page.split("<thead>", 1)[1].split("</thead>", 1)[0].count("<th")
        matched = [
            row.split("</tr>", 1)[0]
            for row in page.split("<tr")[1:]
            if 'data-label="Sign-in"' in row.split("</tr>", 1)[0]
            and ("AGY b" in row.split("</tr>", 1)[0] or "account b" in row.split("</tr>", 1)[0])
        ]
        return head_cells, matched

    head_cells, [row] = render(False)
    assert "peer-x · SIGNED OUT" in row and row.count("<td") == head_cells
    _, [row] = render(True)  # then it has a row of its own already
    assert "Gemini account b (Gemini)" in row and "peer-x · SIGNED OUT" in row


def test_main_loses_only_the_answers_that_take_too_long(fleet, monkeypatch):
    """Defect class: one login that never answers holds up the others for a time limit each, or an answer that comes
    after the limit changes what the page or the alarm already used."""
    release = threading.Event()
    monkeypatch.setattr(account_logins, "_PROBE_TIMEOUT_S", -4.8)

    def late(label):
        release.wait(30)
        return [_login(account=label)]

    monkeypatch.setattr(account_logins, "claude_login_report", late)
    rows = account_logins._probe_all(account_logins._LOGIN_NAMES)
    before = [dict(row) for row in rows]
    release.set()
    assert {row["account"]: row["code"] for row in rows}.items() >= {"a": "probe_timeout", "b": "probe_timeout", "b-sub": None}.items()
    assert rows == before


def test_an_answer_after_the_limit_counts_for_nothing_while_others_are_still_waited_for(fleet, monkeypatch):
    """Defect class (PR 3609 round 1): whether a late answer is used depends on which login the refresh collects last."""
    monkeypatch.setattr(account_logins, "_PROBE_TIMEOUT_S", -4.8)
    real_join, late_done = threading.Thread.join, threading.Event()
    past = threading.Event()

    def late(label):
        past.wait(30)
        return [_login(account=label)]

    def join(thread, timeout=None):
        real_join(thread, timeout)
        if thread.is_alive() and not past.is_set():  # its time is over; now it answers before anything is collected
            past.set()
            real_join(thread, 30)
            late_done.set()

    monkeypatch.setattr(threading.Thread, "join", join)
    monkeypatch.setattr(account_logins, "claude_login_report", late)
    rows = {row["account"]: row["code"] for row in account_logins._probe_all(account_logins._LOGIN_NAMES)}
    assert late_done.is_set() and rows["a"] == "probe_timeout" and rows["b-sub"] is None


def _end_in(fleet, hours):
    return datetime.fromtimestamp(fleet.now + hours * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize(("server", "account", "name"), [
    ("main", "b-sub", "Codex b"), ("peer-x", "b-sub", "Codex b"), ("peer-x", "a", "Claude a")])
def test_a_known_end_is_told_a_day_and_two_hours_before(fleet, server, account, name):
    """Defect class (#2942): a sign-in ends overnight and nobody was told, or a reminder comes at every refresh or again
    after a restart of the Monitor."""
    end, row = _end_in(fleet, 30), None
    row = [_login(account=account, ends_at=end)]
    fleet.servers["peer-x"] = row if server == "peer-x" else []
    if server == "main":
        fleet.logins[account] = row
    hours_left, told = 30.0, {}
    while hours_left > 0.5:
        before = len(fleet.sent)
        fleet.run(30)
        hours_left -= 0.5
        if len(fleet.sent) > before:
            told[hours_left] = fleet.sent[-1][1]
    assert list(told) == [24.0, 2.0] and all("the sign-in ends at" in text for text in told.values())
    assert all(f"{name} on server {server}" in text and end in text for text in told.values())
    account_logins._told_ends.clear()  # the Monitor starts again
    fleet.run(1)
    assert len(fleet.sent) == 3 and len({key for key, _ in fleet.sent}) == 2  # Fleet Comms takes a key once


def test_a_renewed_sign_in_is_not_announced_any_more(fleet):
    """Defect class: the message for two hours comes although the login was renewed, also when it waited for Fleet Comms."""
    fleet.logins["b-sub"] = [_login(ends_at=_end_in(fleet, 24))]
    assert fleet.run() == 1
    fleet.logins["b-sub"] = [_login(ends_at=_end_in(fleet, 240))]
    assert fleet.run(23 * 60) == 1
    fleet.logins["b-sub"], fleet.takes = [_login(ends_at=_end_in(fleet, 2))], False
    fleet.run()
    fleet.takes = True
    assert fleet.run() == 2  # made again while it is true
    fleet.logins["b-sub"], fleet.takes = [_login(ends_at=_end_in(fleet, 2))], False
    fleet.run()
    fleet.logins["b-sub"], fleet.takes = [_login(ends_at=_end_in(fleet, 240))], True
    assert fleet.run() == 2


def test_a_slow_delivery_does_not_make_a_message_due(fleet, monkeypatch):
    """Defect class (PR 3615 round 1): the alarms before it take a while to send, so an end that was further away when the
    login was read is announced, although the login was renewed meanwhile."""
    raise_alarms = account_logins._raise_alarms

    def slow(answers):
        raise_alarms(answers)
        fleet.now += 35

    monkeypatch.setattr(account_logins, "_raise_alarms", slow)
    fleet.logins["b-sub"] = [_login(ends_at=_end_in(fleet, 3))]
    assert fleet.run(0) == 1 and "in less than 24 hours" in fleet.sent[0][1]
    fleet.logins["b-sub"] = [_login(ends_at=_end_in(fleet, 2 + 10 / 3600))]
    account_logins._told_ends.add(("main", "b-sub", _end_in(fleet, 2 + 10 / 3600), 24))
    assert fleet.run(0) == 1
    fleet.logins["b-sub"] = [_login(ends_at=_end_in(fleet, 240))]
    assert fleet.run() == 1


def test_claudes_eight_hours_are_told_only_when_the_timer_did_not_renew_them(fleet, monkeypatch):
    """Defect class: every Claude access, which a timer renews within its eight hours, is announced as an ending sign-in,
    or nobody hears that its renewal failed and it ends soon."""
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {"logged_in": True, "expires_at": _end_in(fleet, 500)})
    fleet.logins["b"] = [_login(account="b", ends_at=_end_in(fleet, 1.5))]  # the report names the access
    assert fleet.run() == 0
    late = _login("claude_account_renewal_late", 7, "b", _end_in(fleet, 5))
    fleet.logins["b"] = [late]
    assert [fleet.run(), fleet.run()] == [1, 1] and "claude_account_renewal_late" in fleet.sent[0][1]
    assert fleet.run(3 * 60) == 2 and "in less than 2 hours" in fleet.sent[1][1]
    assert "eight-hour access ends" in fleet.sent[1][1] and "sign-in ends" not in fleet.sent[1][1]  # nobody has to sign in
    fleet.logins["b"] = [_login("claude_account_policy_cache_present", None, "b", _end_in(fleet, 1.5))]
    assert [fleet.run(), fleet.run()] == [3, 3]  # another fault: the alarm is enough, the access may well be renewed


def test_a_broken_or_silent_login_gets_no_reminder(fleet):
    """Defect class: a login that is signed out already is announced as one that works until its end, or a server that
    does not answer is judged by an end it named long ago."""
    fleet.servers["peer-x"] = [_login(REJECTED, 7, ends_at=_end_in(fleet, 23)), _login(UNANSWERED, ends_at=_end_in(fleet, 23))]
    assert fleet.run() == 1 and REJECTED in fleet.sent[0][1]
    fleet.servers["peer-x"] = [_login(ends_at=_end_in(fleet, 24.1))]
    assert fleet.run(1) == 1
    fleet.servers["peer-x"] = None
    assert fleet.run(20) == 1


def test_a_check_that_hangs_on_main_is_an_outage(fleet, monkeypatch):
    """Defect class: a check that never ends leaves no row, and no row reads as no problem."""
    monkeypatch.setattr(account_logins, "login_report", lambda label: (_ for _ in ()).throw(RuntimeError) if label == "sub" else [_login()])
    fleet.run()
    assert fleet.run(31) == 1 and "Codex a on server main" in fleet.sent[0][1] and UNANSWERED in fleet.sent[0][1]


def test_probe_output_over_the_cap_is_unknown_and_not_kept(tmp_path, monkeypatch):
    """Defect class: an unbounded CLI output is buffered whole in the API process."""
    cap = account_logins._MAX_OUTPUT_BYTES
    noisy = [sys.executable, "-c", f"import os; os.write(1, b'x' * {cap + 1}); os.write(2, b'e' * {cap + 1})"]
    assert account_logins._run(noisy, {}, tmp_path, with_stderr=True) is None
    quiet = [sys.executable, "-c", "import os, sys; os.write(1, b'ok'); os.write(2, b'warn'); sys.exit(3)"]
    # The portable completion proof also works on Python builds without pidfd_open.
    monkeypatch.delattr(account_logins.os, "pidfd_open", raising=False)
    assert account_logins._run(quiet, {}, tmp_path, with_stderr=False) == (3, b"ok")


def _gone_or_zombie(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return True
    return state == "Z"


def test_incomplete_probe_is_unknown_and_leaves_no_process_or_reader(tmp_path, monkeypatch):
    """Defect class: a late, failed-read or descendant-held probe reads as complete, or leaks its process or reader."""
    monkeypatch.setattr(account_logins, "_PROBE_TIMEOUT_S", 1.0)
    valid = 'os.write(1, b\'{"loggedIn": true}\')'
    # Output complete and the pipe closed before the deadline, but the exit comes after it.
    late = [sys.executable, "-c", f"import os, time; {valid}; time.sleep(0.6); os.close(1); time.sleep(0.6)"]
    started = time.monotonic()
    assert account_logins._run(late, {}, tmp_path, with_stderr=False) is None
    assert time.monotonic() - started < 2.5
    marker = tmp_path / "descendant.pid"
    holder = [sys.executable, "-c",
              f"import os, time; {valid}\nif os.fork() == 0:\n    open({str(marker)!r}, 'w').write(str(os.getpid())); "
              "time.sleep(30)\nos._exit(0)"]
    before = {thread.name for thread in threading.enumerate()}
    assert account_logins._run(holder, {}, tmp_path, with_stderr=False) is None
    descendant = int(marker.read_text())
    deadline = time.monotonic() + 3
    while not _gone_or_zombie(descendant) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone_or_zombie(descendant)
    assert {thread.name for thread in threading.enumerate()} <= before
    # A read error is unknown, never the bytes read so far. Popen's own error
    # pipe read asks for at most 50000 bytes; the probe asks for more.
    real_read = account_logins.os.read

    def failing_read(fd: int, size: int) -> bytes:
        if size > 50000:
            raise OSError(5, "Input/output error")
        return real_read(fd, size)

    monkeypatch.setattr(account_logins.os, "read", failing_read)
    ok = [sys.executable, "-c", f"import os; {valid}"]
    assert account_logins._run(ok, {}, tmp_path, with_stderr=False) is None


@pytest.mark.parametrize(
    "content",
    ['{"grok": "soon"}', '{"grok": 20301231}', "[]", "not json", '{"grok": "2030-01-01"}' + " " * 5000],
    ids=["text-date", "number", "array", "not-json", "oversize"],
)
def test_subscription_ends_never_invents_a_date(tmp_path, monkeypatch, content):
    """Defect class: an invalid end-date file yields a date anyway."""
    path = tmp_path / "subscription_ends.json"
    path.write_text(content)
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(path))
    assert account_logins.subscription_ends() == {"ends": {}, "reason": "invalid"}
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(tmp_path / "missing.json"))
    assert account_logins.subscription_ends() == {"ends": {}, "reason": "not_configured"}
    path.write_text('{"grok": "2030-01-01", "muse": null}')
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(path))
    assert account_logins.subscription_ends(today=date(2030, 1, 2)) == {
        "ends": {"grok": {"ends_on": "2030-01-01", "ended": True}, "muse": {"ends_on": None, "ended": False}},
        "reason": None,
    }
    assert Path(path).read_text()  # the reader never rewrites the operator's file


def _write_facts(tmp_path, monkeypatch, content: str) -> Path:
    path = tmp_path / "plan_facts.json"
    path.write_text(content)
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(path))
    return path


@pytest.mark.parametrize(
    "content",
    [
        '{"claude_a": {"renews_on": "2030-02-30"}}',
        '{"claude_a": {"renews_on": null}}',
        '{"claude_a": {"plan": "x", "colour": "red"}}',
        '{"claude_a": {"plan": "' + "x" * 41 + '"}}',
        '{"claude_a": {"banked_resets": {"kind": "weekly", "count": 1}}}',
        '{"claude_a": {"banked_resets": [{"kind": "weekly"}]}}',
        '{"claude_a": {"banked_resets": [{"count": -1}]}}',
        '{"claude_a": {"banked_resets": [{"count": true}]}}',
        '{"claude_a": {"banked_resets": [{"count": 1, "expires_on": "soon"}]}}',
        '{"claude_a": {"banked_resets": [{"count": 1, "note": "x"}]}}',
        '{"claude_a": 3}',
    ],
    ids=["impossible-date", "null-renewal", "unknown-field", "long-plan", "banked-not-list", "banked-no-count",
         "negative-count", "boolean-count", "bad-expiry", "unknown-banked-field", "number-pool"],
)
def test_plan_facts_per_pool_fields_are_validated(tmp_path, monkeypatch, content):
    """Defect class: a malformed per-pool plan-facts entry yields an invented value or an error instead of
    reason=invalid with every plan field unknown, or the older end-date form stops reading."""
    _write_facts(tmp_path, monkeypatch, content)
    assert account_logins.plan_facts(today=date(2030, 1, 10)) == {"pools": {}, "reason": "invalid"}
    assert account_logins.subscription_ends(today=date(2030, 1, 10)) == {"ends": {}, "reason": "invalid"}

    path = _write_facts(tmp_path, monkeypatch, json.dumps({
        "claude_a": {"plan": "Plan A", "renews_on": "2030-01-20",
                     "banked_resets": [{"kind": "weekly", "count": 2, "expires_on": "2030-02-01"},
                                       {"count": 1, "expires_on": "2030-01-01"}]},
        "codex_b": {"banked_resets": []},
        "grok": {"ends_on": "2030-01-31"},
        "muse": None,
    }))
    facts = account_logins.plan_facts(today=date(2030, 1, 10))
    assert facts["reason"] is None
    claude = facts["pools"]["claude_a"]
    assert (claude["plan"], claude["next_renewal_on"], claude["days_to_renewal"], claude["cancelled"]) == (
        "Plan A", "2030-01-20", 10, False)
    assert claude["banked_resets"] == [
        {"kind": "weekly", "count": 2, "expires_on": "2030-02-01", "expired": False},
        {"kind": None, "count": 1, "expires_on": "2030-01-01", "expired": True},
    ]
    assert facts["pools"]["codex_b"]["banked_resets"] == []  # a known zero, not unknown
    assert facts["pools"]["codex_b"]["plan"] is None and facts["pools"]["codex_b"]["next_renewal_on"] is None
    grok = facts["pools"]["grok"]
    assert (grok["cancelled"], grok["ends_on"], grok["days_to_end"], grok["ended"], grok["next_renewal_on"]) == (
        True, "2030-01-31", 21, False, None)
    assert account_logins.subscription_ends(today=date(2030, 1, 10)) == {
        "ends": {"grok": {"ends_on": "2030-01-31", "ended": False}, "muse": {"ends_on": None, "ended": False}},
        "reason": None,
    }
    assert json.loads(path.read_text())["muse"] is None  # the reader never rewrites the operator's file


@pytest.mark.parametrize(
    ("anchor", "today", "expected"),
    [
        (date(2030, 1, 15), date(2030, 1, 15), date(2030, 1, 15)),
        (date(2030, 1, 15), date(2030, 1, 16), date(2030, 2, 15)),
        (date(2029, 11, 20), date(2030, 1, 25), date(2030, 2, 20)),
        (date(2030, 1, 31), date(2030, 2, 10), date(2030, 2, 28)),
        (date(2030, 1, 31), date(2030, 3, 1), date(2030, 3, 31)),
        (date(2031, 12, 31), date(2032, 2, 1), date(2032, 2, 29)),
        (date(2030, 6, 1), date(2030, 1, 10), date(2030, 6, 1)),
        (date(2029, 12, 5), date(2030, 1, 6), date(2030, 2, 5)),
    ],
    ids=["same-day", "day-after", "months-old", "month-end-short", "month-end-long", "leap", "future", "year-wrap"],
)
def test_next_renewal_rolls_forward_by_month(tmp_path, monkeypatch, anchor, today, expected):
    """Defect class: a past monthly renewal anchor is reported as the next renewal, or a month-end anchor
    (the 31st) skips or overflows a month."""
    assert account_logins._next_monthly(anchor, today) == expected
    _write_facts(tmp_path, monkeypatch, json.dumps({"codex_a": {"renews_on": anchor.isoformat()},
                                                    "grok": {"renews_on": anchor.isoformat(), "ends_on": None}}))
    pools = account_logins.plan_facts(today=today)["pools"]
    assert pools["codex_a"]["next_renewal_on"] == expected.isoformat()
    assert pools["codex_a"]["days_to_renewal"] == (expected - today).days
    assert pools["grok"]["next_renewal_on"] is None  # a cancelled plan does not renew


_NOW = "2030-01-01T12:00:00Z"


def _cache_pool(read_at: str | None, weekly_used: float, *, error: str | None = None, **report) -> dict:
    usage = {
        "primary": {"windowMinutes": 300, "usedPercent": 40},
        "secondary": {"windowMinutes": 10080, "usedPercent": weekly_used, "resetsAt": "2030-01-03T00:00:00Z",
                      "resetDescription": "resets Jan 3"},
        "extraRateWindows": [{"title": "Fable only", "window": {"windowMinutes": 10080, "usedPercent": 2,
                                                                 "resetsAt": "2030-01-03T00:00:00Z"}}],
        "accountEmail": "person@example.invalid",
    }
    entry = {
        "usage": {"usage": usage, "rateWindowLabels": {"primary": "Session", "secondary": "Weekly"},
                  "pace": {"secondary": {"deltaPercent": -8, "expectedUsedPercent": 44, "willLastToReset": True,
                                         "summary": "8% in reserve | Expected 44% used | Lasts until reset"}},
                  **report},
        "read_at": read_at, "error": error, "error_at": _NOW if error else None,
    }
    return entry


def _agy_pool(read_at: str) -> dict:
    def window(minutes: int, used: float, resets_at: str) -> dict:
        return {"windowMinutes": minutes, "usedPercent": used, "resetsAt": resets_at,
                "resetDescription": "refresh for person@example.invalid"}

    extra = [
        {"title": "Gemini 5-hour", "window": window(300, 18, "2030-01-01T14:00:00Z")},
        {"title": "Gemini weekly", "window": window(10080, 90, "2030-01-03T00:00:00Z")},
        {"title": "Claude/GPT 5-hour", "window": window(300, 3, "2030-01-01T15:00:00Z")},
        {"title": "Claude/GPT weekly", "window": window(10080, 20, "2030-01-03T00:00:00Z")},
    ]
    usage = {"primary": window(10080, 90, "2030-01-03T00:00:00Z"), "secondary": window(10080, 20, "2030-01-03T00:00:00Z"),
             "extraRateWindows": extra}
    return {"read_at": read_at, "usage": {"usage": usage}, "error": None, "error_at": None}


@pytest.fixture
def usage_files(tmp_path, monkeypatch):
    from lu_machinery.api import claude_account_usage, state_helpers, subscription_usage

    deficit = {"secondary": {"deltaPercent": 18, "expectedUsedPercent": 35, "willLastToReset": False,
                             "etaSeconds": 7200, "summary": "18% in deficit"}}
    cache = {"written_at": _NOW, "pools": {
        "Claude a": _cache_pool("2030-01-01T11:59:00Z", 36),
        "Claude b": _cache_pool("2030-01-01T11:30:00Z", 53, pace=deficit),
        "Codex a": _cache_pool(None, 0, error="TimeoutExpired: person@example.invalid"),
        "Grok+Cursor": _cache_pool("2030-01-01T11:58:00Z", 14),
        "AGY": _agy_pool("2030-01-01T11:57:00Z"),
    }}
    # A Claude or Codex 300-minute window is never published, wherever the cache puts it.
    claude_usage = cache["pools"]["Claude a"]["usage"]
    claude_usage["usage"]["tertiary"] = {"windowMinutes": 300, "usedPercent": 70}
    claude_usage["usage"]["extraRateWindows"].append({"title": "Session", "window": {"windowMinutes": 300, "usedPercent": 60}})
    claude_usage["openaiDashboard"] = {"codeReviewLimit": {"windowMinutes": 300, "usedPercent": 77}}
    # Email-shaped free text is dropped wherever it appears.
    cache["pools"]["Grok+Cursor"]["usage"]["usage"]["details"] = [
        {"rows": [{"label": "Cursor", "value": "14%"}, {"label": "person@example.invalid", "value": "1%"}]}]
    path = tmp_path / "codexbar.json"
    path.write_text(json.dumps(cache))
    monkeypatch.setenv("LU_USAGE_CACHE_FILE", str(path))
    # The validated Monitor samples supersede the external writer's Claude rows.
    # Distinct values and timestamps prevent a stale file or the other account
    # from masquerading as the selected account's observation.
    monkeypatch.setattr(claude_account_usage, "claude_accounts_snapshot", lambda **_kw: {
        "claude:a": {"status": "ok", "stale": False, "updated": "2030-01-01T11:59:00Z", "age_s": 60,
                     "provider_usage": {"windows": {"weekly": {"window_minutes": 10080, "used_pct": 36,
                                          "resets_at": "2030-01-03T00:00:00Z"}},
                                        "fable_weekly": {"window_minutes": 10080, "used_pct": 2}}},
        "claude:b": {"status": "stale", "stale": True, "updated": "2030-01-01T11:30:00Z", "age_s": 1800,
                     "provider_usage": {"windows": {"weekly": {"window_minutes": 10080, "used_pct": 90,
                                          "resets_at": "2030-01-03T00:00:00Z"}}}},
    })
    _write_facts(tmp_path, monkeypatch, '{"claude_a": {"plan": "Plan A", "renews_on": "2029-12-15"}}')
    # No Monitor reading in this process, and no probe may start.
    probes = []
    monkeypatch.setattr(subscription_usage, "_last_good_data", {})
    monkeypatch.setattr(subscription_usage, "_last_failure_data", {})
    monkeypatch.setattr(subscription_usage, "trigger_background_refresh", lambda *a, **k: probes.append(a))
    monkeypatch.setattr(subscription_usage, "fetch_provider_usage", lambda *a, **k: probes.append(a))
    monkeypatch.setenv("CODEXBAR_ON_DEMAND_REFRESH", "1")
    state_helpers.cache_invalidate("codexbar_usage:")
    yield SimpleNamespace(cache=path, probes=probes, tmp=tmp_path)
    state_helpers.cache_invalidate("codexbar_usage:")


def _accounts(snapshot: dict) -> dict:
    return {row["account"]: row for provider in snapshot["providers"] for row in provider["accounts"]}


def _subscription_heading(monkeypatch, providers):
    from lu_machinery.api import runtime_router

    monkeypatch.setattr(runtime_router.subscriptions, "subscriptions_snapshot", lambda providers=providers: {
        "generated_at": _NOW, "stale_after_s": 900,
        "sources": {"usage_cache": {"status": "ok"}, "plan_facts": {"status": "ok", "reason": None}},
        "providers": providers,
    })
    response = runtime_router.runtime_subscriptions()
    return response.headers, json.loads(response.body)


def _heading_provider(provider, account, status, age, *, ended=False, reason=None):
    return {"provider": provider, "label": provider, "accounts": [{
        "account": account,
        "source": "monitor" if provider == "claude" else "usage_cache",
        "reading": {"status": status, "age_s": age, "read_at": _NOW, "reason": reason},
        "plan": {"status": "ok", "ended": ended},
    }]}


def test_subscriptions_view_is_cache_only_and_marks_missing_stale_unknown(usage_files, monkeypatch):
    """Defect class: a missing, stale (over 15 minutes) or failed cache pool shows its numbers as current or
    as zero, or the view starts a provider probe on the request path. Defect class: one unknown subscription
    reading marks the panel heading unavailable and drops its age while other rows are fresh."""
    from datetime import UTC, datetime

    from lu_machinery.api import subscriptions

    now = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    snapshot = subscriptions.subscriptions_snapshot(now=now)
    rows = _accounts(snapshot)
    assert usage_files.probes == []
    assert [p["provider"] for p in snapshot["providers"]] == ["claude", "codex", "agy", "grok"]
    assert set(rows) == {"Claude a", "Claude b", "Codex a", "Codex b", "AGY Gemini", "AGY Claude/GPT", "Grok bot"}

    claude = rows["Claude a"]
    assert (claude["reading"]["status"], claude["reading"]["age_s"]) == ("fresh", 60)
    assert (claude["weekly"]["left_pct"], claude["weekly"]["resets_at"], claude["weekly"]["resets_in_s"]) == (
        64.0, "2030-01-03T00:00:00Z", 129600)
    assert (claude["pace"]["state"], claude["pace"]["headroom_pct"], claude["pace"]["lasts_to_reset"]) == ("reserve", 42.6, True)
    # Claude and Codex report no real 5-hour window: never a number, wherever the cache puts one.
    assert claude["session"] == {"status": "unknown", "reason": "not_reported"}
    assert [(w["label"], w["left_pct"]) for w in claude["extra_windows"]] == [("Fable only", 98.0)]
    assert (claude["plan"]["name"], claude["plan"]["next_renewal_on"]) == ("Plan A", "2030-01-15")
    assert claude["banked_resets"] == {"status": "unknown", "reason": "not_in_plan_facts"}

    stale = rows["Claude b"]
    assert (stale["reading"]["status"], stale["weekly"]["left_pct"]) == ("stale", 10.0)
    assert (stale["pace"]["state"], stale["pace"]["headroom_pct"], stale["pace"]["lasts_to_reset"]) == (
        "deficit", -11.7, False)

    # Each AGY quota group reads its own titled windows; CodexBar has no AGY pace, so it is computed.
    gemini, other = rows["AGY Gemini"], rows["AGY Claude/GPT"]
    assert (gemini["reading"]["status"], gemini["weekly"]["left_pct"], gemini["session"]["left_pct"]) == ("fresh", 10.0, 82.0)
    assert (other["weekly"]["left_pct"], other["session"]["left_pct"], other["session"]["resets_at"]) == (
        80.0, 97.0, "2030-01-01T15:00:00Z")
    assert (gemini["pace"]["source"], gemini["pace"]["state"], gemini["pace"]["lasts_to_reset"]) == ("computed", "deficit", False)
    assert gemini["extra_windows"] == [] and gemini["weekly"]["reset_description"] is None
    assert [row["label"] for row in rows["Grok bot"]["breakdown"]] == ["Cursor"]

    for name, reason in (("Codex a", "no_reading"), ("Codex b", "no_reading")):
        row = rows[name]
        assert row["reading"]["status"] == "unknown", name
        for section in ("weekly", "pace", "session", "credits"):
            assert row[section] == {"status": "unknown", "reason": reason}, (name, section)
    assert rows["Codex a"]["reading"]["last_refresh_error"] == {"at": _NOW, "kind": "TimeoutExpired"}
    assert rows["Grok bot"]["plan"] == {"status": "unknown", "reason": "not_in_plan_facts", "name": None,
                                           "name_source": None}
    assert "example.invalid" not in json.dumps(snapshot)

    # A missing cache or an invalid plan-facts file is unknown with a reason, never an error.
    monkeypatch.setenv("LU_USAGE_CACHE_FILE", str(usage_files.tmp / "missing.json"))
    _write_facts(usage_files.tmp, monkeypatch, "not json")
    broken = subscriptions.subscriptions_snapshot(now=now)
    assert broken["sources"] == {"usage_cache": {"status": "missing", "written_at": None},
                                 "plan_facts": {"status": "unknown", "reason": "invalid"}}
    assert _accounts(broken)["Claude a"]["reading"]["status"] == "fresh"
    assert _accounts(broken)["Codex a"]["reading"]["reason"] == "usage_cache_missing"
    assert _accounts(broken)["Claude a"]["plan"]["reason"] == "invalid"
    assert usage_files.probes == []

    # Heading cases. An ended unknown account is not a reading the panel shows.
    fresh = _heading_provider("codex", "Codex a", "fresh", 60)
    also_fresh = _heading_provider("claude", "Claude a", "fresh", 45)
    ended_unknown = _heading_provider("agy", "AGY Gemini", "unknown", None, reason="provider_error", ended=True)
    headers, _body = _subscription_heading(monkeypatch, [fresh, also_fresh, ended_unknown])
    assert (headers["X-Snapshot-State"], headers["X-Snapshot-Age-S"]) == ("fresh", "60.000")

    # One unknown account beside a fresh row is stale at that row's age.
    agy_unknown = _heading_provider("agy", "AGY Claude/GPT", "unknown", None, reason="provider_error")
    headers, body = _subscription_heading(monkeypatch, [fresh, agy_unknown])
    assert (headers["X-Snapshot-State"], headers["X-Snapshot-Age-S"]) == ("stale", "60.000")
    published = {account["account"]: account["reading"]["status"]
                 for provider in body["providers"] for account in provider["accounts"]}
    assert published == {"Codex a": "fresh", "AGY Claude/GPT": "unknown"}

    # A stale row younger than the bound still degrades the heading.
    young_stale = _heading_provider("claude", "Claude b", "stale", 30)
    headers, _body = _subscription_heading(monkeypatch, [fresh, young_stale])
    assert (headers["X-Snapshot-State"], headers["X-Snapshot-Age-S"]) == ("stale", "60.000")

    codex_unknown = _heading_provider("codex", "Codex a", "unknown", None, reason="no_reading")
    headers, _body = _subscription_heading(monkeypatch, [codex_unknown, agy_unknown])
    assert (headers["X-Snapshot-State"], headers["X-Snapshot-Age-S"]) == ("unavailable", "unknown")
    headers, _body = _subscription_heading(monkeypatch, [ended_unknown])
    assert (headers["X-Snapshot-State"], headers["X-Snapshot-Age-S"]) == ("unavailable", "unknown")


def _agy_group(usage_files, weekly: dict, plans: dict | None = None) -> tuple[dict, dict]:
    """The Claude/GPT row and its pool verdict when the provider names that group ``Claude``."""
    from datetime import UTC, datetime

    from lu_machinery.api import subscriptions

    cache = json.loads(usage_files.cache.read_text())
    extra = cache["pools"]["AGY"]["usage"]["usage"]["extraRateWindows"]
    extra[2:] = [{"title": "Claude 5-hour", "window": {"windowMinutes": 300, "usedPercent": 0}},
                 {"title": "Claude weekly", "window": {"windowMinutes": 10080, **weekly}}]
    usage_files.cache.write_text(json.dumps(cache))
    now = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    row = _accounts(subscriptions.subscriptions_snapshot(now=now))["AGY Claude/GPT"]
    return row, subscriptions.pool_status(row, now=now, pool="agy:claude_gpt", plans=plans)


def test_renamed_group_window_is_still_read(usage_files):
    """Defect class: the provider renames a quota group's window and the pool reads as unknown."""
    row, verdict = _agy_group(usage_files, {"usedPercent": 20, "resetsAt": "2030-01-03T00:00:00Z"})
    assert (row["weekly"]["left_pct"], row["session"]["left_pct"]) == (80.0, 100.0)
    assert (verdict["status"], verdict["spend_allowed"]) == ("cool", True)


@pytest.mark.parametrize(("used", "expected"), [
    (0, ("cool", "too_early_in_window", True)),
    (20, ("unknown", "not_reported", False)),
])
def test_only_an_unused_week_may_lack_its_reset(usage_files, used, expected):
    """Defect class: an unused pool, whose week has no reset time yet, reads as unknown and gets no work; or a
    used week whose reset time is missing passes as healthy."""
    _, verdict = _agy_group(usage_files, {"usedPercent": used})
    assert (verdict["status"], verdict["pace_reason"], verdict["spend_allowed"]) == expected


def test_an_invalid_plan_withholds_spend_from_an_unused_week_too(usage_files):
    """Defect class: an unused week skips the drain plan's check and allows spend on a plan nobody can read."""
    _, verdict = _agy_group(usage_files, {"usedPercent": 0}, {"agy:claude_gpt": None})
    assert (verdict["status"], verdict["target_reason"], verdict["spend_allowed"]) == ("cool", "plan_invalid", False)


def _fixture_now():
    from datetime import UTC, datetime

    return datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def _pool_pace_at_fixture_time():
    from lu_machinery.api import state_router
    from lu_machinery.common.task_store_paths import tasks_dir

    return state_router._pool_pace(_fixture_now(), tasks_dir())


def test_pool_running_out_before_reset_stays_spendable_and_shows_its_run_out(usage_files, monkeypatch):
    """Defect class: a pool with headroom that runs out before its reset (Codex b at a 25-point deficit)
    is held from spend as "hot", or its projected run-out disappears from routing and the metrics.

    Owner order (machinery #1936): burning a pool early is fine. The routing status stays "cool";
    the pace reason and the run-out time stay visible as facts."""
    from lu_machinery.api import state_router, subscriptions

    cache = json.loads(usage_files.cache.read_text())
    cache["pools"]["Codex b"] = json.loads(json.dumps(cache["pools"]["Claude b"]))  # the same deficit pace
    fresh_at = "2030-01-01T11:59:00Z"
    cache["pools"]["Codex b"]["read_at"] = fresh_at
    usage_files.cache.write_text(json.dumps(cache))
    read_monitor = subscriptions._monitor_reading

    def monitor_reading(pool):
        record = read_monitor(pool)
        if pool == "claude:b":
            assert record is not None
            return {**record, "freshness": "fresh", "fetched_at": fresh_at}
        return record

    monkeypatch.setattr(subscriptions, "_monitor_reading", monitor_reading)
    weekly = cache["pools"]["Codex b"]["usage"]["usage"]["secondary"]
    an_hour_ago = weekly["usedPercent"] - (100 - weekly["usedPercent"]) / 2  # at this speed two more hours are left
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings(lambda pool: [
        (an_hour_ago, datetime.fromisoformat(weekly["resetsAt"]), datetime.fromisoformat("2030-01-01T10:59:00+00:00")),
    ] if pool == "codex:b" else []))
    pool_pace = _pool_pace_at_fixture_time()
    assert pool_pace["source"] == "ok"
    codex_b = pool_pace["pools"]["codex:b"]
    assert (codex_b["status"], codex_b["pace_reason"], codex_b["spend_allowed"]) == (
        "cool", "runs_out_before_reset", True)
    assert codex_b["runs_out_at"] == "2030-01-01T13:59:00Z"

    warnings: list[str] = []
    rows = {"codex:b": {"status": "cool"}, "claude": {"status": "cool", "interactive": {"status": "cool"}}}
    state_router._apply_pool_pace(rows, pool_pace, warnings)
    assert rows["codex:b"]["status"] == "cool"
    assert rows["claude"]["status"] == "cool"  # Claude a lasts to its reset: its own status stands
    assert not warnings

    collected = {(sample.labels["pool"], sample.labels["status"]): sample.value
                 for family in subscriptions.PoolPaceCollector(
                     lambda: subscriptions.subscriptions_snapshot(now=_fixture_now())).collect()
                 if family.name == "monitor_subscription_pool_status" for sample in family.samples}
    assert collected[("codex:b", "cool")] == 1.0 and collected[("claude:b", "cool")] == 1.0
    assert not any(status == "hot" for _, status in collected)
    runout = {sample.labels["pool"]: sample.value
              for family in subscriptions.PoolPaceCollector(
                  lambda: subscriptions.subscriptions_snapshot(now=_fixture_now())).collect()
              if family.name == "monitor_subscription_pool_runs_out_seconds" for sample in family.samples}
    assert runout["codex:b"] == 7140  # 13:59 from the fixture's 12:00 clock

    # Defect class: an on-pace reading runs out because the cumulative rate misses reset, and a cap
    # reading is near_cap even when the remainder lasts. Fixed rows, not the cache clock.
    def reading(used: float, delta: float, expected: float, lasts: bool, *, seconds: int | bool | None = 3600):
        state = "on_pace" if abs(delta) <= 2 else "deficit" if delta > 0 else "reserve"
        return {
            "reading": {"status": "fresh"},
            "weekly": {"status": "ok", "used_pct": used, "resets_at": "2030-01-08T00:00:00Z"},
            "pace": {
                "status": "ok", "state": state, "headroom_pct": round(-delta, 1),
                "expected_used_pct": round(expected, 1), "lasts_to_reset": lasts,
                "runs_out_in_s": seconds, "runs_out_at": "2030-01-02T00:00:00Z",
            },
        }

    on_pace = subscriptions.pool_status(reading(15.5, 1.2, 14.3, False))
    assert (on_pace["status"], on_pace["pace_reason"]) == ("cool", "on_pace")
    early = subscriptions.pool_status(reading(68.0, 8.0, 60.0, False, seconds=7200))
    assert (early["status"], early["pace_reason"], early["runs_out_in_s"]) == ("cool", "runs_out_before_reset", 7200)
    lasts = subscriptions.pool_status(reading(99.0, -0.5, 99.5, True))
    assert (lasts["status"], lasts["pace_reason"]) == ("cool", "lasts_to_reset")
    # The same edges the verdict uses: the cap that will not last, a projected run-out already passed
    # (measured headroom still decides), the band boundary, and a boolean duration that is not seconds.
    assert subscriptions.pool_status(reading(99.0, 8.0, 91.0, False))["status"] == "near_cap"
    elapsed = subscriptions.pool_status(reading(80.0, 8.0, 72.0, False, seconds=0))
    assert (elapsed["status"], elapsed["pace_reason"], elapsed["spend_allowed"]) == ("cool", "runs_out_before_reset", True)
    assert subscriptions.pool_status(reading(42.0, 2.0, 40.0, False))["pace_reason"] == "on_pace"
    assert subscriptions.pool_status(reading(42.0, 2.01, 39.99, False))["pace_reason"] == "runs_out_before_reset"
    assert subscriptions.pool_status(reading(40.0, 8.0, 32.0, False, seconds=False))["pace_reason"] == (
        "runs_out_before_reset")

    # The visibility floor sees the provider percentage, before display rounding can
    # lift 0.96 to 1.0 and call an early window running out.
    assert subscriptions._pace(8.0, 0.96, False, None, None, _fixture_now())["reason"] == "too_early_in_window"
    assert subscriptions._pace(0.4, 0.70, False, None, None, _fixture_now())["reason"] == "too_early_in_window"
    assert subscriptions._pace(8.0, 1.0, False, None, None, _fixture_now())["status"] == "ok"
    cache = json.loads(usage_files.cache.read_text())
    report = cache["pools"]["Codex b"]["usage"]
    report["pace"]["secondary"].update(expectedUsedPercent=0.96, deltaPercent=8.0, willLastToReset=False)
    report["usage"]["secondary"]["usedPercent"] = 8.96
    usage_files.cache.write_text(json.dumps(cache))
    early_pool = _pool_pace_at_fixture_time()
    assert (early_pool["pools"]["codex:b"]["status"], early_pool["pools"]["codex:b"]["pace_reason"]) == (
        "cool", "too_early_in_window")
    lane = {"codex:b": {"status": "cool"}}
    state_router._apply_pool_pace(lane, early_pool, [])
    assert lane["codex:b"]["status"] == "cool"
    report["pace"]["secondary"].update(expectedUsedPercent=0.70, deltaPercent=0.4)
    usage_files.cache.write_text(json.dumps(cache))
    assert _pool_pace_at_fixture_time()["pools"]["codex:b"]["pace_reason"] == "too_early_in_window"

    # A provider pace that omits the expected percentage uses the reset's elapsed
    # fraction: a mid-window deficit still runs out before reset, and an early window stays too early.
    omitted = report["pace"]["secondary"]
    omitted.pop("expectedUsedPercent", None)
    omitted.update(deltaPercent=10.0, willLastToReset=False, etaSeconds=7200)
    report["usage"]["secondary"]["usedPercent"] = 60.0
    report["usage"]["secondary"]["resetsAt"] = "2030-01-05T00:00:00Z"
    usage_files.cache.write_text(json.dumps(cache))
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings(lambda _pool: [
        (40.0, datetime.fromisoformat("2030-01-05T00:00:00+00:00"), datetime.fromisoformat("2030-01-01T10:59:00+00:00"))]))
    omitted_pool = _pool_pace_at_fixture_time()["pools"]["codex:b"]
    assert (omitted_pool["status"], omitted_pool["pace_reason"]) == ("cool", "runs_out_before_reset")
    omitted["deltaPercent"] = 0.48
    report["usage"]["secondary"]["usedPercent"] = 1.0
    report["usage"]["secondary"]["resetsAt"] = "2030-01-08T11:08:00Z"
    usage_files.cache.write_text(json.dumps(cache))
    assert _pool_pace_at_fixture_time()["pools"]["codex:b"]["pace_reason"] == "too_early_in_window"

    # A boolean, string, or out-of-range percentage is unknown before any pace verdict.
    # An absent pace at the cap stays near_cap. A missing expected percentage is not malformed.
    malformed = reading(68.0, 8.0, 60.0, False)
    for bad_used in (True, "68", float("nan"), 101):
        malformed["weekly"]["used_pct"] = bad_used
        assert subscriptions.pool_status(malformed)["status"] == "unknown"
    malformed = reading(68.0, 8.0, 60.0, False)
    for bad_headroom in (True, "8", 100.1):
        malformed["pace"]["headroom_pct"] = bad_headroom
        assert subscriptions.pool_status(malformed)["status"] == "unknown"
    malformed = reading(15.5, 1.2, 14.3, False)
    for bad_expected in (True, "14.3", 100.1):
        malformed["pace"]["expected_used_pct"] = bad_expected
        assert subscriptions.pool_status(malformed)["status"] == "unknown"
    malformed["pace"]["expected_used_pct"] = None
    assert subscriptions.pool_status(malformed)["status"] == "cool"
    absent_pace = reading(99.0, 8.0, 91.0, False)
    absent_pace["pace"] = {"status": "unknown", "reason": "not_reported"}
    assert subscriptions.pool_status(absent_pace)["pace_reason"] == "weekly_used_up"

    # A supplied expected percentage that is not a percentage stays unknown. Only a
    # missing one is filled from the reset, and that fill uses the reset the window
    # reader already accepted. A cap that says it lasts stays cool when the pace is early.
    supplied = cache["pools"]["Codex b"]
    supplied["usage"]["pace"]["secondary"].update(deltaPercent=10.0, willLastToReset=False, etaSeconds=7200)
    supplied["usage"]["usage"]["secondary"]["usedPercent"] = 60.0
    supplied["usage"]["usage"]["secondary"]["resetsAt"] = "2030-01-05T00:00:00Z"
    for bad_expected in (False, "60", [], {}, 150, -1, float("nan"), float("inf")):
        supplied["usage"]["pace"]["secondary"]["expectedUsedPercent"] = bad_expected
        row = subscriptions._cache_account(supplied, _fixture_now(), provider="codex")
        assert row["pace"]["reason"] == "not_reported"
        assert subscriptions.pool_status(row)["status"] == "unknown"
    supplied["usage"]["pace"]["secondary"]["expectedUsedPercent"] = None
    filled = subscriptions._cache_account(supplied, _fixture_now(), provider="codex")
    assert subscriptions.pool_status(filled)["pace_reason"] == "runs_out_before_reset"
    supplied["usage"]["pace"]["secondary"]["expectedUsedPercent"] = 0.96
    supplied["usage"]["pace"]["secondary"]["willLastToReset"] = True
    supplied["usage"]["usage"]["secondary"]["usedPercent"] = 99.0
    lasting = subscriptions.pool_status(subscriptions._cache_account(supplied, _fixture_now(), provider="codex"))
    assert lasting["status"] == "cool" and lasting["pace_reason"] != "weekly_used_up"
    supplied["usage"]["pace"]["secondary"]["willLastToReset"] = False
    assert subscriptions.pool_status(
        subscriptions._cache_account(supplied, _fixture_now(), provider="codex"))["pace_reason"] == "weekly_used_up"
    del supplied["usage"]["pace"]["secondary"]["expectedUsedPercent"]
    supplied["usage"]["usage"]["secondary"]["resetsAt"] = "0001-01-01T00:00:00+01:00"
    unreadable_reset = subscriptions._cache_account(supplied, _fixture_now(), provider="codex")
    assert unreadable_reset["reading"]["reason"] != "unreadable_reading"
    assert subscriptions.pool_status(unreadable_reset)["pace_reason"] == "weekly_used_up"
    supplied["usage"]["usage"]["secondary"]["resetsAt"] = 10**400
    huge_reset = subscriptions._cache_account(supplied, _fixture_now(), provider="codex")
    assert huge_reset["reading"]["reason"] != "unreadable_reading"
    assert subscriptions.pool_status(huge_reset)["pace_reason"] == "weekly_used_up"
    supplied["usage"]["usage"]["secondary"].update(usedPercent=1.0, resetsAt="2030-01-08T11:30:00Z")
    supplied["usage"]["pace"]["secondary"]["deltaPercent"] = 0.48
    assert subscriptions.pool_status(
        subscriptions._cache_account(supplied, _fixture_now(), provider="codex"))["pace_reason"] == "too_early_in_window"

    # Defect class: an omitted or null expected percentage is filled from the
    # whole-second display timestamp. A weekly reset at 10:19:12.500, read at
    # 12:00:00, is just under one percent elapsed. The display timestamp makes
    # that 1.0, so a deficit of 8 with eta 7200 runs out before reset. Epoch seconds and epoch
    # milliseconds truncate the same way. The display timestamp stays whole seconds.
    def fractional_pool(resets_at, *, expected_key: bool):
        pace_row = {"deltaPercent": 8, "willLastToReset": False, "etaSeconds": 7200}
        if expected_key:
            pace_row["expectedUsedPercent"] = None
        return {
            "read_at": "2030-01-01T12:00:00Z",
            "usage": {"usage": {"secondary": {"windowMinutes": 10080, "usedPercent": 9.0, "resetsAt": resets_at}},
                      "pace": {"secondary": pace_row}},
        }

    epoch_seconds = 1894097952.5
    for resets_at in ("2030-01-08T10:19:12.500Z", "2030-01-08T11:19:12.500+01:00",
                      epoch_seconds, epoch_seconds * 1000, int(epoch_seconds * 1000)):
        for keep_null in (False, True):
            row = subscriptions._cache_account(
                fractional_pool(resets_at, expected_key=keep_null), _fixture_now(), provider="codex")
            assert row["reading"]["reason"] != "unreadable_reading"
            assert row["weekly"]["resets_at"] == "2030-01-08T10:19:12Z"
            assert (subscriptions.pool_status(row)["status"], subscriptions.pool_status(row)["pace_reason"]) == (
                "cool", "too_early_in_window"), (resets_at, keep_null)

    # Defect class: a supplied non-percentage drops an explicit lasts-to-reset
    # flag, so a pool at the cap that will last becomes near_cap. Below the cap
    # the same rejection stays unknown. A rejected pace whose flag is not true
    # stays near_cap at the cap.
    def rejected_pool(used: float, lasts, expected, *, delta=8):
        return {
            "read_at": "2030-01-01T12:00:00Z",
            "usage": {"usage": {"secondary": {"windowMinutes": 10080, "usedPercent": used,
                                              "resetsAt": "2030-01-05T00:00:00Z"}},
                      "pace": {"secondary": {"deltaPercent": delta, "expectedUsedPercent": expected,
                                             "willLastToReset": lasts, "etaSeconds": 7200}}},
        }

    for bad_expected in (False, True, "60", [], {}, 150, -1, float("nan"), float("inf"), 10**400):
        lasting = subscriptions._cache_account(rejected_pool(99.0, True, bad_expected), _fixture_now(), provider="codex")
        assert lasting["pace"]["reason"] == "not_reported"
        assert lasting["pace"].get("lasts_to_reset") is True
        assert (subscriptions.pool_status(lasting)["status"], subscriptions.pool_status(lasting)["pace_reason"]) == (
            "cool", "lasts_to_reset"), bad_expected
        below = subscriptions._cache_account(rejected_pool(60.0, True, bad_expected), _fixture_now(), provider="codex")
        assert below["pace"].get("lasts_to_reset") is True
        assert subscriptions.pool_status(below)["status"] == "unknown", bad_expected
        capped = subscriptions._cache_account(rejected_pool(99.0, False, bad_expected), _fixture_now(), provider="codex")
        assert "lasts_to_reset" not in capped["pace"]
        assert subscriptions.pool_status(capped)["pace_reason"] == "weekly_used_up", bad_expected
    not_a_flag = subscriptions._cache_account(rejected_pool(99.0, 1, False), _fixture_now(), provider="codex")
    assert "lasts_to_reset" not in not_a_flag["pace"]
    assert subscriptions.pool_status(not_a_flag)["pace_reason"] == "weekly_used_up"
    bad_delta = subscriptions._cache_account(
        rejected_pool(99.0, True, 40, delta=False), _fixture_now(), provider="codex")
    assert bad_delta["pace"].get("lasts_to_reset") is True
    assert subscriptions.pool_status(bad_delta)["pace_reason"] == "lasts_to_reset"

    # Defect class: the cap compared the one-decimal display percent. 98.99 and
    # 98.95 display as 99.0, so a rejected pace below the cap became cool when
    # the flag was true and near_cap when it was not. A percent that is at the
    # cap, including one whose display is also 99.0, keeps the cap verdict.
    for below_cap in (98.99, 98.95):
        for lasts in (True, False):
            row = subscriptions._cache_account(
                rejected_pool(below_cap, lasts, "60"), _fixture_now(), provider="codex")
            assert (row["weekly"]["used_pct"], row["weekly"]["used_pct_exact"]) == (99.0, below_cap)
            assert row["pace"]["reason"] == "not_reported"
            assert subscriptions.pool_status(row)["status"] == "unknown", (below_cap, lasts)
    at_cap = subscriptions._cache_account(rejected_pool(99.04, True, "60"), _fixture_now(), provider="codex")
    assert at_cap["weekly"]["used_pct"] == 99.0
    assert subscriptions.pool_status(at_cap)["pace_reason"] == "lasts_to_reset"
    over = subscriptions._cache_account(rejected_pool(99.04, False, "60"), _fixture_now(), provider="codex")
    assert subscriptions.pool_status(over)["pace_reason"] == "weekly_used_up"
    on_pace = subscriptions._cache_account(
        rejected_pool(98.99, False, 98.4, delta=0.5), _fixture_now(), provider="codex")
    assert (subscriptions.pool_status(on_pace)["status"], subscriptions.pool_status(on_pace)["pace_reason"]) == (
        "cool", "on_pace")


def test_routing_status_of_an_unseen_pool_is_unknown_not_cool(usage_files):
    """Defect class: an account the reader cannot see (Codex b absent from the usage cache, Codex a with no
    reading) keeps a "cool" routing status instead of "unknown"."""
    from lu_machinery.api import state_router

    pool_pace = _pool_pace_at_fixture_time()
    assert pool_pace["pools"]["codex:b"]["status"] == "unknown"
    assert pool_pace["pools"]["codex:a"]["status"] == "unknown"
    rows = {"codex:b": {"status": "cool"}, "codex": {"status": "warm"}, "gemini": {"status": "near_cap"}}
    state_router._apply_pool_pace(rows, pool_pace, [])
    assert rows["codex:b"]["status"] == "unknown"
    assert rows["codex"]["status"] == "unknown"
    assert rows["gemini"]["status"] == "near_cap"  # a known worse status is never softened to unknown


def test_subscriptions_cli_prints_every_account_without_the_api(usage_files):
    """Defect class: the console command depends on the HTTP API, or drops account rows when the Monitor is not
    running (Claude prints unknown while the cache pools, AGY included, print their numbers)."""
    import os
    import subprocess
    from datetime import UTC, datetime, timedelta

    # The command runs on the real clock, so its reading is one minute old now.
    read_at = (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cache = json.loads(usage_files.cache.read_text())
    for pool in cache["pools"].values():
        if pool["read_at"]:
            pool["read_at"] = read_at
    usage_files.cache.write_text(json.dumps(cache))
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(usage_files.tmp),
           "LU_USAGE_CACHE_FILE": str(usage_files.cache),
           "LU_SUBSCRIPTION_ENDS_FILE": os.environ["LU_SUBSCRIPTION_ENDS_FILE"],
           # Any HTTP attempt fails fast instead of reaching a live API.
           "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "no_proxy": ""}
    text = subprocess.run([sys.executable, "-m", "lu_machinery.api.subscriptions"], env=env, capture_output=True,
                          text=True, timeout=60, check=True).stdout
    for account in ("Claude a", "Claude b", "Codex a", "Codex b", "AGY Gemini", "AGY Claude/GPT", "Grok bot"):
        assert f"\n{account}  [" in text, account
    assert "The Claude readings live only in the Monitor API process" in text
    assert "Muse" not in text
    assert "\nClaude a  [UNKNOWN (no_monitor_reading)]" in text
    assert "\nClaude b  [UNKNOWN (no_monitor_reading)]" in text
    assert "AGY Gemini  [fresh, read 1m ago]" in text
    as_json = subprocess.run([sys.executable, "-m", "lu_machinery.api.subscriptions", "--json"], env=env,
                             capture_output=True, text=True, timeout=60, check=True).stdout
    rows = _accounts(json.loads(as_json))
    assert rows["Claude a"]["weekly"] == {"status": "unknown", "reason": "no_reading"}
    assert "Muse" not in rows


def test_dead_claude_logins_on_either_server_alarm_once_and_clear(fleet, monkeypatch):
    """Defect class: the peer is missing, a dead login looks usable, or an account's recovery is never noticed."""
    rejected = "claude_account_login_rejected"
    dead = "claude_account_credentials_expired"
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {
        "account": f"Claude {label}", "provider": "claude", "logged_in": label == "a",
        "error": None if label == "a" else dead, "expires_at": END})
    fleet.servers["peer-x"] = [_login(rejected, 8, "a"), _login(account="b"), _login()]
    assert [fleet.run(), fleet.run()] == [2, 2]
    assert ("peer-x", "Claude a", False, END, rejected) in fleet.shown()
    assert ("peer-x", "Claude b", True, END, None) in fleet.shown()
    assert {row["account"] for row in account_logins.needed_sign_ins()[1]} == {"Claude a", "Claude b"}
    assert any("Claude a on server peer-x" in message for _, message in fleet.sent)
    assert any("Claude b on server main" in message for _, message in fleet.sent)
    fleet.servers["peer-x"] = [_login(account="a"), _login(account="b")]
    assert fleet.run() == 2
    assert [row["account"] for row in account_logins.needed_sign_ins()[1]] == ["Claude b"]


@pytest.mark.parametrize("reason", ["renewal_unknown", "renewal_refused", "renewal_late", "login_rejected"])
def test_main_checks_the_same_renewal_evidence_as_the_peer_before_expiry(fleet, monkeypatch, reason):
    """Defect class: the main server's still-valid status hides an already failed renewal or a rejection."""
    code = f"claude_account_{reason}"
    fleet.logins["b"] = [_login(code, 8, "b")]
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {
        "account": f"Claude {label}", "provider": "claude", "logged_in": True, "expires_at": END})
    fleet.servers["peer-x"] = fleet.logins["b"]
    assert [fleet.run(), fleet.run()] == [2, 2]
    assert all(any(f"Claude b on server {name}" in message and code in message for _, message in fleet.sent)
               for name in ("main", "peer-x"))
    if reason != "renewal_late":
        assert {row["server"] for row in account_logins.needed_sign_ins()[1]} == {"main", "peer-x"}


def test_provider_silence_starts_with_the_first_observation_not_the_age_of_the_login(fleet):
    """Defect class: an old credential timestamp turns a momentary outage into an immediate alarm."""
    fleet.servers["peer-x"] = [_login("claude_account_identity_unavailable", 8, "b")]
    assert fleet.run() == 0
    assert fleet.run(29) == 0
    assert fleet.run(1) == 1


def test_grok_2_0_31_sign_in_reader_names_app_version_cursor_state_without_leaking_address(tmp_path, monkeypatch):
    """Defect class (AC-03 / Grok Build 2.0.31): account_logins expects grok.com in `grok models` and omits app/version/Cursor sign-in state."""
    fixture_dir = Path(__file__).resolve().parents[1] / "agent_runtime" / "fixtures" / "grok"
    status_ok = (fixture_dir / "status_authenticated_2_0_31.json").read_bytes()
    status_out = (fixture_dir / "status_unauthenticated_2_0_31.json").read_bytes()
    models_cursor = (fixture_dir / "models_cursor_2_0_31.txt").read_bytes()

    # 1. _grok_login accepts both `grok status --format json` and `grok models` (cursor.com).
    assert account_logins._grok_login(0, status_ok) is True
    assert account_logins._grok_login(0, status_out) is False
    assert account_logins._grok_login(0, models_cursor) is True

    # 2. Full _grok_logins probe reports app, version, auth_provider and redacts address/userInfo.
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.setattr(account_logins, "grok_is_open", lambda: True)
    monkeypatch.setattr(account_logins, "_grok_checked_at", 0.0)
    monkeypatch.setattr(account_logins, "_grok_cached", None)
    monkeypatch.setattr(account_logins, "_cli", lambda name: "/usr/local/bin/grok" if name == "grok" else None)

    def fake_run(argv, _env, _cwd, *, with_stderr):
        del with_stderr
        if argv[1:] == ["--version"]:
            return 0, b"grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]\n"
        if argv[1:] == ["status", "--format", "json"]:
            return 0, status_ok
        raise AssertionError(argv)

    monkeypatch.setattr(account_logins, "_run", fake_run)
    rows = account_logins._grok_logins("grok")
    assert len(rows) == 1
    row = account_logins._login_row(rows[0])
    pub = runtime_router._public_logins({"state": "ok", "accounts": [row], "servers": []}, {})
    grok_pub = pub["accounts"][0]
    rendered = json.dumps({"rows": rows, "row": row, "pub": pub})
    assert "redacted@example.invalid" not in rendered
    assert "Redacted" not in rendered
    assert (grok_pub["logged_in"], grok_pub["app"], grok_pub["version"], grok_pub["auth_provider"]) == (
        True, "Grok Build", "2.0.31", "cursor",
    )

