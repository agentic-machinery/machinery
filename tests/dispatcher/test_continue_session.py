"""Tests for 48-hour session retention across AGY, Codex and Claude on main and peer servers (#3975)."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.dispatcher import (
    agy_sandbox,
    hands_serve,
    placement,
    session_retention,
    worker,
    write_boundary,
)
from lu_machinery.dispatcher.types import StartRefusal, TaskSpec
from tests.dispatcher.test_providers_b import (
    _bind_agy_test_host,
    _bwrap_usable,
    _launch,
    _linked_worktree,
)
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.host_context.conftest import build_host_layout
from tests.wait_helpers import wait_until

_CID = "11111111-2222-4333-8444-555555555555"
_TID = "019a2b3c-4d5e-7f00-8123-456789abcdef"
_SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _walk_relpaths(root: Path) -> set[str]:
    found: set[str] = set()
    for base, _dirs, files in os.walk(root):
        for name in files:
            found.add(Path(base, name).relative_to(root).as_posix())
    return found


def test_agy_session_export_keeps_conversation_and_transcript_and_drops_oauth_token_and_scratch(tmp_path):
    """Defect class: sandbox session export leaks OAuth tokens, config, scratch, symlinks or hardlinks."""
    app = tmp_path / "sandbox" / "runtime" / "home" / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "brain" / _CID / ".system_generated" / "logs").mkdir(parents=True)
    (app / "brain" / _CID / "scratch").mkdir(parents=True)
    (app / "cache").mkdir(parents=True)
    log = tmp_path / "sandbox" / "runtime" / "logs" / "agy.log"
    log.parent.mkdir(parents=True)
    log.write_text(f"I1228 10:00:00.000000 1 main.go:1] Created conversation {_CID}\n", encoding="utf-8")

    # Allowlisted session files
    (app / "conversations" / f"{_CID}.db").write_bytes(b"sqlite-conv-bytes")
    (app / "conversations" / f"{_CID}.db-wal").write_bytes(b"wal-bytes")
    (app / "brain" / _CID / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        '{"source":"MODEL","type":"PLANNER_RESPONSE"}\n', encoding="utf-8",
    )

    # Secrets, config, unrelated DBs, scratch, symlink escape and hardlink trap that must NEVER be copied.
    (app / "antigravity-oauth-token").write_text("SECRET-OAUTH-TOKEN", encoding="utf-8")
    (app / "settings.json").write_text('{"permissions":{}}', encoding="utf-8")
    (app / "conversation_summaries.db").write_bytes(b"32mb-summary-db")
    (app / "cache" / "blob").write_bytes(b"cache-data")
    (app / "brain" / _CID / "scratch" / "temp.bin").write_bytes(b"scratch-junk")
    (app / "brain" / _CID / "antigravity-oauth-token").write_text("SNEAKY-TOKEN", encoding="utf-8")
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("HOST-SECRET", encoding="utf-8")
    (app / "brain" / _CID / "leak-symlink.txt").symlink_to(outside)
    os.link(outside, app / "brain" / _CID / "leak-hardlink.txt")

    now = 1_800_000_000.0
    result = session_retention.export_agy_session(
        app,
        task_id="audit-ro-1",
        run_nonce="nonce123",
        account="b",
        server="main",
        log_file=log,
        dest_root=tmp_path / "scratch-root",
        now=now,
    )

    assert result["status"] == "available"
    assert result["kind"] == "kept"
    assert result["provider"] == "agy"
    assert result["id"] == _CID
    assert result["account"] == "b"
    assert result["server"] == "main"
    assert result["disposition"] == "retained"
    place = Path(result["place"])
    assert stat.S_IMODE(place.lstat().st_mode) == 0o700
    assert _walk_relpaths(place) == {
        f"conversations/{_CID}.db",
        f"conversations/{_CID}.db-wal",
        f"brain/{_CID}/.system_generated/logs/transcript.jsonl",
        session_retention.META_FILENAME,
    }
    for rel in _walk_relpaths(place):
        assert stat.S_IMODE((place / rel).lstat().st_mode) == 0o600
        assert "SECRET" not in (place / rel).read_text(encoding="utf-8", errors="replace")
    assert session_retention._parse_iso_ts(result["expires_at"]) == pytest.approx(now + 48 * 3600)


def test_codex_session_export_keeps_only_rollout_and_drops_auth_and_config(tmp_path):
    """Defect class: read-only Codex session export copies auth.json, config.toml or symlinked rollouts."""
    codex_home = tmp_path / "codex-home"
    day_dir = codex_home / "sessions" / "2026" / "12" / "28"
    day_dir.mkdir(parents=True)
    rollout = day_dir / f"rollout-2026-12-28T10-00-00-{_TID}.jsonl"
    rollout.write_text(f'{{"type":"session_meta","payload":{{"id":"{_TID}"}}}}\n', encoding="utf-8")

    # Secrets and symlink trap
    (codex_home / "auth.json").write_text('{"tokens":{"access_token":"SECRET"}}', encoding="utf-8")
    (codex_home / "config.toml").write_text('model = "gpt"\n', encoding="utf-8")
    outside = tmp_path / "secret.jsonl"
    outside.write_text("SECRET\n", encoding="utf-8")
    (day_dir / f"rollout-2026-12-28T10-01-00-{_CID}.jsonl").symlink_to(outside)

    stdout = tmp_path / "stdout.log"
    stdout.write_text(json.dumps({"type": "thread.started", "thread_id": _TID}) + "\n", encoding="utf-8")

    result = session_retention.export_codex_session(
        codex_home,
        task_id="codex-ro-1",
        run_nonce="nonce456",
        account="b-sub",
        server="peer-1",
        stdout_path=stdout,
        dest_root=tmp_path / "peer-state",
    )

    assert result["status"] == "available"
    assert result["provider"] == "codex"
    assert result["id"] == _TID
    assert result["account"] == "b-sub"
    assert result["server"] == "peer-1"
    place = Path(result["place"])
    assert place.parent == tmp_path / "peer-state" / session_retention.KEPT_DIR_NAME
    assert _walk_relpaths(place) == {
        f"sessions/2026/12/28/rollout-2026-12-28T10-00-00-{_TID}.jsonl",
        session_retention.META_FILENAME,
    }


def test_claude_session_export_keeps_only_transcript_and_subagents_and_drops_credentials(tmp_path):
    """Defect class: read-only Claude session export copies .credentials.json, settings.json or .claude.json."""
    claude_dir = tmp_path / "claude-login"
    proj = claude_dir / "projects" / "-home-ops-repo"
    sub = proj / _SID / "subagents"
    sub.mkdir(parents=True)
    (proj / f"{_SID}.jsonl").write_text(f'{{"type":"system","subtype":"init","session_id":"{_SID}"}}\n', encoding="utf-8")
    (sub / "agent-1.jsonl").write_text('{"type":"assistant"}\n', encoding="utf-8")

    # Secrets and symlink trap
    (claude_dir / ".credentials.json").write_text('{"claudeAiOauth":"SECRET"}', encoding="utf-8")
    (claude_dir / "settings.json").write_text('{"apiKeyHelper":"cat /secret"}', encoding="utf-8")
    (claude_dir / ".claude.json").write_text('{"oauthAccount":{}}', encoding="utf-8")
    outside = tmp_path / "secret.jsonl"
    outside.write_text("SECRET\n", encoding="utf-8")
    (sub / "escape.jsonl").symlink_to(outside)

    result = session_retention.export_claude_session(
        claude_dir,
        task_id="claude-ro-1",
        run_nonce="nonce789",
        account="b",
        server="main",
        dest_root=tmp_path / "scratch-root",
    )

    assert result["status"] == "available"
    assert result["provider"] == "claude"
    assert result["id"] == _SID
    place = Path(result["place"])
    assert _walk_relpaths(place) == {
        f"projects/-home-ops-repo/{_SID}.jsonl",
        f"projects/-home-ops-repo/{_SID}/subagents/agent-1.jsonl",
        session_retention.META_FILENAME,
    }


def test_session_export_refuses_oversized_session_and_leaves_no_partial_staging(tmp_path, monkeypatch):
    """Defect class: an oversized sandbox session fills disk or leaves behind partial staging directories."""
    monkeypatch.setattr(session_retention, "MAX_SESSION_BYTES", 64)
    codex_home = tmp_path / "codex-home"
    day_dir = codex_home / "sessions" / "2026" / "12" / "28"
    day_dir.mkdir(parents=True)
    (day_dir / f"rollout-2026-12-28T10-00-00-{_TID}.jsonl").write_bytes(b"x" * 200)

    dest_root = tmp_path / "scratch-root"
    result = session_retention.export_codex_session(
        codex_home, task_id="huge-1", run_nonce="nonce-big", dest_root=dest_root,
    )

    assert result["status"] == "missing"
    assert result["reason"] == "session_size_limit_exceeded"
    kept_dir = dest_root / session_retention.KEPT_DIR_NAME
    assert list(kept_dir.iterdir()) == []


@pytest.mark.skipif(not _bwrap_usable(), reason="needs a usable unprivileged bubblewrap")
def test_agy_read_only_sandbox_exports_session_and_removes_scratch_on_exit_and_timeout(
    tmp_path, monkeypatch, configured_roots,  # noqa: F811
):
    """Defect class: reading Gemini sandbox deletes its session on exit or timeout, or leaves its OAuth token."""
    _bind_agy_test_host(monkeypatch, build_host_layout(tmp_path / "host"), configured_roots.product)
    scratch_root = tmp_path / "lu-scratch"
    scratch_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))
    worktree, _head = _linked_worktree(tmp_path)

    # 1. Normal exit: writes conversation DB, transcript, scratch junk, and agy.log.
    cid_ok = str(uuid.uuid4())
    script_ok = (
        f'APP="$AGY_APP_DATA_DIR"; '
        f'mkdir -p "$APP/conversations" "$APP/brain/{cid_ok}/.system_generated/logs" "$APP/brain/{cid_ok}/scratch"; '
        f'printf "db-body" > "$APP/conversations/{cid_ok}.db"; '
        f'printf "tx-body\\n" > "$APP/brain/{cid_ok}/.system_generated/logs/transcript.jsonl"; '
        f'printf "junk" > "$APP/brain/{cid_ok}/scratch/temp.dat"; '
        f'printf "Created conversation {cid_ok}\\n" > "$HOME/../logs/agy.log"'
    )
    argv, env = _launch(tmp_path, worktree, "agy-keep-ok", ["/bin/sh", "-c", script_ok])
    env["LU_SCRATCH_ROOT"] = str(scratch_root)
    run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120, check=False, cwd=worktree)
    receipt = json.loads((tmp_path / "agy-keep-ok.sandbox.json").read_text())
    assert (run.returncode, receipt["status"]) == (0, "ran"), (receipt.get("reason"), run.stderr)
    assert not (tmp_path / "scratch-agy-keep-ok").exists()
    sess = receipt["session"]
    assert sess["status"] == "available" and sess["id"] == cid_ok and sess["kind"] == "kept"
    place = Path(sess["place"])
    assert _walk_relpaths(place) == {
        f"conversations/{cid_ok}.db",
        f"brain/{cid_ok}/.system_generated/logs/transcript.jsonl",
        session_retention.META_FILENAME,
    }
    assert not (place / "antigravity-oauth-token").exists()

    # 2. Timeout (SIGTERM): writes conversation DB + ready sentinel, then sleeps until SIGTERM.
    cid_to = str(uuid.uuid4())
    ready_file = tmp_path / "scratch-agy-keep-to" / "runtime" / "tmp" / "ready"
    script_to = (
        f'APP="$AGY_APP_DATA_DIR"; '
        f'mkdir -p "$APP/conversations" "$APP/brain/{cid_to}/.system_generated/logs"; '
        f'printf "partial-db" > "$APP/conversations/{cid_to}.db"; '
        f'printf "partial-tx\\n" > "$APP/brain/{cid_to}/.system_generated/logs/transcript.jsonl"; '
        f'printf "Created conversation {cid_to}\\n" > "$HOME/../logs/agy.log"; '
        f'touch "$TMPDIR/ready"; exec sleep 60'
    )
    argv_to, env_to = _launch(tmp_path, worktree, "agy-keep-to", ["/bin/sh", "-c", script_to])
    env_to["LU_SCRATCH_ROOT"] = str(scratch_root)
    proc = subprocess.Popen(argv_to, env=env_to, cwd=worktree, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        def _ready_or_exited() -> bool:
            if ready_file.exists():
                return True
            assert proc.poll() is None, f"sandbox exited early with code {proc.returncode}"
            return False

        wait_until(_ready_or_exited, timeout=60.0, message="sandbox ready file")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    receipt_to = json.loads((tmp_path / "agy-keep-to.sandbox.json").read_text())
    assert receipt_to["status"] == "interrupted"
    assert not (tmp_path / "scratch-agy-keep-to").exists()
    sess_to = receipt_to["session"]
    assert sess_to["status"] == "available" and sess_to["id"] == cid_to
    assert (Path(sess_to["place"]) / "conversations" / f"{cid_to}.db").read_bytes() == b"partial-db"


def test_native_session_inspection_records_agy_codex_claude_and_explicit_missing_reasons(tmp_path):
    """Defect class: workspace-write tasks omit session metadata or silently hide missing sessions (AC-05)."""
    home = tmp_path / "home"
    # AGY native
    agy_app = home / ".gemini" / "antigravity-cli"
    (agy_app / "conversations").mkdir(parents=True)
    (agy_app / "conversations" / f"{_CID}.db").write_bytes(b"db")
    agy_log = tmp_path / "agy.log"
    agy_log.write_text(f"conversation={_CID}\n", encoding="utf-8")
    agy_res = session_retention.inspect_native_session(
        "agy", account="a", env={"HOME": str(home)}, log_file=agy_log, server="main",
    )
    assert agy_res["status"] == "available" and agy_res["kind"] == "native" and agy_res["id"] == _CID
    assert agy_res["place"] == str(agy_app)

    # Codex native (partial stream from timed-out run still exposes thread.started)
    codex_home = home / ".codex"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28-{_TID}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    codex_out = tmp_path / "codex.stdout.log"
    codex_out.write_text(json.dumps({"type": "thread.started", "thread_id": _TID}) + "\n", encoding="utf-8")
    codex_res = session_retention.inspect_native_session(
        "codex", account="sub", env={"CODEX_HOME": str(codex_home)}, stdout_path=codex_out, server="peer-1",
    )
    assert codex_res["status"] == "available" and codex_res["id"] == _TID and codex_res["place"] == str(rollout)
    assert codex_res["server"] == "peer-1"

    # Claude native (partial stream from timed-out run still exposes system/init)
    claude_dir = home / ".claude"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    slug = "-".join(str(worktree.resolve()).lstrip("/").split("/"))
    transcript = claude_dir / "projects" / f"-{slug}" / f"{_SID}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"type":"system"}\n', encoding="utf-8")
    claude_out = tmp_path / "claude.stdout.log"
    claude_out.write_text(json.dumps({"type": "system", "subtype": "init", "session_id": _SID}) + "\n", encoding="utf-8")
    claude_res = session_retention.inspect_native_session(
        "claude", account="b", env={"CLAUDE_CONFIG_DIR": str(claude_dir)},
        stdout_path=claude_out, worktree=worktree, server="main",
    )
    assert claude_res["status"] == "available" and claude_res["id"] == _SID and claude_res["place"] == str(transcript)

    # Missing session must explicitly record status="missing" and a concrete reason.
    missing = session_retention.inspect_native_session(
        "codex", account="sub", env={"CODEX_HOME": str(tmp_path / "empty")}, stdout_path=tmp_path / "absent.log",
    )
    assert missing["status"] == "missing" and missing["id"] is None and missing["reason"] == "no_thread_id_observed"


def test_worker_settle_records_session_for_local_and_placed_tasks_including_missing(tmp_path, monkeypatch):
    """Defect class: SIGKILLed sandboxes, placed tasks or never-started runs drop session attribution on records."""
    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))

    # 1. Local read-only Codex killed before write_boundary cleanup ran -> fallback export before discard.
    wb_scratch = write_boundary.scratch("killed-codex")
    rollout = wb_scratch / write_boundary._CODEX_HOME / "sessions" / "2026" / "12" / "28" / f"rollout-1-{_TID}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    (wb_scratch / write_boundary._CODEX_HOME / "auth.json").write_text("SECRET", encoding="utf-8")
    stdout = tmp_path / "killed-codex.stdout.log"
    stdout.write_text(json.dumps({"type": "thread.started", "thread_id": _TID}) + "\n", encoding="utf-8")
    spec = TaskSpec(
        "killed-codex", "codex", "gpt-6.2-sol", "high", "read-only",
        tmp_path, tmp_path / "p", tmp_path / "r", codex_account="sub",
    )
    rec = {"task_id": "killed-codex", "run_nonce": "rn1", "agent": "codex", "mode": "read-only", "codex_account": "sub"}
    settled = worker._finalize_local_session(
        rec, spec, tmp_path / "killed-codex.json", stdout_path=stdout, invocation_env={}, start_refusal=None,
    )
    assert settled is not None and settled["status"] == "available" and settled["id"] == _TID
    assert not (Path(settled["place"]) / "auth.json").exists()

    # 2. Never-started refusal explicitly records status="missing".
    refused = worker._finalize_local_session(
        rec, spec, tmp_path / "killed-codex.json", stdout_path=stdout,
        invocation_env={}, start_refusal=StartRefusal.BOUNDARY,
    )
    assert refused is not None and refused["status"] == "missing" and "never_started" in refused["reason"]

    # 3. Placed read-only and placed write projection preserves peer server and account; missing reports missing.
    placed_ro = {
        "task_id": "p-ro", "agent": "agy", "mode": "read-only", "agy_account": "b",
        "placement": {"server": "peer-a"},
    }
    outcome_ro = {
        "status": "done", "error": None, "current_launch": 1,
        "launches": {"1": {
            "exit_status": 0,
            "boundary": {"session": {
                "schema": session_retention.SCHEMA, "provider": "agy", "id": _CID,
                "status": "available", "kind": "kept", "place": "/peer/kept-sessions/p-ro.rn2",
                "server": "peer", "disposition": "retained",
            }},
        }},
    }
    worker._project_placement(placed_ro, outcome_ro)
    assert placed_ro["session"]["status"] == "available"
    assert placed_ro["session"]["server"] == "peer-a"
    assert placed_ro["session"]["account"] == "b"

    placed_missing = {
        "task_id": "p-miss", "agent": "claude", "mode": "workspace-write", "claude_account": "a",
        "placement": {"server": "peer-a"},
    }
    worker._project_placement(placed_missing, {"status": "failed", "error": "boom", "current_launch": 1, "launches": {"1": {"exit_status": 1}}})
    assert placed_missing["session"]["status"] == "missing"
    assert placed_missing["session"]["server"] == "peer-a"
    assert placed_missing["session"]["reason"] == "placed_session_not_reported"


def test_kept_session_survives_before_48h_and_is_removed_after_48h_by_settle_hands_and_tmp_sweep(tmp_path, monkeypatch):
    """Defect class: kept sessions expire before 48h, linger past 48h, or delete active/mismatched directories."""
    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))

    codex_home = tmp_path / "codex-home"
    rollout = codex_home / "sessions" / "2026" / "12" / "28" / f"rollout-1-{_TID}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")

    t0 = 1_800_000_000.0
    sess = session_retention.export_codex_session(
        codex_home, task_id="exp-1", run_nonce="rn-exp", dest_root=scratch_root, now=t0,
    )
    place = Path(sess["place"])
    assert place.is_dir()

    record = {"task_id": "exp-1", "status": "done", "finished_at": "2026-12-28T00:00:00+00:00", "session": dict(sess)}
    # 47 hours later: MUST NOT expire.
    assert session_retention.session_expired(record, now=t0 + 47 * 3600) is False
    keep_report = session_retention.expire_kept_sessions_dir(scratch_root, apply=True, now=t0 + 47 * 3600)
    assert keep_report["removed"] == 0 and place.is_dir()

    # 49 hours later: dry-run reports would_remove without deleting; active_places protects even past 48h.
    assert session_retention.session_expired(record, now=t0 + 49 * 3600) is True
    dry_report = session_retention.expire_kept_sessions_dir(scratch_root, apply=False, now=t0 + 49 * 3600)
    assert dry_report["would_remove"] == 1 and dry_report["removed"] == 0 and place.is_dir()
    active_report = session_retention.expire_kept_sessions_dir(
        scratch_root, active_places=frozenset({str(place)}), apply=True, now=t0 + 49 * 3600,
    )
    assert active_report["removed"] == 0 and place.is_dir()

    # Identity mismatch refuses removal.
    bad_record = {**record, "session": {**sess, "ino": int(sess["ino"]) + 999999}}
    session_retention.expire_record_session(bad_record, dest_root=scratch_root)
    assert bad_record["session"]["disposition"] == "refused" and place.is_dir()

    # Matching identity removes after 48h and marks removed.
    session_retention.expire_record_session(record, dest_root=scratch_root)
    assert record["session"]["disposition"] == "removed" and not place.exists()

    # Peer hands_serve._expire_kept_sessions removes expired peer sessions while keeping fresh ones.
    peer_root = tmp_path / "peer-state"
    peer_root.mkdir()
    old_peer = session_retention.export_codex_session(
        codex_home, task_id="peer-old", run_nonce="rn-old", dest_root=peer_root, now=time.time() - 50 * 3600,
    )
    fresh_peer = session_retention.export_codex_session(
        codex_home, task_id="peer-new", run_nonce="rn-new", dest_root=peer_root, now=time.time() - 1 * 3600,
    )
    fake_host = SimpleNamespace(root=peer_root)
    hands_serve.Host._expire_kept_sessions(fake_host)
    assert not Path(old_peer["place"]).exists()
    assert Path(fresh_peer["place"]).is_dir()


def test_write_boundary_verify_preserves_validated_session_summary(tmp_path):
    """Defect class: write_boundary.verify drops the exported session summary before main records it."""
    task_file = tmp_path / "t1.json"
    receipt = write_boundary.receipt_file(task_file)
    receipt.write_text(json.dumps({
        "schema": write_boundary.SCHEMA,
        "task_id": "t1",
        "mode": "read-only",
        "status": "ran",
        "canary": {"passed": True},
        "import": {"status": "unchanged", "before": "a" * 40, "after": "a" * 40},
        "session": {
            "schema": session_retention.SCHEMA,
            "provider": "claude",
            "id": _SID,
            "status": "available",
            "kind": "kept",
            "place": "/var/tmp/lu/kept-sessions/t1.rn",
            "disposition": "retained",
        },
    }), encoding="utf-8")
    summary, refusal = write_boundary.verify(task_file, "t1", "read-only")
    assert refusal is None
    assert summary["session"]["provider"] == "claude" and summary["session"]["id"] == _SID


def test_placement_session_blob_constant_and_validation_rejects_malformed_peer_payload():
    """Defect class: a malformed peer session payload injects unexpected keys or types into main's task record."""
    assert placement.SESSION_BLOB == "session"
    assert session_retention.validate_session_record({"schema": "wrong"}) is None
    assert session_retention.validate_session_record({
        "schema": session_retention.SCHEMA, "provider": "agy", "status": "available", "extra_evil": 1,
    }) is None
    valid = session_retention.validate_session_record({
        "schema": session_retention.SCHEMA, "provider": "agy", "status": "available", "id": _CID,
        "kind": "native", "place": "/home/ops/.gemini/antigravity-cli",
    })
    assert valid is not None and valid["id"] == _CID


