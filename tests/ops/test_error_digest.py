"""Exercise the daily report with a journalctl fake and a private task store."""

import json
import logging
import os
import subprocess
import sys
from collections import deque
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from lu_machinery import state_paths
from lu_machinery.api import resilience
from lu_machinery.common.journal_severity import JournalSeverityFormatter
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.providers import codex
from lu_machinery.ops import error_digest as digest

_DAY = "2025-02-01"
_START = 1738368000000000
_END = _START + 86_400_000_000
_REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def journal(tmp_path, monkeypatch):
    task_store = state_paths.tasks_dir(tmp_path)
    task_store.mkdir(parents=True)
    monkeypatch.setattr(store, "tasks_dir", lambda: task_store)
    monkeypatch.setenv("LU_TASKS_DIR", str(task_store))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("DIGEST_FIXTURE", str(tmp_path))
    executable = tmp_path / "journalctl"
    executable.write_text(
        '#!/bin/sh\n'
        'case "$*" in\n'
        '  *--lines=+1*) cat "$DIGEST_FIXTURE/head";;\n'
        '  *--lines=1*) cat "$DIGEST_FIXTURE/tail";;\n'
        '  *--since=*) cat "$DIGEST_FIXTURE/day"; cp "$DIGEST_FIXTURE/next-tail" "$DIGEST_FIXTURE/tail"; '
        'exit "${DIGEST_FIXTURE_EXIT:-0}";;\n'
        '  *) cat "$DIGEST_FIXTURE/coverage";;\n'
        'esac\n'
    )
    executable.chmod(0o700)

    def prepare(rows=(), *, coverage=(), head=_START - 1, tail=_END + 3 * 86_400_000_000, next_tail=None):
        for name, data in (
            ("head", [{"__REALTIME_TIMESTAMP": str(head)}]),
            ("tail", [{"__REALTIME_TIMESTAMP": str(tail)}]),
            ("next-tail", [{"__REALTIME_TIMESTAMP": str(tail if next_tail is None else next_tail)}]),
            ("day", rows),
            ("coverage", coverage),
        ):
            (tmp_path / name).write_text("".join(json.dumps(row) + "\n" for row in data))
        return tmp_path / "reports"

    return prepare


def _entry(unit="writer.service", **fields):
    return {
        "__REALTIME_TIMESTAMP": str(_START),
        "_SYSTEMD_USER_UNIT": unit,
        "_TRANSPORT": "stdout",
        "MESSAGE": "worker failed",
        **fields,
    }


def _run(directory: Path) -> int:
    return digest.main(["--day", _DAY, "--report-dir", str(directory)])


def test_signature_ignores_ids_times_paths(journal, destinations, monkeypatch, caplog):
    """Masking volatile details can also erase a slow request's route and status class."""
    first = (
        "2025-02-01T03:44:55.666+00:00 Failed #41 uuid b69be3b9-cad2-45aa-863e-8e83db33104d "
        "at /var/log/c59bda71/run with 20ms from 192.0.2.5:8100 via https://example.org/#41 "
        "for alice@example.org\ntraceback one"
    )
    second = (
        "2025-02-02 01:00:05Z Failed #91 uuid f7b9e9d9-5ad2-4cb0-bae2-0f1c9ec4a257 "
        "at ~/tmp/run with 5ms from [2001:db8::f]:443 via https://example.net/two "
        "for bob@example.net\ntraceback two"
    )
    templates = [digest.normalise(message, set(), set()) for message in (first, second)]
    assert templates == [
        "<ts> Failed #<n> uuid <uuid> at <path> with <n>ms from <addr> via <url> for <email>"
    ] * 2
    assert [digest.signature("journal", "writer.service", "error", template) for template in templates] == [
        "e872923fc557"
    ] * 2
    github = "gh" + "p_" + "Ab2C" * 9
    slack_tail = "abcdefghijklmnopqrstuvwxyz"
    slack = "xox" + "b-" + "1234567890-2345678901-" + slack_tail
    directory = journal([
        _entry(PRIORITY="3", MESSAGE="padding " * 24 + github),
        _entry(PRIORITY="3", MESSAGE=f"provider refused {slack}"),
    ])
    assert _run(directory) == 0
    report = (directory / f"error-digest-{_DAY}.json").read_text()
    assert "Ab2C" not in report
    assert slack_tail not in report

    monkeypatch.setenv("API_SLOW_REQUEST_MS", "0")
    monkeypatch.setattr(resilience, "_slow_requests", deque())
    app = FastAPI()
    app.middleware("http")(resilience.resilience_middleware)
    app.get("/api/health-detail")(lambda: Response(status_code=200))
    task_statuses = {"fixture-ok": 200, "fixture-task": 500, "private-task": 503}

    @app.get("/api/tasks/{task_id}")
    def task(task_id: str) -> Response:
        return Response(status_code=task_statuses[task_id])

    requests = (
        ("/api/health-detail", 200),
        ("/api/tasks/fixture-ok", 200),
        ("/api/tasks/fixture-task", 500),
        ("/api/tasks/private-task?lookup=private-query", 503),
        ("/api/unknown-task", 404),
    )
    with TestClient(app) as client:
        for path, status in requests:
            assert client.get(path).status_code == status

    log_config = json.loads(machinery_path("api/logging.json").read_text(encoding="utf-8"))
    log_format = log_config["formatters"]["default"]
    formatter = JournalSeverityFormatter(log_format["format"], datefmt=log_format["datefmt"])
    messages = [formatter.format(record).removeprefix("<4>") for record in caplog.records
                if record.name == resilience.__name__ and record.levelno == logging.WARNING]
    assert len(messages) == len(requests)
    unavailable = next(message for message in messages if " status=503 " in message)
    route_field = "path=/api/tasks/{task_id}"
    messages += [
        unavailable.split(" planned_wait_ms=", 1)[0].replace(route_field, "path=/api/tasks/legacy-task"),
        unavailable.replace(route_field, "path=https://example.invalid/api/tasks/unsafe-task?lookup=unsafe-query"),
        unavailable.replace("status=503", "status=700"),
    ]
    journal([_entry(PRIORITY="4", MESSAGE=message) for message in messages])
    slow_directory = directory.with_name("slow-request-reports")
    result = _publish(slow_directory)
    assert result.returncode == 0, result.stderr
    body = _journal_body(destinations("journal"), _DAY)
    rendered = (slow_directory / f"error-digest-{_DAY}.json").read_text()
    expected = {
        "slow_api_request route=/api/health-detail status=2xx": 1,
        "slow_api_request route=/api/tasks/{task_id} status=2xx": 1,
        "slow_api_request route=/api/tasks/{task_id} status=5xx": 2,
        "slow_api_request route=unmatched status=4xx": 1,
        "slow_api_request <invalid-fields>": 2,
        "<ts> [WARNING] lu_machinery.api.resilience: slow_api_request method=GET "
        "path=<path> status=<n> duration_ms=<n>": 1,
    }
    assert {line.rsplit(" - ", 1)[1] for line in body.splitlines() if " - " in line} == set(expected)
    assert {item["template"]: item["count"] for item in json.loads(rendered)["kinds"]} == expected
    for sensitive in ("fixture-ok", "fixture-task", "private-task", "lookup=", "private-query",
                      "unknown-task", "legacy-task", "example.invalid", "unsafe-task", "unsafe-query"):
        assert sensitive not in body and sensitive not in rendered


