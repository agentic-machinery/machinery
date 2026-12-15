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
from lu_machinery.common.repo_root import machinery_path, machinery_root
from lu_machinery.hooks import session_start_gate as gate
from lu_machinery.orchestration import process_identity
from lu_machinery.orchestration import thread_handoff as th
from lu_machinery.session_canary import handoff_select
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_supervisor.remote import RemoteEpicClient, lease_digest
from tests.epics_monitor_stub import isolated_monitor_state as isolated_monitor_state
from tests.host_context.conftest import git
from tests.launcher_sandbox import launcher_environment
from tests.orchestration.test_thread_handoff import sample_snapshot

REPO = Path(__file__).resolve().parents[2]


def test_directed_cto_round_trip_binds_each_provider_and_rejects_receipt_drift(tmp_path, monkeypatch, capsys):
    """Defect classes: stale CTO transfers and recovery against the wrong checkout."""
    from lu_machinery import host_context
    from tests.host_context.conftest import build_host_layout

    layout = build_host_layout(tmp_path / "host")
    load = host_context.load_host_context
    monkeypatch.setattr(host_context, "load_host_context", lambda *, role="all", **kw: load(role=role, env=kw.get("env", layout.env)))
    gather_git = th.gather_git_state
    _rollover_fixture(monkeypatch)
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
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **_: {"lease": monitor} if key == stream else {})
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "epics")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)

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
        monitor.update({
            "state": "active", "lease_digest": lease_digest(lease_from_environment()),
            "expires_at": "2026-11-03T12:00:00Z", "stream_id": stream, "generation": generation,
        })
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

    def prepare(generation, source, target, predecessor):
        select(source, predecessor, generation)
        note.update(
            id=f"C-{generation}", created_utc="2026-11-02T20:22:30Z",
            statement=f"1. Reconcile C-201.\nHandoff token: keeper-{generation}\n"
            f"Predecessor thread: {predecessor}\nStream generation: {generation}\nDestination provider: {target}\n",
        )
        return invoke(
            "prepare", "--agent", f"{source}-epics", "--active-thread-id", predecessor,
            "--cto-target", target, "--cto-note", note["id"],
        )

    def packet_args_for(prepared):
        return ("--agent", prepared["agent"], "--lineage-id", prepared["lineage_id"],
                "--rollover-id", prepared["rollover_id"])

    paths = []
    for generation, source, target, predecessor, successor in (
        (1, "claude", "codex", "claude-first", "codex-next"),
        (2, "codex", "claude", "codex-next", "claude-return"),
    ):
        prepared = prepare(generation, source, target, predecessor)
        packet = tmp_path / prepared["state_file"]
        paths.append(packet)
        pending = packet.read_bytes()
        assert detect(source, rc=2)["error_code"] == "CTO_ROLLOVER_WRONG_DESTINATION"
        receipt = detect(target)["cto_receipt"]
        assert detect(target, "--current-thread-id", successor, rc=2)["error_code"] == "CTO_ROLLOVER_RECEIPT_MISMATCH"
        monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, receipt)
        start = SimpleNamespace(
            detect=True, repo_root=str(tmp_path), agent=f"{target}-epics",
            session_id=successor, stream=stream, cto_target=target, task_family="",
        )
        assert gate.phase_rollover_detect(start)["detect_status"] == "directed"
        select(target, successor, generation + 1)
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
    assert paths[0] != paths[1]
    assert [th.load_state(path)["replacement"]["status"] for path in paths] == ["started", "started"]

    for generation, source, target in ((4, "claude", "codex"), (6, "codex", "claude")):
        predecessor, successor = f"{source}-before-cancel", f"{source}-after-cancel"
        prepared = prepare(generation, source, target, predecessor)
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

        detected = detect(source)
        assert detected["rollover_id"] == prepared["rollover_id"]
        assert detected["cto_receipt"] != old_receipt
        monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, detected["cto_receipt"])
        select(source, successor, generation + 1)
        start = gate.phase_rollover_detect(SimpleNamespace(
            detect=True, repo_root=str(tmp_path), agent=f"{source}-epics",
            session_id=successor, stream=stream, cto_target=source, task_family="",
        ))
        assert start["detect_status"] == "directed"
        assert "bootstrap-replacement" in start["context"] and "confirm-replacement" in start["context"]
        assert invoke("bootstrap-replacement", *packet_args, "-t", successor, "-e", "SessionStart")["status"] == "resumed"
        assert invoke("confirm-replacement", *packet_args)["status"] == "started"
        final = th.load_state(packet)["replacement"]
        assert final["thread_id"] == successor and final["cto_cancellation"] == cancelled["receipt"]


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


