"""Unit tests for thin fleet-comms CLI (plane-status + formal-job get)."""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.fleet_comms import cli as comms_cli
from lu_machinery.fleet_comms.cli import (
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    build_parser,
    get_formal_review_job,
    main,
)
from lu_machinery.fleet_comms.migrations import MIGRATIONS, apply_migrations
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError
from tests.helpers.product_tree import configured_roots as configured_roots


def _seed_plane_db(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "comms.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        assert apply_migrations(conn) == MIGRATIONS[-1].version
        conn.execute(
            """INSERT INTO formal_review_jobs(
                review_id, repository, pr_number, head_sha, gate_kind,
                state, snapshot_artifact_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "rev-abc",
                "learn-ukrainian/learn-ukrainian.github.io",
                5512,
                "deadbeefcafebabe0123456789abcdef01234567",
                "cross-family-review",
                "open",
                None,
                "2026-07-20T12:00:00Z",
            ),
        )
        conn.execute(
            """INSERT INTO formal_review_attempts(
                review_attempt_id, review_id, attempt_number,
                completion_state, raw_capture_artifact_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                "att-1",
                "rev-abc",
                1,
                "incomplete",
                None,
                "2026-07-20T12:01:00Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_plane_status_cli_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "shadow")
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    tele = tmp_path / "tele.jsonl"
    tele.write_text(
        json.dumps({"event": "plane_complete", "parity_ok": True}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FLEET_COMMS_PLANE_TELEMETRY", str(tele))

    rc = main(["plane-status"])
    assert rc == EXIT_OK
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["mode"] == "shadow"
    assert data["enabled"] is True
    assert data["read_only"] is True
    assert data["response_schema_version"] == "comms.v2"
    assert data["store"]["kind"] == "comms-plane"
    assert data["store"]["reachable"] is False
    assert "plane_root" not in data
    assert data["parity_telemetry"]["event_count"] == 1


def test_plane_status_cli_root_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Every --root entrypoint refuses a checkout before invoking its handler."""
    monkeypatch.delenv("FLEET_COMMS_MESSAGE_PLANE", raising=False)
    monkeypatch.delenv("FLEET_COMMS_ROOT", raising=False)
    root = tmp_path / "custom-root"
    root.mkdir()
    rc = main(["plane-status", "--root", str(root)])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    # Config default is authority; --root only redirects storage, not mode.
    assert data["mode"] == "authority"
    assert data["response_schema_version"] == "comms.v2"
    assert data["store"]["kind"] == "comms-plane"
    assert "plane_root" not in data

    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    before = sorted(checkout.rglob("*"))
    pending = [((), build_parser())]
    entrypoints = []
    while pending:
        command, parser = pending.pop()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                pending.extend(((*command, name), child) for name, child in action.choices.items())
        if not any("--root" in action.option_strings for action in parser._actions):
            continue
        argv = list(command)
        required = [action for action in parser._actions if action.required]
        for group in parser._mutually_exclusive_groups:
            if group.required:
                required.append(group._group_actions[0])
        for action in required:
            if action.option_strings:
                argv.append(action.option_strings[0])
            argv.append("1" if action.type is int or action.dest == "timeout"
                        else "fixture:1" if action.dest == "items" else "fixture")
        entrypoints.append((argv, parser.get_default("func").__name__))
    assert len(entrypoints) == 36
    assert any(argv[:2] == ["deliveries", "wait"] for argv, _ in entrypoints)
    assert any(argv[:1] == ["seat-wait"] for argv, _ in entrypoints)
    assert any(argv[:1] == ["coordinator-watch"] for argv, _ in entrypoints)
    for argv, handler_name in entrypoints:
        handler = Mock(side_effect=AssertionError("unsafe root reached command handler"))
        with monkeypatch.context() as guard:
            guard.setattr(f"lu_machinery.fleet_comms.cli.{handler_name}", handler)
            assert main([*argv, "--root", str(checkout)]) == EXIT_ERROR
        output = capsys.readouterr()
        if handler_name == "cmd_fleet_exchange":
            assert output.err == ""
            assert json.loads(output.out) == {
                "content_included": False,
                "error": "plane_root_is_git_checkout",
                "read_only": True,
                "response_schema_version": "comms.v2",
                "source": "authority",
            }
        else:
            assert output.out == ""
            assert output.err == "plane_root_is_git_checkout\n"
        handler.assert_not_called()
    assert sorted(checkout.rglob("*")) == before

    boundary_args = SimpleNamespace(root=str(checkout), tasks_dir=str(tmp_path / "uncreated"))
    with pytest.raises(PlaneRootAnchorError, match=r"^plane_root_is_git_checkout$"):
        comms_cli._resolve_plane_db(boundary_args)
    with pytest.raises(PlaneRootAnchorError, match=r"^plane_root_is_git_checkout$"):
        comms_cli.cmd_bottleneck_metrics(boundary_args)
    assert not (tmp_path / "uncreated").exists()
    assert comms_cli._resolve_plane_db(SimpleNamespace(root=str(root))) == root / "comms.sqlite3"

    alias = tmp_path / "checkout-alias"
    alias.symlink_to(checkout, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    assert main(["plane-status", "--root", "checkout-alias/absent/.."]) == EXIT_ERROR
    assert capsys.readouterr().err == "plane_root_is_git_checkout\n"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(alias))
    assert main(["plane-status"]) == EXIT_ERROR
    assert capsys.readouterr().err == "plane_root_is_git_checkout\n"

    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    state = tmp_path / "state"
    default_root = state / "batch_state" / "fleet-comms" / "v1"
    default_root.parent.mkdir(parents=True)
    default_root.symlink_to(loop)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    before = sorted(tmp_path.rglob("*"))
    monkeypatch.chdir(checkout)
    connect = Mock(side_effect=AssertionError("unresolvable root reached backend"))
    monkeypatch.setattr(comms_cli, "cp_connect", connect)
    monkeypatch.setattr("lu_machinery.fleet_comms.message_plane.cp_connect", connect)
    for env_root in (str(loop), None):
        if env_root is not None:
            monkeypatch.setenv("FLEET_COMMS_ROOT", env_root)
        else:
            monkeypatch.delenv("FLEET_COMMS_ROOT", raising=False)
        assert main(["plane-status"]) == EXIT_ERROR
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err == "plane_root_unresolvable\n"
        with pytest.raises(PlaneRootAnchorError, match=r"^plane_root_unresolvable$"):
            comms_cli._resolve_plane_db(SimpleNamespace(root=None))
    connect.assert_not_called()
    assert sorted(tmp_path.rglob("*")) == before


def test_get_formal_review_job_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plane"
    _seed_plane_db(root)
    job = get_formal_review_job("rev-abc", root=root)
    assert job["review_id"] == "rev-abc"
    assert job["pr_number"] == 5512
    assert job["gate_kind"] == "cross-family-review"
    assert len(job["attempts"]) == 1
    assert job["attempts"][0]["review_attempt_id"] == "att-1"

    # Even an existing DB at a checkout root must be refused before opening it.
    (root / ".git").mkdir()
    before = (root / "comms.sqlite3").read_bytes()
    connect = Mock(side_effect=AssertionError("checkout root reached a connection"))
    monkeypatch.setattr("lu_machinery.fleet_comms.cli.cp_connect", connect)
    with pytest.raises(PlaneRootAnchorError, match=r"^plane_root_is_git_checkout$"):
        get_formal_review_job("rev-abc", root=root)
    connect.assert_not_called()
    assert (root / "comms.sqlite3").read_bytes() == before


def test_formal_job_get_cli(tmp_path: Path, capsys) -> None:
    root = tmp_path / "plane"
    _seed_plane_db(root)
    rc = main(["formal-job", "get", "rev-abc", "--root", str(root)])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["review_id"] == "rev-abc"
    assert data["repository"] == "learn-ukrainian/learn-ukrainian.github.io"
    assert data["attempts"][0]["completion_state"] == "incomplete"


def test_formal_job_get_not_found(tmp_path: Path, capsys) -> None:
    root = tmp_path / "plane"
    _seed_plane_db(root)
    rc = main(["formal-job", "get", "missing", "--root", str(root)])
    assert rc == EXIT_NOT_FOUND
    err = capsys.readouterr().err
    assert "not found" in err


def test_formal_job_get_missing_db(tmp_path: Path, capsys) -> None:
    rc = main(["formal-job", "get", "rev-abc", "--root", str(tmp_path / "empty")])
    assert rc == EXIT_ERROR
    assert "plane DB not found" in capsys.readouterr().err


@pytest.mark.parametrize(("caller", "initiator"), [(None, "operator"), ("claude", "claude")])
def test_acp_discuss_cli_scopes_active_transport_and_restores_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    caller,
    initiator,
) -> None:
    """Also fails when a shell without agent identity starts a discussion whose legs refuse the unknown Source."""
    from lu_machinery.agent_runtime import acpx_discuss

    observed: list[object] = []

    def fake_run_discussion(**kwargs):
        observed.extend((os.environ.get("LU_ACPX_TRANSPORT"), kwargs["participants"], kwargs["initiator"]))
        return {"state": "COMPLETE"}

    for variable in (
        "LU_RUNTIME_INITIATOR", "SESSION_HANDOFF_AGENT", "CODEX_THREAD_ID", "CODEX_SESSION",
        "CLAUDE_AGENT_NAME", "GROK_AGENT", "GEMINI_SESSION",
    ):
        monkeypatch.delenv(variable, raising=False)
    if caller:
        monkeypatch.setenv("SESSION_HANDOFF_AGENT", caller)
    monkeypatch.setenv("LU_ACPX_TRANSPORT", "shadow")
    monkeypatch.setattr(acpx_discuss, "run_discussion", fake_run_discussion)
    monkeypatch.setattr("sys.stdin", io.StringIO("bounded design question"))

    rc = main(
        [
            "acp-discuss",
            "--cwd",
            str(tmp_path),
            "--task-id",
            "task-6094",
            "--correlation-id",
            "corr-6094",
            "--idempotency-key",
            "idem-6094",
            "--with",
            "claude,deepseek",
            "--rounds",
            "2",
            "--json",
        ]
    )

    assert rc == EXIT_OK
    assert observed == ["active", ("claude", "deepseek"), initiator]
    assert os.environ["LU_ACPX_TRANSPORT"] == "shadow"
    assert json.loads(capsys.readouterr().out) == {"state": "COMPLETE"}


def test_supported_bridge_command_defaults_to_durable_acp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    configured_roots,
) -> None:
    from lu_machinery.ai_agent_bridge import _discuss

    # The private bridge checkout uses the explicit ACP test workspace hook.
    monkeypatch.setenv("AB_REPO_ROOT", str(configured_roots.primary))
    monkeypatch.setenv("LU_TEST_ACP_PRIMARY_ROOT", str(configured_roots.primary))
    monkeypatch.setattr(
        "lu_machinery.fleet_comms.artifacts.default_plane_root",
        lambda **_kwargs: tmp_path / "authority-plane",
    )
    monkeypatch.delenv("LU_AGENT_COMM_TRANSPORT", raising=False)
    monkeypatch.delenv("LU_RUNTIME_INITIATOR", raising=False)
    monkeypatch.delenv("LU_RUNTIME_INITIATOR_SOURCE", raising=False)
    # Keep launcher-provided seat identity out of the default-initiator check.
    for variable in (
        "SESSION_HANDOFF_AGENT",
        "SESSION_STREAM_AGENT",
        "CODEX_SESSION",
        "CLAUDE_AGENT_NAME",
        "GROK_AGENT",
        "GEMINI_SESSION",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-6159")
    observed: dict[str, object] = {}

    def fake_run_discussion(**kwargs):
        observed.update(kwargs)
        return {
            "conversation_id": "conversation_" + ("a" * 32),
            "state": "COMPLETE",
            "rounds_completed": 2,
            "synthesis": "ACP synthesis",
        }

    monkeypatch.setattr("lu_machinery.agent_runtime.acpx_discuss.run_discussion", fake_run_discussion)
    monkeypatch.setattr(
        "lu_machinery.agent_runtime.runner.invoke",
        lambda *_a, **_k: pytest.fail("eligible ACP discussion must not call bridge runtime"),
    )
    args = SimpleNamespace(
        channel="architecture",
        body="Compare the bounded options.",
        with_agents="claude,deepseek",
        max_rounds=2,
        review=False,
        models=None,
    )

    assert _discuss.handle_discuss(args) == 0
    assert observed["participants"] == ("claude", "deepseek")
    assert observed["initiator"] == "codex"
    assert "Compare the bounded options." in str(observed["prompt"])
    assert "--- monitor: project state" not in str(observed["prompt"])
    output = capsys.readouterr().out
    assert "transport: ACP (claude, deepseek)" in output
    assert "conversation: conversation_" in output
    from lu_machinery.fleet_comms.authority import AuthorityService

    with AuthorityService(root=tmp_path / "authority-plane") as authority:
        result = authority.store.connection.execute(
            "SELECT body_inline FROM comms_messages WHERE kind = 'discussion-result'"
        ).fetchone()
    assert result is not None
    assert "[ACP COMPLETE]" in str(result["body_inline"])


def test_acp_discuss_cli_busy_is_body_free_no_queue_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    from lu_machinery.agent_runtime import acpx_discuss

    def refuse_busy(**_kwargs):
        raise acpx_discuss.AcpxDiscussionBusyError("private holder details")

    monkeypatch.setattr(acpx_discuss, "run_discussion", refuse_busy)
    monkeypatch.setattr("sys.stdin", io.StringIO("bounded design question"))

    rc = main(
        [
            "acp-discuss",
            "--cwd",
            str(tmp_path),
            "--task-id",
            "task-6094",
            "--correlation-id",
            "corr-6094",
            "--idempotency-key",
            "idem-6094",
            "--json",
        ]
    )

    output = capsys.readouterr()
    assert rc == EXIT_ERROR
    assert json.loads(output.out) == {
        "classification": "busy",
        "queued": False,
        "retryable": False,
        "state": "BUSY",
    }
    assert output.err == ""
    assert "private holder details" not in output.out


def test_acp_verify_cli_exit_codes_and_compact_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    from lu_machinery.agent_runtime import acpx_discuss

    conversation_id = "conversation_" + ("a" * 32)
    monkeypatch.setattr(
        acpx_discuss,
        "verify_discussion_receipt",
        lambda **_kwargs: {
            "conversation_id": conversation_id,
            "verified": True,
            "content_included": False,
        },
    )

    rc = main(
        [
            "acp-verify",
            "--conversation-id",
            conversation_id,
            "--root",
            str(tmp_path),
            "--require-replay",
            "--json",
        ]
    )

    assert rc == EXIT_OK
    assert json.loads(capsys.readouterr().out) == {
        "content_included": False,
        "conversation_id": conversation_id,
        "verified": True,
    }


def test_cli_collectors_emit_store_not_db_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLEET_COMMS_ROOT", raising=False)
    missing_plane = tmp_path / "missing-plane"

    for command in ("metrics", "backlog", "dead-letters"):
        rc = main([command, "--root", str(missing_plane)])
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["response_schema_version"] == "comms.v2"
        assert payload["store"]["kind"] == "comms-plane"
        assert payload["store"]["reachable"] is False
        assert "db_path" not in payload


def _publish_receipt(capsys, argv: list[str], expected: int = EXIT_OK) -> dict | None:
    assert main(argv) == expected
    output = capsys.readouterr()
    return json.loads(output.out) if expected == EXIT_OK else None


@pytest.mark.usefixtures("placeholder_seats_registered")
def test_publish_accepts_an_empty_message_body_defect_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Defect class: publish accepts an empty message body.

    "-" with empty stdin and a whitespace-only literal were delivered as the
    empty-string digest; both must be refused with ``message_body_empty``
    before any message is written.
    """
    from lu_machinery.fleet_comms.authority import AuthorityService

    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    assert main(["channel", "create", "cto", "--subscriber", "codex"]) == EXIT_OK
    capsys.readouterr()
    for body, stdin in (("-", ""), ("  \n\t", None)):
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        argv = ["channel", "publish", "cto", body, "--sender", "devops", "--idempotency-key", f"empty-{len(body)}"]
        assert main(argv) == EXIT_ERROR
        assert "message_body_empty" in capsys.readouterr().err
    with AuthorityService(root=root) as service:
        assert service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0] == 0


@pytest.mark.usefixtures("placeholder_seats_registered")
def test_publish_retry_after_context_revision_returns_original_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Defect class: a same-key retry is refused after store state the caller never sent changes.

    A publisher that crashed after commit retries with the same key and payload.
    The channel's context revision and its subscribers change in between; the
    retry must return the original receipt, field for field, never a refusal or
    a second message.
    """
    from lu_machinery.fleet_comms.authority import AuthorityService

    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    assert main(["channel", "create", "cto", "--subscriber", "codex"]) == EXIT_OK
    assert main(["channel", "context", "cto", "context revision one"]) == EXIT_OK
    capsys.readouterr()
    direct = ["channel", "publish", "cto", "digest proposal", "--sender", "devops", "--recipient", "other",
              "--recipient", "codex", "--correlation-id", "", "--kind", "proposal", "--idempotency-key", "retry-direct"]
    fanout = ["channel", "publish", "cto", "fan-out notice", "--sender", "devops", "--idempotency-key", "retry-fanout"]
    receipts = [_publish_receipt(capsys, argv) for argv in (direct, fanout)]

    # The publisher crashes here, after commit; the channel then moves on.
    assert main(["channel", "context", "cto", "context revision two"]) == EXIT_OK
    assert main(["channel", "subscribe", "cto", "agy"]) == EXIT_OK
    capsys.readouterr()

    assert [_publish_receipt(capsys, argv) for argv in (direct, fanout)] == receipts
    with AuthorityService(root=root) as service:
        connection = service.store.connection
        assert connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0] == 2
        assert sorted(
            row[0] for row in connection.execute("SELECT recipient FROM authority_deliveries")
        ) == ["codex", "codex", "other"]


@pytest.mark.usefixtures("placeholder_seats_registered")
def test_publish_same_key_different_payload_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Control: a different message, recipient or context pin under a used key is still refused."""
    from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError

    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    assert main(["channel", "create", "cto", "--subscriber", "codex"]) == EXIT_OK
    assert main(["channel", "context", "cto", "context revision one"]) == EXIT_OK
    capsys.readouterr()
    base = ["channel", "publish", "cto", "--sender", "devops", "--idempotency-key", "retry-control"]
    original = _publish_receipt(capsys, [*base[:3], "digest proposal", *base[3:], "--recipient", "other"])
    assert original is not None
    for argv in (
        [*base[:3], "another proposal", *base[3:], "--recipient", "other"],
        [*base[:3], "digest proposal", *base[3:], "--recipient", "codex"],
        [*base[:3], "digest proposal", *base[3:]],
    ):
        assert main(argv) == EXIT_ERROR
        assert "idempotency_key_reused_with_different_payload" in capsys.readouterr().err
    with AuthorityService(root=root) as service:
        message = service.get_message(original["message_id"])
        with pytest.raises(AuthorityServiceError, match="idempotency_key_reused_with_different_payload"):
            service.publish_message(
                sender="devops", body="digest proposal", channel="cto", recipients=("other",),
                provenance={"Source": "operator", "Agent": "devops", "Via": "fleet-comms"},
                context_revisions={"pinned": message.context_revisions["channel"]},
                idempotency_key="retry-control",
            )
        assert service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0] == 1


@pytest.mark.usefixtures("placeholder_seats_registered")
def test_coordinator_watch_cli_dry_run_apply_and_write_boundary_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: coordinator-watch CLI writes during dry-run, skips write-boundary refusal, or drops model_calls=0."""
    from lu_machinery.fleet_comms import coordinator_watch as cw
    from lu_machinery.fleet_comms.authority import AuthorityService

    root = tmp_path / "plane"
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    monkeypatch.delenv("LU_FLEET_COMMS_RELAY", raising=False)
    with AuthorityService(root=root):
        pass

    fresh_pr = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at="2026-12-18T14:00:00Z",
        repositories=(
            {"key": "machinery", "repository": "agentic-machinery/machinery", "status": "ok", "pull_requests": []},
            {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "ok", "pull_requests": []},
        ),
    )
    monkeypatch.setattr(cw, "fetch_pr_telemetry_from_monitor", lambda _url=None: fresh_pr)
    monkeypatch.setattr(cw, "_load_leases_from_db", lambda _db=None: [])
    monkeypatch.setattr(cw, "_utc_now", lambda: cw._parse_iso_utc("2026-12-18T14:01:00Z"))

    # 1. Dry-run (default without --apply) emits coordinator-watch.v1 JSON with model_calls=0 and writes no messages.
    rc_dry = main([
        "coordinator-watch",
        "--root",
        str(root),
        "--tasks-dir",
        str(tasks),
        "--no-mail-filing",
    ])
    assert rc_dry == EXIT_OK
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["schema_version"] == "coordinator-watch.v1"
    assert dry_out["applied"] is False
    assert dry_out["model_calls"] == 0
    assert dry_out["content_included"] is False
    assert dry_out["reports_published"] == []
    assert dry_out["streams"]
    with AuthorityService(root=root) as service:
        assert service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0] == 0

    # 2. --apply publishes deterministic hourly reports once; immediate repeat is quiet_repeat with 0 publishes/wakes.
    rc_apply = main([
        "coordinator-watch",
        "--apply",
        "--root",
        str(root),
        "--tasks-dir",
        str(tasks),
        "--no-mail-filing",
    ])
    assert rc_apply == EXIT_OK
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["applied"] is True
    assert apply_out["model_calls"] == 0
    assert len(apply_out["reports_published"]) == len(apply_out["streams"])
    assert apply_out["wakes"] == []

    rc_repeat = main([
        "coordinator-watch",
        "--apply",
        "--root",
        str(root),
        "--tasks-dir",
        str(tasks),
        "--no-mail-filing",
    ])
    assert rc_repeat == EXIT_OK
    repeat_out = json.loads(capsys.readouterr().out)
    assert repeat_out["reports_published"] == []
    assert repeat_out["wakes"] == []
    assert all(s["report_action"] == "quiet_repeat" for s in repeat_out["streams"])

    # 3. Inside a read-only write boundary, coordinator-watch is refused with EXIT_ERROR.
    monkeypatch.setenv("LU_WRITE_BOUNDARY_BROKER", "/tmp/unused.sock")
    rc_broker = main(["coordinator-watch"])
    assert rc_broker == EXIT_ERROR
    assert "read-only workers" in capsys.readouterr().err


@pytest.fixture
def page_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, placeholder_seats_registered):
    """A plane with the ``cto`` channel, and ``publish`` that returns the page the stored message carries."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    root, tasks = tmp_path / "plane", tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "writer.json").write_text(json.dumps({"task_id": "writer", "page": "bio/oleksa-dovbush"}))
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    for name in ("LU_WRITE_BOUNDARY_BROKER", "LU_PAGE"):
        monkeypatch.delenv(name, raising=False)
    assert main(["channel", "create", "cto", "--subscriber", "codex"]) == EXIT_OK
    capsys.readouterr()

    def publish(sender: str, key: str, *extra: str, body: str = "a report") -> tuple[str, str | None]:
        receipt = _publish_receipt(capsys, ["channel", "publish", "cto", body, "--sender", sender, "--recipient", "codex",
                                            "--idempotency-key", key, *extra])
        assert receipt is not None
        with AuthorityService(root=root) as service:
            return receipt["message_id"], service.get_message(receipt["message_id"]).provenance.get("Page")

    return publish


def test_a_tasks_message_carries_its_page_without_the_sender_naming_it(page_plane, monkeypatch, capsys) -> None:
    """Defect class: a message of a page's task cannot be found by the page, or a seat's message gets a page."""
    assert page_plane("writer", "k1")[1] == "bio/oleksa-dovbush"
    assert page_plane("devops", "k2")[1] is None
    assert page_plane("writer", "k3", "--page", "hist/kyiv")[1] == "hist/kyiv"
    monkeypatch.setenv("LU_PAGE", "a1/greetings")  # a worker that signs with another name than its task
    assert page_plane("devops", "k4")[1] == "a1/greetings"
    assert main(["channel", "publish", "cto", "text", "--sender", "writer", "--idempotency-key", "k5",
                 "--page", "../secret"]) == EXIT_ERROR
    assert "page_invalid" in capsys.readouterr().err


def test_a_retry_whose_page_label_changed_returns_the_first_receipt(page_plane, tmp_path: Path, capsys) -> None:
    """Defect class: a message sent before its task had a page label (or whose record cannot be read for a moment)
    is refused on its retry as another message, or the label lets a really different message pass under the key."""
    record = tmp_path / "tasks" / "writer.json"
    labelled = record.read_text()
    record.write_text("{damaged")
    first = page_plane("writer", "retry")
    record.write_text(labelled)
    assert first[1] is None and page_plane("writer", "retry") == first
    assert main(["channel", "publish", "cto", "another report", "--sender", "writer", "--recipient", "codex",
                 "--idempotency-key", "retry"]) == EXIT_ERROR
    assert "idempotency_key_reused_with_different_payload" in capsys.readouterr().err