def test_boundary_cleanup_exports_sessions_before_removing_sandbox_scratch(tmp_path, monkeypatch):
    """Defect class: agy_sandbox or write_boundary cleanup deletes scratch before exporting the session or skips export on interrupt."""
    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))

    # 1. agy_sandbox._Boundary.cleanup() on interrupted run (timeout) exports conversation & removes scratch + token.
    agy_base = tmp_path / "agy-sandbox-scratch"
    app = agy_base / "runtime" / "home" / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "brain" / _CID / ".system_generated" / "logs").mkdir(parents=True)
    (app / "conversations" / f"{_CID}.db").write_bytes(b"conv-db")
    (app / "brain" / _CID / ".system_generated" / "logs" / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    (app / "antigravity-oauth-token").write_text("SECRET-OAUTH", encoding="utf-8")
    log = agy_base / "runtime" / "logs" / "agy.log"
    log.parent.mkdir(parents=True)
    log.write_text(f"conversation={_CID}\n", encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    agy_receipt: dict = {"schema": agy_sandbox.SCHEMA, "task_id": "agy-to", "status": "interrupted"}
    agy_args = SimpleNamespace(
        task_id="agy-to", worktree=str(worktree), scratch=str(agy_base),
        receipt=str(tmp_path / "agy-to.sandbox.json"), agy_account="b",
    )
    agy_b = agy_sandbox._Boundary(agy_args, agy_receipt)
    agy_b.created = True
    agy_b.run_nonce = "rn-to"
    agy_b.cleanup()
    assert not agy_base.exists()
    assert agy_receipt["session"]["status"] == "available" and agy_receipt["session"]["id"] == _CID
    agy_place = Path(agy_receipt["session"]["place"])
    assert not (agy_place / "antigravity-oauth-token").exists()
    assert (agy_place / "conversations" / f"{_CID}.db").read_bytes() == b"conv-db"

    # 2. write_boundary._Boundary._export_session() exports to peer state root for placed AGY, Codex and Claude.
    peer_state = tmp_path / "peer-state"
    peer_state.mkdir()
    wb_base = tmp_path / "wb-scratch"
    claude_dir = wb_base / "claude-login"
    (claude_dir / "projects" / "-repo").mkdir(parents=True)
    (claude_dir / "projects" / "-repo" / f"{_SID}.jsonl").write_text("{}\n", encoding="utf-8")
    (claude_dir / ".credentials.json").write_text("SECRET-CLAUDE", encoding="utf-8")
    wb_receipt: dict = {"schema": write_boundary.SCHEMA, "task_id": "wb-c", "status": "ran"}
    wb_args = SimpleNamespace(
        task_id="wb-c", placement_state=str(peer_state),
    )
    wb_b = object.__new__(write_boundary._Boundary)
    wb_b.args = wb_args
    wb_b.receipt = wb_receipt
    wb_b.session_export = ("claude", claude_dir, "rn-c", "b", None)
    wb_b._export_session()
    assert wb_receipt["session"]["status"] == "available" and wb_receipt["session"]["id"] == _SID
    wb_place = Path(wb_receipt["session"]["place"])
    assert wb_place.parent == peer_state / session_retention.KEPT_DIR_NAME
    assert not (wb_place / ".credentials.json").exists()
    assert (wb_place / "projects" / "-repo" / f"{_SID}.jsonl").is_file()