@pytest.fixture
def cto_predecessor(tmp_path, monkeypatch, capsys, isolated_monitor_state):
    """Run a real watcher and launcher with a disposable Fleet, Monitor, checkout and idle TTY.

    Directed launches use the real supervisor and a disposable scope manager.
    """
    import contextlib
    import hashlib
    import pty
    import shutil
    import signal

    from lu_machinery.fleet_comms.authority import AuthorityService
    from lu_machinery.host_context import load_host_context
    from lu_machinery.session_streams.db import SessionStreamDatabase
    from lu_machinery.session_streams.store import SessionStreamStore
    from tests.epics_monitor_stub import epics_monitor_stub
    from tests.host_context.conftest import build_host_layout
    from tests.wait_helpers import wait_for_line

    def invoke(*args):
        rc = th.main(list(args))
        output = capsys.readouterr()
        assert rc == 0, output
        return json.loads(output.out)

    layout = build_host_layout(tmp_path)
    from lu_machinery import host_context

    load = host_context.load_host_context
    monkeypatch.setattr(host_context, "load_host_context", lambda *, role="all", **kw: load(role=role, env=kw.get("env", layout.env)))
    # Fleet writes require a physical install. Replace the fixture's source link
    # inside its disposable runtime only, preserving the release identity check.
    package, = (layout.python.parents[1] / "lib").glob("python*/site-packages/lu_machinery")
    assert package.is_symlink() and package.resolve() == machinery_root().resolve()
    package.unlink()
    shutil.copytree(machinery_root(), package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    root = Path(layout.data["state_root"])
    primary = Path(layout.data["repos"]["machinery"])
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "primary")
    stream = th.cto_rollover_stream()
    thread = "01234567-1234-1234-1234-123456789abc"
    capsule = root / ".agent/session-capsules" / stream.replace(":", "-") / "session.json"
    capsule.parent.mkdir(mode=0o700, parents=True)
    note = root / "note"
    cli = root / "driver-state"
    cli.write_text(
        "#!/bin/sh\ncase $1 in\n"
        f"list) echo '['; cat {shlex.quote(str(note))}; echo ']' ;;\n"
        f"show) cat {shlex.quote(str(note))} ;;\n*) exit 2 ;;\nesac\n"
    )
    cli.chmod(0o700)
    sessions = SessionStreamStore(SessionStreamDatabase(root / "streams.sqlite3"))
    with contextlib.ExitStack() as stack:
        base = stack.enter_context(epics_monitor_stub(sessions))
        layout.data["monitor_url"] = base
        remote = RemoteEpicClient(base=base)
        fleet = root / "batch_state" / "fleet-comms" / "v1"
        service = stack.enter_context(AuthorityService(root=fleet))
        master, slave = pty.openpty()
        stack.callback(os.close, master)
        stack.callback(os.close, slave)

        def start(source, target, *, verifier=None):
            from tests.lib.test_launcher_driver_scope import directed_scope_fixture

            directed = verifier is None
            slot, harness = th.CTO_ROLLOVER_SLOTS[source]
            if verifier is not None:
                assert verifier.resolve().is_relative_to(tmp_path.resolve())
                layout.data["private_tools"]["cto-handoff-verify"] = {
                    "path": str(verifier), "sha256": hashlib.sha256(verifier.read_bytes()).hexdigest(),
                }
            layout.write()
            note.write_text(json.dumps(dict(
                id="C-123", created_utc="2026-11-02T20:22:30Z", lane="cto", kind="handoff_note", status="active",
                statement=f"Handoff token: keeper-123\nPredecessor thread: {thread}\nStream generation: 1\n"
                f"Destination provider: {target}\n",
            )))
            env = launcher_environment(
                layout.env, tmp_path=tmp_path, LU_PYTHON=str(layout.python), LU_STATE_ROOT=str(root),
                LU_PRIMARY_REPO_ROOT=str(primary), LU_PRODUCT_ROOT=layout.data["repos"]["public"],
                FLEET_COMMS_ROOT=str(fleet), LU_DRIVER_STATE_CLI=str(cli), LU_MONITOR_LOOPBACK=base,
                DELEGATE_MONITOR_API=base, LU_MONITOR_HOST_ID="fixture-host",
                SESSION_EPIC="epics", SESSION_SEAT="cto", LC_SESSION_ROOT=str(primary),
                LEARN_UKRAINIAN_SESSION_ID=thread, SESSION_HANDOFF_AGENT=slot,
                SESSION_SUPERVISOR_CAPSULE_PATH=str(capsule), SESSION_STREAM_ID=stream,
                SESSION_STREAM_SESSION_ID="fixture", SESSION_STREAM_LEASE_ID="lease-1",
                SESSION_STREAM_GENERATION="1", SESSION_STREAM_FENCING_TOKEN="1", SESSION_STREAM_AGENT=source,
                SESSION_STREAM_HARNESS=harness, SESSION_STREAM_INSTANCE_ID="instance-1",
                SESSION_STREAM_TASK_ID=f"launcher-{source}-cto",
            )
            for name in ("LU_TASKS_DIR", "LU_GITHUB_CACHE_DIR"):
                del env[name]
            if source == "codex":
                env["CODEX_SESSION"] = "1"
            load_host_context(env=env)
            monkeypatch.setattr(th, "gather_snapshot", lambda root, _url: {**sample_snapshot(root), "git": th.gather_git_state(root)})
            monkeypatch.setattr(th, "primary_root", lambda: primary)
            monkeypatch.setattr(th, "shared_state_root", lambda: root)
            for name in ("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER"):
                monkeypatch.delenv(name, raising=False)
            for name, value in env.items():
                if name.startswith("SESSION_") or name in {
                    "LC_SESSION_ROOT", "LU_MONITOR_LOOPBACK", "LU_DRIVER_STATE_CLI", "LU_MONITOR_HOST_ID",
                    "CODEX_SESSION", "LU_STATE_ROOT", "LEARN_UKRAINIAN_SESSION_ID",
                }:
                    monkeypatch.setenv(name, value)
            child = root / "provider.py"
            child.write_text(
                "import os, signal, sys\nfrom pathlib import Path\n"
                "assert sys.stdin.isatty()\n"
                "def stopped(*_):\n    Path('stopped').touch()\n    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, stopped)\n"
                "Path('child').write_text(str(os.getpid()) + '\\n')\nsignal.pause()\n"
            )
            script = f"""
set -euo pipefail
source {shlex.quote(str(package / "lib/launcher_core.sh"))}
source {shlex.quote(str(package / "lib/session_supervisor.sh"))}
LC_ROOT=$PWD LC_MODE=driver LC_DRY_RUN=0 LC_PROVIDER={source} LC_CODEX_CTO={int(source == "codex")} LC_DRIVER_LEASE_CLAIMED=1
LC_DRIVER_ORIGINAL_ARGS=(--here)
export SESSION_STREAM_PROCESS_ID=$$
launcher_exec_command "$1" "$2"
"""
            command = ["bash", "-c", script, f"start-{source}-cto.sh", sys.executable, str(child)]
            if directed:
                command = directed_scope_fixture(tmp_path, package, layout, root, source, target, env, cli)
                # prepare and ready run in this source process. Share the fixture
                # store it already opened. Only the installed subprocesses may
                # open the plane under the simulated host's state root.
                monkeypatch.setattr("lu_machinery.fleet_comms.authority.AuthorityService",
                                    lambda: AuthorityService(store=service.store))
                child.write_text(child.read_text().replace("import os,", "import time, os,").replace(
                    "Path('stopped').touch()", "Path('stopped').write_text(str(time.time_ns()))",
                ))
            proc = subprocess.Popen(
                command,
                cwd=root, env=env, stdin=slave, start_new_session=True,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )

            def cleanup():
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=5)

            stack.callback(cleanup)
            def check_launcher():
                assert proc.poll() is None, proc.communicate(timeout=5)
                return False

            launcher = int(wait_for_line(root / "launcher", timeout=10, stop_if=check_launcher)) if directed else proc.pid
            env["SESSION_STREAM_PROCESS_ID"] = str(launcher)
            monkeypatch.setenv("SESSION_STREAM_PROCESS_ID", str(launcher))
            capsule.write_text(json.dumps(dict(
                launcher=f"start-{source}-cto.sh", session_id="fixture", lease_id="lease-1",
                process_id=launcher, native_session_id=thread,
            )))
            expected = lease_from_environment()
            lease, _ = remote.claim(stream_id=stream, holder=expected.holder, lineage_id="fixture",
                                    session_id=expected.session_id, lease_id=expected.lease_id)
            assert lease_digest(lease) == lease_digest(expected)
            th.write_json_atomic(root / th.default_thread_lease_path(slot), {
                "state": "held", "owner_thread_id": thread, "agent": slot, "generation": 1,
            })
            if directed:
                from lu_machinery.fleet_comms import authority

                # Requests precede the final note. The authority stores whole seconds.
                with monkeypatch.context() as earlier:
                    earlier.setattr(authority, "_utc_now", lambda: th.utc_now() - timedelta(seconds=2))
                    req = th.publish_cto_request(service, predecessor=thread, destination=target,
                                                 generation=1, reason="explicit")
                record = json.loads(note.read_text())
                record["created_utc"] = th.utc_now().isoformat()
                record["statement"] = record["statement"].replace("Handoff token: keeper-123",
                                                                  f"Request id: {req['request_id']}")
                note.write_text(json.dumps(record))
            prepared = invoke("prepare", "--agent", slot, "--active-thread-id", thread,
                              "--cto-target", target, "--cto-note", "C-123")
            receipt = prepared["cto_receipt"] if directed else invoke(
                "detect", "--agent", f"{target}-epics", "--stream", stream, "--cto-target", target,
            )["cto_receipt"]
            ready = ["ready-cto", "--agent", slot, "--lineage-id", prepared["lineage_id"],
                     "--rollover-id", prepared["rollover_id"], "--generation", str(prepared["generation"]),
                     "--cto-receipt", receipt, "--request-id", req["request_id"]] if directed else []
            pid = int(wait_for_line(root / "child", timeout=10, stop_if=check_launcher))
            assert proc.poll() is None, proc.communicate(timeout=5)
            return SimpleNamespace(
                proc=proc, provider_pid=pid, tty=master, root=root, service=service, lease=lease, remote=remote, env=env,
                prepared=prepared, receipt=receipt, invoke=invoke, capsule=capsule, thread=thread, note=note, ready=ready,
            )

        yield start