def test_task_ids_normalised_by_exact_set():
    """Normalize known whole identities and keep nearby words and unknown IDs."""
    task = "stalled-work-b69be3b9-cad2-45aa-863e-8e83db33104d"
    assert digest.normalise(
        f"triage failed: ({task}), pending-work. pending-work-retry pre-pending-work pending-writer codex codexbar",
        {task, "pending-work"},
        {"codex"},
    ) == (
        "triage failed: (<task>), <task>. pending-work-retry pre-pending-work pending-writer <agent> codexbar"
    )


def test_rejected_commands_do_not_split_worker_signature():
    """Policy refusals must keep one reason without publishing the command."""
    templates = []
    for word in ("fixture-command-alpha", "fixture-command-beta"):
        detail = json.dumps(f"`printf {word}` rejected: blocked by policy")
        message = f"CreateProcess {{ message: {json.dumps(f'Rejected({detail})')} }}"
        diagnostic = f"ERROR exec_command failed: {message}"
        parsed = codex.parse("", f"another stderr line\n{diagnostic}\n", 1, None)
        template = digest.normalise(diagnostic, set(), set())
        assert parsed.error == "codex: exited with status 1: [stderr_cause=exec_policy_rejected]"
        assert isinstance(parsed, codex.CodexParsedResult)
        assert parsed.exec_rejection_reasons == ("exec_policy_rejected",)
        assert template == "CreateProcess { reason_code: exec_policy_rejected }"
        templates.append(template)
    assert len({digest.signature("worker", "codex", "error", template) for template in templates}) == 1


def test_rejection_does_not_merge_other_error_kinds():
    """A launch failure must stay distinct from a policy refusal and hide its details."""
    rejection = digest.normalise("CreateProcess { message: Rejected(echo denied) }", set(), set())
    failure = digest.normalise("CreateProcess { message: Failed(echo denied) }", set(), set())
    unrelated = digest.normalise("OtherProcess { message: Rejected(echo denied) }", set(), set())
    detail = json.dumps("Failed to create unified exec process: fixture-command-gamma (os error 7)")
    message = f"CreateProcess {{ message: {json.dumps(f'Rejected({detail})')} }}"
    parsed = codex.parse("", message, 1, None)
    launch = digest.normalise(message, set(), set())
    assert parsed.error == "codex: exited with status 1: [stderr_cause=exec_launch_failed_os_error_7]"
    assert isinstance(parsed, codex.CodexParsedResult)
    assert parsed.exec_rejection_reasons == ("exec_launch_failed_os_error_7",)
    assert launch == "CreateProcess { reason_code: exec_launch_failed_os_error_7 }"
    assert failure == "CreateProcess { message: Failed(echo denied) }"
    assert unrelated == "OtherProcess { message: Rejected(echo denied) }"
    assert len({
        digest.signature("worker", "codex", "error", rejection),
        digest.signature("worker", "codex", "error", failure),
        digest.signature("worker", "codex", "error", launch),
        digest.signature("worker", "codex", "error", unrelated),
        digest.signature("journal", "codex", "error", rejection),
        digest.signature("worker", "other", "error", rejection),
        digest.signature("worker", "codex", "warning", rejection),
    }) == 7


