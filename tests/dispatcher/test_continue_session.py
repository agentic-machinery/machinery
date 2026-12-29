"""Tests for 48-hour session retention across AGY, Codex and Claude on main and peer servers (#3975)."""

from __future__ import annotations

import gzip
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
    cli,
    hands_serve,
    placement,
    session_retention,
    store,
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
from tests.dispatcher.test_review_metadata import dispatch  # noqa: F401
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


@pytest.mark.parametrize("kind", ["kept", "native"])
@pytest.mark.parametrize("models, known", [(["gpt-a", "gpt-a"], "gpt-a"), (["gpt-a", "gpt-b"], None), ([], None), ([7], None)])
def test_a_codex_record_names_the_one_model_its_session_names(tmp_path, kind, models, known):
    """Defect class: a Codex record lacks the model that ran, or claims one that the session does not prove."""
    home = tmp_path / "codex-home"
    rollout = home / "sessions/2026/12/28" / f"rollout-2026-12-28T10-00-00-{_TID}.jsonl"
    rollout.parent.mkdir(parents=True)
    events = [{"type": "session_meta", "payload": {"id": _TID}},
              {"type": "response_item", "payload": {"text": '"turn_context"', "model": "gpt-quoted"}},
              *({"type": "turn_context", "payload": {"model": model}} for model in models)]
    rollout.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    stdout = tmp_path / "stdout.log"
    stdout.write_text(json.dumps({"type": "thread.started", "thread_id": _TID}) + "\n", encoding="utf-8")
    if kind == "kept":
        session = session_retention.export_codex_session(
            home, task_id="run", run_nonce="n", stdout_path=stdout, dest_root=tmp_path / "peer")
    else:
        session = session_retention.inspect_native_session("codex", env={"CODEX_HOME": str(home)}, stdout_path=stdout)
    # The way every route takes: over the wire, through validation, into the task record.
    record = {"session": session_retention.validate_session_record(json.loads(json.dumps(session)))}
    assert record["session"]["status"] == "available"
    worker._record_session_model(record)
    assert record.get("resolved_model") == known
    assert record.get("resolved_model_known", False) is (known is not None)
    assert session_retention.validate_session_record({**session, "model": "a b"}) is None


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
    wb_b.base = wb_base
    wb_b.receipt = wb_receipt
    wb_b.session_export = ("claude", claude_dir, "rn-c", "b", None)
    wb_b._export_session()
    assert wb_receipt["session"]["status"] == "available" and wb_receipt["session"]["id"] == _SID
    wb_place = Path(wb_receipt["session"]["place"])
    assert wb_place.parent == peer_state / session_retention.KEPT_DIR_NAME
    assert not (wb_place / ".credentials.json").exists()
    assert (wb_place / "projects" / "-repo" / f"{_SID}.jsonl").is_file()


def test_agy_parent_symlink_escape_refused_with_and_without_trusted_root(tmp_path):
    """Defect class: a sandboxed Gemini run replaces runtime/home/.gemini or runtime/logs with a symlink to host data (F3)."""
    host_gemini = tmp_path / "host-gemini"
    host_app = host_gemini / "antigravity-cli"
    (host_app / "conversations").mkdir(parents=True)
    (host_app / "conversations" / f"{_CID}.db").write_bytes(b"HOST-SECRET-DB")
    host_logs = tmp_path / "host-logs"
    host_logs.mkdir()
    (host_logs / "agy.log").write_text(f"conversation={_CID}\n", encoding="utf-8")

    sandbox_base = tmp_path / "sandbox"
    home = sandbox_base / "runtime" / "home"
    home.mkdir(parents=True)
    (home / ".gemini").symlink_to(host_gemini)
    (sandbox_base / "runtime" / "logs").symlink_to(host_logs)

    dest_root = tmp_path / "dest"
    app_via_link = home / ".gemini" / "antigravity-cli"
    log_via_link = sandbox_base / "runtime" / "logs" / "agy.log"

    # Both trusted_root-anchored and unanchored calls must refuse parent symlink traversal.
    for trusted in (sandbox_base, None):
        res = session_retention.export_agy_session(
            app_via_link, task_id="escape-test", run_nonce="rn-esc",
            log_file=log_via_link, dest_root=dest_root, trusted_root=trusted,
        )
        assert res["status"] == "missing"
        assert res["reason"] == "sandbox_app_dir_unavailable"
    assert not (dest_root / session_retention.KEPT_DIR_NAME).exists() or list(
        (dest_root / session_retention.KEPT_DIR_NAME).iterdir()
    ) == []

    # Even with a real app_dir, a symlinked runtime/logs directory cannot supply a conversation ID.
    assert session_retention.extract_agy_session_id(log_file=log_via_link, trusted_root=sandbox_base) is None