@pytest.mark.parametrize("source,target", [("codex", "claude"), ("claude", "codex")])
def test_invalid_directed_receipt_cannot_stop_an_attached_provider(cto_predecessor, source, target, tmp_path):
    """A malformed request must leave the exact predecessor live and ordinary mail untouched."""
    from tests.wait_helpers import wait_until

    verifier = tmp_path / "must-not-run"
    verifier.write_text("#!/bin/sh\ntouch " + shlex.quote(str(tmp_path / "queried")) + "\nexit 1\n")
    verifier.chmod(0o700)
    case = cto_predecessor(source, target, verifier=verifier)
    stream = case.lease.stream_id
    service = case.service
    inbox, = service.publish_message(
        sender="fixture", recipients=("claude-cto",), body="HANDOFF-DONE keeper-123",
        correlation_id="ordinary", idempotency_key="ordinary",
    ).delivery_ids
    pending = service.get_delivery(inbox)
    event = dict(
        sender="cto-keeper", recipient=f"supervisor:{stream}", correlation_id="fixture", idempotency_key="fixture",
        body=json.dumps(dict(schema="supervisory-wake.v1", action="cto-handoff", generation=1,
                             stream_id=stream, cto_receipt=case.receipt[:-1])),
    )
    did, = service.enqueue_supervisory_request(**event).delivery_ids
    assert service.enqueue_supervisory_request(**event).delivery_ids == (did,)

    def refused():
        assert case.proc.poll() is None, case.proc.communicate(timeout=5)
        return service.supervisory_delivery_status(did) == "refused"

    wait_until(refused, timeout=30, message="malformed receipt refusal")
    assert not (tmp_path / "queried").exists()
    assert service.get_delivery(inbox) == pending
    current = case.remote.stream(stream)["lease"]
    assert current["state"] == "active" and current["lease_digest"] == lease_digest(case.lease)
    assert not (case.root / "stopped").exists()
    assert th.load_state(case.root / case.prepared["state_file"])["replacement"]["status"] == "pending_start"