def test_missing_priority_is_unparsed_not_info(journal):
    """Missing and unparseable journal priority must remain visible."""
    directory = journal([
        _entry(), _entry(PRIORITY=["3", "6"]), _entry(PRIORITY="6"), _entry(PRIORITY="4"),
    ])
    assert _run(directory) == 0
    report = json.loads((directory / f"error-digest-{_DAY}.json").read_bytes())
    assert report["totals"] == {"error": 0, "warning": 1, "unparsed": 2}
    assert report["journal"]["units"] == [
        {"family": "writer.service", "coverage": "tagged", "error": 0, "warning": 1, "unparsed": 2},
    ]


def test_partial_window_fails_closed(journal, monkeypatch, capsys):
    """A late head, stale tail or failed reader can yield an incomplete day."""
    directory = journal(head=_START + 1)
    assert _run(directory) == 1
    assert "journal: partial (head_after_window_start)" in capsys.readouterr().err
    assert not directory.exists()

    journal([_entry(PRIORITY="4")], tail=_END - 1, next_tail=_END)
    assert _run(directory) == 1
    assert "journal: partial (tail_before_window_end)" in capsys.readouterr().err
    assert not directory.exists()

    journal([_entry(PRIORITY="4")])
    monkeypatch.setenv("DIGEST_FIXTURE_EXIT", "1")
    assert _run(directory) == 1
    assert "journal: unavailable (journalctl_refused)" in capsys.readouterr().err
    assert not directory.exists()


def test_untagged_unit_reported_unproven_not_zero(journal):
    """Child syslog priority cannot prove tagging for a unit's stdout."""
    uid = str(os.getuid())
    directory = journal(
        [_entry(PRIORITY="6"), _entry(PRIORITY="5", _TRANSPORT="syslog"),
         _entry("tagged.service", PRIORITY="6"),
         _entry("child.service", PRIORITY="3", _TRANSPORT="journal", _COMM="systemd",
                _SYSTEMD_UNIT=f"user@{uid}.service", _UID=uid,
                MESSAGE_ID=digest._UNIT_FAILURE, USER_UNIT="writer.service"),
         _entry("init.scope", PRIORITY="6", _TRANSPORT="journal", _COMM="systemd",
                _SYSTEMD_UNIT=f"user@{uid}.service", _UID=uid,
                MESSAGE_ID=digest._UNIT_FAILURE, USER_UNIT="tagged.service")],
        coverage=[_entry("tagged.service", PRIORITY="7")],
    )
    assert _run(directory) == 0
    path = directory / f"error-digest-{_DAY}.json"
    first = path.read_bytes()
    report = json.loads(first)
    assert report["journal"]["units"] == [
        {"family": "child.service", "coverage": "severity unproven", "error": 1},
        {"family": "tagged.service", "coverage": "tagged", "error": 1, "warning": 0, "unparsed": 0},
        {"family": "writer.service", "coverage": "severity unproven"},
    ]
    assert [item["group"] for item in report["kinds"] if item["template"] == "unit-failed"] == [["tagged.service"]]
    journal(head=_START + 1)
    assert _run(directory) == 0
    assert path.read_bytes() == first


@pytest.fixture
def destinations(tmp_path, monkeypatch):
    binding = tmp_path / "host.json"
    binding.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(tmp_path)}))
    monkeypatch.setenv("LU_HOST_CONTEXT", str(binding))
    fake = tmp_path / "fake-digest-destination"
    fake.write_text(
        f"#!{sys.executable}\n"
        """\
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["journal", "list"]:
    if os.environ.get("DIGEST_FAKE_JOURNAL_FAIL") == "list":
        sys.exit(1)
    assert args[args.index("--project") + 1] == "fleet"
    assert args[args.index("--type") + 1] == "note" and "--json" in args
    limit = int(args[args.index("--limit") + 1])
    offset = int(args[args.index("--offset") + 1])
    assert 1 <= limit <= 100
    path = Path(os.environ["DIGEST_FIXTURE"], "journal-writes.json")
    keys = list(reversed(json.loads(path.read_text()))) if path.exists() else []
    entries = [{"source_key": key} for key in keys[offset:offset + limit]]
    print(json.dumps({"schema": "journal.v1", "total": len(keys), "entries": entries}))
    sys.exit(0)
if args[:2] == ["journal", "add"]:
    assert args[2:6] == ["--project", "fleet", "--type", "note"]
    assert args[6] == "--headline" and args[8].startswith("--body=") and args[9] == "--source-key"
    assert len(args) == 11 and len(args[8].removeprefix("--body=")) <= 2000
    assert os.environ["LU_INBOX_WORKER"] == "devops"
    target, key, body = "journal", args[10], args[7] + "\\n" + args[8].removeprefix("--body=")
    fail = os.environ.get("DIGEST_FAKE_JOURNAL_FAIL")
    if fail and (fail == "1" or key.endswith(fail)):
        sys.exit(1)
else:
    assert args == [
        "channel", "publish", "cto", "-", "--sender=devops",
        "--recipient", "claude-cto", "--kind", "proposal", "--idempotency-key", args[-1],
    ]
    target, key, body = "fleet", args[10], sys.stdin.read()
    if os.environ.get("DIGEST_FAKE_FLEET_FAIL") == "before_write":
        sys.exit(1)
path = Path(os.environ["DIGEST_FIXTURE"], target + "-writes.json")
writes = json.loads(path.read_text()) if path.exists() else {}
if key in writes:
    if target == "fleet":
        assert writes[key] == body
else:
    writes[key] = body
    path.write_text(json.dumps(writes))
if target == "fleet" and os.environ.get("DIGEST_FAKE_FLEET_FAIL") == "after_write":
    sys.exit(1)
"""
    )
    fake.chmod(0o700)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(fake))
    monkeypatch.setenv("LU_ERROR_DIGEST_FLEET_CLI", str(fake))

    def writes(target):
        path = tmp_path / f"{target}-writes.json"
        return json.loads(path.read_text()) if path.exists() else {}

    return writes


