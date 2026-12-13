"""Synthetic launcher continuity cases for Refs #10916."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import session_supervisor
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.hooks import session_start_gate as gate
from lu_machinery.orchestration import process_identity
from lu_machinery.orchestration import thread_handoff as th
from lu_machinery.session_canary import handoff_select
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_supervisor.remote import RemoteEpicClient, lease_digest
from tests.host_context.conftest import git
from tests.launcher_sandbox import launcher_environment
from tests.orchestration.test_thread_handoff import sample_snapshot

REPO = Path(__file__).resolve().parents[2]


def _seed_monitor_db_lease(
    state_root: Path,
    *,
    stream: str,
    session_id: str,
    lease_id: str,
    generation: int,
    fencing_token: int,
    agent: str,
    harness: str,
    instance_id: str,
    process_id: int,
    task_id: str | None = None,
    host_id: str | None = None,
    heartbeat_at: str = "2026-11-02T20:20:00Z",
    expires_at: str = "2026-11-03T12:00:00Z",
    ttl_seconds: int = 900,
) -> Path:
    """Seed Monitor's authoritative SQLite store with one exact active stream lease."""
    from lu_machinery.session_streams.db import DEFAULT_RELATIVE_DATABASE, SessionStreamDatabase

    db_path = state_root / DEFAULT_RELATIVE_DATABASE
    for suffix in ("", "-wal", "-shm"):
        stale = Path(f"{db_path}{suffix}")
        if stale.exists():
            stale.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    epic_num = int(stream.split(":")[1])
    db = SessionStreamDatabase(db_path)
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO streams(stream_id, kind, epic_number, created_at) VALUES (?, 'epic', ?, ?)",
            (stream, epic_num, heartbeat_at),
        )
        conn.execute(
            "INSERT INTO sessions(session_id, stream_id, state, lineage_id, opened_at, updated_at, closed_at, state_version) "
            "VALUES (?, ?, 'open', ?, ?, ?, NULL, 1)",
            (session_id, stream, f"lineage-{generation}", heartbeat_at, heartbeat_at),
        )
        cur = conn.execute(
            "INSERT INTO lease_events(stream_id, session_id, lease_id, generation, fencing_token, event_type, "
            "holder_kind, holder_agent, holder_harness, holder_instance_id, holder_task_id, holder_process_id, "
            "holder_host_id, ttl_seconds, ts, proof_json, reason) "
            "VALUES (?, ?, ?, ?, ?, 'acquired', 'process', ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'fixture seed')",
            (
                stream, session_id, lease_id, generation, fencing_token,
                agent, harness, instance_id, task_id, process_id, host_id, ttl_seconds, heartbeat_at,
            ),
        )
        event_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO stream_leases(stream_id, session_id, lease_id, generation, fencing_token, state, "
            "holder_kind, holder_agent, holder_harness, holder_instance_id, holder_task_id, holder_process_id, "
            "holder_host_id, heartbeat_at, expires_at, ttl_seconds, version, last_event_id) "
            "VALUES (?, ?, ?, ?, ?, 'active', 'process', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                stream, session_id, lease_id, generation, fencing_token,
                agent, harness, instance_id, task_id, process_id, host_id,
                heartbeat_at, expires_at, ttl_seconds, event_id,
            ),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return db_path


def _write_sealed_incumbent_capsule(
    state_root: Path,
    stream: str,
    *,
    session_id: str,
    lease_id: str,
    generation: int,
    fencing_token: int,
    agent: str,
    harness: str,
    instance_id: str,
    process_id: int,
    task_id: str | None,
    model: str | None,
    effort: str | None,
    account: str | None = None,
    claude_config_dir: str | None = None,
    codex_home: str | None = None,
    host_id: str | None = None,
    mode: int = 0o600,
) -> tuple[Path, str]:
    from lu_machinery.session_supervisor.remote import envelope_digest

    stream_safe = stream.replace(":", "-").replace(" ", "-")
    capsule_dir = state_root / ".agent" / "session-capsules" / stream_safe
    capsule_dir.mkdir(parents=True, exist_ok=True)
    capsule = {
        "schema_version": 1,
        "written_at": "2026-11-02T20:20:00Z",
        "launcher": f"start-{agent}-cto.sh",
        "epic": "epics",
        "stream_id": stream,
        "session_id": session_id,
        "lease_id": lease_id,
        "generation": generation,
        "fencing_token": fencing_token,
        "agent": agent,
        "harness": harness,
        "instance_id": instance_id,
        "process_id": process_id,
        "host_id": host_id,
        "holder_kind": "process",
        "task_id": task_id,
        "model": model,
        "effort": effort,
        "account": account,
        "claude_config_dir": claude_config_dir,
        "codex_home": codex_home,
    }
    path = capsule_dir / f"2026-11-02T20-20-{generation:02d}Z-{process_id}.json"
    path.write_text(json.dumps(capsule, indent=2) + "\n", encoding="utf-8")
    path.chmod(mode)
    digest = envelope_digest({
        "stream_id": stream,
        "session_id": session_id,
        "lease_id": lease_id,
        "generation": generation,
        "fencing_token": fencing_token,
        "holder": {
            "agent": agent,
            "harness": harness,
            "instance_id": instance_id,
            "task_id": task_id,
            "process_id": process_id,
            "holder_kind": "process",
            "host_id": host_id,
        },
    })
    _seed_monitor_db_lease(
        state_root,
        stream=stream,
        session_id=session_id,
        lease_id=lease_id,
        generation=generation,
        fencing_token=fencing_token,
        agent=agent,
        harness=harness,
        instance_id=instance_id,
        process_id=process_id,
        task_id=task_id,
        host_id=host_id,
    )
    return path, digest


def _render_cto_host_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    codex_enabled: str = "1",
    codex_account: str = "sub",
) -> tuple[Path, Path, Path, Path, Path]:
    """Create a host-bound rendered lu-start-cto wrapper, accounts, workspace and role file."""
    home = tmp_path / "home"
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True, exist_ok=True)
    workspace = tmp_path / "cto-workspace"
    cfg = tmp_path / "cto-cfg"
    acct_a = tmp_path / "claude-a"
    acct_b = tmp_path / "claude-b"
    codex_home = home / ".codex"
    for directory in (workspace, cfg, acct_a, acct_b, codex_home):
        directory.mkdir(mode=0o700, exist_ok=True)
    role = cfg / "CTO-ROLE-PROMPT.txt"
    role.write_text("You are the operator-appointed CTO AND cross-epic lead.\n")
    role.chmod(0o600)
    profile = tmp_path / "selector.sh"
    profile.write_text("LU_FLEET_REPO_SELECTOR_FILE=/fixture/selector.yaml\n")
    source = machinery_path("lib/lu-start-cto.workspace.sh").read_text()
    for key, value in {
        "REPO": str(workspace),
        "CFG": str(cfg),
        "LAUNCHER": str(machinery_path("start-claude-cto.sh")),
        "CODEX_LAUNCHER": str(machinery_path("start-codex-cto.sh")),
        "CODEX_ENABLED": codex_enabled,
        "CODEX_ACCOUNT": codex_account,
        "SELECTOR_PROFILE": str(profile),
        "MODEL": "claude-opus-5-5",
        "EFFORT": "high",
        "KICK": "kick",
        "ACCOUNT_A": str(acct_a),
        "ACCOUNT_B": str(acct_b),
    }.items():
        source = source.replace("@" + key + "@", shlex.quote(value))
    wrapper = bindir / "lu-start-cto"
    wrapper.write_text(source)
    wrapper.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    return home, workspace, cfg, acct_a, acct_b