def test_truncated_export_after_partial_copy_aborts_and_leaves_no_kept_session(tmp_path, monkeypatch):
    """Defect class: hitting byte/file limits after copying the first file finalizes a truncated session as available (F4)."""
    monkeypatch.setattr(session_retention, "MAX_SESSION_BYTES", 64)
    dest_root = tmp_path / "dest"

    # 1. AGY: conversations/<id>.db fits (10 bytes), brain/<id>/huge.jsonl exceeds 64 bytes.
    agy_base = tmp_path / "agy-trunc"
    app = agy_base / "runtime" / "home" / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "brain" / _CID).mkdir(parents=True)
    (app / "conversations" / f"{_CID}.db").write_bytes(b"0123456789")
    (app / "brain" / _CID / "huge.jsonl").write_bytes(b"X" * 200)
    agy_res = session_retention.export_agy_session(
        app, task_id="agy-trunc", run_nonce="rn-1", dest_root=dest_root, trusted_root=agy_base,
    )
    assert agy_res["status"] == "missing"
    assert agy_res["reason"] == "session_size_limit_exceeded"
    assert agy_res["id"] == _CID

    # 2. Claude: <sid>.jsonl fits (10 bytes), subagents/agent-1.jsonl exceeds 64 bytes.
    cl_base = tmp_path / "cl-trunc"
    cl_dir = cl_base / "claude-login"
    sub_dir = cl_dir / "projects" / "-repo" / _SID / "subagents"
    sub_dir.mkdir(parents=True)
    (cl_dir / "projects" / "-repo" / f"{_SID}.jsonl").write_bytes(b"0123456789")
    (sub_dir / "agent-1.jsonl").write_bytes(b"Y" * 200)
    cl_res = session_retention.export_claude_session(
        cl_dir, task_id="cl-trunc", run_nonce="rn-2", dest_root=dest_root, trusted_root=cl_base,
    )
    assert cl_res["status"] == "missing"
    assert cl_res["reason"] == "session_size_limit_exceeded"
    assert list((dest_root / session_retention.KEPT_DIR_NAME).iterdir()) == []


def test_project_placement_preserves_boundary_memory_audit_and_handles_missing_launch():
    """Defect class: _project_placement drops boundary/memory/audit when launch exists or crashes with TypeError when launch is absent (F1)."""
    # 1. Present launch projects boundary, memory, change_capture AND session.
    record: dict = {
        "agent": "agy",
        "agy_account": "b",
        "server": "peer-1",
        "placement": {"server": "peer-1"},
    }
    outcome = {
        "status": "done",
        "error": None,
        "current_launch": 1,
        "launches": {
            "1": {
                "exit_status": 0,
                "memory": {"memory_peak_bytes": 12345, "memory_max_bytes": 99999},
                "change_capture": {"protected": {}},
                "boundary": {
                    "canary_passed": True,
                    "session": {
                        "schema": session_retention.SCHEMA,
                        "provider": "agy",
                        "id": _CID,
                        "status": "available",
                        "kind": "kept",
                        "place": "/var/tmp/peer/kept-sessions/t1.rn",
                    },
                },
            },
        },
    }
    worker._project_placement(record, outcome)
    assert record["returncode"] == 0
    assert record["worker_memory_peak_bytes"] == 12345
    assert record["audit_peer"] == {"protected": {}}
    assert record["write_boundary"]["canary_passed"] is True
    assert record["session"]["status"] == "available" and record["session"]["id"] == _CID
    assert record["session"]["server"] == "peer-1" and record["session"]["account"] == "b"

    # 2. Missing launch does not raise TypeError and records explicit missing session.
    record_missing: dict = {
        "agent": "codex",
        "codex_account": "sub",
        "server": "peer-1",
        "placement": {"server": "peer-1"},
    }
    worker._project_placement(record_missing, {
        "status": "failed", "error": "prepare_refused", "current_launch": 1, "launches": {},
    })
    assert record_missing["session"]["status"] == "missing"
    assert record_missing["session"]["reason"] == "placed_launch_not_imported"


def test_dead_supervisor_observe_exports_local_sandbox_session_before_discard(tmp_path, monkeypatch):
    """Defect class: a task whose supervisor died crashes in _observe() without exporting or recording its session (F5)."""
    from lu_machinery.dispatcher import change_audit, git, item_owner

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_dir))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_kw: None)
    monkeypatch.setattr(item_owner, "hand_over", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a, **_kw: {})
    monkeypatch.setattr(change_audit, "settle", lambda *_a, **_kw: None)
    monkeypatch.setattr("lu_machinery.orchestration.dead_worker_state.worker_liveness", lambda *_a, **_kw: False)

    # Seed surviving AGY read-only sandbox scratch as left behind by a SIGKILLed supervisor.
    task_id = "crashed-agy-1"
    run_nonce = "rn-crash"
    base = agy_sandbox.scratch(task_id)
    app = base / "runtime" / "home" / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "conversations" / f"{_CID}.db").write_bytes(b"survived-crash")
    log = base / "runtime" / "logs" / "agy.log"
    log.parent.mkdir(parents=True)
    log.write_text(f"conversation={_CID}\n", encoding="utf-8")

    wt = tmp_path / "wt"
    wt.mkdir()
    rec = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "status": "running",
        "pid": 999999,
        "process_start": "dead:1",
        "started_at": "2026-12-28T20:00:00+00:00",
        "agent": "agy",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "mode": "read-only",
        "worktree_path": str(wt),
        "prompt_file": str(tasks_dir / f"{task_id}.prompt"),
        "result_file": str(tasks_dir / f"{task_id}.result"),
        "claude_account": None,
        "agy_account": "b",
        "provider": None,
        "options": {},
        "read_only_scratch": str(base),
    }
    store.replace(rec, tasks_dir / f"{task_id}.json")
    settled = worker._observe(dict(rec), placement_reconcile=False)
    assert settled["status"] == "crashed"
    assert settled["session"]["status"] == "available"
    assert settled["session"]["id"] == _CID
    assert settled["session"]["kind"] == "kept"
    assert (Path(settled["session"]["place"]) / "conversations" / f"{_CID}.db").read_bytes() == b"survived-crash"