def _publish(directory: Path, day: str = _DAY) -> subprocess.CompletedProcess[str]:
    env = {
        name: os.environ[name] for name in (
            "PATH", "DIGEST_FIXTURE", "DIGEST_FIXTURE_EXIT", "DIGEST_FAKE_FLEET_FAIL",
            "DIGEST_FAKE_JOURNAL_FAIL", "LU_HOST_CONTEXT", "ERROR_DIGEST_MAX_NEW",
            "LU_DRIVER_STATE_CLI", "LU_ERROR_DIGEST_FLEET_CLI",
        ) if name in os.environ
    }
    return subprocess.run(
        [sys.executable, "-m", "lu_machinery.ops.error_digest",
         "--day", day, "--report-dir", str(directory), "--publish", "--sender", "devops"],
        cwd=_REPO, env=env, text=True, capture_output=True, check=False, timeout=20,
    )


def _proposal_days(proposals: dict[str, str]) -> list[str]:
    """Each Fleet key is bound to its day, sender and body; return the days in order."""
    days = [key.split(":")[2] for key in proposals]
    expected = [digest._proposal_key(day, "devops", body) for day, body in zip(days, proposals.values(), strict=True)]
    assert list(proposals) == expected
    return days


def _journal_entry(notes, day):
    matching = [key for key in notes if key == f"error-digest:{day}" or key.startswith(f"error-digest:{day}:")]
    assert matching == [f"error-digest:{day}"]
    return notes[matching[0]]


def _journal_body(notes, day):
    return _journal_entry(notes, day).split("\n", 1)[1]


def test_rejected_commands_count_as_repeats_in_next_digest(journal, destinations):
    """Command variants can inflate NEW and hide recurrences across digest days."""
    directory = journal([_entry(PRIORITY="3", MESSAGE="CreateProcess { message: Rejected(echo denied) }")])
    first = _publish(directory)
    assert first.returncode == 0, first.stderr
    notes = destinations("journal")
    assert "1 kinds (1 new)" in _journal_entry(notes, _DAY).splitlines()[0]

    later_day = "2025-02-02"
    later_commands = (
        "CreateProcess{\tmessage:\tRejected ( diff <(sort left) <(sort right) )}",
        """CreateProcess { message: Rejected(printf '%s' 'literal ) and }') }""",
        r'CreateProcess { message: Rejected "sed \"s/(old)/new/\" feed" }',
        "CreateProcess { message: Rejected 'wc -l < notes' }",
    )
    typed = {
        "CreateProcess { reason_code: exec_policy_rejected }": (
            "CreateProcess { message: Rejected(`fixture-command-policy` rejected: blocked by policy) }"
        ),
        "CreateProcess { reason_code: exec_launch_failed_os_error_2 }": (
            "CreateProcess { message: Rejected(Failed to create unified exec process: fixture-command-launch (os error 2)) }"
        ),
    }
    journal([
        _entry(PRIORITY="3", MESSAGE=message, __REALTIME_TIMESTAMP=str(_END))
        for message in (*later_commands, *typed.values())
    ])
    later = _publish(directory, later_day)
    assert later.returncode == 0, later.stderr
    notes = destinations("journal")
    assert "6 errors, 0 warnings, 3 kinds (2 new)" in _journal_entry(notes, later_day).splitlines()[0]
    first_kind, = json.loads((directory / f"error-digest-{_DAY}.json").read_bytes())["kinds"]
    later_report = (directory / f"error-digest-{later_day}.json").read_text()
    later_kinds = {kind["template"]: kind for kind in json.loads(later_report)["kinds"]}
    assert later_kinds.pop(first_kind["template"]) == {**first_kind, "count": len(later_commands)}
    assert {template: kind["count"] for template, kind in later_kinds.items()} == dict.fromkeys(typed, 1)
    assert "fixture-command-" not in later_report
    assert "fixture-command-" not in _journal_body(notes, later_day)
    assert _proposal_days(destinations("fleet")) == [_DAY, later_day]