def test_directed_cto_round_trip_binds_each_provider_and_rejects_receipt_drift(tmp_path, monkeypatch, capsys):
    """Defect classes: stale CTO transfers, unbound designations, lost cancel recovery and wrong checkout."""
    gather_git = th.gather_git_state
    _rollover_fixture(monkeypatch)
    _home, workspace, cfg, acct_a, _acct_b = _render_cto_host_fixture(tmp_path, monkeypatch)
    primary, product = tmp_path / "primary", tmp_path / "product"
    for checkout in (primary, product):
        checkout.mkdir()
        git(checkout, "init", "--template=")
        git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", checkout.name)
    monkeypatch.setattr(th, "primary_root", lambda: primary)
    monkeypatch.setattr(th, "product_root", lambda: product)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    monkeypatch.setattr(th, "gather_git_state", gather_git)
    stream = th.cto_rollover_stream()
    note = {}
    native_thread = ""
    monitor = {}
    monkeypatch.setattr(handoff_select, "read_newest_handoff_note", lambda lane: note if lane == "cto" else None)
    monkeypatch.setattr(
        handoff_select,
        "read_handoff_note_by_id",
        lambda lane, note_id, *, allow_superseded=False: (
            note
            if lane == "cto"
            and note.get("id") == note_id
            and (allow_superseded or note.get("status") not in ("done", "dropped"))
            and note.get("status") != "dropped"
            else None
        ),
    )
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **_: {"lease": monitor} if key == stream else {})
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "epics")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CTO_DESIGNATION_REVISION", raising=False)
    monkeypatch.delenv("CTO_DESIGNATION_DIGEST", raising=False)
    monkeypatch.delenv("CTO_DESIGNATION_ROLE_SHA256", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)

    def native_identity(payload, event):
        assert event == payload["hook_event_name"] == "PreToolUse"
        if payload["session_id"] != native_thread:
            raise ValueError("unverified native ID")
        return "claude-cto-" + native_thread

    monkeypatch.setattr(session_supervisor, "codex_cto_hook_identity", native_identity)

    def select(provider, thread, generation):
        nonlocal native_thread
        native_thread = thread
        slot, harness = th.CTO_ROLLOVER_SLOTS[provider]
        for key, value in {
            "ID": stream, "SESSION_ID": f"launcher-{thread}", "LEASE_ID": f"lease-{generation}",
            "GENERATION": str(generation), "FENCING_TOKEN": str(generation), "AGENT": provider,
            "INSTANCE_ID": f"instance-{generation}", "HARNESS": harness,
            "TASK_ID": f"launcher-{provider}-cto", "PROCESS_ID": "42",
        }.items():
            monkeypatch.setenv(f"SESSION_STREAM_{key}", value)
        monkeypatch.setenv("SESSION_HANDOFF_AGENT", slot)
        monkeypatch.setenv("LEARN_UKRAINIAN_SESSION_ID", thread)
        if provider == "claude":
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(acct_a))
            monkeypatch.delenv("CODEX_HOME", raising=False)
        else:
            monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
            monkeypatch.setenv("CODEX_HOME", str(_home / ".codex"))
        monitor.update({
            "state": "active", "lease_digest": lease_digest(lease_from_environment()),
            "expires_at": "2026-11-03T12:00:00Z", "stream_id": stream, "generation": generation,
            "holder": {"agent": provider, "harness": harness, "task_id": f"launcher-{provider}-cto", "process_id": 42},
        })
        _write_sealed_incumbent_capsule(
            tmp_path,
            stream,
            session_id=f"launcher-{thread}",
            lease_id=f"lease-{generation}",
            generation=generation,
            fencing_token=generation,
            agent=provider,
            harness=harness,
            instance_id=f"instance-{generation}",
            process_id=42,
            task_id=f"launcher-{provider}-cto",
            model="claude-opus-5-5" if provider == "claude" else "gpt-6.3-astra",
            effort="high",
            account="a" if provider == "claude" else "sub",
            claude_config_dir=str(acct_a) if provider == "claude" else None,
            codex_home=str(_home / ".codex") if provider == "codex" else None,
        )
        th.write_json_atomic(tmp_path / th.default_thread_lease_path(slot), {
            "state": "held", "owner_thread_id": thread, "agent": slot, "generation": generation,
        })

    def invoke(*args, rc=0):
        assert th.main(list(args)) == rc
        return json.loads(capsys.readouterr().out)

    def detect(provider, *args, rc=0):
        return invoke(
            "detect", "--agent", f"{provider}-epics", "--stream", stream, "--cto-target", provider,
            *args, rc=rc,
        )

    def tuple_for(provider):
        return ("claude", "a", "claude-opus-5-5", "high") if provider == "claude" else ("codex", "sub", "gpt-6.3-astra", "high")

    def cas_to(target_provider, source_provider, generation, expected_rev, *, rollback=False):
        tp, ta, tm, te = tuple_for(target_provider)
        sp, sa, sm, se = tuple_for(source_provider)
        args = [
            "cto-designation-set",
            "--provider", tp, "--account", ta, "--model", tm, "--effort", te,
            "--approval-ref", f"op-rev-{expected_rev + 1}",
            "--source-generation", str(generation),
            "--source-lease-digest", monitor["lease_digest"],
            "--expected-revision", str(expected_rev),
        ]
        if rollback:
            args.append("--rollback")
        else:
            args.extend(["--source-provider", sp, "--source-account", sa, "--source-model", sm, "--source-effort", se])
        return invoke(*args)

    def prepare(generation, source, target, predecessor, designation):
        select(source, predecessor, generation)
        note.update(
            id=f"C-{generation}", created_utc="2026-11-02T20:22:30Z",
            statement=(
                f"1. Reconcile C-201.\nHandoff token: keeper-{generation}\n"
                f"Predecessor thread: {predecessor}\nStream generation: {generation}\n"
                f"Destination provider: {target}\n"
                f"Designation revision: {designation['revision']}\n"
                f"Target digest: {designation['tuple_digest']}\n"
            ),
        )
        return invoke(
            "prepare", "--agent", f"{source}-epics", "--active-thread-id", predecessor,
            "--cto-target", target, "--cto-note", note["id"],
        )

    def packet_args_for(prepared):
        return ("--agent", prepared["agent"], "--lineage-id", prepared["lineage_id"],
                "--rollover-id", prepared["rollover_id"])

    # Bootstrap designation from active Claude incumbent (generation 1).
    select("claude", "claude-first", 1)
    des = invoke(
        "cto-designation-set", "--bootstrap",
        "--provider", "claude", "--account", "a", "--model", "claude-opus-5-5", "--effort", "high",
        "--approval-ref", "op-bootstrap-1",
        "--source-generation", "1", "--source-lease-digest", monitor["lease_digest"],
    )
    assert des["revision"] == 1 and des["state"] == "confirmed"

    paths = []
    for generation, source, target, predecessor, successor in (
        (1, "claude", "codex", "claude-first", "codex-next"),
        (2, "codex", "claude", "codex-next", "claude-return"),
    ):
        select(source, predecessor, generation)
        des = cas_to(target, source, generation, des["revision"])
        assert des["state"] == "pending_transfer"
        # Crash in gap before prepare blocks blind cold start for the target.
        assert detect(target, rc=2)["error_code"] == "CTO_ROLLOVER_TRANSFER_REQUIRED"
        prepared = prepare(generation, source, target, predecessor, des)
        packet = tmp_path / prepared["state_file"]
        paths.append(packet)
        pending = packet.read_bytes()
        assert detect(source, rc=2)["error_code"] == "CTO_DESIGNATION_PROVIDER_MISMATCH"
        receipt = detect(target)["cto_receipt"]
        assert detect(target, "--current-thread-id", successor, rc=2)["error_code"] == "CTO_ROLLOVER_RECEIPT_MISMATCH"
        monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, receipt)
        monkeypatch.setenv("CTO_DESIGNATION_REVISION", str(des["revision"]))
        monkeypatch.setenv("CTO_DESIGNATION_DIGEST", des["designation_digest"])
        select(target, successor, generation + 1)
        start = SimpleNamespace(
            detect=True, repo_root=str(tmp_path), project_dir=str(workspace), agent=f"{target}-epics",
            session_id=successor, stream=stream, cto_target=target, task_family="",
            observed_model=des["model"],
        )
        assert gate.phase_rollover_detect(start)["detect_status"] == "directed"
        packet_args = packet_args_for(prepared)
        advance = ("advance-cto", *packet_args, "--thread-id", successor)
        assert invoke(*advance, "--confirm", rc=2)["error_code"] == "CTO_ROLLOVER_RESUME_REQUIRED"
        assert invoke("confirm-started", *packet_args, "--new-thread-id", successor, rc=2)["error_code"] == (
            "CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE"
        )
        statement = note["statement"]
        note["statement"] += "\nLater edit"
        assert invoke(*advance, rc=2)["error_code"] == "CTO_ROLLOVER_NOTE_CHANGED"
        note["statement"] = statement
        assert packet.read_bytes() == pending
        assert invoke(*advance)["status"] == "resumed"
        cancel = ("cancel-cto", *packet_args, "--generation", str(th.load_state(packet)["replacement"]["generation"]))
        assert invoke(*cancel, rc=2)["error_code"] == "CTO_ROLLOVER_ALREADY_BOUND"
        select(target, successor, generation + 2)
        assert invoke(*advance, "--confirm", rc=2)["error_code"] == "CTO_ROLLOVER_DESTINATION_CHANGED"
        select(target, successor, generation + 1)
        assert invoke(*advance, "--confirm")["status"] == "started"
        confirmed = packet.read_bytes()
        assert invoke(*cancel, rc=2)["error_code"] == "CTO_ROLLOVER_ALREADY_BOUND"
        assert invoke(*advance, "--confirm")["status"] == "started"
        assert packet.read_bytes() == confirmed
        # Confirming promoted the designation to confirmed at the new generation.
        des = invoke("cto-designation-show")
        assert des["state"] == "confirmed" and des["confirmed_generation"] == generation + 1
        monkeypatch.delenv("CTO_DESIGNATION_REVISION", raising=False)
        monkeypatch.delenv("CTO_DESIGNATION_DIGEST", raising=False)
    assert paths[0] != paths[1]
    assert [th.load_state(path)["replacement"]["status"] for path in paths] == ["started", "started"]

    # Same-seat rotation after confirmation succeeds without changing revision or depending on original source gen.
    select("claude", "claude-return", 3)
    same_seat = prepare(3, "claude", "claude", "claude-return", des)
    same_det = detect("claude")
    same_receipt = same_det["cto_receipt"]
    assert (same_det["source_provider"], same_det["source_generation"], same_det["source_lease_digest"]) == (
        "claude", 3, monitor["lease_digest"],
    )
    from lu_machinery.orchestration import cto_start_probe as probe_mod
    assert probe_mod._parse_rollover_output(
        f"{same_receipt}\t{same_det['source_provider']}\t{same_det['source_generation']}\t{same_det['source_lease_digest']}"
    ) == (same_receipt, ("claude", 3, monitor["lease_digest"]))
    monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, same_receipt)
    select("claude", "claude-same-next", 4)
    same_args = packet_args_for(same_seat)
    assert invoke("advance-cto", *same_args, "--thread-id", "claude-same-next")["status"] == "resumed"
    assert invoke("advance-cto", *same_args, "--thread-id", "claude-same-next", "--confirm")["status"] == "started"
    assert invoke("cto-designation-show")["revision"] == des["revision"]

    # Both directed cancellations + lost-response reconcile without changing note + rollback CAS at higher revision.
    for generation, source, target in ((4, "claude", "codex"), (6, "codex", "claude")):
        if des["provider"] != source:
            select(des["provider"], f"{des['provider']}-setup-{generation}", generation - 1)
            des = cas_to(source, des["provider"], generation - 1, des["revision"])
            prep_setup = prepare(generation - 1, "claude", source, f"claude-setup-{generation}", des)
            monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, detect(source)["cto_receipt"])
            select(source, f"{source}-before-cancel", generation)
            s_args = packet_args_for(prep_setup)
            assert invoke("advance-cto", *s_args, "--thread-id", f"{source}-before-cancel")["status"] == "resumed"
            assert invoke("advance-cto", *s_args, "--thread-id", f"{source}-before-cancel", "--confirm")["status"] == "started"
            des = invoke("cto-designation-show")
        predecessor, successor = f"{source}-before-cancel", f"{source}-after-cancel"
        select(source, predecessor, generation)
        des = cas_to(target, source, generation, des["revision"])
        prepared = prepare(generation, source, target, predecessor, des)
        packet = tmp_path / prepared["state_file"]
        pending = packet.read_bytes()
        replacement = th.load_state(packet)["replacement"]
        assert replacement["source_checkout"]["full_head"] == git(primary, "rev-parse", "HEAD").stdout.decode().strip()
        packet_args = packet_args_for(prepared)
        cancel = ("cancel-cto", *packet_args, "--generation", str(replacement["generation"]))
        old_receipt = detect(target)["cto_receipt"]
        for flag, wrong in (("--agent", f"{target}-epics"), ("--lineage-id", "lineage-missing"),
                            ("--rollover-id", "rollover-missing"), ("--generation", "99")):
            assert invoke(*cancel, flag, wrong, rc=2)["error_code"] == "CTO_ROLLOVER_PACKET_INVALID"
        with monkeypatch.context() as patch:
            patch.setattr(RemoteEpicClient, "stream", lambda *_args, **_kwargs: {"lease": None})
            assert invoke(*cancel, rc=2)["error_code"] == "CTO_ROLLOVER_STATE_UNVERIFIED"
        source_lease = monitor.copy()
        monitor.update(state="released", generation=generation + 1)
        assert invoke(*cancel, rc=2)["error_code"] == "CTO_ROLLOVER_STREAM_ADVANCED"
        monitor.update(source_lease, state="released")
        assert packet.read_bytes() == pending

        bound = th.load_state(packet)
        bound["replacement"]["thread_id"] = "bound-before-resume"
        th.write_json_atomic(packet, bound)
        assert invoke(*cancel, rc=2)["error_code"] == "CTO_ROLLOVER_ALREADY_BOUND"
        packet.write_bytes(pending)

        cancelled = invoke(*cancel)
        assert cancelled["status"] == "cancelled"
        assert th.load_state(packet)["replacement"]["cto_cancellation"] == cancelled["receipt"]
        assert cancelled["receipt"]["transfer_receipt"] == old_receipt
        assert invoke(*cancel, rc=2)["error_code"] == "CTO_ROLLOVER_ALREADY_CANCELLED"
        assert detect(target, "--cto-receipt", old_receipt, "--current-thread-id", "late-target", rc=2)[
            "error_code"
        ] == "CTO_ROLLOVER_WRONG_DESTINATION"

        # Reconcile a lost cancel response BEFORE designation rollback without changing the note.
        reconciled = detect(source, "--reconcile-cancelled")
        assert reconciled["cto_cancelled"] is True
        assert reconciled["original_transfer_receipt"] == old_receipt
        assert reconciled["cto_receipt"] != old_receipt
        # Before rollback CAS, launching source is refused because designation still names target.
        assert detect(source, rc=2)["error_code"] == "CTO_DESIGNATION_PROVIDER_MISMATCH"

        # Rollback CAS requires a higher approved revision and exact source evidence.
        des = cas_to(source, target, generation, des["revision"], rollback=True)
        assert des["state"] == "confirmed" and des["provider"] == source

        detected = detect(source)
        assert detected["rollover_id"] == prepared["rollover_id"]
        assert detected["cto_receipt"] == reconciled["cto_receipt"]
        monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, detected["cto_receipt"])
        monkeypatch.setenv("CTO_DESIGNATION_REVISION", str(des["revision"]))
        monkeypatch.setenv("CTO_DESIGNATION_DIGEST", des["designation_digest"])
        select(source, successor, generation + 1)
        start = gate.phase_rollover_detect(SimpleNamespace(
            detect=True, repo_root=str(tmp_path), project_dir=str(workspace), agent=f"{source}-epics",
            session_id=successor, stream=stream, cto_target=source, task_family="",
            observed_model=des["model"],
        ))
        assert start["detect_status"] == "directed"
        assert "bootstrap-replacement" in start["context"] and "confirm-replacement" in start["context"]
        assert invoke("bootstrap-replacement", *packet_args, "-t", successor, "-e", "SessionStart")["status"] == "resumed"
        assert invoke("confirm-replacement", *packet_args)["status"] == "started"
        final = th.load_state(packet)["replacement"]
        assert final["thread_id"] == successor and final["cto_cancellation"] == cancelled["receipt"]
        monkeypatch.delenv("CTO_DESIGNATION_REVISION", raising=False)
        monkeypatch.delenv("CTO_DESIGNATION_DIGEST", raising=False)
    assert not (cfg / "cto-provider").exists() and not (cfg / "claude-account").exists()