@pytest.mark.parametrize("source,target", [
    ("codex", "claude"), ("claude", "codex"), ("codex", "codex"), ("claude", "claude"),
])
def test_directed_exit_reaps_without_generic_replay(cto_predecessor, source, target, tmp_path, monkeypatch, capsys):
    """No pane reads, lock gap, leaked route, premature ack, duplicate or wrong-generation launch."""
    import signal
    import time
    from itertools import pairwise

    from tests.wait_helpers import wait_for_line, wait_until

    case = cto_predecessor(source, target)
    unit = (tmp_path / "cgroup").read_text().strip().split("/")[-1]
    assert unit.startswith(f"lu-driver-{source}-epics-")
    # The disposable manager controls this fixture's cgroup projection.
    monkeypatch.setattr("lu_machinery.fleet_comms.authority._SELF_CGROUP", tmp_path / "cgroup")
    committed = []
    publish = type(case.service)._publish_cto_ready

    def timed_publish(service, ready):
        result = publish(service, ready)
        committed.append(time.time_ns())
        return result

    # The durable transaction is the starting line, independent of how
    # long it took the caller to validate/prep the publication.
    monkeypatch.setattr(type(case.service), "_publish_cto_ready", timed_publish)
    before_command = time.time_ns()
    did = case.invoke(*case.ready)["delivery_id"]
    started, = committed
    assert case.invoke(*case.ready)["delivery_id"] == did

    def acknowledged():
        assert case.proc.poll() is None, case.proc.communicate(timeout=5)
        return case.service.get_delivery(did).state == "acknowledged"

    try:
        wait_until(acknowledged, timeout=30, message="live successor acknowledgment")
    except (TimeoutError, AssertionError):
        from lu_machinery.fleet_comms.authority import cto_transfer_projection

        print(cto_transfer_projection(case.service.store.connection, case.lease.stream_id))
        print((case.root / "times").read_text())
        if case.proc.poll() is None:
            os.killpg(case.proc.pid, signal.SIGKILL)
            print(case.proc.communicate(timeout=5))
        raise
    pid = int(wait_for_line(case.root / "successor", timeout=10))
    assert case.service.supervisory_delivery_status(did) == "acted_on"
    lease = case.remote.stream(case.lease.stream_id)["lease"]
    assert (lease["state"], lease["generation"], lease["holder"]["agent"]) == ("active", 2, target)
    times = [line.split() for line in (case.root / "times").read_text().splitlines()]
    assert [row[0] for row in times] == ["scope", "admission", "collected", "scope", "claim", "working"]
    assert times[0][2] == times[2][2] == unit
    assert times[3][2].startswith(f"lu-driver-{target}-epics-") and times[3][2] != unit
    assert times[1][2] == times[5][2] == target and times[4][2] == "2"
    assert not (case.root / "forbidden").exists()
    term = int((case.root / "stopped").read_text())
    stamps = [started, int(times[1][1]), term, *(int(row[1]) for row in times[2:])]
    with capsys.disabled():
        print("CTO_TIMES_MS", source, target, [round((b - a) / 1e6, 2) for a, b in pairwise(stamps)],
              "publication", round((started - before_command) / 1e6, 2))
    assert sorted(stamps) == stamps and (term - started) < 5_000_000_000
    os.kill(pid, signal.SIGTERM)
    case.proc.communicate(timeout=10)
    assert case.remote.stream(case.lease.stream_id)["lease"]["state"] == "released"