def test_bound_review_attempt_boundary_exports_allowlisted_session_before_temp_cleanup(tmp_path, monkeypatch):
    """Defect class: bound formal review attempts delete their temp home without retaining the session (F6)."""
    import tempfile

    from lu_machinery.agent_runtime.attempt_boundary import AttemptBoundary

    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))

    # 1. AttemptBoundary.cleanup() exports allowlisted AGY session, drops OAuth token, deletes temp home.
    temp_dir = tempfile.TemporaryDirectory(dir=tmp_path)
    write_root = Path(temp_dir.name) / "runtime"
    home = write_root / "home"
    app = home / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "brain" / _CID / ".system_generated" / "logs").mkdir(parents=True)
    (app / "conversations" / f"{_CID}.db").write_bytes(b"bound-review-db")
    (app / "brain" / _CID / ".system_generated" / "logs" / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    (app / "antigravity-oauth-token").write_text("SECRET-REVIEW-TOKEN", encoding="utf-8")

    boundary = object.__new__(AttemptBoundary)
    boundary.temp = temp_dir
    boundary.egress = None
    boundary.connection = None
    boundary.egress_evidence = {}
    boundary.created_interpreter = False
    boundary.agent = "agy"
    boundary.write_root = write_root
    boundary._session_trusted_root = write_root
    boundary._session_home = home
    boundary._session_task_id = "review-bound-1"
    boundary._session_run_nonce = "rn-rev"
    boundary._session_account = "b"

    evidence = boundary.cleanup()
    assert not write_root.exists()
    sess = evidence["session"]
    assert sess["status"] == "available" and sess["id"] == _CID and sess["kind"] == "kept"
    place = Path(sess["place"])
    assert not (place / "antigravity-oauth-token").exists()
    assert (place / "conversations" / f"{_CID}.db").read_bytes() == b"bound-review-db"

    # 2. worker._finalize_local_session preserves the bound attempt session rather than overwriting it with missing.
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = TaskSpec(
        "review-bound-1", "agy", "gemini-4-neon-high", "high", "read-only",
        wt, tmp_path / "p", tmp_path / "r", None, None, {}, agy_account="b",
    )
    record = {"agent": "agy", "agy_account": "b", "run_nonce": "rn-rev", "review_attempt": {"review_id": "r1"}, "session": sess}
    finalized = worker._finalize_local_session(
        record, spec, tmp_path / "review-bound-1.json",
        stdout_path=tmp_path / "out.log", invocation_env=None, start_refusal=None,
    )
    assert finalized is not None and finalized["status"] == "available" and finalized["id"] == _CID

    # 3. Export timeout budget aborts without failing cleanup and records explicit missing reason.
    temp_to = tempfile.TemporaryDirectory(dir=tmp_path)
    wr_to = Path(temp_to.name) / "runtime"
    home_to = wr_to / "home"
    codex_rollout = home_to / ".codex" / "sessions" / "2026" / "12" / "28" / f"rollout-2026-12-28-{_TID}.jsonl"
    codex_rollout.parent.mkdir(parents=True)
    codex_rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    res_to = session_retention.export_attempt_home_session(
        "codex", home_to, trusted_root=wr_to, task_id="review-to", run_nonce="rn-to",
        dest_root=scratch_root, max_duration_s=-1.0,
    )
    temp_to.cleanup()
    assert res_to["status"] == "missing" and res_to["reason"] == "session_export_timeout"


def test_claude_writer_projects_symlink_resolves_durable_transcript_path(tmp_path):
    """Defect class: Claude write runs via claude_writer_config symlink view/projects -> login/projects and are wrongly recorded as missing (R2-1)."""
    login_dir = tmp_path / "durable-claude-login"
    wt = tmp_path / "worktree"
    wt.mkdir()
    slug = "-".join(str(wt.resolve()).lstrip("/").split("/"))
    durable_transcript = login_dir / "projects" / f"-{slug}" / f"{_SID}.jsonl"
    durable_transcript.parent.mkdir(parents=True)
    durable_transcript.write_text('{"type":"system"}\n', encoding="utf-8")

    # Simulate claude_writer_config temporary view under task scratch with projects symlink.
    scratch_view = tmp_path / "task-scratch" / "claude-view"
    scratch_view.mkdir(parents=True)
    (scratch_view / "projects").symlink_to(login_dir / "projects")

    stdout = tmp_path / "claude.stdout.log"
    stdout.write_text(json.dumps({"type": "system", "subtype": "init", "session_id": _SID}) + "\n", encoding="utf-8")

    res = session_retention.inspect_native_session(
        "claude", account="b", env={"CLAUDE_CONFIG_DIR": str(scratch_view)},
        stdout_path=stdout, worktree=wt, server="main",
    )
    assert res["status"] == "available" and res["id"] == _SID and res["kind"] == "native"
    # Recorded place must be the durable transcript path, never the ephemeral scratch view symlink.
    assert res["place"] == str(durable_transcript.resolve())


def test_retried_agy_formal_review_exports_latest_conversation(tmp_path):
    """Defect class: an AGY formal review retried inside one AttemptBoundary has two conversations and loses its session (R2-2)."""
    dest_root = tmp_path / "dest"
    wr = tmp_path / "runtime"
    home = wr / "home"
    app = home / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    old_cid = "11111111-1111-4111-8111-111111111111"
    new_cid = "22222222-2222-4222-8222-222222222222"
    old_db = app / "conversations" / f"{old_cid}.db"
    new_db = app / "conversations" / f"{new_cid}.db"
    old_db.write_bytes(b"failed-first-try")
    new_db.write_bytes(b"succeeded-retry")
    os.utime(old_db, (1_700_000_000, 1_700_000_000))
    os.utime(new_db, (1_700_000_100, 1_700_000_100))

    res = session_retention.export_attempt_home_session(
        "agy", home, trusted_root=wr, task_id="review-retry", run_nonce="rn-retry",
        account="b", dest_root=dest_root,
    )
    assert res["status"] == "available" and res["id"] == new_cid and res["kind"] == "kept"
    place = Path(res["place"])
    assert (place / "conversations" / f"{new_cid}.db").read_bytes() == b"succeeded-retry"
    assert not (place / "conversations" / f"{old_cid}.db").exists()


def test_observe_crashed_second_account_codex_and_claude_resolve_account_homes(tmp_path, monkeypatch):
    """Defect class: dead-supervisor recovery (env=None) ignores second-account Codex/Claude homes (R2-3)."""
    from lu_machinery.agent_runtime import attempt_boundary, codex_accounts

    # Point ambient env at account-a directories to ensure env=None does not inherit them for second accounts.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "wrong-codex-a"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "wrong-claude-a"))

    # Second Codex account (b-sub)
    codex_b = tmp_path / "codex-b-home"
    rollout = codex_b / "sessions" / "2026" / "12" / "29" / f"rollout-2026-12-29-{_TID}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    monkeypatch.setattr(
        codex_accounts, "load_codex_account_binding",
        lambda _env=None, label="api": SimpleNamespace(codex_home=codex_b),
    )
    codex_out = tmp_path / "codex-b.stdout.log"
    codex_out.write_text(json.dumps({"type": "thread.started", "thread_id": _TID}) + "\n", encoding="utf-8")
    res_codex = session_retention.inspect_native_session(
        "codex", account="b-sub", env=None, stdout_path=codex_out, server="main",
    )
    assert res_codex["status"] == "available" and res_codex["id"] == _TID and res_codex["place"] == str(rollout)

    # Second Claude account (b)
    claude_b = tmp_path / "claude-b-config"
    wt = tmp_path / "wt-b"
    wt.mkdir()
    slug = "-".join(str(wt.resolve()).lstrip("/").split("/"))
    transcript = claude_b / "projects" / f"-{slug}" / f"{_SID}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"type":"system"}\n', encoding="utf-8")
    monkeypatch.setattr(
        attempt_boundary, "load_claude_account_binding",
        lambda label, environ=None: SimpleNamespace(config_dir=claude_b),
    )
    claude_out = tmp_path / "claude-b.stdout.log"
    claude_out.write_text(json.dumps({"type": "system", "subtype": "init", "session_id": _SID}) + "\n", encoding="utf-8")
    res_claude = session_retention.inspect_native_session(
        "claude", account="b", env=None, stdout_path=claude_out, worktree=wt, server="main",
    )
    assert res_claude["status"] == "available" and res_claude["id"] == _SID and res_claude["place"] == str(transcript)