def test_cto_designation_cas_security_concurrency_and_lock_discipline(tmp_path, monkeypatch, capsys):
    """Defect classes: concurrent CAS races, unverified/mismatched bootstrap incumbent tuple,
    divergent --repo-root lock bypass, symlink/mode/schema/stale-gen tampering, and start.lock inversion."""
    import concurrent.futures
    import fcntl

    _rollover_fixture(monkeypatch)
    _home, _workspace, cfg, acct_a, acct_b = _render_cto_host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    stream = th.cto_rollover_stream()
    capsule_path, lease_dig = _write_sealed_incumbent_capsule(
        tmp_path,
        stream,
        session_id="launcher-boot",
        lease_id="lease-10",
        generation=10,
        fencing_token=10,
        agent="claude",
        harness="claude-code",
        instance_id="instance-10",
        process_id=999999,
        task_id="launcher-claude-driver",
        model="claude-opus-5-5",
        effort="high",
        claude_config_dir=str(acct_a),
    )
    monitor = {
        "state": "active",
        "stream_id": stream,
        "generation": 10,
        "lease_digest": lease_dig,
        "expires_at": "2026-11-03T12:00:00Z",
        "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-driver", "process_id": 999999},
    }
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **_: {"lease": monitor} if key == stream else {})

    # F3: divergent --repo-root or state_root cannot lock a separate .cto-rollover.lock for the shared host designation.
    divergent = tmp_path / "other-checkout"
    divergent.mkdir()
    with pytest.raises(ValueError, match="CTO_DESIGNATION_STATE_ROOT_MISMATCH"):
        th.set_cto_designation(
            state_root=divergent, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    assert th.main([
        "--repo-root", str(divergent), "cto-designation-set", "--bootstrap",
        "--provider", "claude", "--account", "a", "--model", "claude-opus-5-5", "--effort", "high",
        "--approval-ref", "op-boot", "--source-generation", "10", "--source-lease-digest", lease_dig,
    ]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "CTO_DESIGNATION_STATE_ROOT_MISMATCH"
    assert th.main([
        "--repo-root", str(divergent), "cancel-cto",
        "--agent", "claude-epics", "--lineage-id", "lineage-x", "--rollover-id", "rollover-x", "--generation", "1",
    ]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "CTO_DESIGNATION_STATE_ROOT_MISMATCH"

    # F5: bootstrap refuses missing, world-readable, wrong-model (Sonnet), or wrong-account runtime evidence.
    saved_capsule = capsule_path.read_bytes()
    capsule_path.unlink()
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_UNVERIFIED"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    capsule_path.write_bytes(saved_capsule)
    capsule_path.chmod(0o644)
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_UNVERIFIED"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    # Default-Sonnet incumbent on the same epics lease refuses Opus bootstrap.
    _write_sealed_incumbent_capsule(
        tmp_path, stream, session_id="launcher-boot", lease_id="lease-10", generation=10, fencing_token=10,
        agent="claude", harness="claude-code", instance_id="instance-10", process_id=999999,
        task_id="launcher-claude-driver", model="claude-sonnet-5-5", effort="high", claude_config_dir=str(acct_a),
    )
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_MISMATCH"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    # Wrong Claude account directory refuses bootstrap for account a.
    _write_sealed_incumbent_capsule(
        tmp_path, stream, session_id="launcher-boot", lease_id="lease-10", generation=10, fencing_token=10,
        agent="claude", harness="claude-code", instance_id="instance-10", process_id=999999,
        task_id="launcher-claude-driver", model="claude-opus-5-5", effort="high", claude_config_dir=str(acct_b),
    )
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_MISMATCH"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    # Restore valid Opus + account a sealed 0600 capsule.
    capsule_path.write_bytes(saved_capsule)
    capsule_path.chmod(0o600)

    # Corrupt legacy claude-account blocks bootstrap (never defaults to a).
    (cfg / "claude-account").write_text("corrupt-account\n")
    with pytest.raises(ValueError, match="CTO_DESIGNATION_LEGACY_ACCOUNT_INVALID"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    (cfg / "claude-account").unlink()

    # Symlink at cto-designation.v1.json refuses bootstrap.
    target_file = tmp_path / "outside.json"
    target_file.write_text("{}")
    des_path = cfg / "cto-designation.v1.json"
    des_path.symlink_to(target_file)
    with pytest.raises(ValueError, match="CTO_DESIGNATION_UNSAFE_FILE"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-boot", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
        )
    des_path.unlink()

    # Concurrent bootstrap writers yield exactly one success.
    def do_bootstrap(idx: int) -> str:
        try:
            rec = th.set_cto_designation(
                state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
                approval_ref=f"op-boot-{idx}", source_generation=10, source_lease_digest=lease_dig, bootstrap=True,
            )
            return f"ok:{rec['revision']}"
        except ValueError as exc:
            return f"err:{exc}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(do_bootstrap, [1, 2]))
    assert outcomes == ["err:CTO_DESIGNATION_ALREADY_EXISTS", "ok:1"]
    assert des_path.stat().st_mode & 0o777 == 0o600

    # Live CAS MUST NOT require start.lock (incumbent holds lifetime start.lock!).
    with open(cfg / "start.lock", "a+") as held_start_lock:
        fcntl.flock(held_start_lock, fcntl.LOCK_EX)

        # Stale generation / bad approval / uncataloged model / bad effort / duplicate change all refuse.
        with pytest.raises(ValueError, match="CTO_DESIGNATION_STALE_GENERATION"):
            th.set_cto_designation(
                state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
                approval_ref="op-2", source_generation=9, source_lease_digest=lease_dig, expected_revision=1,
                source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            )
        with pytest.raises(ValueError, match="CTO_DESIGNATION_MODEL_INVALID"):
            th.set_cto_designation(
                state_root=tmp_path, provider="claude", account="b", model="claude-sonnet-5-5", effort="high",
                approval_ref="op-2", source_generation=10, source_lease_digest=lease_dig, expected_revision=1,
                source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            )
        with pytest.raises(ValueError, match="CTO_DESIGNATION_EFFORT_INVALID"):
            th.set_cto_designation(
                state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="medium",
                approval_ref="op-2", source_generation=10, source_lease_digest=lease_dig, expected_revision=1,
                source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            )
        with pytest.raises(ValueError, match="CTO_DESIGNATION_UNCHANGED"):
            th.set_cto_designation(
                state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
                approval_ref="op-2", source_generation=10, source_lease_digest=lease_dig, expected_revision=1,
                source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            )

        # Two concurrent CAS writers at expected_revision=1 yield exactly one success (even with start.lock held!).
        def do_cas(idx: int) -> str:
            try:
                rec = th.set_cto_designation(
                    state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
                    approval_ref=f"op-cas-{idx}", source_generation=10, source_lease_digest=lease_dig,
                    expected_revision=1, source_provider="claude", source_account="a",
                    source_model="claude-opus-5-5", source_effort="high",
                )
                return f"ok:{rec['revision']}"
            except ValueError as exc:
                return f"err:{exc}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            cas_outcomes = sorted(pool.map(do_cas, [1, 2]))
        assert cas_outcomes == ["err:CTO_DESIGNATION_STALE_REVISION", "ok:2"]

        # Second change during pending_transfer refuses.
        with pytest.raises(ValueError, match="CTO_DESIGNATION_TRANSFER_IN_PROGRESS"):
            th.set_cto_designation(
                state_root=tmp_path, provider="claude", account="b", model="claude-opus-5-5", effort="high",
                approval_ref="op-3", source_generation=10, source_lease_digest=lease_dig, expected_revision=2,
                source_provider="codex", source_account="sub", source_model="gpt-6.3-astra", source_effort="high",
            )

        # Absent-seat rollback refuses while start.lock is held, succeeds once start.lock is released.
        monitor["state"] = "released"
        with pytest.raises(ValueError, match="CTO_DESIGNATION_START_IN_PROGRESS"):
            th.set_cto_designation(
                state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
                approval_ref="op-rb", source_generation=10, source_lease_digest=lease_dig, expected_revision=2,
                rollback=True,
            )

    rolled = th.set_cto_designation(
        state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
        approval_ref="op-rb", source_generation=10, source_lease_digest=lease_dig, expected_revision=2,
        rollback=True,
    )
    assert rolled["revision"] == 3 and rolled["state"] == "confirmed" and rolled["rollback_of_revision"] == 2

    # Insecure file mode (0o644) and malformed schema both refuse on read.
    des_path.chmod(0o644)
    with pytest.raises(session_supervisor.CtoDesignationRefused, match="CTO_DESIGNATION_UNSAFE_FILE"):
        session_supervisor.resolve_cto_designation()
    des_path.chmod(0o600)
    des_path.write_text('{"schema_version": 1, "extra": true}\n')
    with pytest.raises(session_supervisor.CtoDesignationRefused, match="CTO_DESIGNATION_SCHEMA_INVALID"):
        session_supervisor.resolve_cto_designation()


def test_cto_rollover_lock_order_and_cancel_vs_advance_interleaving(tmp_path, monkeypatch, capsys):
    """Defect classes: missing outer .cto-rollover.lock on advance/confirm and cancel-vs-advance races."""
    import contextlib

    gather_git = th.gather_git_state
    _rollover_fixture(monkeypatch)
    _home, _workspace, cfg, acct_a, _acct_b = _render_cto_host_fixture(tmp_path, monkeypatch)
    primary = tmp_path / "primary"
    primary.mkdir()
    git(primary, "init", "--template=")
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "primary")
    monkeypatch.setattr(th, "primary_root", lambda: primary)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    monkeypatch.setattr(th, "gather_git_state", gather_git)
    stream = th.cto_rollover_stream()
    note = {}
    monitor = {}
    monkeypatch.setattr(handoff_select, "read_newest_handoff_note", lambda lane: note if lane == "cto" else None)
    monkeypatch.setattr(
        handoff_select,
        "read_handoff_note_by_id",
        lambda lane, note_id, *, allow_superseded=False: (
            note
            if lane == "cto"
            and note.get("id") == note_id
            and (allow_superseded or note.get("status") not in ("done", "dropped"))
            and note.get("status") != "dropped"
            else None
        ),
    )
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **_: {"lease": monitor} if key == stream else {})
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "epics")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(session_supervisor, "codex_cto_hook_identity", lambda payload, event: "claude-cto-" + payload["session_id"])

    lock_events: list[tuple[str, str]] = []
    real_lock = th.task_family_advisory_lock

    @contextlib.contextmanager
    def recording_lock(path: Path):
        lock_events.append(("acquire", path.name))
        with real_lock(path):
            yield
        lock_events.append(("release", path.name))

    monkeypatch.setattr(th, "task_family_advisory_lock", recording_lock)

    def select(provider, thread, generation):
        slot, harness = th.CTO_ROLLOVER_SLOTS[provider]
        for key, value in {
            "ID": stream, "SESSION_ID": f"launcher-{thread}", "LEASE_ID": f"lease-{generation}",
            "GENERATION": str(generation), "FENCING_TOKEN": str(generation), "AGENT": provider,
            "INSTANCE_ID": f"instance-{generation}", "HARNESS": harness,
            "TASK_ID": f"launcher-{provider}-cto", "PROCESS_ID": "42",
        }.items():
            monkeypatch.setenv(f"SESSION_STREAM_{key}", value)
        monkeypatch.setenv("SESSION_HANDOFF_AGENT", slot)
        monkeypatch.setenv("LEARN_UKRAINIAN_SESSION_ID", thread)
        if provider == "claude":
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(acct_a))
            monkeypatch.delenv("CODEX_HOME", raising=False)
        else:
            monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
            monkeypatch.setenv("CODEX_HOME", str(_home / ".codex"))
        monitor.update({
            "state": "active", "lease_digest": lease_digest(lease_from_environment()),
            "expires_at": "2026-11-03T12:00:00Z", "stream_id": stream, "generation": generation,
            "holder": {"agent": provider, "harness": harness, "task_id": f"launcher-{provider}-cto", "process_id": 42},
        })
        _write_sealed_incumbent_capsule(
            tmp_path,
            stream,
            session_id=f"launcher-{thread}",
            lease_id=f"lease-{generation}",
            generation=generation,
            fencing_token=generation,
            agent=provider,
            harness=harness,
            instance_id=f"instance-{generation}",
            process_id=42,
            task_id=f"launcher-{provider}-cto",
            model="claude-opus-5-5" if provider == "claude" else "gpt-6.3-astra",
            effort="high",
            account="a" if provider == "claude" else "sub",
            claude_config_dir=str(acct_a) if provider == "claude" else None,
            codex_home=str(_home / ".codex") if provider == "codex" else None,
        )
        th.write_json_atomic(tmp_path / th.default_thread_lease_path(slot), {
            "state": "held", "owner_thread_id": thread, "agent": slot, "generation": generation,
        })

    def invoke(*args, rc=0):
        assert th.main(list(args)) == rc
        return json.loads(capsys.readouterr().out)

    select("claude", "c-1", 1)
    th.set_cto_designation(
        state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
        approval_ref="op-1", source_generation=1, source_lease_digest=monitor["lease_digest"], bootstrap=True,
    )
    des = th.set_cto_designation(
        state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
        approval_ref="op-2", source_generation=1, source_lease_digest=monitor["lease_digest"], expected_revision=1,
        source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
    )
    note.update(
        id="C-1", created_utc="2026-11-02T20:22:30Z",
        statement=(
            f"1. Reconcile.\nHandoff token: tok-1\nPredecessor thread: c-1\nStream generation: 1\n"
            f"Destination provider: codex\nDesignation revision: {des['revision']}\nTarget digest: {des['tuple_digest']}\n"
        ),
    )

    # Prepare acquires outer .cto-rollover.lock BEFORE .native-intent.lock.
    lock_events.clear()
    prepared = invoke("prepare", "--agent", "claude-epics", "--active-thread-id", "c-1", "--cto-target", "codex", "--cto-note", "C-1")
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]
    pargs = ("--agent", prepared["agent"], "--lineage-id", prepared["lineage_id"], "--rollover-id", prepared["rollover_id"])
    receipt = invoke("detect", "--agent", "codex-epics", "--stream", stream, "--cto-target", "codex")["cto_receipt"]

    # Advance-cto resume & confirm both acquire outer .cto-rollover.lock BEFORE .native-intent.lock.
    monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, receipt)
    select("codex", "x-2", 2)
    lock_events.clear()
    assert invoke("advance-cto", *pargs, "--thread-id", "x-2")["status"] == "resumed"
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]

    # Once bound, cancel-cto MUST refuse (never both bind and cancel).
    lock_events.clear()
    pkt_gen = th.load_state(tmp_path / prepared["state_file"])["replacement"]["generation"]
    assert invoke("cancel-cto", *pargs, "--generation", str(pkt_gen), rc=2)["error_code"] == "CTO_ROLLOVER_ALREADY_BOUND"
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]

    lock_events.clear()
    assert invoke("advance-cto", *pargs, "--thread-id", "x-2", "--confirm")["status"] == "started"
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]

    # Cancellation bootstrap-replacement & confirm-replacement also take outer .cto-rollover.lock BEFORE .native-intent.lock.
    des3 = th.set_cto_designation(
        state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
        approval_ref="op-3", source_generation=2, source_lease_digest=monitor["lease_digest"], expected_revision=2,
        source_provider="codex", source_account="sub", source_model="gpt-6.3-astra", source_effort="high",
    )
    note.update(
        id="C-2", created_utc="2026-11-02T20:23:30Z",
        statement=(
            f"1. Reconcile.\nHandoff token: tok-2\nPredecessor thread: x-2\nStream generation: 2\n"
            f"Destination provider: claude\nDesignation revision: {des3['revision']}\nTarget digest: {des3['tuple_digest']}\n"
        ),
    )
    prep2 = invoke("prepare", "--agent", "codex-epics", "--active-thread-id", "x-2", "--cto-target", "claude", "--cto-note", "C-2")
    pargs2 = ("--agent", prep2["agent"], "--lineage-id", prep2["lineage_id"], "--rollover-id", prep2["rollover_id"])
    monitor["state"] = "released"
    lock_events.clear()
    pkt_gen2 = th.load_state(tmp_path / prep2["state_file"])["replacement"]["generation"]
    assert invoke("cancel-cto", *pargs2, "--generation", str(pkt_gen2))["status"] == "cancelled"
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]

    th.set_cto_designation(
        state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
        approval_ref="op-4", source_generation=2, source_lease_digest=monitor["lease_digest"], expected_revision=3,
        rollback=True,
    )
    derived = invoke("detect", "--agent", "codex-epics", "--stream", stream, "--cto-target", "codex")["cto_receipt"]
    monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, derived)
    select("codex", "x-3", 3)
    lock_events.clear()
    assert invoke("bootstrap-replacement", *pargs2, "-t", "x-3", "-e", "SessionStart")["status"] == "resumed"
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]
    lock_events.clear()
    assert invoke("confirm-replacement", *pargs2)["status"] == "started"
    assert lock_events[:2] == [("acquire", ".cto-rollover.lock"), ("acquire", ".native-intent.lock")]
    assert not (cfg / "cto-provider").exists() and not (cfg / "claude-account").exists()