def test_delayed_acceptance_cannot_outlive_the_handoff_note(ready_packet):
    """Changing the note during transport must leave the predecessor and every attempt intact."""
    case = ready_packet
    did = case.invoke(*case.ready)["delivery_id"]

    def changed(*_):
        assert case.service.get_delivery(did).attempt_count == 0
        case.note["statement"] += "Changed during transport\\n"
        return True

    assert case.consume(preflight=changed) is None
    assert case.service.get_delivery(did).attempt_count == 0
    assert not case.service.cto_consumed(did)
    assert case.monitor["state"] == "active"


@pytest.fixture
def ready_packet(tmp_path, monkeypatch, capsys):
    """Use actual packet locks, a proven Claude owner, a Fleet store and a controlled Monitor clock."""
    from lu_machinery.ai_agent_bridge import _inbox_watch as watch
    from lu_machinery.fleet_comms import authority, cli
    from tests.orchestration.test_thread_handoff import _v2_lease

    gather_git = th.gather_git_state
    _rollover_fixture(monkeypatch)
    primary = tmp_path / "primary"
    primary.mkdir()
    git(primary, "init", "--template=")
    git(primary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "source")
    stream = th.cto_rollover_stream()
    monitor, note = {}, {}
    monkeypatch.setattr(th, "primary_root", lambda: primary)
    monkeypatch.setattr(th, "shared_state_root", lambda: tmp_path)
    monkeypatch.setattr(th, "gather_git_state", gather_git)
    monkeypatch.setattr(th, "cto_protocol_enabled", lambda: True)
    scope = "lu-driver-claude-epics-05592eda-1b2c-4d3e-8f4a-5b6c7d8e9f01.scope"
    cgroup = tmp_path / "cgroup"
    cgroup.write_text(f"0::/fixture/lu.slice/lu-driver.slice/{scope}/tools\n")
    monkeypatch.setattr(authority, "_SELF_CGROUP", cgroup)
    monkeypatch.setattr(authority, "_utc_now", lambda: th.utc_now() - timedelta(minutes=1))
    monkeypatch.setattr(handoff_select, "read_newest_handoff_note", lambda lane: note if lane == "cto" else None)
    monkeypatch.setattr(RemoteEpicClient, "stream", lambda self, key, **kw: {"lease": monitor} if key == stream else {})
    monkeypatch.setattr(session_supervisor, "codex_cto_hook_identity", lambda payload, event: "claude-cto-successor")
    monkeypatch.setattr(th, "_default_machine_id", lambda: "machine-a")
    monkeypatch.setattr(th, "_derive_owner_liveness_fields", lambda pid: {
        "owner_pid": 4242, "owner_pid_started_at": 1000.0, "owner_machine_id": "machine-a",
    })
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "epics")
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)

    def select(provider, thread, generation, session_id):
        slot, harness = th.CTO_ROLLOVER_SLOTS[provider]
        for name, value in {
            "ID": stream, "SESSION_ID": session_id, "LEASE_ID": f"lease-{generation}",
            "GENERATION": str(generation), "FENCING_TOKEN": str(generation), "AGENT": provider,
            "INSTANCE_ID": f"instance-{generation}", "HARNESS": harness,
            "TASK_ID": f"launcher-{provider}-cto", "PROCESS_ID": "42",
        }.items():
            monkeypatch.setenv(f"SESSION_STREAM_{name}", value)
        monkeypatch.setenv("LEARN_UKRAINIAN_SESSION_ID", thread)
        monkeypatch.setenv("SESSION_HANDOFF_AGENT", slot)
        lease = lease_from_environment()
        monitor.update(stream_id=stream, generation=generation, lease_digest=lease_digest(lease),
                       expires_at="2026-11-03T12:00:00Z", state="active", session_state="open",
                       holder=dict(agent=provider, harness=harness))
        th.write_json_atomic(tmp_path / th.default_thread_lease_path(slot), {
            **_v2_lease(owner_thread_id=thread, generation=3, agent=slot), "state": "held",
        })
        return lease

    def invoke(*args, rc=0):
        result = cli.main(list(args)) if args[0] == "deliveries" else th.main(list(args))
        output = capsys.readouterr()
        assert result == rc, output
        return json.loads(output.out)

    source = select("claude", "before", 7, "predecessor")
    request = invoke("deliveries", "cto-request", "--generation", "7", "--predecessor", "before",
                     "--destination", "codex", "--reason", "explicit")
    note.update(id="C-77", created_utc="2026-11-02T20:22:30Z",
                statement=f"Request id: {request['request_id']}\nPredecessor thread: before\n"
                          "Stream generation: 7\nDestination provider: codex\n")
    prepared = invoke("prepare", "--agent", "claude-epics", "--active-thread-id", "before",
                      "--cto-target", "codex", "--cto-note", "C-77")
    held = th.load_state(tmp_path / th.default_thread_lease_path("claude-epics"))
    assert held["state"] == "held" and th._same_owner_identity_confirmed(held, 42, require_proof=True)
    identity = ["--agent", prepared["agent"], "--lineage-id", prepared["lineage_id"],
                "--rollover-id", prepared["rollover_id"]]
    selectors = [*identity, "--generation", str(prepared["generation"])]
    receipt = prepared["cto_receipt"]
    ready = ["ready-cto", *selectors, "--request-id", request["request_id"], "--cto-receipt", receipt]
    event = watch.SupervisoryRequest("", stream, "cto-handoff", 7, receipt)
    supervisor = SimpleNamespace(remote=RemoteEpicClient(), build_capsule=lambda **kw: None)

    def consume(lease=source, preflight=lambda destination, fingerprint: (destination, fingerprint) == ("codex", receipt),
                restart_preflight=None):
        return watch.consume_supervisory_event(service, supervisor, lease, directed_preflight=preflight,
                                                restart_preflight=restart_preflight)

    with authority.AuthorityService() as service:
        yield SimpleNamespace(
            invoke=invoke, service=service, ready=ready, receipt=receipt, cancel=["cancel-cto", *selectors],
            path=tmp_path / prepared["state_file"], monitor=monitor, source=source, note=note, stream=stream,
            select=select, consume=consume, event=event, remote=supervisor.remote, cgroup=cgroup, scope=scope,
            advance=["advance-cto", *identity, "--thread-id", "successor"],
            detect=["detect", "--agent", "codex-epics", "--cto-target", "codex", "--stream", stream],
        )