def test_second_run_same_day_adds_no_entry_or_message(journal, destinations, monkeypatch):
    """A rerun can duplicate the journal entry or Fleet proposal."""
    directory = journal([_entry(PRIORITY="3"), _entry(PRIORITY="3")])
    monkeypatch.setenv("DIGEST_FIXTURE_EXIT", "1")
    failed = _publish(directory)
    assert failed.returncode == 1
    assert "journal: unavailable (journalctl_refused)" in failed.stderr
    assert destinations("journal") == destinations("fleet") == {}
    monkeypatch.delenv("DIGEST_FIXTURE_EXIT")
    first = _publish(directory)
    assert first.returncode == 0, first.stderr
    notes, proposals = destinations("journal"), destinations("fleet")
    entry = _journal_entry(notes, _DAY)
    assert _proposal_days(proposals) == [_DAY]
    (fleet_key,) = proposals
    assert entry.startswith(f"Error digest {_DAY}: 2 errors, 0 warnings, 1 kinds (1 new); 0 units unproven")
    assert "UTC window: 2025-02-01T00:00:00+00:00 through 2025-02-02T00:00:00+00:00 (end exclusive)." in entry
    assert "worker failed" in _journal_body(notes, _DAY)
    kind = digest.signature("journal", "writer.service", "error", "worker failed")
    assert f"{kind} (2): writer.service error - worker failed" in proposals[fleet_key]
    ledger = directory / "error-digest-kinds.v1.json"
    first_ledger = ledger.read_bytes()
    assert json.loads(first_ledger)[kind]["proposal_day"] == _DAY
    second = _publish(directory)
    assert second.returncode == 0, second.stderr
    assert destinations("journal") == notes
    assert destinations("fleet") == proposals
    assert ledger.read_bytes() == first_ledger
    print(f"run 1: +{len(notes)} journal entry, +{len(proposals)} Fleet proposal")
    print(f"run 2: +{len(destinations('journal')) - len(notes)} journal entries, "
          f"+{len(destinations('fleet')) - len(proposals)} Fleet proposals")

    next_day = "2025-02-02"
    journal([_entry(PRIORITY="4", MESSAGE="request stalled", __REALTIME_TIMESTAMP=str(_START + 86_400_000_000))])
    monkeypatch.setenv("DIGEST_FAKE_JOURNAL_FAIL", "1")
    failed = _publish(directory, next_day)
    assert failed.returncode == 1
    assert "journal write: unavailable (write_refused)" in failed.stderr
    assert destinations("journal") == notes
    proposals = destinations("fleet")
    assert _proposal_days(proposals) == [_DAY, next_day] and next(iter(proposals)) == fleet_key

    monkeypatch.delenv("DIGEST_FAKE_JOURNAL_FAIL")
    recovered = _publish(directory, next_day)
    assert recovered.returncode == 0, recovered.stderr
    assert "1 warnings, 1 kinds (1 new)" in _journal_entry(destinations("journal"), next_day)
    assert destinations("fleet") == proposals


def test_failed_publish_leaves_ledger_unchanged(journal, destinations, monkeypatch):
    """A kind can be marked proposed before Fleet accepts the message."""
    directory = journal([_entry(PRIORITY="3")])
    directory.mkdir()
    ledger = directory / "error-digest-kinds.v1.json"
    ledger.write_text("{}\n")
    previous = ledger.read_bytes()
    monkeypatch.setenv("DIGEST_FAKE_FLEET_FAIL", "before_write")
    failed = _publish(directory)
    assert failed.returncode == 1
    assert "Fleet publish: unavailable (write_refused)" in failed.stderr
    assert ledger.read_bytes() == previous
    assert destinations("fleet") == {}
    state = directory / ".error-digest-publish.v2.json"
    attempt = json.loads(state.read_bytes())["attempt"]
    assert (attempt["day"], attempt["sender"]) == (_DAY, "devops")
    assert f"Fleet proposal for {_DAY} (1 kinds) not confirmed" in _journal_entry(destinations("journal"), _DAY)

    # An ambiguous completion on a later run must still leave the kind ledger
    # unchanged. The pending proposal is resent under its own key, never a fresh one.
    next_day = "2025-02-02"
    journal([_entry(PRIORITY="3", MESSAGE="new failure", __REALTIME_TIMESTAMP=str(_START + 86_400_000_000))])
    monkeypatch.setenv("DIGEST_FAKE_FLEET_FAIL", "after_write")
    ambiguous = _publish(directory, next_day)
    assert ambiguous.returncode == 1
    assert ledger.read_bytes() == previous
    fleet = destinations("fleet")
    assert _proposal_days(fleet) == [_DAY]
    (fleet_key,) = fleet
    assert json.loads(state.read_bytes())["attempt"] == attempt

    monkeypatch.delenv("DIGEST_FAKE_FLEET_FAIL")
    next_run = _publish(directory, next_day)
    assert next_run.returncode == 0, next_run.stderr
    proposals = destinations("fleet")
    assert _proposal_days(proposals) == [_DAY, next_day]
    assert proposals[fleet_key] == fleet[fleet_key]
    next_fleet_key = list(proposals)[1]
    kind = digest.signature("journal", "writer.service", "error", "worker failed")
    new_kind = digest.signature("journal", "writer.service", "error", "new failure")
    assert new_kind in proposals[next_fleet_key] and kind not in proposals[next_fleet_key]
    rows = json.loads(ledger.read_bytes())
    assert {sig: row["proposal_day"] for sig, row in rows.items()} == {kind: _DAY, new_kind: next_day}
    assert json.loads(state.read_bytes()) == {"attempt": None}
    notes = destinations("journal")
    assert sorted(notes) == [f"error-digest:{_DAY}", f"error-digest:{next_day}"]