def test_cto_advance_confirm_recovers_after_partial_write(tmp_path, monkeypatch, capsys):
    """Defect class: interrupted advance-cto --confirm leaving packet started while designation stays pending_transfer."""
    gather_git = th.gather_git_state
    _rollover_fixture(monkeypatch)
    _home, _workspace, cfg, acct_a, _acct_b = _render_cto_host_fixture(tmp_path, monkeypatch)
    primary = tmp_path / "primary"
    primary.mkdir()
    git(primary, "init", "--template=")
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "primary")
    monkeypatch.setattr(th, "primary_root", lambda: primary)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    monkeypatch.setattr(th, "gather_git_state", gather_git)
    stream = th.cto_rollover_stream()
    note: dict[str, object] = {}
    monitor: dict[str, object] = {}
    monkeypatch.setattr(handoff_select, "read_newest_handoff_note", lambda lane: note if lane == "cto" else None)
    monkeypatch.setattr(
        handoff_select,
        "read_handoff_note_by_id",
        lambda lane, note_id, *, allow_superseded=False: (
            note
            if lane == "cto"
            and note.get("id") == note_id
            and (allow_superseded or note.get("status") not in ("done", "dropped"))
            and note.get("status") != "dropped"
            else None
        ),
    )
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **_: {"lease": monitor} if key == stream else {})
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "epics")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(session_supervisor, "codex_cto_hook_identity", lambda payload, event: "codex-cto-" + payload["session_id"])

    def select(provider: str, thread: str, generation: int) -> None:
        slot, harness = th.CTO_ROLLOVER_SLOTS[provider]
        for key, value in {
            "ID": stream, "SESSION_ID": f"launcher-{thread}", "LEASE_ID": f"lease-{generation}",
            "GENERATION": str(generation), "FENCING_TOKEN": str(generation), "AGENT": provider,
            "INSTANCE_ID": f"instance-{generation}", "HARNESS": harness,
            "TASK_ID": f"launcher-{provider}-cto", "PROCESS_ID": "42",
        }.items():
            monkeypatch.setenv(f"SESSION_STREAM_{key}", value)
        monkeypatch.setenv("SESSION_HANDOFF_AGENT", slot)
        monkeypatch.setenv("LEARN_UKRAINIAN_SESSION_ID", thread)
        if provider == "claude":
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(acct_a))
            monkeypatch.delenv("CODEX_HOME", raising=False)
        else:
            monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
            monkeypatch.setenv("CODEX_HOME", str(_home / ".codex"))
        monitor.update({
            "state": "active", "lease_digest": lease_digest(lease_from_environment()),
            "expires_at": "2026-11-03T12:00:00Z", "stream_id": stream, "generation": generation,
            "holder": {"agent": provider, "harness": harness, "task_id": f"launcher-{provider}-cto", "process_id": 42},
        })
        _write_sealed_incumbent_capsule(
            tmp_path, stream, session_id=f"launcher-{thread}", lease_id=f"lease-{generation}",
            generation=generation, fencing_token=generation, agent=provider, harness=harness,
            instance_id=f"instance-{generation}", process_id=42, task_id=f"launcher-{provider}-cto",
            model="claude-opus-5-5" if provider == "claude" else "gpt-6.3-astra", effort="high",
            account="a" if provider == "claude" else "sub",
            claude_config_dir=str(acct_a) if provider == "claude" else None,
            codex_home=str(_home / ".codex") if provider == "codex" else None,
        )
        th.write_json_atomic(tmp_path / th.default_thread_lease_path(slot), {
            "state": "held", "owner_thread_id": thread, "agent": slot, "generation": generation,
        })

    def invoke(*args: str, rc: int = 0) -> dict[str, object]:
        assert th.main(list(args)) == rc
        return json.loads(capsys.readouterr().out)

    select("claude", "c-1", 1)
    th.set_cto_designation(
        state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
        approval_ref="op-1", source_generation=1, source_lease_digest=monitor["lease_digest"], bootstrap=True,
    )
    des = th.set_cto_designation(
        state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
        approval_ref="op-2", source_generation=1, source_lease_digest=monitor["lease_digest"], expected_revision=1,
        source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
    )
    note.update(
        id="C-10", created_utc="2026-11-02T20:22:30Z",
        statement=(
            f"1. Reconcile.\nHandoff token: tok-10\nPredecessor thread: c-1\nStream generation: 1\n"
            f"Destination provider: codex\nDesignation revision: {des['revision']}\nTarget digest: {des['tuple_digest']}\n"
        ),
    )
    prepared = invoke("prepare", "--agent", "claude-epics", "--active-thread-id", "c-1", "--cto-target", "codex", "--cto-note", "C-10")
    pargs = ("--agent", prepared["agent"], "--lineage-id", prepared["lineage_id"], "--rollover-id", prepared["rollover_id"])
    receipt = invoke("detect", "--agent", "codex-epics", "--stream", stream, "--cto-target", "codex")["cto_receipt"]
    monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, receipt)
    monkeypatch.setenv("CTO_DESIGNATION_REVISION", str(des["revision"]))
    monkeypatch.setenv("CTO_DESIGNATION_DIGEST", des["designation_digest"])
    select("codex", "x-2", 2)
    assert invoke("advance-cto", *pargs, "--thread-id", "x-2")["status"] == "resumed"

    # Interrupt after writing the terminal started packet but before updating cto-designation.v1.json.
    real_write = th._write_cto_designation_atomic
    with monkeypatch.context() as patch:
        patch.setattr(th, "_write_cto_designation_atomic", lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("CTO_DESIGNATION_WRITE_FAILED")))
        assert invoke("advance-cto", *pargs, "--thread-id", "x-2", "--confirm", rc=2)["error_code"] == "CTO_DESIGNATION_WRITE_FAILED"
    assert th.load_state(tmp_path / prepared["state_file"])["replacement"]["status"] == "started"
    assert json.loads((cfg / "cto-designation.v1.json").read_text())["state"] == "pending_transfer"

    # Non-confirm call cannot mask unfinished confirmation; wrong destination cannot repair it.
    assert invoke("advance-cto", *pargs, "--thread-id", "x-2", rc=2)["error_code"] == "CTO_ROLLOVER_CONFIRM_REQUIRED"
    select("codex", "x-2", 3)
    assert invoke("advance-cto", *pargs, "--thread-id", "x-2", "--confirm", rc=2)["error_code"] == "CTO_ROLLOVER_DESTINATION_CHANGED"
    assert json.loads((cfg / "cto-designation.v1.json").read_text())["state"] == "pending_transfer"

    # Exact destination retry repairs cto-designation.v1.json to confirmed with confirmed_generation == 2.
    select("codex", "x-2", 2)
    monkeypatch.setattr(th, "_write_cto_designation_atomic", real_write)
    assert invoke("advance-cto", *pargs, "--thread-id", "x-2", "--confirm")["status"] == "started"
    repaired = json.loads((cfg / "cto-designation.v1.json").read_text())
    assert repaired["state"] == "confirmed" and repaired["confirmed_generation"] == 2