def test_empty_directory_fanout_aborts_on_dir_limit(tmp_path, monkeypatch):
    """Defect class: many empty directories inside brain/<id>/ bypass file limits and export deadline (R2-4)."""
    monkeypatch.setattr(session_retention, "MAX_SESSION_FILES", 3)
    dest_root = tmp_path / "dest"
    base = tmp_path / "agy-dirs"
    app = base / "runtime" / "home" / ".gemini" / "antigravity-cli"
    (app / "conversations").mkdir(parents=True)
    (app / "conversations" / f"{_CID}.db").write_bytes(b"db")
    brain = app / "brain" / _CID
    for i in range(6):
        (brain / f"empty_{i}").mkdir(parents=True)
    res = session_retention.export_agy_session(
        app, task_id="agy-dirs", run_nonce="rn-dirs", dest_root=dest_root, trusted_root=base,
    )
    assert res["status"] == "missing" and res["reason"] == "session_dir_limit_exceeded"
    assert list((dest_root / session_retention.KEPT_DIR_NAME).iterdir()) == []


def test_latest_codex_and_claude_selection_ignores_symlinks(tmp_path):
    """Defect class: a symlink rollout or transcript with a newer mtime hijacks latest-session selection (R3-2)."""
    dest_root = tmp_path / "dest"
    decoy = tmp_path / "decoy.jsonl"
    decoy.write_text('{"decoy":true}\n', encoding="utf-8")

    # Codex: real rollout + symlink with newer mtime.
    cx_base = tmp_path / "cx-sym"
    day = cx_base / "codex-home" / "sessions" / "2026" / "12" / "29"
    day.mkdir(parents=True)
    real_tid = "019a2b3c-4d5e-7f00-8123-456789abcde1"
    fake_tid = "019a2b3c-4d5e-7f00-8123-456789abcde2"
    real_rollout = day / f"rollout-2026-12-29-{real_tid}.jsonl"
    real_rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    os.utime(real_rollout, (1_700_000_000, 1_700_000_000))
    (day / f"rollout-2026-12-29-{fake_tid}.jsonl").symlink_to(decoy)
    cx_res = session_retention.export_codex_session(
        cx_base / "codex-home", task_id="cx-sym", run_nonce="rn-cx",
        dest_root=dest_root, trusted_root=cx_base,
    )
    assert cx_res["status"] == "available" and cx_res["id"] == real_tid

    # Claude: real transcript + symlink with newer mtime.
    cl_base = tmp_path / "cl-sym"
    proj = cl_base / "claude-login" / "projects" / "-repo"
    proj.mkdir(parents=True)
    real_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeee1"
    fake_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeee2"
    real_tx = proj / f"{real_sid}.jsonl"
    real_tx.write_text('{"type":"system"}\n', encoding="utf-8")
    os.utime(real_tx, (1_700_000_000, 1_700_000_000))
    (proj / f"{fake_sid}.jsonl").symlink_to(decoy)
    cl_res = session_retention.export_claude_session(
        cl_base / "claude-login", task_id="cl-sym", run_nonce="rn-cl",
        dest_root=dest_root, trusted_root=cl_base,
    )
    assert cl_res["status"] == "available" and cl_res["id"] == real_sid


_PRIVATE = "private-example-never-print"