def test_kinds_above_the_proposal_cap_are_never_dropped_or_reproposed(journal, destinations, monkeypatch):
    """New error kinds above the proposal cap are silently dropped or re-proposed."""
    monkeypatch.setenv("ERROR_DIGEST_MAX_NEW", "5")
    # Words only: normalisation would merge messages that differ by a number.
    first = [f"first {letter}{letter} failed" for letter in "ghijklmnopqr"]
    later = [f"later {letter}{letter} failed" for letter in "ghijklmnop"]

    def day(offset, messages, repeats):
        stamp = str(_START + offset * 86_400_000_000)
        return journal([
            _entry(PRIORITY="3", MESSAGE=message, __REALTIME_TIMESTAMP=stamp)
            for message in messages for _ in range(repeats)
        ])

    def listed():
        return [
            line.rsplit(" - ", 1)[1] for body in destinations("fleet").values()
            for line in body.splitlines() if " - " in line
        ]

    directory = day(0, first, 2)
    run = _publish(directory)
    assert run.returncode == 0, run.stderr
    assert len(set(listed())) == len(listed()) == 10
    left_over = set(first) - set(listed())

    # Busier new kinds overflow the next day. Fleet commits, then reports failure.
    day(1, later, 3)
    monkeypatch.setenv("DIGEST_FAKE_FLEET_FAIL", "after_write")
    assert _publish(directory, "2025-02-02").returncode == 1
    sent = destinations("fleet")
    assert left_over <= set(listed())
    monkeypatch.delenv("DIGEST_FAKE_FLEET_FAIL")
    for _ in range(2):
        retry = _publish(directory, "2025-02-02")
        assert retry.returncode == 0, retry.stderr
        assert destinations("fleet") == sent

    day(2, [], 0)
    for _ in range(2):
        drained = _publish(directory, "2025-02-03")
        assert drained.returncode == 0, drained.stderr
    assert sorted(listed()) == sorted(first + later)
    ledger = json.loads((directory / "error-digest-kinds.v1.json").read_bytes())
    assert len(ledger) == len(first + later)
    assert _proposal_days(destinations("fleet")) == [_DAY, "2025-02-02", "2025-02-03"]


def test_one_entry_per_day_for_many_kinds_retry_and_partial(journal, destinations, monkeypatch):
    """A day with 1,249 kinds writes one bounded entry; retries add none; partial still writes one."""
    # Distinct alphabetic messages so normalise() keeps 1,249 separate kinds.
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    messages = [
        f"err {alphabet[i // 676]}{alphabet[(i // 26) % 26]}{alphabet[i % 26]} failed"
        for i in range(1249)
    ]
    rows = [_entry(PRIORITY="3", MESSAGE=message) for message in messages]
    # Give the last 10 messages extra occurrences so they are unambiguously the 10 largest.
    for idx in range(1239, 1249):
        rows.extend(_entry(PRIORITY="3", MESSAGE=messages[idx]) for _ in range(idx - 1238))
    directory = journal(rows)
    monkeypatch.setenv("DIGEST_FAKE_FLEET_FAIL", "before_write")
    assert _publish(directory).returncode == 1
    notes = destinations("journal")
    assert sorted(notes) == [f"error-digest:{_DAY}"]
    body = _journal_body(notes, _DAY)
    assert len(body) <= digest._JOURNAL_BODY_LIMIT
    assert "not confirmed" in body
    shown = [line.rsplit(" - ", 1)[1] for line in body.splitlines() if " - " in line]
    assert len(shown) == 10 and set(shown) == set(messages[1239:1249])
    last_line = body.splitlines()[-1]
    assert "1239 more new kinds" in last_line and "reports" in last_line
    assert str(directory) not in body

    # Retry succeeds on Fleet (so summary differs without "not confirmed"), yet adds no second journal entry.
    monkeypatch.delenv("DIGEST_FAKE_FLEET_FAIL")
    completed = _publish(directory)
    assert completed.returncode == 0, completed.stderr
    assert destinations("journal") == notes

    # A partial journal window still writes its one entry, and a retry writes none.
    partial_day = "2025-02-02"
    partial_dir = journal(head=_END + 1)
    assert _publish(partial_dir, partial_day).returncode == 1
    partial_notes = destinations("journal")
    assert f"error-digest:{partial_day}" in partial_notes
    assert len(partial_notes) == len(notes) + 1
    assert _publish(partial_dir, partial_day).returncode == 1
    assert destinations("journal") == partial_notes


def test_backfill_recognizes_only_completed_legacy_days(journal, destinations, tmp_path):
    directory = journal()
    assert _run(directory) == 0
    key = f"error-digest:{_DAY}:{'a' * 64}"
    legacy = {f"{key}:part:2": "details", f"{key}:part:1": "summary"}
    legacy.update({f"other:{i}": "later note" for i in range(100)})
    notes = tmp_path / "journal-writes.json"
    notes.write_text(json.dumps(legacy))
    next_day = date(2025, 2, 2)
    digest._publish_run(next_day, directory, "devops", backfill=True, max_new=20)
    published = destinations("journal")
    assert published.keys() - legacy.keys() == {f"error-digest:{next_day}"}
    digest._publish_run(next_day, directory, "devops", backfill=True, max_new=20)
    assert destinations("journal") == published

    # Continuations alone mean the old writer did not finish.
    del published[f"{key}:part:1"]
    notes.write_text(json.dumps(published))
    digest._publish_run(next_day, directory, "devops", backfill=True, max_new=20)
    assert destinations("journal").keys() - published.keys() == {f"error-digest:{_DAY}"}


def test_journal_skips_oversized_kind_and_fills_ten_slots_in_rank_order(journal, destinations):
    rows = [_entry("|" * 1000, PRIORITY="3", MESSAGE="oversized")] * 12
    for count, label in enumerate("abcdefghijk", 1):
        rows.extend([_entry(PRIORITY="3", MESSAGE=f"failed {label}")] * count)
    directory = journal(rows)
    result = _publish(directory)
    assert result.returncode == 0, result.stderr
    body = _journal_body(destinations("journal"), _DAY)
    assert len(body) <= 2000
    assert [line[-1] for line in body.splitlines() if line.startswith("- ")] == list("kjihgfedcb")
    assert "2 more new kinds" in body