def test_ready_binds_only_the_publishing_seats_own_driver_scope(ready_packet, monkeypatch):
    """A missing, ambiguous or foreign process scope cannot be supplied by the environment or a retry."""
    c = ready_packet
    valid = c.cgroup.read_text()
    monkeypatch.setenv("LU_DRIVER_SCOPE_UNIT", c.scope)
    c.cgroup.unlink()
    assert c.invoke(*c.ready, rc=2)["error_code"] == "CTO_ROLLOVER_SCOPE_UNVERIFIED"
    for bad in ("", "0::/\n", valid * 2, valid.replace("/tools", "/extra.scope"),
                valid.replace("lu-driver.slice", "other.slice"), valid.replace("claude", "codex"),
                valid.replace("epics", "devops"), valid.replace("05592eda", "fake")):
        c.cgroup.write_text(bad)
        assert c.invoke(*c.ready, rc=2)["error_code"] == "CTO_ROLLOVER_SCOPE_UNVERIFIED"
    assert c.invoke("deliveries", "cto-transfer")["transfer"] is None
    c.cgroup.write_text(valid)
    monkeypatch.setenv("LU_DRIVER_SCOPE_UNIT", "wrong.scope")
    did = c.invoke(*c.ready)["delivery_id"]
    c.cgroup.write_text(valid.replace("05592eda", "ffffffff"))
    assert c.invoke(*c.ready, rc=2)["error_code"] == "CTO_ROLLOVER_SCOPE_UNVERIFIED"
    c.cgroup.unlink()
    view = c.invoke("deliveries", "cto-transfer", "--cto-receipt", c.receipt)["transfer"]
    assert view["source_scope_unit"] == c.scope and view["delivery_id"] == did
    assert c.consume().delivery_id == did