@pytest.fixture
def saved_run(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    path = store.record_path("audit")
    record = {
        "task_id": "audit", "run_nonce": "first", "started_at": store.now(),
        "status": "timeout", "agent": "codex", "error": _PRIVATE,
        "session": {"schema": "session-retention.v1", "status": "available", "provider": "codex",
                    "id": _SID, "place": _PRIVATE, "account": _PRIVATE, "server": "main"},
    }
    log, _ = store.name_stream_logs(record, path)
    log.parent.mkdir()
    return path, record, log


def _stream(*events):
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


def test_timed_out_codex_keeps_unfinished_steps_without_printing_private_data(saved_run, capsys):
    path, record, log = saved_run
    path.write_text(json.dumps(record))
    log.write_bytes(_stream(
        {"type": "thread.started", "thread_id": _SID},
        {"type": "item.completed", "item": {"type": "command_execution", "command": "git diff " + _PRIVATE,
                                           "aggregated_output": _PRIVATE, "exit_code": 1}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": _PRIVATE}},
        {"type": "item.started", "item": {"type": "file_change", "changes": [{"path": _PRIVATE}]}},
    ) + b'{"type":')
    before = path.read_bytes(), log.read_bytes()
    assert cli.main(["session", "audit", "--run-nonce", "first"]) == 0
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    assert "timeout" in out and out.index("git diff") < out.index("message") < out.index("file change")
    assert "failed" in out and "started" in out
    assert before == (path.read_bytes(), log.read_bytes())


def test_archived_peer_gemini_reads_compressed_import_after_checkout_removal(saved_run, capsys):
    path, record, log = saved_run
    record.update(agent="agy", placement={"server": "peer"})
    record["session"].update(provider="agy", server="peer")
    archive = path.parent / store.ARCHIVE_DIR_NAME
    archive.mkdir()
    (archive / path.name).write_text(json.dumps(record))
    log.with_suffix(".log.gz").write_bytes(gzip.compress(_stream(
        {"event": "init", "init": {"conversation_id": _SID}},
        {"event": "step_update", "step_update": {"tool_name": "view_file", "state": "DONE",
                                                  "tool_info": {"output": _PRIVATE}}},
        {"event": "step_update", "step_update": {"tool_name": _PRIVATE, "state": "ERROR"}},
        {"event": "result", "result": {"status": "SUCCESS", "response": _PRIVATE}},
    )))
    assert cli.main(["session", "audit"]) == 0
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    assert out.index("read file") < out.index("failed") < out.index("result")


def test_claude_calls_results_and_bound_review_trace_hide_login_data(saved_run, capsys):
    path, record, log = saved_run
    record.update(agent="claude", status="done")
    record["session"].update(provider="claude")
    path.write_text(json.dumps(record))
    log.write_bytes(_stream(
        {"type": "system", "subtype": "init", "session_id": _SID, "apiKeySource": _PRIVATE},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest " + _PRIVATE}},
            {"type": "thinking", "thinking": _PRIVATE}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": _PRIVATE}]}},
    ))
    assert cli.main(["session", "audit"]) == 0
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    assert out.index("pytest") < out.index("failed")
    record["review_attempt"] = {"attempt_id": "review"}
    path.write_text(json.dumps(record))
    log.write_bytes(_stream({"name": "Read", "arguments": {"path": _PRIVATE}, "result": _PRIVATE}))
    assert cli.main(["session", "audit"]) == 0
    out, err = capsys.readouterr()
    assert "read file" in out and _PRIVATE not in out + err


@pytest.mark.parametrize("fault", [
    "running", "nonce", "task", "session", "missing", "stale", "symlink", "corrupt", "unrecognized",
    "provider", "time", "oversize", "many", "long",
])
def test_untrusted_or_unavailable_stream_never_yields_a_timeline(saved_run, capsys, fault, monkeypatch):
    path, record, log = saved_run
    events = _stream({"type": "thread.started", "thread_id": _SID}, {"type": "turn.completed"})
    log.write_bytes(events)
    if fault == "running":
        record["status"] = "running"
    elif fault == "nonce":
        record["run_nonce"] = "second"
    elif fault == "task":
        record["task_id"] = "different"
    elif fault == "session":
        record["session"]["id"] = "11111111-2222-4333-8444-555555555555"
    elif fault == "missing":
        log.unlink()
        other = path.parent / "other"
        other.write_bytes(events)
    elif fault == "stale":
        os.utime(log, (1, 1))
    elif fault == "symlink":
        log.symlink_to(log.rename(path.parent / "other"))
        log.with_suffix(".log.gz").write_bytes(gzip.compress(events))
    elif fault == "corrupt":
        log.unlink()
        log.with_suffix(".log.gz").write_bytes(gzip.compress(events)[:-4])
    elif fault == "provider":
        record["agent"] = _PRIVATE
    elif fault == "time":
        record["started_at"] = _PRIVATE
    elif fault == "oversize":
        monkeypatch.setattr(session_retention, "MAX_SESSION_BYTES", len(events) - 1)
    elif fault == "many":
        from lu_machinery.dispatcher import session_steps

        monkeypatch.setattr(session_steps, "_MAX_STEPS", 1)
        log.write_bytes(events + events)
    elif fault == "long":
        log.write_bytes(events + _stream({"type": "turn.completed", "data": "x" * (4 * 1024 * 1024)}))
    elif fault == "unrecognized":
        log.write_bytes(_stream({"type": _PRIVATE}, {"type": []}, {"item": None}))
    path.write_text(json.dumps(record))
    assert cli.main(["session", "audit", "--run-nonce", "first"]) == 2
    out, err = capsys.readouterr()
    assert not out and err and _PRIVATE not in err


def test_task_reused_while_reading_suppresses_buffered_steps(saved_run, capsys, monkeypatch):
    from lu_machinery.common import task_log_io

    path, record, log = saved_run
    path.write_text(json.dumps(record))
    log.write_bytes(_stream({"type": "turn.completed"}))
    original = task_log_io.open_task_log_below

    def replace_record(*args, **kwargs):
        path.write_text(json.dumps({**record, "status": "running", "run_nonce": "later"}))
        return original(*args, **kwargs)

    monkeypatch.setattr(task_log_io, "open_task_log_below", replace_record)
    assert cli.main(["session", "audit"]) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("stdout", [None, "other.stdout.log"])
def test_missing_or_conflicting_log_binding_prevents_even_opening_stdout(saved_run, monkeypatch, capsys, stdout):
    from lu_machinery.common import task_log_io

    path, record, log = saved_run
    record["log_paths"]["stdout"] = stdout
    path.write_text(json.dumps(record))
    log.write_bytes(_stream({"type": "turn.completed"}))
    monkeypatch.setattr(task_log_io, "open_task_log_below", lambda *a, **kw: pytest.fail("opened unbound log"))
    assert cli.main(["session", "audit"]) == 2
    assert not capsys.readouterr().out


@pytest.fixture
def followup(saved_run, monkeypatch):
    from lu_machinery.dispatcher import task_inputs
    from lu_machinery.dispatcher.ownership import PLACED_WORKTREE_ENV

    monkeypatch.delenv(PLACED_WORKTREE_ENV, raising=False)

    for marker in task_inputs._WORKER_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")
    path, record, log = saved_run
    root = path.parent
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setattr(session_retention, "resolve_scratch_root", lambda: root)
    message = root / "question"
    message.write_text("What did you conclude?")
    record.update(schema_version=2, run_nonce="a" * 32, repo="public", mode="read-only",
                  owned_paths=[], options={}, server="main", hard_timeout=120, silence_timeout=60,
                  initial_response_timeout=15)
    path.with_suffix(".result").write_text("first answer")

    def prepare(agent="claude", mode="read-only", server="main", tokens=400_000):
        label, model, home = {
            "agy": ("b", "gemini-4-neon-high", root / ".gemini/antigravity-cli"),
            "codex": ("b-sub", "gpt-6.2-sol", root / ".codex"),
            "claude": ("b", "claude-opus-5-6", root / ".claude"),
        }[agent]
        record.update(agent=agent, mode=mode, model=model, server=server,
                      owned_paths=["src"] if mode == "workspace-write" else [], **{f"{agent}_account": label})
        if agent == "agy":
            main = home / "conversations" / f"{_SID}.db"
            data = b"conversation"
            log.write_bytes(_stream({"event": "init", "conversation_id": _SID}, {
                "event": "step_update", "step_update": {"usage": {"input_tokens": tokens - 100, "cache_read_tokens": 100}},
            }, {"event": "result", "result": {"usage": {"input_tokens": 900000}}}))
        elif agent == "codex":
            main = home / "sessions/2026/12/28" / f"rollout-2026-12-28-{_SID}.jsonl"
            data = _stream({"type": "session_meta", "payload": {"id": _SID}},
                           {"type": "event_msg", "timestamp": store.now(), "payload": {
                               "type": "token_count", "info": {"last_token_usage": {"input_tokens": tokens}}}})
            log.write_bytes(_stream({"type": "thread.started", "thread_id": _SID}))
        else:
            main = home / "projects/-old" / f"{_SID}.jsonl"
            data = _stream({"type": "assistant", "timestamp": store.now(), "sessionId": _SID,
                            "message": {"usage": {"input_tokens": tokens, "cache_read_input_tokens": 0,
                                                  "cache_creation_input_tokens": 0}}})
            log.write_bytes(_stream({"type": "system", "session_id": _SID}))
        main.parent.mkdir(parents=True)
        main.write_bytes(data)
        if mode == "read-only":
            record["session"] = session_retention.export_sandbox_session(
                agent, home, task_id="audit", run_nonce=record["run_nonce"], account=label,
                server="main" if server == "main" else "peer", dest_root=root, trusted_root=root, log_file=None,
            )
            main = Path(record["session"]["place"]) / main.relative_to(home)
        else:
            record["session"] = session_retention.inspect_native_session(
                agent, account=label, server=server, stdout_path=log, env={"HOME": str(root),
                    "CODEX_HOME": str(home), "CLAUDE_CONFIG_DIR": str(home), "AGY_APP_DATA_DIR": str(home)})
        assert record["session"]["status"] == "available", record["session"]
        record["session"]["server"] = server
        path.write_text(json.dumps(record))
        return home, main

    return SimpleNamespace(prepare=prepare, path=path, record=record, root=root, log=log,
                           command=["continue", "audit", "--message", str(message)])


@pytest.mark.parametrize("agent", ["agy", "codex", "claude"])
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.parametrize("server", ["main", "peer-1"])
def test_continue_launch_keeps_identity_and_authority(followup, monkeypatch, agent, mode, server):
    """The actual launch must see the selected conversation, never a fresh session or broader scope."""
    import io

    from lu_machinery.dispatcher import hands_ssh, runtime_context, session_continue
    from lu_machinery.dispatcher.providers import agy, claude, codex

    home, main = followup.prepare(agent, mode, server)
    received = []
    monkeypatch.setattr(cli, "_dispatch", lambda args: received.append(args) or 0)
    monkeypatch.setattr("lu_machinery.dispatcher.session_continue.account_home", lambda *a: home)
    monkeypatch.setattr(agy, "read_only_refusal", lambda agent: None)
    monkeypatch.setattr(agy, "workspace_sources_refusal", lambda *a: None)
    monkeypatch.setattr(agy, "has_ambient_sources_config", lambda *a, **k: False)
    monkeypatch.setattr(agy, "_workspace_sources_settings", lambda **k: None)
    monkeypatch.setattr(codex, "_workspace_sources_transport", lambda *a: [])
    monkeypatch.setattr(claude, "_sources_mcp_config", lambda mode: '{"mcpServers":{}}')
    monkeypatch.setattr("lu_machinery.dispatcher.checks.check_model_admission", lambda *a: None)
    for provider in (codex, claude):
        monkeypatch.setattr(provider, "sources_tool_sets", lambda: (("verify_word",), ()))

    def call(self, verb, fields):
        assert self.server == server
        reply = io.BytesIO()
        request = json.dumps(dict(v=1, verb=verb, **fields))
        hands_serve.serve(SimpleNamespace(root=followup.root), request, io.BytesIO(), reply)
        return json.loads(reply.getvalue()), b""

    if server != "main":
        import types

        peer = SimpleNamespace(server=server)
        peer._call = types.MethodType(call, peer)
        peer.probe_session = types.MethodType(hands_ssh.SshHands.probe_session, peer)
        monkeypatch.setattr(placement.PlacementConfiguration, "hands", lambda self, name: peer if name == server else None)
    assert cli.main(followup.command) == 0
    [args] = received
    assert (args.server, args.agent, args.model, args.mode) == (server, agent, followup.record["model"], mode)
    account = f"{agent}_account"
    assert getattr(args, account) == followup.record[account]
    assert args.owned_path == followup.record["owned_paths"] and args.task_id != "audit"
    assert not getattr(args, "pr_scope", None)
    if server != "main":
        assert peer.server == args.server
    assert session_continue.reported(agent, followup.log.read_text(), _SID)
    assert not session_continue.reported(agent, followup.log.read_text(), _CID)
    assert not session_continue.reported(agent, "{}", _SID)
    assert followup.path.with_suffix(".result").read_text() == "first answer"
    tree = followup.root / "new"
    tree.mkdir()
    spec = TaskSpec(args.task_id, agent, args.model, args.effort, mode, tree, Path(args.prompt_file),
                    followup.root / "new.result", options={"continuation": args.continuation, "dry_run": "True"},
                    **{account: getattr(args, account)})
    argv = runtime_context.build(spec, {"HOME": str(followup.root)}).argv
    if agent == "agy":
        assert f"--conversation={_SID}" in argv
    elif agent == "codex":
        assert argv[:3] == ["codex", "exec", "resume"] and argv[-2:] == [_SID, "-"] and "-C" not in argv
    else:
        assert argv[argv.index("--resume") + 1] == _SID
        assert ("--restricted" in argv) == (mode == "read-only")
    target = followup.root / "private" if mode == "read-only" else None
    if target:
        target.mkdir()
    session_continue.prepare(args.continuation, tree, target, followup.root if server != "main" else None)
    if target or agent == "claude":
        copies = [p for p in (target or home).rglob(main.name) if p != main]
        assert len(copies) == 1 and copies[0].read_bytes() == main.read_bytes()
        if agent == "claude":
            assert copies[0].parent.name == str(tree.resolve()).replace("/", "-").replace("_", "-").replace(".", "-")
        with pytest.raises(ValueError, match="continue_session_gone"):
            session_continue.prepare(args.continuation, tree, target, followup.root if server != "main" else None)


@pytest.mark.parametrize("fault", ["gone", "active", "too_big", "unavailable", "unknown", "account", "server", "nonce"])
def test_continue_refuses_before_dispatch(followup, monkeypatch, capsys, fault):
    """A refusal cannot even enter dispatch, which could create a hold, worktree or child."""
    from lu_machinery.dispatcher import session_continue

    home, main = followup.prepare(tokens=400_001 if fault == "too_big" else 400_000)
    monkeypatch.setattr(cli, "_dispatch", lambda *a: pytest.fail("admitted a refused continuation"))

    def account(*args):
        if fault == "unavailable":
            raise ValueError("unavailable")
        return home

    monkeypatch.setattr(session_continue, "account_home", account)
    if fault == "gone":
        main.unlink()
    elif fault == "active":
        followup.record["status"] = "running"
    elif fault == "unknown":
        main.write_text("{}\n")
    elif fault in ("account", "server"):
        followup.record["session"][fault] = "other"
    elif fault == "nonce":
        meta = Path(followup.record["session"]["place"]) / session_retention.META_FILENAME
        meta.write_text(json.dumps(dict(json.loads(meta.read_text()), run_nonce="b" * 32)))
    followup.path.write_text(json.dumps(followup.record))
    refusals = []
    assert cli.main(followup.command, refusal_out=refusals) == 2
    assert not capsys.readouterr().out
    expected = {"active": "continue_task_still_running", "too_big": "continue_context_above_400000",
                "unavailable": "continue_account_unavailable", "unknown": "continue_context_unknown",
                "account": "continue_identity_mismatch"}
    assert refusals[-1].code == expected.get(fault, "continue_session_gone")


def test_projected_turn_can_only_continue_its_own_child(followup, monkeypatch):
    """The host authorizes the exact starter, derives the cap class, and never opens a peer path."""
    from lu_machinery.fleet_comms import peer_relay as relay

    followup.prepare()
    parent = {"task_id": "turn-1", "run_nonce": "f" * 32}
    request = dict(task=parent["task_id"], nonce=parent["run_nonce"], verb="turn-dispatch",
                   continue_task="audit", idempotency_key="send")
    for option in ("mode", "agent", "server", "owned_path"):
        with pytest.raises(relay.Refused):
            relay.parse_request(json.dumps({**request, option: "override"}))
    relay.parse_request(json.dumps(request))
    monkeypatch.setattr(relay, "_local_agy_turn", lambda *a: parent)
    with pytest.raises(relay.Refused, match="relay_child_not_owned"):
        relay._coordinator_turn_dispatch(None, request, "hello")
    followup.record.update(parent_task_id="turn-1", parent_run_nonce=parent["run_nonce"], pr=8)
    followup.path.write_text(json.dumps(followup.record))
    sent = []
    monkeypatch.setattr(relay, "_start_relayed_child", lambda *a, **k: sent.append((a, k)) or 0)
    assert relay._coordinator_turn_dispatch(None, request, "hello") == 0
    [(args, kwargs)] = sent
    assert kwargs["is_review"]
    parsed = cli.build_parser().parse_args(kwargs["argv_for"](args[4]))
    assert parsed.source == "audit" and parsed.message_text == "hello" and not parsed.message


@pytest.mark.usefixtures("configured_roots", "dispatch")
def test_continued_review_rechecks_family_and_binds_current_head(followup, monkeypatch):
    """A stale checkout or same-family author cannot reuse the previous review's admission."""
    from lu_machinery.dispatcher import admission, git, output_schema, session_continue
    from lu_machinery.review import record_cf_verdict as cf
    from tests.helpers import current_sol

    home, _ = followup.prepare("codex")
    monkeypatch.setattr(session_continue, "account_home", lambda *a: home)
    monkeypatch.setattr(admission, "codex_account", lambda a, label: {"codex_account": label})
    monkeypatch.setattr(cli, "child_env", lambda spec: {})
    monkeypatch.setattr(cf, "_pr", lambda *a: dict(headRefName="feature", headRefOid="a" * 40))
    monkeypatch.setattr(cf, "_run_json", lambda *a: dict(headRefOid="a" * 40, statusCheckRollup=[]))
    monkeypatch.setattr(cf, "_pr_files_and_tier", lambda *a: ([], "high"))
    source = followup.record
    source.update(model=current_sol(), review_profile="code", review_mode="cross_family", review_risk="high",
                  review_author_model=current_sol(), review_branch="feature", pr=42, require_review_verdict=True,
                  pinned_head="d" * 40, output_schema_sha256=output_schema.bind_review_schema(None, home)["output_schema_sha256"])
    followup.path.write_text(json.dumps(source))
    refusals = []
    assert cli.main(followup.command, refusal_out=refusals) == 2
    assert refusals[-1].code == store.RefusalReason.REVIEW_INDEPENDENCE.value
    source.update(review_author_model="claude-opus-5-5")
    followup.path.write_text(json.dumps(source))
    with monkeypatch.context() as change:
        change.setattr(cf, "_pr", lambda *a: dict(headRefName="feature", headRefOid="b" * 40))
        assert cli.main(followup.command, refusal_out=refusals) == 2
        assert refusals[-1].code == store.RefusalReason.REVIEW_HEAD_MISMATCH.value
    worker.start.assert_not_called()
    git.create_worktree.assert_not_called()
    assert cli.main(followup.command) == 0
    spec, new, *_ = worker.start.call_args.args
    assert (spec.agent, spec.model, spec.codex_account) == ("codex", current_sol(), "b-sub")
    assert new["continued_from"]["run_nonce"] == source["run_nonce"]
    assert new["review_branch"] == "feature" and new["pinned_head"] == "a" * 40
    assert new["require_review_verdict"] and new["review_author_model"] == source["review_author_model"]
    assert store.read("audit")["pinned_head"] == "d" * 40


def test_placed_claude_login_retry_does_not_reseed_the_same_checkout(followup, monkeypatch):
    """A queued v1 order must retain its deadlines across upgrades and retry without reseeding the transcript."""
    from lu_machinery.dispatcher import checks, ownership, session_continue

    home, original = followup.prepare("claude", "workspace-write")
    monkeypatch.setattr(session_continue, "account_home", lambda *a: home)
    parser = cli.build_parser()
    args = session_continue.request(parser, parser.parse_args(followup.command))
    tree = followup.root / "checkout"
    tree.mkdir()
    peer = followup.root / "peer"
    monkeypatch.setenv(ownership.TASK_ID_ENV, args.task_id)
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(peer))
    # Freeze the older sender's v1 layout, independent of the current packer. Both attempts use the same upload.
    request = dict(
        version=1, task_id=args.task_id, run_nonce="c" * 32, agent=args.agent, model=args.model, mode=args.mode, recipient=None,
        claude_account=args.claude_account, codex_account=None, effort=None, provider=None,
        hard_timeout=args.hard_timeout, silence_timeout=args.silence_timeout,
        initial_response_timeout=args.initial_response_timeout,
        options={"continuation": args.continuation, "placement_github_networks": "192.0.2.0/24"})
    blobs = {"spec": json.dumps(request).encode(), "prompt": b"question"}
    monkeypatch.setattr(checks, "check_model_admission", lambda *a: None)
    monkeypatch.setattr(worker, "_placed_write_start", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(worker, "_finish_placed_write", lambda *a: None)
    monkeypatch.setattr(worker.scratch, "start", lambda *a: None)

    class AtProvider(Exception):
        pass

    def before_launch(spec, **kwargs):
        assert worker.deadlines(spec.options) == (args.hard_timeout, args.silence_timeout, args.initial_response_timeout)
        [copy] = [p for p in home.rglob(original.name) if p != original]
        assert copy.read_bytes() == original.read_bytes()
        raise AtProvider(copy.stat().st_ino)

    monkeypatch.setattr(worker, "_build_invocation", before_launch)
    mask = os.umask(0o077)
    try:
        for attempt in (1, 2):
            out = peer / "launches" / str(attempt) / "out"
            out.mkdir(parents=True)
            with pytest.raises(AtProvider) as launch:
                worker.run_placed_provider(task_id=args.task_id, run_nonce="c" * 32, launch_number=attempt,
                                           worktree=tree, peer_state=peer, run_dir=out, blobs=blobs)
            if attempt == 1:
                inode = launch.value.args[0]
            else:
                assert launch.value.args[0] == inode
    finally:
        os.umask(mask)