def test_unreadable_journal_history_blocks_replay_of_saved_day(journal, destinations, monkeypatch):
    directory = journal()
    assert _run(directory) == 0
    monkeypatch.setenv("DIGEST_FAKE_JOURNAL_FAIL", "list")
    assert _publish(directory).returncode == 1
    assert f"error-digest:{_DAY}" not in destinations("journal")


@pytest.mark.parametrize("retry", [False, True])
def test_publish_ranks_shared_signature_once_with_combined_count(journal, destinations, monkeypatch, retry):
    common = _entry("", PRIORITY="4", SYSLOG_IDENTIFIER="writer", MESSAGE="shared warning")
    directory = journal([common, common, {**common, "_SYSTEMD_UNIT": "daemon.service"}]
                        + [_entry(PRIORITY="4", MESSAGE="other warning")] * 2)
    if retry:
        monkeypatch.setenv("DIGEST_FAKE_JOURNAL_FAIL", "1")
        assert _publish(directory).returncode == 1
        assert not destinations("journal")
        assert len(destinations("fleet")) == 1
        monkeypatch.delenv("DIGEST_FAKE_JOURNAL_FAIL")
    result = _publish(directory)
    assert result.returncode == 0, result.stderr
    proposals = destinations("fleet")
    sig = digest.signature("journal", "ident:writer", "warning", "shared warning")
    assert len(proposals) == 1 and f"{sig} (3)" in next(iter(proposals.values()))
    note = _journal_entry(destinations("journal"), _DAY)
    assert "4 warnings" in note.splitlines()[0] and "(2 new)" in note.splitlines()[0]
    rows = [line for line in note.splitlines() if line.startswith("- ")]
    assert len(rows) == 2 and f"{sig} (3)" in rows[0] and "other warning" in rows[1]
    assert "0 more new kinds" in note


def _xino_warning(path):
    return f"overlayfs: fs on '{path}' does not support file handles, falling back to xino=off."


def _kernel(message, priority="4"):
    return _entry("", PRIORITY=priority, _TRANSPORT="kernel", SYSLOG_IDENTIFIER="kernel", MESSAGE=message)


def test_pytest_xino_warnings_do_not_inflate_kernel_counts_before_or_after_pivot_root(journal):
    directory = journal([
        _kernel(_xino_warning("/var/tmp/lu/pytest-runs/runs/test/upper")),
        _kernel(_xino_warning("/oldroot/var/tmp/lu/pytest-runs/runs/test/upper")),
    ])
    assert _run(directory) == 0
    report = json.loads((directory / f"error-digest-{_DAY}.json").read_bytes())
    assert report["journal"]["entries"] == 2
    assert report["totals"]["warning"] == 0
    assert report["kinds"] == []


def test_pytest_xino_filter_preserves_other_warnings_and_kernel_errors(journal):
    path = "/var/tmp/lu/pytest-runs/runs/test/upper"
    warning = _xino_warning(path)
    other = f"overlayfs: fs on '{path}' does not support d_type."
    oom = "Memory cgroup out of memory: Killed process 1234"
    directory = journal([
        _kernel(warning),
        _kernel(_xino_warning("/var/tmp/lu/production/upper")),
        _kernel(_xino_warning("/var/tmp/lu/pytest-runs/../production/upper")),
        _kernel(_xino_warning("/var/tmp/lu/pytest-runs-old/upper")),
        _kernel(other),
        _kernel(warning, priority="3"),
        _kernel(oom, priority="3"),
        _entry(PRIORITY="4", SYSLOG_IDENTIFIER="kernel", MESSAGE=warning),
    ])
    assert _run(directory) == 0
    report = json.loads((directory / f"error-digest-{_DAY}.json").read_bytes())
    kernel = next(unit for unit in report["journal"]["units"] if unit["family"] == "ident:kernel")
    assert kernel["warning"] == 4
    assert kernel["error"] == 2
    assert {(kind["source"], kind["severity"], kind["template"]): kind["count"] for kind in report["kinds"]} == {
        ("host", "warning", _xino_warning("<path>")): 3,
        ("host", "warning", other.replace(path, "<path>")): 1,
        ("host", "error", _xino_warning("<path>")): 1,
        ("host", "error", oom.replace("1234", "<n>")): 1,
        ("journal", "warning", _xino_warning("<path>")): 1,
    }


def test_host_notices_are_separate_from_application_errors(journal, destinations):
    """Host kernel and system notices can inflate application error counts."""
    directory = journal([
        _entry(PRIORITY="3", SYSLOG_IDENTIFIER="kernel", _SYSTEMD_UNIT="user@.service"),
        _entry("", PRIORITY="3", _TRANSPORT="kernel", SYSLOG_IDENTIFIER="kernel", MESSAGE="kernel notice"),
        _entry("", PRIORITY="4", _TRANSPORT="journal", _PID="1", MESSAGE="system warning"),
        _entry("", PRIORITY="4", _SYSTEMD_UNIT="daemon.service", MESSAGE="daemon warning",
               __REALTIME_TIMESTAMP=str(_END - 1)),
    ], tail=_END)
    result = _publish(directory)
    assert result.returncode == 0, result.stderr
    entry = _journal_entry(destinations("journal"), _DAY)
    assert entry.startswith(f"Error digest {_DAY}: 1 errors, 0 warnings, 4 kinds")
    report = json.loads((directory / f"error-digest-{_DAY}.json").read_bytes())
    assert {kind["source"] for kind in report["kinds"]} == {"journal", "host"}
    assert sum(kind["count"] for kind in report["kinds"] if kind["source"] == "host") == 3