def test_cto_designation_bootstrap_verifies_pre_upgrade_incumbent_against_real_redacted_monitor(tmp_path, monkeypatch):
    """Defect class (F5): upgrading a healthy pre-Card-A CTO incumbent whose Monitor status redacts
    process_id and whose prior-release capsule lacks generation/fencing_token/model/effort."""
    from lu_machinery.api.epics_router import _lease_payload
    from lu_machinery.session_streams.model import HolderKind, Lease, LeaseHolder

    _rollover_fixture(monkeypatch)
    _home, _workspace, _cfg, acct_a, _acct_b = _render_cto_host_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    stream = th.cto_rollover_stream()
    launcher_pid = os.getpid()
    host_id = "upgrade-host"
    lease = Lease(
        stream_id=stream,
        session_id="prior-session-1",
        lease_id="prior-lease-1",
        generation=4,
        fencing_token=4,
        holder=LeaseHolder(
            agent="claude",
            harness="claude-code",
            instance_id="prior-instance-4",
            process_id=launcher_pid,
            task_id="launcher-claude-driver",
            holder_kind=HolderKind.PROCESS,
            host_id=host_id,
        ),
        heartbeat_at="2026-11-02T20:20:00Z",
        expires_at="2026-11-03T12:00:00Z",
        ttl_seconds=900,
        version=1,
    )
    # Real Monitor public serializer omits process_id, session_id, lease_id, instance_id.
    redacted_status = _lease_payload(
        lease, projection_state="active", session_state="active",
        now=datetime(2026, 11, 2, 20, 25, tzinfo=UTC), reveal_envelope=False,
    )
    assert "process_id" not in redacted_status["holder"]
    monkeypatch.setattr(
        RemoteEpicClient, "stream", lambda self, key, **_: {"lease": redacted_status} if key == stream else {}
    )
    _seed_monitor_db_lease(
        tmp_path,
        stream=stream,
        session_id=lease.session_id,
        lease_id=lease.lease_id,
        generation=lease.generation,
        fencing_token=lease.fencing_token,
        agent=lease.holder.agent,
        harness=lease.holder.harness,
        instance_id=lease.holder.instance_id,
        process_id=lease.holder.process_id or launcher_pid,
        task_id=lease.holder.task_id,
        host_id=lease.holder.host_id,
        heartbeat_at=lease.heartbeat_at,
        expires_at=lease.expires_at,
        ttl_seconds=lease.ttl_seconds,
    )

    # Write a prior-release 0644 capsule (NO generation, fencing_token, model, effort, account, claude_config_dir).
    capsule_dir = tmp_path / ".agent" / "session-capsules" / stream.replace(":", "-")
    capsule_dir.mkdir(parents=True, exist_ok=True)
    prior_capsule = capsule_dir / "2026-11-02T20-20-00Z-prior.json"
    prior_capsule.write_text(
        json.dumps({
            "schema_version": 1,
            "written_at": "2026-11-02T20:20:00Z",
            "launcher": "start-claude-cto.sh",
            "epic": "epics",
            "stream_id": stream,
            "session_id": lease.session_id,
            "lease_id": lease.lease_id,
            "agent": "claude",
            "harness": "claude-code",
            "instance_id": lease.holder.instance_id,
            "process_id": launcher_pid,
            "task_id": lease.holder.task_id,
        }) + "\n",
        encoding="utf-8",
    )
    prior_capsule.chmod(0o644)

    # Without a live provider child carrying the lease envelope, bootstrap refuses.
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_UNVERIFIED"):
        th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-upgrade", source_generation=4, source_lease_digest=redacted_status["lease_digest"],
            bootstrap=True,
        )

    fake_claude = tmp_path / "claude"
    fake_claude.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n", encoding="utf-8")
    fake_claude.chmod(0o755)
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "CLAUDE_CONFIG_DIR": str(acct_a),
        "LU_MONITOR_HOST_ID": host_id,
        "SESSION_STREAM_ID": stream,
        "SESSION_STREAM_SESSION_ID": lease.session_id,
        "SESSION_STREAM_LEASE_ID": lease.lease_id,
        "SESSION_STREAM_GENERATION": str(lease.generation),
        "SESSION_STREAM_FENCING_TOKEN": str(lease.fencing_token),
        "SESSION_STREAM_AGENT": "claude",
        "SESSION_STREAM_HARNESS": "claude-code",
        "SESSION_STREAM_INSTANCE_ID": lease.holder.instance_id,
        "SESSION_STREAM_PROCESS_ID": str(launcher_pid),
        "SESSION_STREAM_TASK_ID": lease.holder.task_id or "",
        "SESSION_STREAM_HOLDER_KIND": "process",
    }

    # Pre-upgrade baseline default-Sonnet child on epics lease refuses Opus bootstrap.
    sonnet_child = subprocess.Popen(
        [str(fake_claude), "--model", "claude-sonnet-5-5", "--effort", "high"],
        env=child_env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_MISMATCH"):
            th.set_cto_designation(
                state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
                approval_ref="op-upgrade", source_generation=4, source_lease_digest=redacted_status["lease_digest"],
                bootstrap=True,
            )
    finally:
        if sonnet_child.stdin is not None:
            sonnet_child.stdin.close()
        sonnet_child.wait(timeout=5)

    # Genuine pre-upgrade Opus child bound to the exact lease_digest succeeds.
    opus_child = subprocess.Popen(
        [str(fake_claude), "--model", "claude-opus-5-5", "--effort", "high"],
        env=child_env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        rec = th.set_cto_designation(
            state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
            approval_ref="op-upgrade", source_generation=4, source_lease_digest=redacted_status["lease_digest"],
            bootstrap=True,
        )
        assert rec["revision"] == 1 and rec["state"] == "confirmed" and rec["confirmed_generation"] == 4
    finally:
        if opus_child.stdin is not None:
            opus_child.stdin.close()
        opus_child.wait(timeout=5)


@pytest.fixture(params=["codex-infra", "codex-devops"])
def packet(tmp_path, monkeypatch, capsys, request):
    agent = request.param
    monkeypatch.setattr(th, "gather_snapshot", lambda root, _url: sample_snapshot(root))
    monkeypatch.setattr(th, "gather_git_state", lambda root: sample_snapshot(root)["git"])
    for name in ("LEARN_UKRAINIAN_CLAUDEX_RUN_ID", "LEARN_UKRAINIAN_CLAUDEX_LAUNCH_GENERATION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 1, 2, tzinfo=UTC))
    handoff = Path("docs/session-state/lane-handoff.md")
    monkeypatch.setattr(th, "default_handoff_path", lambda _agent: handoff)
    assert th.main([
        "--repo-root", str(tmp_path), "prepare", "--agent", agent,
        "--active-thread-id", "synthetic-predecessor", "--harness", "codex-cli",
        "--stream-epic", "1234",
    ]) == 0
    output = json.loads(capsys.readouterr().out)
    lease = tmp_path / output["state_file"]
    state = th.load_state(lease)
    return SimpleNamespace(root=tmp_path, agent=agent, handoff=tmp_path / handoff, lease=lease, state=state)


def _launcher_detection(packet, *, stream="epic:1234"):
    # A fixture interpreter wrapper exercises the real shell parser and real
    # detector without installing an environment in the dispatch checkout.
    python = packet.root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o755)
    script = packet.root / "scripts/orchestration/thread_handoff.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from lu_machinery.orchestration.thread_handoff import main\n"
        "raise SystemExit(main())\n"
    )
    # The real detector uses this agent-specific canonical role handoff path.
    canonical_handoff = packet.root / f"docs/session-state/current.{packet.agent}.md"
    if canonical_handoff != packet.handoff and packet.handoff.is_file():
        canonical_handoff.parent.mkdir(parents=True, exist_ok=True)
        canonical_handoff.write_bytes(packet.handoff.read_bytes())
        stamp = packet.handoff.stat().st_mtime
        os.utime(canonical_handoff, (stamp, stamp))
    env = launcher_environment(SESSION_STREAM_ID=stream)
    return subprocess.run(
        ["bash", "-c", 'source "$1"; resolve_codex_pending_rollover "$2" "$3"; '
         'rc=$?; printf "BOUND=%s\\n" "${CODEX_LAUNCHER_ROLLOVER_ID:-}"; exit "$rc"',
         "bash", str(machinery_path('lib/thread_rollover_link.sh')), str(packet.root), packet.agent],
        env=env, capture_output=True, text=True, check=False, timeout=15,
    )


def _handoff_at(packet, delta):
    packet.handoff.parent.mkdir(parents=True, exist_ok=True)
    packet.handoff.write_text("Durable lane handoff\n")
    prepared = th.parse_iso_datetime(packet.state["replacement"]["prepared_at"])
    stamp = (prepared + delta).timestamp()
    os.utime(packet.handoff, (stamp, stamp))


def test_pending_packet_older_than_lane_handoff_is_not_bound(packet, capsys):
    _handoff_at(packet, timedelta(hours=1))
    before = packet.lease.read_bytes()
    assert th.main(["--repo-root", str(packet.root), "detect", "--agent", packet.agent]) == 0
    detected = json.loads(capsys.readouterr().out)
    assert detected["status"] == "none"
    assert detected["skipped_stale"][0]["newer_handoff"] == "docs/session-state/lane-handoff.md"
    launched = _launcher_detection(packet)
    assert launched.returncode == 0, launched.stderr
    assert "BOUND=\n" in launched.stdout
    started = gate.phase_rollover_detect(SimpleNamespace(
        detect=True, repo_root=str(packet.root), agent=packet.agent,
        session_id="synthetic-fresh-thread", stream="epic:1234", task_family="",
    ))
    assert started["status"] == "ok"
    assert "Pending packet predates lane handoff" in started["context"]
    assert packet.lease.read_bytes() == before


@pytest.mark.parametrize("handoff_age", [-1, 0])
def test_live_pending_packet_is_still_bound(packet, capsys, handoff_age):
    _handoff_at(packet, timedelta(hours=handoff_age))
    assert th.main(["--repo-root", str(packet.root), "detect", "--agent", packet.agent]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending_start"
    launched = _launcher_detection(packet)
    assert launched.returncode == 0, launched.stderr
    assert f"BOUND={packet.state['replacement']['rollover_id']}\n" in launched.stdout


def test_clean_tracked_handoff_uses_commit_time_instead_of_checkout_mtime(tmp_path):
    handoff = tmp_path / "docs/session-state/current.codex-infra.md"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("Durable role handoff\n")
    env = launcher_environment()
    env.update(GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "docs/session-state/current.codex-infra.md"],
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture"],
    ):
        subprocess.run(command, cwd=tmp_path, env=env, check=True, capture_output=True, timeout=10)
    assert th.newer_lane_handoff(
        tmp_path, agent="codex-infra", stream="", prepared_at="2026-01-02T00:00:00Z",
    ) is None
    handoff.write_text("New durable handoff\n")
    assert th.newer_lane_handoff(
        tmp_path, agent="codex-infra", stream="", prepared_at="2026-01-02T00:00:00Z",
    ) == "docs/session-state/current.codex-infra.md"



def test_handoff_git_probe_is_bounded_and_ignores_inherited_git_redirect(tmp_path, monkeypatch):
    handoff = tmp_path / "docs/session-state/current.codex-infra.md"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("Durable role handoff\n")
    monkeypatch.setenv("GIT_DIR", "unrelated-repository")
    calls = []

    def timed_out(_args, *, cwd, timeout_s, env):
        calls.append((cwd, timeout_s, env))
        return process_identity.CommandResult(returncode=124, stdout="", stderr="synthetic timeout")

    monkeypatch.setattr(th, "run_command", timed_out)
    with pytest.raises(ValueError, match="whether the lane handoff is tracked"):
        th.newer_lane_handoff(tmp_path, agent="codex-infra", stream="", prepared_at="2026-01-02T00:00:00Z")
    assert calls[0][0] == tmp_path
    assert calls[0][1] == 10
    assert "GIT_DIR" not in calls[0][2]


# --- #12567: one rollover namespace per Codex lane, and a DB-first canary ---


def _rollover_fixture(monkeypatch):
    monkeypatch.setattr(th, "gather_snapshot", lambda r, _url: sample_snapshot(r))
    monkeypatch.setattr(th, "gather_git_state", lambda r: sample_snapshot(r)["git"])
    for name in (
        "LEARN_UKRAINIAN_CLAUDEX_RUN_ID", "LEARN_UKRAINIAN_CLAUDEX_LAUNCH_GENERATION",
        "SESSION_HANDOFF_AGENT", "SESSION_EPIC", "SESSION_STREAM_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 11, 2, 20, 23, tzinfo=UTC))
    monkeypatch.setattr(th, "default_handoff_path", lambda _agent: Path("docs/session-state/lane-handoff.md"))


def _prepare(root, capsys, agent, thread):
    assert th.main([
        "--repo-root", str(root), "prepare", "--agent", agent, "--active-thread-id", thread,
        "--harness", "codex-cli", "--stream-epic", "1001",
    ]) == 0
    return json.loads(capsys.readouterr().out)


def _launcher_prelease(root, slot, stream):
    """The launcher's pre-lease call: explicit stream, no SESSION_STREAM_ID yet."""
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o755)
    script = root / "scripts/orchestration/thread_handoff.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from lu_machinery.orchestration.thread_handoff import main\n"
        "raise SystemExit(main())\n"
    )
    env = launcher_environment()
    return subprocess.run(
        ["bash", "-c", 'source "$1"; resolve_codex_pending_rollover "$2" "$3" "$4"; rc=$?; '
         'printf "BOUND=%s %s %s\\n" "${CODEX_LAUNCHER_ROLLOVER_AGENT:-}" '
         '"${CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID:-}" "${CODEX_LAUNCHER_ROLLOVER_ID:-}"; exit "$rc"',
         "bash", str(machinery_path('lib/thread_rollover_link.sh')), str(root), slot, stream],
        env=env, capture_output=True, text=True, check=False, timeout=60,
    )