@pytest.mark.parametrize("scenario", ["interrupted", "concurrent", "cancel-prepared"])
def test_ready_retry_and_cancel_are_serialized(ready_packet, monkeypatch, capsys, scenario):
    """Lost commit replies and interrupted cancellation must converge on one original delivery."""
    from concurrent.futures import ThreadPoolExecutor

    from lu_machinery.fleet_comms.authority import AuthorityService

    c = ready_packet
    if scenario == "cancel-prepared":
        assert c.invoke(*c.cancel)["status"] == "cancelled"
        c.invoke(*c.ready, rc=2)
        assert c.invoke("deliveries", "cto-transfer")["transfer"] is None
        return
    original = AuthorityService._publish_cto_ready

    def lost_reply(service, ready):
        original(service, ready)
        raise OSError("lost response")

    if scenario == "concurrent":
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(th.main, (c.ready, c.ready))) == [0, 0]
        capsys.readouterr()
    else:
        with monkeypatch.context() as patch:
            patch.setattr(AuthorityService, "_publish_cto_ready", lost_reply)
            c.invoke(*c.ready, rc=2)
    projected = c.invoke("deliveries", "cto-transfer")["transfer"]
    assert c.invoke(*c.ready)["delivery_id"] == projected["delivery_id"]
    assert c.invoke(*c.ready)["delivery_id"] == projected["delivery_id"]
    assert len(c.service.store.connection.execute(
        "SELECT * FROM comms_messages WHERE kind='supervisory-request'"
    ).fetchall()) == 1
    write = th.write_json_atomic

    def interrupted(path, state):
        write(path, state)
        raise OSError("lost packet response")

    with monkeypatch.context() as patch:
        patch.setattr(th, "write_json_atomic", interrupted)
        c.invoke(*c.cancel, rc=2)
    source_detect = ["detect", "--agent", "claude-epics", "--cto-target", "claude", "--stream", c.stream]
    assert c.invoke(*source_detect, rc=2)["error_code"] == "CTO_ROLLOVER_CANCELLATION_INCOMPLETE"
    assert c.consume() is None
    assert not c.service.cto_consumed(projected["delivery_id"])
    cancelled = c.invoke(*c.cancel)
    assert cancelled == c.invoke(*c.cancel)
    assert c.invoke(*source_detect)["cto_cancelled"] is True
    assert c.invoke("deliveries", "cto-transfer")["transfer"] is None
    assert c.service.get_delivery(projected["delivery_id"]).state == "failed"
    c.invoke(*c.ready, rc=2)


@pytest.mark.parametrize("change", ["request", "duplicate", "token", "digest", "lease", "destination",
                                     "stale", "generation", "monitor-generation", "thread-lease", "identity", "capability"])
def test_ready_rejects_stale_request_note_lease_or_destination(ready_packet, change, monkeypatch):
    """Every component of the immutable binding is revalidated at publication."""
    c = ready_packet
    command = c.ready.copy()
    if change == "request":
        command.extend(["--request-id", "message_" + "e" * 32])
    elif change == "duplicate":
        c.note["statement"] += c.note["statement"]
    elif change == "token":
        c.note["statement"] += "Handoff token: keeper\n"
    elif change == "digest":
        c.note["statement"] += "change"
    elif change == "lease":
        c.monitor.update(lease_digest="e" * 64)
    elif change == "destination":
        packet = th.load_state(c.path)
        packet["replacement"]["cto_transfer"].update(target_slot="claude-epics", target_harness="claude-code")
        th.write_json_atomic(c.path, packet)
    elif change == "stale":
        monkeypatch.setattr(th, "utc_now", lambda: datetime(2026, 11, 12, tzinfo=UTC))
        c.monitor.update(expires_at="2026-11-13T00:00:00Z")
    elif change == "generation":
        command.extend(["--generation", "7"])
    elif change == "monitor-generation":
        c.monitor.update(generation=8)
    elif change == "thread-lease":
        th.write_json_atomic(th.shared_state_root() / th.default_thread_lease_path("claude-epics"),
                             dict(agent="claude-epics", owner_thread_id="before", generation=4, state="held"))
    elif change == "identity":
        monkeypatch.setenv("LEARN_UKRAINIAN_SESSION_ID", "other")
    else:
        monkeypatch.setattr(th, "cto_protocol_enabled", lambda: False)
    assert c.invoke(*command, rc=2)["error_code"].startswith("CTO_ROLLOVER_")
    assert c.invoke("deliveries", "cto-transfer")["transfer"] is None