def test_published_rows_preserve_boundaries_between_scanned_fields(journal, destinations, monkeypatch):
    """Severity adjacency and whitespace folding can make a stored kind fail egress."""
    monkeypatch.setenv("ERROR_DIGEST_MAX_NEW", "1")
    directory = journal([
        _entry("", PRIORITY="3", _TRANSPORT="syslog", SYSLOG_IDENTIFIER="ssh", MESSAGE="client failed"),
        _entry(PRIORITY="4", MESSAGE="a\0ssh\0fixture-alias"),
        _entry("", PRIORITY="4", SYSLOG_IDENTIFIER="a\0ssh\0fixture-alias suffix", MESSAGE="group warning"),
        _entry("", PRIORITY="4", SYSLOG_IDENTIFIER="fe80:", MESSAGE="prefix warning"),
    ])
    result = _publish(directory)
    assert result.returncode == 0, result.stderr
    proposal, = destinations("fleet").values()
    for body in (proposal, _journal_body(destinations("journal"), _DAY)):
        assert "ident:ssh [error] - client failed" in body
        assert "[warning] - <withheld:opsec:ssh-alias>" in body
        assert "<withheld:opsec:ssh-alias> [warning] - group warning" in body
        assert "fixture-alias" not in body
    assert "ident:fe80: (1 new kinds, 1 occurrences)" in proposal

    def refused_proposal(*args):
        raise digest.DigestError("egress: refused (opsec_scan)")

    next_day = "2025-02-02"
    journal([_entry(PRIORITY="3", MESSAGE="new application failure", __REALTIME_TIMESTAMP=str(_END))])
    monkeypatch.setattr(digest, "_prepare_proposal", refused_proposal)
    assert digest.main(["--day", next_day, "--report-dir", str(directory), "--publish"]) == 1
    entry = _journal_entry(destinations("journal"), next_day)
    assert "egress: refused (opsec_scan)" in entry
    assert "new application failure" in entry
    assert list(destinations("fleet").values()) == [proposal]


def test_mcp_failures_group_by_server_name_not_anonymous_transport(journal):
    """Defect class: an MCP client failure counted without its server name has no owner (#2466).

    Kinds must be grouped by the recorded server name, one count per server and phase; a malformed
    entry is reported as unreadable rather than counted under a guessed server.
    """
    journal()
    start, end = digest._window(digest.date.fromisoformat(_DAY))
    finished = "2025-02-01T12:00:00Z"

    def record(task_id, status, failures):
        return {"task_id": task_id, "agent": "codex", "model": "fixture-model", "status": status,
                "finished_at": finished, "mcp_failures": failures}

    def failure(server, phase, count=1):
        return {"server": server, "phase": phase, "attribution": "sole_configured_server", "count": count}

    records = [
        record("mcp-a", "failed", [failure("sources", "transport", 2), failure("sources", "resources/list")]),
        record("mcp-b", "done", [failure("sources", "transport"), failure("wikipedia", "initialize")]),
        record("mcp-c", "failed", [failure("sources", "transport")]),
        record("mcp-d", "done", [{"phase": "transport", "count": 1}, failure("sources", "Bad Phase"),
                                 failure("sources", "transport", 0), failure("sources", "transport", True)]),
        record("mcp-e", "done", "sources"),
    ]
    report = digest.Digest(records)
    assert report.collect_tasks(records, start, end) == 5
    kinds = {(kind["source"], tuple(kind["group"]), kind["severity"], kind["template"]): kind["count"]
             for kind in report.report(digest.date.fromisoformat(_DAY), 0, 5)["kinds"]}
    unreadable = ("digest", ("codex", "fixture-model"), "error", "digest/unreadable-record/invalid-mcp-failure")
    assert kinds == {
        ("mcp", ("sources",), "error", "mcp/transport"): 3,
        ("mcp", ("sources",), "error", "mcp/resources/list"): 1,
        ("mcp", ("sources",), "warning", "mcp/transport"): 1,
        ("mcp", ("wikipedia",), "warning", "mcp/initialize"): 1,
        ("task", ("codex", "fixture-model"), "error", "task/failed/untyped"): 2,
        unreadable: 5,
    }
    workers = report.report(digest.date.fromisoformat(_DAY), 0, 5)["tasks"]["workers"]
    assert workers == [{"agent": "codex", "model": "fixture-model", "error": 11, "warning": 2}]


def test_out_of_window_payloads_are_released_but_their_names_still_redact_the_journal(journal, monkeypatch):
    """Discarding past days must not expose old task identifiers or count their errors again."""
    import weakref

    class Row(dict):
        pass

    retained = weakref.WeakValueDictionary()
    parse = store.parse_task_record

    def track(path, raw):
        row = Row(parse(path, raw))
        retained[path.name] = row
        assert len(retained) <= 3
        return row

    monkeypatch.setattr(store, "parse_task_record", track)
    for i in range(20):
        row = dict(task_id=f"past-job-{i}", agent="pastagent", status="failed", finished_at="2025-01-30T00:00:00Z")
        (store.tasks_dir() / f"{i}.json").write_text(json.dumps(row))
    directory = journal([_entry(PRIORITY="3", MESSAGE="pastagent refused past-job-17")])
    assert _run(directory) == 0
    report = json.loads((directory / f"error-digest-{_DAY}.json").read_text())
    assert report["tasks"]["settled"] == 0
    assert report["kinds"] and "pastagent" not in str(report) and "past-job" not in str(report)