def test_bare_codex_prepare_inside_a_lane_uses_the_launcher_slot(tmp_path, monkeypatch, capsys):
    _rollover_fixture(monkeypatch)
    legacy = _prepare(tmp_path, capsys, "codex", "legacy-thread")
    assert legacy["state_file"].startswith(".agent/thread-rollovers/codex/")

    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "codex-core")
    lane = _prepare(tmp_path, capsys, "codex", "lane-thread")
    assert lane["state_file"].startswith(".agent/thread-rollovers/codex-core/")

    # A lineage that exists only under the bare namespace stays addressable there.
    legacy_lineage = th.load_state(tmp_path / legacy["state_file"])["lineage_id"]
    lane_lineage = th.load_state(tmp_path / lane["state_file"])["lineage_id"]
    assert th.resolve_rollover_agent("codex", state_root=tmp_path, lineage_id=legacy_lineage) == "codex"
    assert th.resolve_rollover_agent("codex", state_root=tmp_path, lineage_id=lane_lineage) == "codex-core"
    assert th.resolve_rollover_agent("codex-atlas", state_root=tmp_path) == "codex-atlas"
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-core")
    assert th.resolve_rollover_agent("codex", state_root=tmp_path) == "codex"


def test_2026_11_02_relaunch_resumes_the_lane_packet_and_mints_ten_anchors(tmp_path, monkeypatch, capsys):
    """Packet under the lane slot, older bare-namespace packets, empty markdown, DB handoff present."""
    from lu_machinery.session_canary import codex_lane, handoff_select, recall_core

    _rollover_fixture(monkeypatch)
    for index in range(5):  # The lane's earlier, never-resumed packets under `codex`.
        earlier = datetime(2026, 10, 31, 21, tzinfo=UTC) + timedelta(hours=7 * index)
        monkeypatch.setattr(th, "utc_now", lambda earlier=earlier: earlier)
        _prepare(tmp_path, capsys, "codex", f"earlier-predecessor-{index}")
    monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 11, 2, 20, 23, tzinfo=UTC))
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "codex-core")  # Exported by the launcher.
    prepared = _prepare(tmp_path, capsys, "codex", "ninth-compaction-predecessor")
    lease = th.load_state(tmp_path / prepared["state_file"])
    rollover_id = lease["replacement"]["rollover_id"]
    monkeypatch.delenv("SESSION_HANDOFF_AGENT")

    launched = _launcher_prelease(tmp_path, "codex-core", "epic:1001")
    assert launched.returncode == 0, launched.stderr
    assert f"BOUND=codex-core {lease['lineage_id']} {rollover_id}\n" in launched.stdout
    assert "left unchanged (never deleted): 5 bare provider namespace" in launched.stdout
    assert len(list((tmp_path / ".agent/thread-rollovers/codex").glob("*/lease.json"))) == 5

    # SessionStart binds and resumes exactly the exported packet.
    common = ["--agent", "codex-core", "--lineage-id", lease["lineage_id"], "--rollover-id", rollover_id]
    assert th.main(["--repo-root", str(tmp_path), "bind-replacement", *common,
                    "--replacement-task-id", "fresh-codex-task", "--evidence", "launcher binding"]) == 0
    assert th.main(["--repo-root", str(tmp_path), "resume", *common,
                    "--replacement-thread-id", "fresh-codex-task"]) == 0
    capsys.readouterr()
    assert th.main(["--repo-root", str(tmp_path), "detect", "--agent", "codex-core", "--stream", "epic:1001",
                    "--current-thread-id", "fresh-codex-task"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert (resumed["status"], resumed["rollover_id"], resumed["resumed_thread_id"]) == (
        "resumed", rollover_id, "fresh-codex-task",
    )

    # The canary: stale markdown sections, the lane's newest DB handoff_note.
    epic = tmp_path / ".claude/curriculum-upgrade-epic"
    epic.mkdir(parents=True)
    (epic / "INTERIM-DRIVER-HANDOFF.md").write_text("# Interim\n\n## Next drive order\n\n## Hands-off\n")
    stream = [{"type": "binding_order", "body": f"Binding order {i} stays in force."} for i in range(1, 4)] + [
        {"type": "negative_constraint", "body": f"Negative constraint {i} stays in force."} for i in range(1, 3)
    ]
    note = {
        "id": "C-4170", "kind": "handoff_note", "lane": "curriculum-upgrade", "owner": "codex-core",
        "status": "open", "created_utc": "2026-11-02 20:23:39.965370+00:00",
        "statement": "FINAL FULL-CONTENT DB HANDOFF.\n1. Render then check first.\n"
                     "2. Settle the held review.\n3. Dispatch the next ready module.\n",
        "done_when": "The successor verifies the exact lineage and rollover.",
        "source_ref": "message_663911947591427db15cc10b3d612fe5",
    }
    reads = []
    monkeypatch.setattr(handoff_select, "load_stream_entries", lambda *_a, **_k: list(stream))
    monkeypatch.setattr(recall_core.subprocess, "run", lambda command, **_k: subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(handoff_select, "_driver_state_cli", lambda: "lu-driver-state")
    monkeypatch.setattr(handoff_select, "fetch_newest_handoff_note", lambda lane: reads.append(lane))
    mint = ["--repo", str(tmp_path), "mint", "--epic", "curriculum-upgrade", "--stream", "epic:1001"]
    assert codex_lane.main(mint) == 1
    assert "no readable active DB handoff note for lane curriculum-upgrade" in capsys.readouterr().err

    monkeypatch.setattr(handoff_select, "fetch_newest_handoff_note", lambda lane: reads.append(lane) or note)
    monkeypatch.setattr(handoff_select, "_read_driver_state", lambda _cli, *args: note
                        if args == ("show", "--", "C-4170") else None)
    assert codex_lane.main(mint) == 0
    assert reads == ["curriculum-upgrade"] * 2
    facts = json.loads((epic / "canary/facts.json").read_text())
    assert len(facts) == 10
    assert any("C-4170" in fact["a"] for fact in facts)


def test_a_newer_bare_namespace_packet_still_competes_with_the_lane_packet(tmp_path, monkeypatch, capsys):
    _rollover_fixture(monkeypatch)
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "codex-core")
    _prepare(tmp_path, capsys, "codex", "lane-predecessor")
    monkeypatch.delenv("SESSION_HANDOFF_AGENT")
    monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 11, 2, 21, 0, tzinfo=UTC))
    _prepare(tmp_path, capsys, "codex", "later-bare-predecessor")

    assert th.main(["--repo-root", str(tmp_path), "detect", "--agent", "codex-core", "--stream", "epic:1001"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "ambiguous"


def test_a_claude_slot_keeps_its_ambiguity_refusal(tmp_path, monkeypatch, capsys):
    """Review F1: only Codex lanes let their own packet win over the bare namespace."""
    _rollover_fixture(monkeypatch)
    monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 11, 1, 9, tzinfo=UTC))
    _prepare(tmp_path, capsys, "claude", "older-bare-predecessor")
    monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 11, 2, 9, tzinfo=UTC))
    _prepare(tmp_path, capsys, "claude-core", "lane-predecessor")

    assert th.main(["--repo-root", str(tmp_path), "detect", "--agent", "claude-core", "--stream", "epic:1001"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "ambiguous"


@pytest.mark.parametrize(
    ("argv", "agent"),
    [
        (["prepare", "--agent", "codex"], "codex-core"),
        (["prepare", "--agent", "codex", "--state-file", ".agent/thread-rollovers/codex/lineage-x/lease.json"], "codex"),
        (["claim-thread-lease", "--agent", "codex", "--current-thread-id", "t"], "codex"),
    ],
)
def test_explicit_packet_selectors_keep_their_namespace(tmp_path, monkeypatch, argv, agent):
    """Review F2: an explicit state file or lease keeps the namespace it names."""
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "codex-core")
    args = th.build_parser().parse_args(["--repo-root", str(tmp_path), *argv])
    th.apply_lane_slot(args)
    assert args.agent == agent


def test_ordinary_cas_requires_verified_incumbent_tuple_and_prepared_note_survives_superseding_note(
    tmp_path, monkeypatch, capsys,
):
    """Defect classes (F-cto-incumbent-identity, F-cto-tracker-window, F-cto-cas-source-release,
    F-test-cto-cas-lock-order): ordinary designation CAS accepting an unverified/general-driver
    Claude lease on a later generation or committing after a Monitor release (prior or current
    release), and tracker status changes (done or dropped) invalidating a prepared transfer."""
    import sqlite3
    import threading

    from lu_machinery.session_streams.db import DEFAULT_RELATIVE_DATABASE, SessionStreamDatabase
    from lu_machinery.session_streams.hooks import lease_from_environment
    from lu_machinery.session_streams.store import SessionStreamStore
    from lu_machinery.session_supervisor import read_cto_designation_file
    from lu_machinery.session_supervisor.remote import RemoteEpicClient, lease_digest

    gather_git = th.gather_git_state
    _rollover_fixture(monkeypatch)
    _home, _workspace, cfg, acct_a, _acct_b = _render_cto_host_fixture(tmp_path, monkeypatch)
    primary = tmp_path / "primary"
    primary.mkdir()
    git(primary, "init", "--template=")
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "primary")
    monkeypatch.setattr(th, "primary_root", lambda: primary)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
    monkeypatch.setattr(th, "gather_git_state", gather_git)
    stream = th.cto_rollover_stream()
    notes_by_id: dict[str, dict[str, object]] = {}
    newest_note: list[dict[str, object] | None] = [None]
    monitor: dict[str, object] = {}
    # Exercise real handoff_select.read_handoff_note_by_id (only stubbing the tracker CLI read).
    monkeypatch.setattr(handoff_select, "_driver_state_cli_for_lane", lambda lane: Path("/fake/lu-driver-state") if lane == "cto" else None)
    monkeypatch.setattr(
        handoff_select,
        "_read_driver_state",
        lambda cli, *argv: notes_by_id.get(argv[-1]) if argv and argv[0] == "show" else None,
    )
    monkeypatch.setattr(handoff_select, "read_newest_handoff_note", lambda lane: newest_note[0] if lane == "cto" else None)
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **_: {"lease": monitor} if key == stream else {})
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "epics")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(acct_a))

    def bind_lease(gen: int, thread: str, *, model: str, task_id: str, write_capsule: bool = True) -> str:
        for key, value in {
            "ID": stream, "SESSION_ID": f"launcher-{thread}", "LEASE_ID": f"lease-{gen}",
            "GENERATION": str(gen), "FENCING_TOKEN": str(gen), "AGENT": "claude",
            "INSTANCE_ID": f"instance-{gen}", "HARNESS": "claude-code",
            "TASK_ID": task_id, "PROCESS_ID": "42",
        }.items():
            monkeypatch.setenv(f"SESSION_STREAM_{key}", value)
        monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-epics")
        monkeypatch.setenv("LEARN_UKRAINIAN_SESSION_ID", thread)
        digest = lease_digest(lease_from_environment())
        monitor.update({
            "state": "active", "lease_digest": digest, "expires_at": "2026-11-03T12:00:00Z",
            "stream_id": stream, "generation": gen,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": task_id, "process_id": 42},
        })
        if write_capsule:
            _write_sealed_incumbent_capsule(
                tmp_path, stream, session_id=f"launcher-{thread}", lease_id=f"lease-{gen}",
                generation=gen, fencing_token=gen, agent="claude", harness="claude-code",
                instance_id=f"instance-{gen}", process_id=42, task_id=task_id,
                model=model, effort="high", account="a", claude_config_dir=str(acct_a),
            )
        th.write_json_atomic(tmp_path / th.default_thread_lease_path("claude-epics"), {
            "state": "held", "owner_thread_id": thread, "agent": "claude-epics", "generation": gen,
        })
        return digest

    # 1. Bootstrap confirmed Claude Opus CTO at gen 1.
    gen1_digest = bind_lease(1, "c-1", model="claude-opus-5-5", task_id="launcher-claude-cto")
    des1 = th.set_cto_designation(
        state_root=tmp_path, provider="claude", account="a", model="claude-opus-5-5", effort="high",
        approval_ref="op-1", source_generation=1, source_lease_digest=gen1_digest, bootstrap=True,
    )

    # 2. F-cto-incumbent-identity: general Claude epics driver (Sonnet) takes gen 2 -> ordinary CAS MUST refuse!
    gen2_sonnet_digest = bind_lease(2, "c-sonnet-2", model="claude-sonnet-5-5", task_id="launcher-claude-driver")
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_MISMATCH"):
        th.set_cto_designation(
            state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
            expected_revision=des1["revision"], approval_ref="op-2",
            source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            source_generation=2, source_lease_digest=gen2_sonnet_digest,
        )

    # Unverified gen 3 (no capsule, no live proc) also refuses ordinary CAS!
    gen3_unverified_digest = bind_lease(
        3, "c-unverified-3", model="claude-opus-5-5", task_id="launcher-claude-driver", write_capsule=False,
    )
    with pytest.raises(ValueError, match="CTO_DESIGNATION_INCUMBENT_UNVERIFIED"):
        th.set_cto_designation(
            state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
            expected_revision=des1["revision"], approval_ref="op-2",
            source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            source_generation=3, source_lease_digest=gen3_unverified_digest,
        )

    # 2b. F-cto-cas-source-release (prior-release Monitor release after final HTTP check and during
    # temp-file staging, BEFORE atomic rename): real SessionStreamStore.release_remote_session
    # (the exact handler Monitor's /v1/{stream}/release calls) commits the release while the
    # designation temp file is staged; BEGIN IMMEDIATE MUST see state='released', refuse
    # CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED, clean up the temp file, and leave rev 1 untouched!
    gen4_opus_digest = bind_lease(4, "c-opus-4", model="claude-opus-5-5", task_id="launcher-claude-cto")
    incumbent_lease = lease_from_environment()
    db_path = tmp_path / DEFAULT_RELATIVE_DATABASE
    authority_store = SessionStreamStore(SessionStreamDatabase(db_path))
    real_fsync = th.os.fsync
    released_after_stage = [False]

    def release_during_staging(fd: int) -> None:
        real_fsync(fd)
        if not released_after_stage[0]:
            released_after_stage[0] = True
            # Prior-release incumbent closes straight through Monitor's lease authority without
            # taking .cto-rollover.lock and without updating the stale HTTP snapshot.
            authority_store.release_remote_session(incumbent_lease)

    monkeypatch.setattr(th.os, "fsync", release_during_staging)
    try:
        with pytest.raises(ValueError, match="CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED"):
            th.set_cto_designation(
                state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
                expected_revision=des1["revision"], approval_ref="op-2",
                source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
                source_generation=4, source_lease_digest=gen4_opus_digest,
            )
    finally:
        monkeypatch.setattr(th.os, "fsync", real_fsync)
    assert released_after_stage[0] is True
    assert read_cto_designation_file(cfg, policy=None, check_enabled=False)["revision"] == des1["revision"]
    assert list(cfg.glob("*.tmp")) == [], "failed fenced designation commit must unlink staged temp file"

    # 2c. F-cto-cas-source-release + F-test-cto-cas-lock-order (reverse contention at lease authority):
    # Real Monitor release holds SQLite BEGIN IMMEDIATE first; set_cto_designation observes real
    # SQLITE_BUSY contention on BEGIN IMMEDIATE, waits until release commits, then refuses!
    gen4_opus_digest = bind_lease(4, "c-opus-4", model="claude-opus-5-5", task_id="launcher-claude-cto")
    incumbent_lease = lease_from_environment()
    authority_store = SessionStreamStore(SessionStreamDatabase(db_path))
    cas_observed_busy = threading.Event()
    release_tx_entered = threading.Event()
    allow_release_commit = threading.Event()

    real_store_tx = authority_store._transaction

    from contextlib import contextmanager as _cm

    @_cm
    def paused_release_tx(*, now=None):
        with real_store_tx(now=now) as conn:
            release_tx_entered.set()
            assert allow_release_commit.wait(timeout=5.0)
            yield conn

    monkeypatch.setattr(authority_store, "_transaction", paused_release_tx)
    rev_release_thread = threading.Thread(
        target=lambda: authority_store.release_remote_session(incumbent_lease),
        daemon=True,
    )
    rev_release_thread.start()
    assert release_tx_entered.wait(timeout=5.0)

    # Probe SQLite write lock contention deterministically before unblocking release commit.
    probe_conn = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
    try:
        with pytest.raises(sqlite3.OperationalError):
            probe_conn.execute("BEGIN IMMEDIATE")
    finally:
        probe_conn.close()

    real_db_connect = SessionStreamDatabase.connect

    def observe_cas_busy(self, *, read_only: bool = False, now=None):
        if not read_only and self.path == db_path:
            # Confirm real SQLite BEGIN IMMEDIATE contention at CAS entry, then unblock release.
            check_conn = sqlite3.connect(self.path, timeout=0.0, isolation_level=None)
            try:
                check_conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                cas_observed_busy.set()
                allow_release_commit.set()
            else:
                check_conn.execute("ROLLBACK")
            finally:
                check_conn.close()
        return real_db_connect(self, read_only=read_only, now=now)

    monkeypatch.setattr(SessionStreamDatabase, "connect", observe_cas_busy)
    try:
        with pytest.raises(ValueError, match="CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED"):
            th.set_cto_designation(
                state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
                expected_revision=des1["revision"], approval_ref="op-2b",
                source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
                source_generation=4, source_lease_digest=gen4_opus_digest,
            )
    finally:
        monkeypatch.setattr(SessionStreamDatabase, "connect", real_db_connect)
        allow_release_commit.set()
        rev_release_thread.join(timeout=5.0)
    assert cas_observed_busy.is_set(), "CAS never observed real SQLite BEGIN IMMEDIATE contention from release"
    assert read_cto_designation_file(cfg, policy=None, check_enabled=False)["revision"] == des1["revision"]

    # 2d. F-cto-cas-source-release + F-test-cto-cas-lock-order (forward contention at lease authority):
    # During atomic os.replace of cto-designation.v1.json, SQLite BEGIN IMMEDIATE MUST be held so a
    # concurrent Monitor release_remote_session observes real SQLITE_BUSY and can only commit AFTER
    # the new designation revision is atomically renamed into place!
    gen4_opus_digest = bind_lease(4, "c-opus-4", model="claude-opus-5-5", task_id="launcher-claude-cto")
    incumbent_lease = lease_from_environment()
    authority_store_fwd = SessionStreamStore(SessionStreamDatabase(db_path))
    real_replace = th.os.replace
    release_saw_revision: list[int] = []
    release_blocked_at_replace = [False]
    release_done = threading.Event()
    fwd_release_thread: list[threading.Thread] = []

    def run_monitor_release() -> None:
        authority_store_fwd.release_remote_session(incumbent_lease)
        release_saw_revision.append(read_cto_designation_file(cfg, policy=None, check_enabled=False)["revision"])
        release_done.set()

    def assert_sqlite_lock_held_at_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst == "cto-designation.v1.json":
            # Deterministic proof that Monitor's SQLite BEGIN IMMEDIATE lock is held right now.
            check_conn = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    check_conn.execute("BEGIN IMMEDIATE")
                release_blocked_at_replace[0] = True
            finally:
                check_conn.close()
            t = threading.Thread(target=run_monitor_release, daemon=True)
            fwd_release_thread.append(t)
            t.start()
        return real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(th.os, "replace", assert_sqlite_lock_held_at_replace)
    try:
        des2 = th.set_cto_designation(
            state_root=tmp_path, provider="codex", account="sub", model="gpt-6.3-astra", effort="high",
            expected_revision=des1["revision"], approval_ref="op-2",
            source_provider="claude", source_account="a", source_model="claude-opus-5-5", source_effort="high",
            source_generation=4, source_lease_digest=gen4_opus_digest,
        )
    finally:
        monkeypatch.setattr(th.os, "replace", real_replace)
        for t in fwd_release_thread:
            t.join(timeout=5.0)
    assert release_blocked_at_replace[0] is True and release_done.is_set()
    assert release_saw_revision == [des2["revision"]]
    # Restore active gen-4 lease for subsequent transfer prepare/detect checks.
    gen4_opus_digest = bind_lease(4, "c-opus-4", model="claude-opus-5-5", task_id="launcher-claude-cto")

    # 3. F-cto-tracker-window: prepare a directed packet bound to C-10, then simulate both
    # lu-driver-state add (status="done") and lu-driver-state status dropped (status="dropped").
    # After prepare, tracker status changes MUST NOT invalidate detect or advance-cto; locked
    # cancel-cto is the sole withdrawal operation, while content tampering still refuses.
    c10: dict[str, object] = {
        "id": "C-10", "lane": "cto", "kind": "handoff_note", "status": "open",
        "created_utc": "2026-11-02T20:00:00Z",
        "statement": (
            "Handoff token: tok-10\nPredecessor thread: c-opus-4\nStream generation: 4\n"
            f"Destination provider: codex\nDesignation revision: {des2['revision']}\n"
            f"Target digest: {des2['tuple_digest']}\n"
        ),
    }
    notes_by_id["C-10"] = c10
    newest_note[0] = c10
    assert th.main(["prepare", "--agent", "claude-epics", "--active-thread-id", "c-opus-4",
                    "--cto-target", "codex", "--cto-note", "C-10"]) == 0
    capsys.readouterr()

    # Publish newer note C-11, marking C-10 status="done" (matching driver_tracker.py add behavior).
    c10["status"] = "done"
    c11: dict[str, object] = {
        "id": "C-11", "lane": "cto", "kind": "handoff_note", "status": "open",
        "created_utc": "2026-11-02T20:05:00Z", "statement": "Routine newer note\n",
    }
    notes_by_id["C-11"] = c11
    newest_note[0] = c11
    assert th.main(["detect", "--agent", "codex-epics", "--stream", stream, "--cto-target", "codex"]) == 0
    detected = json.loads(capsys.readouterr().out)
    assert detected["status"] == "directed" and detected["note_id"] == "C-10"

    # Marking C-10 status="dropped" after prepare MUST NOT invalidate detect or bind/confirm.
    c10["status"] = "dropped"
    assert th.main(["detect", "--agent", "codex-epics", "--stream", stream, "--cto-target", "codex"]) == 0
    detected_dropped = json.loads(capsys.readouterr().out)
    assert detected_dropped["status"] == "directed" and detected_dropped["note_id"] == "C-10"
    assert detected_dropped["cto_receipt"] == detected["cto_receipt"]

    # Tampering with C-10 statement content still fails closed (hash mismatch).
    c10["statement"] = str(c10["statement"]) + "tampered\n"
    assert th.main(["detect", "--agent", "codex-epics", "--stream", stream, "--cto-target", "codex"]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "CTO_ROLLOVER_NOTE_CHANGED"