@pytest.mark.parametrize("cancel_first", [True, False])
def test_cancel_before_consumption_races_acceptance_safely(ready_packet, cancel_first):
    """Cancel during preflight restores ordinary claims. Consumption wins the opposite race."""
    from lu_machinery.fleet_comms.authority import AuthorityStaleLeaseError

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    worker = "claude-cto-before"
    with pytest.raises(AuthorityStaleLeaseError):
        c.service.claim_next_delivery("claude-cto", worker)
    if cancel_first:
        def cancel_during_preflight(*_):
            assert c.invoke(*c.cancel)["status"] == "cancelled"
            return True

        assert c.consume(preflight=cancel_during_preflight) is None
        assert not c.service.cto_consumed(did)
        assert c.service.claim_next_delivery("claude-cto", worker).delivery.lease_owner == worker
    else:
        assert c.consume().delivery_id == did
        assert c.invoke(*c.cancel, rc=2)["error_code"] == "CTO_ROLLOVER_READY_IRREVOCABLE"
        with pytest.raises(AuthorityStaleLeaseError):
            c.service.claim_next_delivery("claude-cto", worker)


def test_natural_exit_requires_the_exact_released_and_closed_source(ready_packet):
    """A missing close, expired holder or different source may not stand in for predecessor consumption."""
    from lu_machinery.ai_agent_bridge import _inbox_watch as watch

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    command = ["deliveries", "cto-natural-exit", did, "--cto-receipt", c.receipt]
    for state, session in (("active", "open"), ("expired", "closed"), ("released", "rolling")):
        c.monitor.update(state=state, session_state=session)
        c.invoke(*command, rc=3)
    c.monitor.update(state="released", session_state="closed", lease_digest="e" * 64)
    c.invoke(*command, rc=3)
    c.monitor.update(lease_digest=lease_digest(c.source))
    assert watch.supervisory_launch_plan(c.service, c.remote, did, c.stream) is None
    assert c.invoke(*command)["status"] == "closed-source-verified"
    assert c.invoke(*command)["status"] == "closed-source-verified"
    projection = c.invoke("deliveries", "cto-transfer", "--cto-receipt", c.receipt)["transfer"]
    assert projection["natural_exit"] and projection["consumed"] and projection["fence_token"] == 1
    assert watch.supervisory_launch_plan(c.service, c.remote, did, c.stream).delivery_id == did
    assert not watch.wake_driver_once(c.service, c.remote, stream_id=c.stream, epic="epics", launcher=Path("unused"),
                                      run=lambda *a, **k: pytest.fail("generic restart"))
    assert c.invoke(*c.cancel, rc=2)["error_code"] == "CTO_ROLLOVER_READY_IRREVOCABLE"


def test_directed_generation_is_exact(ready_packet, monkeypatch):
    """G, G+2, another launcher session or the wrong provider cannot bind or confirm G+1."""
    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    event = c.consume()
    session = event.successor_session_id
    monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, c.receipt)
    for provider, generation, session_id in (("codex", 7, session), ("codex", 9, session),
                                             ("codex", 8, "wrong"), ("claude", 8, session)):
        wrong = c.select(provider, "successor", generation, session_id)
        c.invoke(*c.advance, rc=2)
        if generation == 8:
            assert c.consume(wrong) is None
            assert c.service.get_delivery(did).state == "running"
    c.select("codex", "successor", 8, session)
    assert c.invoke(*c.advance)["status"] == "resumed"
    c.select("codex", "successor", 9, session)
    c.invoke(*c.advance, "--confirm", rc=2)
    c.select("codex", "successor", 8, session)
    assert c.invoke(*c.advance, "--confirm")["status"] == "started"
    assert c.invoke(*c.cancel, rc=2)["error_code"] == "CTO_ROLLOVER_READY_IRREVOCABLE"
