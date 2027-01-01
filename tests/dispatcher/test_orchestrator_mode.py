"""Orchestrator dispatch mode: a CTO-started stream turn that writes no product change (DRIVERS-1122).

The tests own their data: a private task store, a Monitor (an in-process fake, or the production epics router over
a test-owned store on a loopback port) and the dispatcher sandbox's stub provider.
"""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.dispatcher import git, host_admission, ownership, store, worker
from lu_machinery.orchestration import dead_worker_state, dispatch_admission
from lu_machinery.orchestration.issue_stream_audit import load_registry as _load_stream_registry
from lu_machinery.session_supervisor import remote
from tests.dispatcher.conftest import await_file, run_git
from tests.epics_monitor_stub import isolated_monitor_state, public_lease  # noqa: F401
from tests.helpers.product_tree import configured_roots  # noqa: F401

_STREAMS = _load_stream_registry()
STREAM = f"epic:{_STREAMS['practice'][0]}"
OTHER_STREAM = f"epic:{_STREAMS['hramatka'][0]}"
STREAM_LANE = "practice"
TASK_ENV = ownership.TASK_ID_ENV


def _fake_driver_state_cli(tmp_path: Path, notes: dict[str, dict | None]) -> Path:
    """Write a test-owned fake ``lu-driver-state`` executable serving ``show -- <id>``."""
    db_file = tmp_path / "driver-state-notes.json"
    db_file.write_text(json.dumps(notes), encoding="utf-8")
    script = tmp_path / "fake-lu-driver-state"
    script.write_text(
        f"#!{sys.executable}\n"
        "from datetime import UTC, datetime\n"
        "import json, sys\n"
        f"notes = json.loads(open({str(db_file)!r}, encoding='utf-8').read())\n"
        "args = sys.argv[1:]\n"
        "if len(args) >= 2 and args[0] == 'show':\n"
        "    ref = args[-1]\n"
        "    item = notes.get(ref)\n"
        "    if item is None:\n"
        "        sys.stderr.write(f'not found: {ref}\\n')\n"
        "        raise SystemExit(2)\n"
        "    if isinstance(item, dict) and item.get('created_utc') == '__NOW__':\n"
        "        item = {**item, 'created_utc': datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S.%f+00:00')}\n"
        "    print(json.dumps(item))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _fresh_note(note_id: str, *, lane: str = STREAM_LANE, created_utc: str | None = None, **extra) -> dict:
    created = created_utc or "__NOW__"
    return {
        "id": note_id,
        "alias": None,
        "kind": "handoff_note",
        "lane": lane,
        "status": "open",
        "created_utc": created,
        "statement": "Verified milestone handoff.",
        **extra,
    }


_MISSING = object()
_DEAD_PID = 2**22 + 1  # above the default pid_max, so never a live process
_LAUNCHED = dict(pid=_DEAD_PID, process_start="boot:1", launch_mode="scope", launch_unit="lu-worker-prior",
                 provider_pgid=None)


def _lease(state="active", session_state="open", expires_in=600, **fields):
    """Monitor's projection of one lease on STREAM, as its stream route answers (envelope only as lease_digest)."""
    ttl = fields.get("ttl_seconds", 900)
    expires_dt = datetime.now(UTC) + timedelta(seconds=expires_in)
    heartbeat_dt = expires_dt - timedelta(seconds=ttl if type(ttl) is int else 900)
    expires = expires_dt.isoformat().replace("+00:00", "Z")
    heartbeat = heartbeat_dt.isoformat().replace("+00:00", "Z")
    envelope = {"stream_id": STREAM, "session_id": "session-1", "lease_id": "lease-1", "generation": 2,
                "fencing_token": 2, "state": state, "session_state": session_state, "heartbeat_at": heartbeat,
                "expires_at": expires, "ttl_seconds": 900, "version": 1, "age_seconds": 0,
                "holder": {"agent": "claude", "harness": "codex-cli", "instance_id": "legacy-1", "task_id": None,
                           "process_id": 4321, "holder_kind": "process", "host_id": None}}
    return {**public_lease(envelope), **fields}


@pytest.fixture
def cto_seat(monkeypatch):
    """The caller is the CTO seat: no dispatched-task or write-boundary marker in its environment."""
    for name in (TASK_ENV, "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def task_store(tmp_path, monkeypatch, configured_roots):  # noqa: F811
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    return tasks


def _orchestrator_record(task_id, **fields):
    record = dict(schema_version=2, task_id=task_id, agent="claude", mode="workspace-write", status="running",
                  run_nonce=f"nonce-{task_id}", pid=None, started_at=store.now(), owned_paths=[],
                  orchestrator={"stream": STREAM})
    record.update(fields)
    return record


def _write(record):
    store._write(store.record_path(record["task_id"]), record)


# --- entry ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        (["--mode", "orchestrator"], "--mode orchestrator and --stream go together"),
        (["--mode", "workspace-write", "--stream", STREAM], "--mode orchestrator and --stream go together"),
        (["--mode", "orchestrator", "--stream", "practice"], "canonical epic:<N> stream id"),
        (["--mode", "orchestrator", "--stream", "shared:practice"], "canonical epic:<N> stream id"),
        (["--mode", "orchestrator", "--stream", "epic:7\n"], "canonical epic:<N> stream id"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto-1"], "only the CTO seat"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--owned-path", "x.py"],
         "takes no --owned-path"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--branch", "codex/x"],
         "takes no --branch"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--pr", "0"], "takes no --pr"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--require-review-verdict"],
         "takes no --require-review-verdict"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--task-id", "turn-1.sandbox"],
         "ends like a dispatcher sidecar"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--task-id", "turn-review.next"],
         "Monitor-safe token"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--task-id", "turn-1.2.3.4"],
         "Monitor-safe token"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--task-id", "turn-vps"],
         "Monitor-safe token"),
        (["--mode", "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", "--research-role", "advisory"],
         "--research-role is driver"),
    ],
)
def test_entry_refuses_anything_but_the_cto_seat_on_a_canonical_stream(task_store, cto_seat, monkeypatch, capsys,
                                                                       flags, reason):
    """Defect class: a caller other than the CTO, or a non-canonical stream or product scope, enters the mode."""
    from lu_machinery.dispatcher import cli

    for target, name in ((git, "create_worktree"), (worker, "start"), (host_admission, "reserve")):
        monkeypatch.setattr(target, name, lambda *_a, _name=name, **_k: pytest.fail(f"{_name} ran before refusal"))
    task_id = [] if "--task-id" in flags else ["--task-id", "turn-1"]
    code = cli.main(["dispatch", "--agent", "claude", "--model", "claude-opus-5-5", *task_id,
                     "--prompt", "drive", *flags])
    assert code == 2
    assert reason in capsys.readouterr().err
    assert not store.read("turn-1", missing_ok=True)


@pytest.mark.parametrize(("marker", "value"), [(TASK_ENV, "some-worker"), (TASK_ENV, ""),
                                               ("LU_WRITE_BOUNDARY_BROKER", "/broker.sock"),
                                               ("LU_WRITE_BOUNDARY_BROKER", "")])
def test_entry_refuses_a_caller_inside_a_dispatched_task(task_store, cto_seat, monkeypatch, capsys, marker, value):
    """Defect class: a running task (a turn or a worker copying --initiator claude-cto) starts a turn."""
    from lu_machinery.dispatcher import cli

    monkeypatch.setenv(marker, value)
    monkeypatch.setattr(worker, "start", lambda *_a, **_k: pytest.fail("spawned"))
    assert cli.main(["dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--task-id", "turn-1",
                     "--prompt", "drive", "--mode", "orchestrator", "--stream", STREAM,
                     "--initiator", "claude-cto"]) == 2
    assert "only the CTO seat" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        (["--task-id", "worker-1"], "a turn's --task-id starts with 'turn-'"),  # T6: its tree would not read as a turn's
        (["--task-id", "turn-1", "--worktree", "/trees/elsewhere"], "takes no --worktree path"),  # T6
        (["--task-id", "turn-1", "--hard-timeout", "0"], "orchestrator_timeout_refused"),  # T5: 0 disables a deadline
        (["--task-id", "turn-1", "--hard-timeout", "86400"], "orchestrator_timeout_refused"),  # T5
    ],
)
def test_entry_refuses_a_turn_without_a_turn_id_its_own_tree_or_a_bounded_deadline(task_store, cto_seat, monkeypatch,
                                                                                   capsys, flags, reason):
    """Defect classes T5, T6: a turn starts under a task id or tree path that does not mark its tree as a turn's, or
    with a deadline that leaves its scope unbounded or its lease beyond Monitor's limit."""
    from lu_machinery.dispatcher import cli

    for target, name in ((git, "create_worktree"), (worker, "start"), (host_admission, "reserve")):
        monkeypatch.setattr(target, name, lambda *_a, _name=name, **_k: pytest.fail(f"{_name} ran before refusal"))
    assert cli.main(["dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--prompt", "drive", "--mode",
                     "orchestrator", "--stream", STREAM, "--initiator", "claude-cto", *flags]) == 2
    assert reason in capsys.readouterr().err


# --- admission -----------------------------------------------------------------------------------------------------


def test_admission_scan_leaves_a_dead_record_the_writer_refuses_and_reports_only_what_it_wrote(
    task_store, monkeypatch, capsys,
):
    """Defect classes: a dead task record already holding NaN makes every admission scan raise (#1440); the admission
    receipt reports a dead record as marked crashed when its heal was refused or declined and nothing was written;
    one such record ends ``dispatch list`` and hides every other record."""
    from lu_machinery.dispatcher import cli

    monkeypatch.setattr(dispatch_admission, "host_failures", lambda *_a: [])
    # A test-owned PID view: the initial namespace, where every worker pid in this store is dead, for the scan
    # and for the locked recheck alike, whatever namespace the test runner is in.
    initial = dead_worker_state.INITIAL_PID_NAMESPACE
    monkeypatch.setattr(dead_worker_state, "_pid_namespace", lambda process="self": initial)
    monkeypatch.setattr(dead_worker_state, "_proc_pid_namespace", lambda: initial)
    monkeypatch.setattr(dispatch_admission, "process_alive", lambda _pid: False)

    def dead_worker(task_id, **fields):
        record = _orchestrator_record(task_id, pid=4_194_305, **fields)  # above the kernel's pid_max
        del record["orchestrator"]
        return record

    path = store.record_path("worker-nan")
    launch = dict(model="m", effort="high", provider="claude", claude_account=None, process_start="boot:1",
                  worktree_path=str(task_store), worktree_base_sha=None, prompt_file=str(task_store / "prompt"),
                  result_file=str(task_store / "result"))  # what dispatch list's own heal reads
    nan_record = dead_worker("worker-nan", usage={"input_tokens": float("nan")}, **launch)
    path.write_text(json.dumps(nan_record))  # as stored pre-#1440
    before = path.read_bytes()
    _write(dead_worker("worker-raced"))
    _write(dead_worker("worker-dead"))
    real_mark = host_admission.mark_dead_worker_terminal

    def settled_first(record_path, state, **kwargs):  # its supervisor settles it between the scan and the heal
        if state["task_id"] == "worker-raced":
            _write({**state, "status": "done", "finished_at": store.now()})
        return real_mark(record_path, state, **kwargs)

    monkeypatch.setattr(host_admission, "mark_dead_worker_terminal", settled_first)
    decision = host_admission.evaluate("workspace-write", sweep=True)
    assert decision.admitted, decision.failures
    assert path.read_bytes() == before
    assert ('dead task record worker-nan.json not healed: TASK_RECORD_NON_FINITE: ["usage", "input_tokens"]'
            in capsys.readouterr().err)
    assert store.read("worker-raced")["status"] == "done"
    assert store.read("worker-dead")["status"] == "crashed"
    assert sorted(decision.dead_task_ids) == ["worker-dead", "worker-nan", "worker-raced"]
    assert decision.swept_task_ids == ("worker-dead",)
    assert decision.to_record()["swept_crashed"] == ["worker-dead"]
    assert "; 1 record(s) marked crashed: worker-dead;" in decision.summary()
    assert "; 2 record(s) dead pid, not counted: " in decision.summary()
    assert cli.main(["list", "--full"]) == 0  # list heals every record before it filters
    listed = capsys.readouterr()
    rows = {row["task_id"]: row for row in json.loads(listed.out, parse_constant=pytest.fail)}  # strict JSON
    assert {task_id: row["status"] for task_id, row in rows.items()} == {
        "worker-nan": "running", "worker-raced": "done", "worker-dead": "crashed"}
    assert rows["worker-nan"]["usage"] is None
    assert 'task record worker-nan not healed: TASK_RECORD_NON_FINITE: ["usage", "input_tokens"]' in listed.err
    assert path.read_bytes() == before


def test_a_turn_takes_no_write_slot_but_keeps_the_host_checks(task_store, monkeypatch):
    """Defect class: turns starve workers of write slots, or the slot exemption skips host admission."""
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "1")
    live = _orchestrator_record("turn-live", pid=os.getpid())
    live["process_start"] = worker._identity(os.getpid())
    _write(live)
    worker_decision = host_admission.evaluate("workspace-write", sweep=False)
    assert worker_decision.admitted, worker_decision.failures  # the live turn holds no slot
    assert worker_decision.live_task_ids == ()
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    assert not host_admission.evaluate("workspace-write", sweep=False).admitted
    assert host_admission.evaluate("workspace-write", sweep=False, orchestrator=True).admitted
    real_failures = dispatch_admission.host_failures
    monkeypatch.setattr(dispatch_admission, "host_failures", lambda *_a: ["MemAvailable below the floor"])
    refused = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    assert not refused.admitted and refused.failures == ("MemAvailable below the floor",)
    monkeypatch.setattr(dispatch_admission, "host_failures", real_failures)
    # A malformed orchestrator record is not exempt: it still counts as a writer.
    _write(_orchestrator_record("turn-bad", pid=os.getpid(), process_start=worker._identity(os.getpid()),
                                orchestrator={"stream": None}))
    assert host_admission.evaluate("workspace-write", sweep=False).live_task_ids == ("turn-bad",)
    # A turn's provider launch still paces its meter: cadence counts it, the slot counters do not.
    _write(_orchestrator_record("turn-cursor", agent="cursor", pid=os.getpid(),
                                process_start=worker._identity(os.getpid())))
    scan = dispatch_admission.scan_task_records(task_store, record_liveness=lambda _r: True, meter="grok+cursor",
                                                min_interval_s=60)
    assert (scan.live_on_meter, scan.last_meter_launch_age_s is not None) == (0, True)


# --- the stream lease: one Monitor claim per stream (DRIVERS-1122 PR 2) --------------------------------------------


def _monitor_store(tmp_path):
    from lu_machinery.session_streams.db import SessionStreamDatabase
    from lu_machinery.session_streams.store import SessionStreamStore

    return SessionStreamStore(SessionStreamDatabase(tmp_path / "monitor" / "epics.sqlite3"))


@pytest.fixture
def monitor(tmp_path, monkeypatch, request):
    """A loopback Monitor serving the production epics router over a test-owned store."""
    from tests.epics_monitor_stub import epics_monitor_stub

    request.getfixturevalue("isolated_monitor_state")

    (tmp_path / "monitor").mkdir()
    store_ = _monitor_store(tmp_path)
    with epics_monitor_stub(store_) as base:
        monkeypatch.setenv("LU_MONITOR_LOOPBACK", base)
        yield SimpleNamespace(base=base, store=store_, client=remote.RemoteEpicClient(base=base))


def _legacy(name="legacy"):
    from lu_machinery.session_streams.model import LeaseHolder

    return LeaseHolder("codex", "codex-cli", name, process_id=os.getpid())


def test_pinned_neon_turn_cannot_run_or_bill_as_the_other_account(
    sandbox, monitor, cto_seat, dispatch_slice_probe, tmp_path, monkeypatch, capsys,
):
    """A b turn must survive admission and record reload with b's meter and projected login, never a's."""
    from lu_machinery.agent_runtime import agy_accounts
    from lu_machinery.dispatcher import admission, cli, environment, placement, pool_selector
    from lu_machinery.dispatcher.providers import agy
    from tests.dispatcher.conftest import in_process_repo

    in_process_repo(sandbox, monkeypatch)
    monkeypatch.setenv(placement.SETTINGS_ENV, "")
    home = tmp_path / "home"
    other = home / "second"
    for label, root in (("a", home), ("b", other)):
        login = root.joinpath(*agy_accounts.LOGIN_PARTS)
        login.parent.mkdir(parents=True)
        root.chmod(0o700)
        login.write_text(f"fixture-{label}")
        login.chmod(0o600)
    binding = tmp_path / "accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(other)}}}))
    binding.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(agy_accounts.ACCOUNTS_FILE_ENV, str(binding))
    for key in agy_accounts.AMBIENT_AUTH_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {}})
    dispatch_slice_probe["ready"] = True
    # Keep the real reserve, lease, record and provider launcher. No supervisor or provider runs.
    monkeypatch.setattr(admission, "spawn_supervisor", lambda *_a, **_kw: (
        SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), {"launch_mode": "scope"}))
    stream = f"epic:{_STREAMS['curriculum-upgrade'][0]}"
    args = ["dispatch", "--agent", "agy", "--model", "gemini-4-neon-high", "--mode", "orchestrator",
            "--stream", stream, "--prompt", "drive", "--hard-timeout", "600", "--account-reason", "fixture"]
    assert cli.main([*args, "--agy-account", "b", "--initiator", "worker"]) == 2
    assert "only the CTO seat" in capsys.readouterr().err
    args += ["--initiator", "claude-cto"]
    lease, _ = _legacy_claim(monitor.client, stream)
    assert cli.main([*args, "--agy-account", "b", "--dry-run"]) == 3
    assert "orchestrator_stream_leased" in capsys.readouterr().err
    monitor.client.release(lease)
    assert cli.main([*args, "--agy-account", "a", "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (plan["agy_account"], plan["agy_pool"], plan["agy_home"]) == ("a", "agy:gemini", str(home))
    assert "--agy-account" not in plan["argv"]
    args += ["--agy-account", "b"]
    assert cli.main([*args, "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (plan["agy_account"], plan["agy_pool"], plan["agy_home"]) == ("b", "agy:gemini:b", str(other))
    assert plan["orchestrator"] == {"stream": stream}
    assert cli.main([*args, "--task-id", "turn-neon"]) == 0
    task, nonce = capsys.readouterr().out.splitlines()
    assert cli.main(["status", task, "--run-nonce", nonce]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["orchestrator"] == {"stream": stream} and record["mode"] == "workspace-write"
    assert record["session_handoff_agent"] == "gemini-core"
    assert record["research_role"] == "driver" and record["owned_paths"] == []
    assert record["turn_lease"]["lease"]["holder"]["instance_id"] == nonce
    assert record["account_choice"]["source"] == "explicit"
    assert record["account_choice"]["chosen"] == record["agy_account"] == "b"
    assert record["admission"]["meter"] == "agy:gemini:b"

    spec = worker._spec(store.read(task, nonce), {})
    launch = agy.build(spec, environment.child_env(spec))
    assert launch.argv[launch.argv.index("--agy-account") + 1] == "b"
    assert launch.env["LU_INBOX_WORKER"] == f"{task}-{nonce}"
    assert launch.env["SESSION_HANDOFF_AGENT"] == "gemini-core"
    assert launch.env["SESSION_EPIC"] == "curriculum-upgrade"
    Path(launch.env["LU_TASK_SCRATCH"]).mkdir()
    # Run a fixture probe in the actual AGY namespace. A copied login would have a different inode.
    probe = tmp_path / "agy"
    probe.write_text(
        "#!/bin/sh\nset -eu\n"
        'test -z "${LU_AGY_ACCOUNTS_FILE+x}"\n'
        'test ! -e "$HOME/second/.gemini"\n'
        'stat -c "%d:%i" "$HOME/.gemini/antigravity-cli/antigravity-oauth-token"\n'
    )
    probe.chmod(0o700)
    argv = [sys.executable, *launch.argv[1:]]
    command = argv.index("--") + 1
    assert argv[command] == "agy"
    argv[command] = str(probe)
    assert launch.env[TASK_ENV] == task
    result = subprocess.run(argv, cwd=spec.worktree, env=launch.env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    selected = other.joinpath(*agy_accounts.LOGIN_PARTS).stat()
    assert result.stdout.strip() == f"{selected.st_dev}:{selected.st_ino}"


def _legacy_claim(client, stream=STREAM, name="legacy", ttl=900):
    return client.claim(stream_id=stream, holder=_legacy(name), lineage_id=f"{name}-lineage", ttl_seconds=ttl,
                        session_id=f"{name}-session", lease_id=f"{name}-lease")


def _reserve(task_id, stream=STREAM, *, launch=None, nonce=None, ttl=3600, force_reason=None, agent="claude"):
    """Reserve ``stream`` for turn ``task_id`` as dispatch does, then hand the record on as to a supervisor."""
    decision = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    with host_admission.reserve(task_id, "workspace-write", decision, agent=agent, disk_guard=lambda: False,
                                force_reason=force_reason, orchestrator={"stream": stream},
                                run_nonce=nonce or uuid.uuid4().hex, turn_ttl_s=ttl, launch=launch) as hold:
        store.replace({**hold, "prompt_file": "/prompts/turn.md"}, store.record_path(task_id))
    return hold


# A dispatcher process that reserves a stream on "go", reports, and holds it until "done" (stdin).
_CONTENDER = """
import sys, uuid
from lu_machinery.dispatcher import host_admission
task_id, stream = sys.argv[1:3]
decision = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
print("ready", flush=True)
sys.stdin.readline()
try:
    with host_admission.reserve(task_id, "workspace-write", decision, agent="claude", disk_guard=lambda: False,
                                orchestrator={"stream": stream}, run_nonce=uuid.uuid4().hex, turn_ttl_s=3600,
                                launch={"started": False}):
        print("held", flush=True)
        sys.stdin.readline()
except host_admission.Refused as exc:
    print("refused", exc.code, exc, flush=True)
"""


def test_dispatch_processes_and_a_legacy_launcher_contending_for_one_stream_get_one_lease(task_store, monitor):
    """Defect class T1: two dispatcher processes both start a turn on one stream (check-then-act across processes), a
    legacy launcher claims beside a turn or a turn beside a legacy lease, or one stream's lease blocks another."""
    contenders = [(f"turn-{n}", STREAM) for n in range(4)] + [("turn-other", "epic:8")]
    procs = [subprocess.Popen([sys.executable, "-c", _CONTENDER, task_id, stream], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for task_id, stream in contenders]
    # Bounds every pipe read: a contender that hangs is killed, which ends its output.
    watchdog = threading.Timer(120, lambda: [proc.kill() for proc in procs])
    watchdog.start()
    try:
        for proc in procs:
            assert proc.stdout.readline() == "ready\n", proc.stderr.read()
        for proc in procs:  # every process has its admission decision; now they all claim at once
            proc.stdin.write("go\n")
            proc.stdin.flush()
        results = [proc.stdout.readline() for proc in procs]
        held = [task_id for (task_id, _stream), line in zip(contenders, results, strict=True) if line == "held\n"]
        assert len(held) == 2 and "turn-other" in held, results
        [winner] = [task_id for task_id in held if task_id != "turn-other"]
        refused = [line for line in results if line.startswith("refused")]
        assert len(refused) == 3
        assert all(line.startswith(f"refused 3 ❌ orchestrator_stream_leased: {STREAM} has an active lease")
                   for line in refused), refused
        assert monitor.client.stream(STREAM)["lease"]["holder"]["task_id"] == winner
        # A legacy launcher's claim is refused while the turn holds the stream, with the turn conflict's detail.
        with pytest.raises(remote.RemoteClaimConflictError, match="turn_lease_uncleared"):
            _legacy_claim(monitor.client)
    finally:
        for proc in procs:
            with contextlib.suppress(BrokenPipeError, ValueError):
                proc.stdin.write("done\n")
                proc.stdin.close()
            proc.wait(timeout=60)
        watchdog.cancel()
    # Each hold ended before any supervisor could start, so both leases were released exactly.
    assert {monitor.client.stream(stream)["lease"]["state"] for stream in (STREAM, "epic:8")} == {"released"}
    # The other order: a legacy lease holds the stream, and a turn is refused beside it.
    _legacy_claim(monitor.client)
    with pytest.raises(host_admission.Refused, match=f"orchestrator_stream_leased: {STREAM} has an active lease"):
        _reserve("turn-next", force_reason="operator says go")
    assert store.read("turn-next", missing_ok=True) is None  # refused before any hold


# The provider routes that may coordinate the KubeDojo stream, each with the launcher slot it maps to (#3110).
KUBE_DOJO_STREAM = f"epic:{_STREAMS['kube-dojo'][0]}"
_KUBE_DOJO_COORDINATORS = (
    ("claude", "claude-opus-5-5", "claude-kube-dojo"),
    ("codex", "gpt-6.2-sol", "codex-kube-dojo"),
    ("agy", "gemini-4-neon-high", "gemini-kube-dojo"),
)
_VIDEOS_COORDINATORS = (
    ("claude", "claude-opus-5-5", "claude-videos"),
    ("codex", "gpt-6.2-sol", "codex-videos"),
    ("agy", "gemini-4-neon-high", "gemini-videos"),
)
_T3_CODE_COORDINATORS = (
    ("claude", "claude-opus-5-5", "claude-t3-code"),
    ("codex", "gpt-6.2-sol", "codex-t3-code"),
    ("agy", "gemini-4-neon-high", "gemini-t3-code"),
)


@pytest.mark.parametrize(("agent", "model", "slot"), _T3_CODE_COORDINATORS)
def test_t3_code_orchestrator_dry_run_admits_registered_coordinator_and_successor(
    sandbox, monitor, cto_seat, dispatch_slice_probe, monkeypatch, capsys, agent, model, slot,
):
    """Detect missing t3-code coordinator registration or a slot without stream succession."""
    from lu_machinery.dispatcher import admission, cli, environment
    from lu_machinery.fleet import ignored_task_output
    from lu_machinery.session_streams.receipts import register_manifest_inventory
    from tests.dispatcher.conftest import in_process_repo

    in_process_repo(sandbox, monkeypatch)
    dispatch_slice_probe["ready"] = True
    monkeypatch.setattr(admission, "spawn_supervisor", lambda *_a, **_k: pytest.fail("a dry run spawned"))
    register_manifest_inventory(
        monitor.store, sandbox.repo, streams_yaml=Path("lu_machinery/config/issue_streams.yaml"), read_handoff_files=False,
    )
    stream, task_id = "epic:15125", f"turn-t3-code-{agent}"
    args = ["dispatch", "--agent", agent, "--model", model, "--mode", "orchestrator", "--stream", stream,
            "--prompt", "Drive the T3 Code stream", "--hard-timeout", "600", "--initiator", "claude-cto",
            "--task-id", task_id, "--dry-run"]
    # allow-hardcoded-epic: #4063 requires a dry run for this exact epic.
    assert cli.main(args) == 0, capsys.readouterr().err
    # allow-hardcoded-epic: check that admission preserves the requested epic from #4063.
    assert json.loads(capsys.readouterr().out)["orchestrator"] == {"stream": stream}
    assert store.read(task_id, missing_ok=True) is None
    identity = environment.orchestrator_identity(stream, agent=agent, model=model)
    assert (identity.session_epic, identity.slot) == ("t3-code", slot)
    # allow-hardcoded-epic: the successor must use the same lease as this dry run.
    assert ignored_task_output.succession_streams()[0].get(slot) == stream


@pytest.mark.parametrize(("agent", "model", "slot"), _VIDEOS_COORDINATORS)
def test_videos_orchestrator_dry_run_admits_registered_coordinator_and_successor(
    sandbox, monitor, cto_seat, dispatch_slice_probe, monkeypatch, capsys, agent, model, slot,
):
    """Detect missing films coordinator registration or a slot without stream succession."""
    from lu_machinery.dispatcher import admission, cli, environment
    from lu_machinery.fleet import ignored_task_output
    from lu_machinery.session_streams.receipts import register_manifest_inventory
    from tests.dispatcher.conftest import in_process_repo

    in_process_repo(sandbox, monkeypatch)
    dispatch_slice_probe["ready"] = True
    monkeypatch.setattr(admission, "spawn_supervisor", lambda *_a, **_k: pytest.fail("a dry run spawned"))
    register_manifest_inventory(
        monitor.store, sandbox.repo, streams_yaml=Path("lu_machinery/config/issue_streams.yaml"), read_handoff_files=False,
    )
    stream, task_id = "epic:14937", f"turn-videos-{agent}"
    args = ["dispatch", "--agent", agent, "--model", model, "--mode", "orchestrator", "--stream", stream,
            "--prompt", "Drive the films stream", "--hard-timeout", "600", "--initiator", "claude-cto",
            "--task-id", task_id, "--dry-run"]
    # allow-hardcoded-epic: #3907 requires a dry run for this exact epic.
    assert cli.main(args) == 0, capsys.readouterr().err
    # allow-hardcoded-epic: check that admission preserves the requested epic from #3907.
    assert json.loads(capsys.readouterr().out)["orchestrator"] == {"stream": stream}
    assert store.read(task_id, missing_ok=True) is None
    identity = environment.orchestrator_identity(stream, agent=agent, model=model)
    assert (identity.session_epic, identity.slot) == ("videos", slot)
    # allow-hardcoded-epic: the successor must use the same lease as this dry run.
    assert ignored_task_output.succession_streams()[0].get(slot) == stream


@pytest.mark.parametrize(("agent", "model", "slot"), _KUBE_DOJO_COORDINATORS)
def test_kube_dojo_dry_run_admits_each_routed_coordinator_provider_on_a_free_stream_only(
    sandbox, monitor, cto_seat, dispatch_slice_probe, monkeypatch, capsys, agent, model, slot,
):
    """Defect class (#3110): a provider the routing policy lets coordinate the KubeDojo stream has no registered
    slot there, so the CTO's turn on it is refused with orchestrator_slot_unregistered; or its dry run reports the
    stream free while the standing driver or another provider's coordinator turn holds it."""
    from lu_machinery.dispatcher import admission, cli
    from tests.dispatcher.conftest import in_process_repo

    in_process_repo(sandbox, monkeypatch)
    dispatch_slice_probe["ready"] = True
    monkeypatch.setattr(admission, "spawn_supervisor", lambda *_a, **_k: pytest.fail("a dry or refused run spawned"))
    args = ["dispatch", "--agent", agent, "--model", model, "--mode", "orchestrator", "--stream", KUBE_DOJO_STREAM,
            "--prompt", "drive", "--hard-timeout", "600", "--initiator", "claude-cto", "--task-id", f"turn-kd-{agent}"]
    leased = f"orchestrator_stream_leased: {KUBE_DOJO_STREAM} has an active lease"
    standing, _ = _legacy_claim(monitor.client, KUBE_DOJO_STREAM)
    assert cli.main([*args, "--dry-run"]) == 3
    assert leased in capsys.readouterr().err
    monitor.client.release(standing)
    assert cli.main([*args, "--dry-run"]) == 0, capsys.readouterr().err
    assert json.loads(capsys.readouterr().out)["orchestrator"] == {"stream": KUBE_DOJO_STREAM}
    other = next(name for name, _model, _slot in _KUBE_DOJO_COORDINATORS if name != agent)
    _reserve(f"turn-kd-live-{other}", KUBE_DOJO_STREAM, agent=other, launch={"started": True})
    for flags in (["--dry-run"], []):
        assert cli.main([*args, *flags]) == 3
        assert leased in capsys.readouterr().err
    assert store.read(f"turn-kd-{agent}", missing_ok=True) is None


@pytest.mark.parametrize(("holder", "model", "slot"), _KUBE_DOJO_COORDINATORS)
def test_kube_dojo_has_one_live_coordinator_whichever_provider_holds_the_stream(task_store, monitor, holder, model,
                                                                                slot):
    """Defect class (#3110): a provider's slot on the KubeDojo stream carries its own lease, so a second coordinator
    (another provider's turn, the same provider's, or a standing launcher driver) starts beside a live one."""
    from lu_machinery.dispatcher import environment

    identity = environment.orchestrator_identity(KUBE_DOJO_STREAM, agent=holder, model=model)
    assert (identity.slot, identity.session_epic) == (slot, "kube-dojo")
    leased = f"orchestrator_stream_leased: {KUBE_DOJO_STREAM} has an active lease"
    # The stream's standing launcher driver holds it: no provider's turn starts beside that driver.
    standing, _ = _legacy_claim(monitor.client, KUBE_DOJO_STREAM)
    assert host_admission.turn_lease_probe(KUBE_DOJO_STREAM).startswith(leased)
    with pytest.raises(host_admission.Refused, match=leased):
        _reserve(f"turn-kd-live-{holder}", KUBE_DOJO_STREAM, agent=holder, launch={"started": True})
    assert store.read(f"turn-kd-live-{holder}", missing_ok=True) is None
    monitor.client.release(standing)
    assert host_admission.turn_lease_probe(KUBE_DOJO_STREAM) is None  # free: a dry run would admit the turn
    # This provider's turn holds it: every provider's second turn and the standing driver are refused.
    held = _reserve(f"turn-kd-live-{holder}", KUBE_DOJO_STREAM, agent=holder, launch={"started": True})
    for second, _model, _slot in _KUBE_DOJO_COORDINATORS:
        with pytest.raises(host_admission.Refused, match=leased) as refusal:
            _reserve(f"turn-kd-second-{second}", KUBE_DOJO_STREAM, agent=second)
        assert refusal.value.code == 3
        assert store.read(f"turn-kd-second-{second}", missing_ok=True) is None
    assert host_admission.turn_lease_probe(KUBE_DOJO_STREAM).startswith(leased)
    with pytest.raises(remote.RemoteClaimConflictError, match="turn_lease_uncleared"):
        _legacy_claim(monitor.client, KUBE_DOJO_STREAM)
    lease = monitor.client.stream(KUBE_DOJO_STREAM)["lease"]
    assert (lease["state"], lease["holder"]["agent"], lease["holder"]["task_id"]) == ("active", holder, held["task_id"])
    # The lease is the stream's own: another stream still admits a turn.
    assert _reserve("turn-other-stream", OTHER_STREAM)["turn_lease"]["lease"]["stream_id"] == OTHER_STREAM


@pytest.mark.parametrize(("agent", "model", "_slot"), _KUBE_DOJO_COORDINATORS)
def test_kube_dojo_coordinator_slot_maps_to_its_stream_for_terminal_abandon_succession(agent, model, _slot):
    """Defect class (#3110): the slot a KubeDojo coordinator turn runs under, which its workers record as their
    initiator, has no succession row for the stream, so a successor holding the stream's lease cannot record
    terminal abandonment of that coordinator's settled worker trees (STREAM_UNMAPPED)."""
    from lu_machinery.dispatcher import environment
    from lu_machinery.fleet import ignored_task_output

    slot = environment.orchestrator_identity(KUBE_DOJO_STREAM, agent=agent, model=model).slot
    assert ignored_task_output.succession_streams()[0].get(slot) == KUBE_DOJO_STREAM


@pytest.mark.parametrize(("agent", "model"), [("grok", "grok-4.7"), ("cursor", "auto"), ("muse", "muse-wonder-full-1.0"),
                                              ("opencode", "deepseek-v4.1-flash")])
def test_kube_dojo_refuses_a_coordinator_provider_without_a_registered_slot(agent, model):
    """Defect class (#3110): registering the routed providers' KubeDojo slots also admits a provider that has no
    driver role on the stream."""
    from lu_machinery.dispatcher import environment

    with pytest.raises(ValueError, match=f"orchestrator_slot_unregistered: '{agent}-kube-dojo'"):
        environment.orchestrator_identity(KUBE_DOJO_STREAM, agent=agent, model=model)


def _answer(nonce, ttl=3600, **changes):
    """Monitor's claim answer for this turn's new lease, with ``changes`` applied (``lease.<field>`` for its lease)."""
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    now = datetime.now(UTC)
    heartbeat = now.isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(seconds=ttl)).isoformat().replace("+00:00", "Z")
    lease = dict(stream_id=STREAM, session_id=f"turn-session-{nonce}", lease_id=f"turn-lease-{nonce}", generation=3,
                 fencing_token=3, state="active", session_state="open", heartbeat_at=heartbeat, expires_at=expires,
                 ttl_seconds=ttl, version=1, age_seconds=0,
                 holder=dict(agent="claude", harness=TURN_HOLDER_HARNESS, instance_id=nonce, task_id="turn-1",
                             process_id=os.getpid(), holder_kind="process", host_id=None))
    answer = {"schema": "remote-epic-lifecycle.v1", "stream_id": STREAM, "session_state": "open", "outcome": "claimed",
              "lease": lease}
    for key, value in changes.items():
        target, name = (lease, key.removeprefix("lease.")) if key.startswith("lease.") else (answer, key)
        if name.startswith("holder."):
            target = lease["holder"]
            name = name.removeprefix("holder.")
        if value is _MISSING:
            target.pop(name)
        else:
            target[name] = value
    return answer


def _conflict(detail):
    return remote.RemoteClaimConflictError(f"Monitor API refused request (409): {detail}", detail=detail)


@pytest.mark.parametrize(
    ("answer", "refused"),
    [
        ({}, None),
        (_conflict("turn_lease_uncleared: an active lease ...; current holder=codex/codex-cli"),
         "orchestrator_stream_leased"),
        (_conflict("epic claim rejected by a session-stream invariant"), "orchestrator_lease_unknown"),
        (_conflict("epic stream already has live session; current holder=codex/codex-cli"), "orchestrator_lease_unknown"),
        (_conflict("turn_lease_unclearedX"), "orchestrator_lease_unknown"),
        (remote.RemoteSupervisorError("Monitor API refused request (403): loopback mutation required"),
         "orchestrator_lease_unknown"),
        (remote.RemoteUnreachableError("Monitor API unreachable; no remote claim was made"), "orchestrator_lease_unknown"),
        (TimeoutError("the answer was lost"), "orchestrator_lease_unknown"),
        (AttributeError("'list' object has no attribute 'get'"), "orchestrator_lease_unknown"),
        ({"schema": _MISSING}, "orchestrator_lease_unknown"),
        ({"schema": "remote-epic-lifecycle.v2"}, "orchestrator_lease_unknown"),
        ({"schema": True}, "orchestrator_lease_unknown"),
        ({"outcome": "replayed"}, "orchestrator_lease_unknown"),
        ({"outcome": "recovered"}, "orchestrator_lease_unknown"),
        ({"outcome": _MISSING}, "orchestrator_lease_unknown"),
        ({"stream_id": "epic:8"}, "orchestrator_lease_unknown"),
        ({"lease": None}, "orchestrator_lease_unknown"),
        ({"lease.stream_id": "epic:8"}, "orchestrator_lease_unknown"),
        ({"lease.session_id": "session-other"}, "orchestrator_lease_unknown"),
        ({"lease.lease_id": "lease-other"}, "orchestrator_lease_unknown"),
        ({"lease.state": "expired"}, "orchestrator_lease_unknown"),
        ({"lease.session_state": "rolling"}, "orchestrator_lease_unknown"),
        ({"lease.holder.harness": "codex-cli"}, "orchestrator_lease_unknown"),
        ({"lease.holder.instance_id": "f" * 32}, "orchestrator_lease_unknown"),
        ({"lease.holder.task_id": "turn-2"}, "orchestrator_lease_unknown"),
        ({"lease.holder.host_id": "elsewhere"}, "orchestrator_lease_unknown"),
        ({"lease.holder.process_id": _MISSING}, "orchestrator_lease_unknown"),
        ({"lease.holder.process_id": float(os.getpid())}, "orchestrator_lease_unknown"),  # equal, but not an integer
        ({"lease.generation": True}, "orchestrator_lease_unknown"),
        ({"lease.fencing_token": 0}, "orchestrator_lease_unknown"),
        ({"ttl": 7200}, "orchestrator_lease_unknown"),  # valid 7200s projection, wrong TTL for this 3600s claim
        ({"lease.ttl_seconds": True}, "orchestrator_lease_unknown"),
        ({"lease.version": True}, "orchestrator_lease_unknown"),
        ({"lease.version": 0}, "orchestrator_lease_unknown"),
        ({"lease.age_seconds": -1}, "orchestrator_lease_unknown"),
        ({"lease.age_seconds": True}, "orchestrator_lease_unknown"),
        ({"lease.heartbeat_at": "soon"}, "orchestrator_lease_unknown"),
        ({"lease.heartbeat_at": (datetime.now(UTC) + timedelta(seconds=7200)).isoformat().replace("+00:00", "Z")},
         "orchestrator_lease_unknown"),  # heartbeat after expiry
        ({"lease.heartbeat_at": (datetime.now(UTC) - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")},
         "orchestrator_lease_unknown"),  # expiry - heartbeat != ttl_seconds
        ({"session_state": "closed"}, "orchestrator_lease_unknown"),  # top-level disagrees with nested open
        ({"session_state": _MISSING}, "orchestrator_lease_unknown"),
        ({"lease.expires_at": "soon"}, "orchestrator_lease_unknown"),
        ({"lease.heartbeat_at": "2025-12-31T23:00:00Z", "lease.expires_at": "2026-01-01T00:00:00Z"},
         "orchestrator_lease_unknown"),  # valid 3600s projection, already past
        ({"lease.heartbeat_at": "2098-12-31T23:00:00Z", "lease.expires_at": "2099-01-01T00:00:00Z"},
         "orchestrator_lease_unknown"),  # valid 3600s projection, beyond the TTL asked for
    ],
)
def test_a_claim_answer_that_is_not_exactly_this_turns_new_lease_starts_nothing(task_store, monkeypatch, answer,
                                                                                refused):
    """Defect class T3: a replayed, recovered, malformed, foreign or lost claim answer, or a 409 that is not a turn
    conflict, reads as this turn's lease (or as a held stream), or the dispatcher retries the claim."""
    nonce = "a" * 32
    calls = []

    def claim(self, **kwargs):
        calls.append(kwargs)
        if isinstance(answer, BaseException):
            raise answer
        # The claim answer echoes the envelope the claim chose (machinery-infra#1659: ids are random, not the nonce).
        return None, _answer(nonce, **{"lease.session_id": kwargs["session_id"], "lease.lease_id": kwargs["lease_id"],
                                       **answer})

    monkeypatch.setattr(remote.RemoteEpicClient, "claim", claim)
    if refused is None:
        envelope = host_admission.claim_turn(STREAM, "turn-1", nonce, agent="claude", ttl_s=3600)
        assert envelope["lease"]["holder"]["instance_id"] == nonce and set(envelope) == {"monitor", "lease"}
    else:
        with pytest.raises(host_admission.Refused, match=f"^❌ {refused}: ") as error:
            host_admission.claim_turn(STREAM, "turn-1", nonce, agent="claude", ttl_s=3600)
        assert error.value.code == 3
    assert len(calls) == 1  # never retried
    assert calls[0]["holder"].instance_id == nonce
    for name, prefix in (("session_id", "turn-session-"), ("lease_id", "turn-lease-")):
        minted = calls[0][name]
        assert minted.startswith(prefix) and nonce not in minted and len(minted) == len(prefix) + 32


def test_a_monitor_outage_before_or_after_the_claim_commits_is_unknown(task_store, monitor, monkeypatch):
    """Defect class T3: an outage before the claim reads as 'no lease', or a claim Monitor committed whose answer
    was lost frees the stream, is retried, or starts the turn."""
    real_request = remote.RemoteEpicClient._request
    lost = {"claim": True}

    def request(self, method, path, payload=None):
        answer = real_request(self, method, path, payload)
        if path.endswith("/claim") and lost["claim"]:
            raise TimeoutError("the claim's answer was lost after Monitor committed it")
        return answer

    monkeypatch.setattr(remote.RemoteEpicClient, "_request", request)
    with pytest.raises(host_admission.Refused, match="orchestrator_lease_unknown"):
        _reserve("turn-1")
    assert store.read("turn-1", missing_ok=True) is None  # nothing started
    # The committed claim holds the stream: no turn and no legacy launcher passes it until an operator releases it.
    lost["claim"] = False
    with pytest.raises(host_admission.Refused, match="orchestrator_stream_leased"):
        _reserve("turn-2")
    with pytest.raises(remote.RemoteClaimConflictError, match="turn_lease_uncleared"):
        _legacy_claim(monitor.client)
    monitor.store.force_release_remote_session(stream_id=STREAM, actor_agent="claude-cto", actor_host_id="host-a",
                                               reason="the lost claim's turn never started")
    assert _reserve("turn-3")["turn_lease"]["lease"]["holder"]["task_id"] == "turn-3"
    # Before the commit: an unreachable Monitor claims nothing.
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", "http://127.0.0.1:9")
    with pytest.raises(host_admission.Refused, match="orchestrator_lease_unknown"):
        _reserve("turn-4", stream="epic:8")
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", monitor.base)
    assert monitor.store.lease_projection("epic:8") is None


def test_a_dry_run_reads_a_projection_whose_session_disagrees_with_its_lease_as_unknown(monkeypatch):
    """Defect class T1: a dry run reports a stream free from a projection whose own session state contradicts its
    lease (an open session beside a released lease, or beside no lease), or whose lifecycle schema is unsupported."""
    for lease, session in ((_lease(state="released", session_state="closed"), "open"), (None, "open")):
        monkeypatch.setattr(remote.RemoteEpicClient, "stream", lambda self, stream_id, digest_limit=20, lease=lease,
                            session=session: {"schema": "remote-epic-lifecycle.v1", "stream_id": stream_id,
                                              "session_state": session, "lease": lease})
        assert host_admission.turn_lease_probe(STREAM).startswith("orchestrator_lease_unknown"), (lease, session)
    for bad_schema in (_MISSING, "remote-epic-lifecycle.v2", True):
        for lease, session in ((None, None), (_lease(state="released", session_state="closed"), "closed")):
            payload = {"stream_id": STREAM, "session_state": session, "lease": lease}
            if bad_schema is not _MISSING:
                payload["schema"] = bad_schema
            monkeypatch.setattr(remote.RemoteEpicClient, "stream",
                                lambda self, stream_id, digest_limit=20, payload=payload: payload)
            assert host_admission.turn_lease_probe(STREAM).startswith("orchestrator_lease_unknown"), (bad_schema, lease)


@pytest.mark.parametrize(
    ("lease", "refused"),
    [
        (None, None),
        (_lease(), "orchestrator_stream_leased"),
        (_lease(session_state="rolling"), "orchestrator_stream_leased"),
        (_lease(state="expired", expires_in=-5), "orchestrator_stream_leased"),  # a turn never supersedes it
        (_lease(state="released", session_state="closed"), None),
        (_lease(state="released", session_state="open"), "orchestrator_lease_unknown"),  # the states disagree
        (_lease(state="active", session_state="closed"), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", stream_id="epic:8"), "orchestrator_lease_unknown"),
        ({key: value for key, value in _lease(state="released", session_state="closed").items()
          if key in {"state", "session_state", "expires_at"}}, "orchestrator_lease_unknown"),  # no identity
        (_lease(holder=None), "orchestrator_lease_unknown"),
        (_lease(holder={"agent": "claude"}), "orchestrator_lease_unknown"),
        (_lease(generation=True), "orchestrator_lease_unknown"),
        # A released lease decides "free" only with a well-formed identity, fence and holder.
        (_lease(state="released", session_state="closed", lease_digest=""), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", lease_digest="f" * 63), "orchestrator_lease_unknown"),
        ({key: value for key, value in _lease(state="released", session_state="closed").items()
          if key != "lease_digest"}, "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", fencing_token=0), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", generation=-1), "orchestrator_lease_unknown"),
        # The status never publishes a holder's pid or instance id: a holder carrying one is not its projection.
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "process_id": 4321}),
         "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "instance_id": "legacy-1"}),
         "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "holder_kind": "robot"}),
         "orchestrator_lease_unknown"),
        (_lease(holder={**_lease()["holder"], "agent": ""}), "orchestrator_lease_unknown"),
        # An app thread's holder carries a canonical UUID task id and no pid, as Monitor itself requires.
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "holder_kind": "app_thread",
                                                                  "task_id": None}),
         "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "holder_kind": "app_thread",
                                                                  "task_id": "turn-1"}),
         "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "holder_kind": "app_thread",
                                                                  "task_id": "0b9a3a9e-6a8e-4f53-9d0c-7d6f1e2a4b5c"}),
         None),
        (_lease(state="released", session_state="closed", lease_digest=True), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", ttl_seconds=True), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", version=True), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", age_seconds=True), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", heartbeat_at="soon"), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed",
                heartbeat_at=(datetime.now(UTC) + timedelta(seconds=7200)).isoformat().replace("+00:00", "Z")),
         "orchestrator_lease_unknown"),  # heartbeat after expiry
        (_lease(state="released", session_state="closed",
                heartbeat_at=(datetime.now(UTC) - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")),
         "orchestrator_lease_unknown"),  # expiry - heartbeat != ttl_seconds
        (_lease(state="released", session_state="closed", lease_digest="g" * 64), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", lease_digest="[redacted]"), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", lease_digest="F" * 64), "orchestrator_lease_unknown"),
        (_lease(state="released", session_state="closed", holder={**_lease()["holder"], "host_id": "bad.host"}),
         "orchestrator_lease_unknown"),
        ({**_lease(), "expires_at": "soon"}, "orchestrator_lease_unknown"),
        ("lease", "orchestrator_lease_unknown"),
        (_MISSING, "orchestrator_lease_unknown"),  # no lease field is not the projection's explicit null
        ({key: value for key, value in _lease().items() if key != "session_state"}, "orchestrator_lease_unknown"),
        (_lease(state="held"), "orchestrator_lease_unknown"),
        ({**_lease(state="released", session_state="closed"), "expires_at": None}, "orchestrator_lease_unknown"),
    ],
)
def test_a_dry_run_reads_any_active_lease_as_busy(monkeypatch, lease, refused):
    """Defect class T1: a dry run reports a stream free that a turn's claim would be refused on (an expired but
    uncleared lease), or reads an unreadable lease as none."""
    session = lease.get("session_state") if isinstance(lease, dict) else None
    monkeypatch.setattr(remote.RemoteEpicClient, "stream", lambda self, stream_id, digest_limit=20: {
        "schema": "remote-epic-lifecycle.v1", "stream_id": stream_id, "session_state": session,
        **({} if lease is _MISSING else {"lease": lease})})
    reason = host_admission.turn_lease_probe(STREAM)
    if refused is None:
        assert reason is None
    else:
        assert reason.startswith(refused), reason


@pytest.mark.parametrize(("progress", "record", "released"), [
    ({"started": False}, "kept", True),  # this dispatch never started a supervisor
    ({"started": False}, "deleted", True),
    ({"started": True}, "kept", False),  # a supervisor may run, whatever the record says
    ({"started": True}, "deleted", False),
    ({"started": True}, "replaced", False),
    ({"started": True}, "damaged", False),  # and the damaged record never escapes the dispatch as an error
    ({"started": False}, "damaged", True),
    ({"started": None}, "kept", False),  # damaged progress is not proof
    (None, "kept", False),  # no progress given
])
def test_a_pre_launch_abort_releases_the_lease_only_on_the_dispatchers_own_progress(task_store, monkeypatch, progress,
                                                                                     record, released):
    """Defect class T4: a lost, replaced or stale hold record reads as 'never launched' and releases the stream's
    lease while a supervisor this dispatch started may still run."""
    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM}}
    releases = []
    monkeypatch.setattr(host_admission, "claim_turn", lambda *_a, **_k: envelope)
    monkeypatch.setattr(host_admission, "release_turn", lambda lease, **kwargs: releases.append((lease, kwargs)))
    decision = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    nonce = "b" * 32
    with host_admission.reserve("turn-1", "workspace-write", decision, agent="claude", disk_guard=lambda: False,
                                orchestrator={"stream": STREAM}, run_nonce=nonce, turn_ttl_s=3600,
                                launch=progress) as hold:
        assert (hold["run_nonce"], hold["turn_lease"]) == (nonce, envelope)
        path = store.record_path("turn-1")
        if record == "deleted":
            path.unlink()
        elif record == "replaced":
            path.write_text(json.dumps({**hold, "run_nonce": "f" * 32}))
        elif record == "damaged":
            path.write_text("{")
    expected = [(envelope, {"stream": STREAM, "task_id": "turn-1", "run_nonce": nonce})]
    assert releases == (expected if released else [])


def _refused_launch(task_store, monkeypatch, tmp_path, error, *, record_change=None):
    """Run reserve() and worker.start as dispatch does, with the scope layer raising ``error``; the releases made."""
    from lu_machinery.dispatcher import admission
    from lu_machinery.dispatcher.types import TaskSpec
    from lu_machinery.orchestration import dispatch_isolation

    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM, "generation": 3}}
    releases = []
    monkeypatch.setattr(host_admission, "claim_turn", lambda *_a, **_k: envelope)
    monkeypatch.setattr(host_admission, "release_turn", lambda lease, **kwargs: releases.append(lease))

    def spawn(*_args, **_kwargs):
        raise error

    real_cleanup = worker._guard_launch_cleanup

    def cleanup(path, spec, record, exc):  # what another writer leaves in the record before its read-back
        real_cleanup(path, spec, record, exc)
        if record_change:
            path.write_text(json.dumps({**json.loads(path.read_text()), **record_change}))

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    monkeypatch.setattr(worker, "_guard_launch_cleanup", cleanup)
    decision = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    launch = {"record": False, "started": False}
    with pytest.raises(admission.LaunchRefused), host_admission.reserve(
            "turn-1", "workspace-write", decision, agent="codex", disk_guard=lambda: False,
            orchestrator={"stream": STREAM}, run_nonce="c" * 32, turn_ttl_s=3600, launch=launch) as hold:
        path = store.record_path("turn-1")
        spec = TaskSpec("turn-1", "codex", "m", None, "workspace-write", tmp_path, path.with_suffix(".prompt"),
                        path.with_suffix(".result"))
        record = {**hold, "status": "spawning", "pid": None, "prompt_file": str(spec.prompt_file)}
        worker.start(spec, record, b"prompt", 60, progress=launch, scope_limits=(660, 30, 4e9))
    return envelope, releases


@pytest.mark.parametrize(("after_popen", "record_change", "released"), [
    (False, None, True),  # C-6991: the probe's fallback refusal or the start deadline, before any Popen
    (True, None, False),  # systemd-run was started (even if it exited): a scope may hold it
    (False, {"run_nonce": "f" * 32}, False),  # the record read back is another run's
    (False, {"turn_lease": {"monitor": "http://127.0.0.1:9", "lease": {}}}, False),  # it holds another lease
    (False, {"pid": 4242}, False),  # it names a process
    (False, {"task_id": "turn-2"}, False),  # it is another task's
    (False, {"orchestrator": None}, False),  # it is no longer a turn on this stream
    (False, {"orchestrator": {"stream": "epic:8"}}, False),
    (False, {"status": "running"}, False),
    (False, {"returncode_reason": ["dispatch_isolation_failed"]}, False),  # malformed: never raises, never proof
    (False, {"returncode_reason": "worker_spawn_failed"}, False),  # not a placement refusal
    (False, {"turn_lease": {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM, "generation": 3.0}}},
     False),  # equal, but not the same JSON value
])
def test_a_launch_refused_before_any_process_releases_only_its_own_lease(task_store, monkeypatch, tmp_path,
                                                                          after_popen, record_change, released):
    """Defect class T4: a launch the scope layer refused before any of its processes started keeps a lease no turn
    holds, or a refusal after systemd-run started, or a record that is not this run's unstarted failure, releases a
    lease a running scope may hold."""
    from lu_machinery.orchestration import dispatch_isolation

    error = (dispatch_isolation.DispatchIsolationError if after_popen else dispatch_isolation.LaunchNotStarted)(
        "refused")
    envelope, releases = _refused_launch(task_store, monkeypatch, tmp_path, error, record_change=record_change)
    assert releases == ([envelope] if released else [])
    if record_change is None:  # this run's own record: the failed launch is recorded
        state = store.read("turn-1")
        assert (state["status"], state["pid"], state["returncode_reason"]) == ("failed", None, "dispatch_isolation_failed")


def test_pre_launch_spawn_setup_failure_releases_only_its_own_turn_lease(task_store, monkeypatch, tmp_path):
    """Defect class: a pre-spawn setup failure after store.create writes prompt_file (prompt creation or stderr log
    open raising before spawn_supervisor starts) leaks the turn's Monitor stream lease, or a post-start/tampered
    record releases a lease a running supervisor may hold."""
    from lu_machinery.dispatcher import admission
    from lu_machinery.dispatcher.types import TaskSpec

    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM, "generation": 4}}
    releases: list[tuple] = []
    monkeypatch.setattr(host_admission, "claim_turn", lambda *_a, **_k: envelope)
    monkeypatch.setattr(host_admission, "release_turn", lambda lease, **kwargs: releases.append((lease, kwargs)))
    decision = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)

    def _run_setup_failure(task_id: str, fail_at: str, *, record_change: dict | None = None):
        releases.clear()
        for existing in task_store.glob(f"{task_id}*"):
            if existing.is_file():
                existing.unlink()
        nonce = "d" * 32
        launch = {"record": False, "started": False}
        real_cleanup = worker._guard_launch_cleanup
        real_create = store.create

        def cleanup(path, spec, record, exc):
            real_cleanup(path, spec, record, exc)
            if record_change is not None:
                data = json.loads(path.read_text())
                for k, v in record_change.items():
                    if v is _MISSING:
                        data.pop(k, None)
                    else:
                        data[k] = v
                path.write_text(json.dumps(data))

        def create_fail_prompt(rec, prompt_bytes):
            path = store.record_path(rec["task_id"])
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            store._write(path, rec, exclusive=False)
            raise FileExistsError(17, "File exists", rec["prompt_file"])

        def fail_spawn(*_a, **_k):
            raise RuntimeError("ambiguous spawn error after started=True")

        with monkeypatch.context() as patch:
            patch.setattr(worker, "_guard_launch_cleanup", cleanup)
            if fail_at == "prompt":
                patch.setattr(store, "create", create_fail_prompt)
            elif fail_at == "stderr":
                patch.setattr(store, "create", real_create)
                logs_blocker = task_store / "logs"
                if logs_blocker.is_dir():
                    import shutil

                    shutil.rmtree(logs_blocker)
                logs_blocker.write_text("not a directory")
            elif fail_at == "after_started":
                patch.setattr(admission, "spawn_supervisor", fail_spawn)
            with pytest.raises((FileExistsError, OSError, RuntimeError)), host_admission.reserve(
                task_id, "workspace-write", decision, agent="claude", disk_guard=lambda: False,
                orchestrator={"stream": STREAM}, run_nonce=nonce, turn_ttl_s=3600, launch=launch,
            ) as hold:
                path = store.record_path(task_id)
                spec = TaskSpec(task_id, "claude", "m", None, "workspace-write", tmp_path,
                                path.with_suffix(".prompt"), path.with_suffix(".result"))
                record = {**hold, "status": "spawning", "pid": None, "prompt_file": str(spec.prompt_file)}
                worker.start(spec, record, b"prompt", 60, progress=launch, scope_limits=(660, 30, 4e9))
            logs_path = task_store / "logs"
            if logs_path.is_file():
                logs_path.unlink()
        return nonce, list(releases)

    # Pre-spawn failures after store.create writes prompt_file release the exact lease.
    for case_id, fail_at in (("turn-setup-prompt", "prompt"), ("turn-setup-stderr", "stderr")):
        nonce, rel = _run_setup_failure(case_id, fail_at)
        assert rel == [(envelope, {"stream": STREAM, "task_id": case_id, "run_nonce": nonce})], (fail_at, rel)
        state = store.read(case_id)
        assert (state["status"], state["pid"], state["returncode_reason"], state["never_started_reason"]) == (
            "failed", None, "spawn_setup_failed", "setup_refusal",
        )

    # An unexpected error AFTER progress["started"]=True must NOT release, even though pid is None.
    _nonce, rel = _run_setup_failure("turn-after-started", "after_started")
    assert rel == []

    # Tampered, replaced, or incomplete records on disk fail closed and keep the lease held.
    for idx, bad in enumerate((
        {"run_nonce": "f" * 32},
        {"turn_lease": {"monitor": "http://127.0.0.1:9", "lease": {"stream_id": STREAM}}},
        {"pid": 4242},
        {"launch_mode": "scope"},
        {"status": "spawning"},
        {"orchestrator": {"stream": OTHER_STREAM}},
        {"never_started_reason": _MISSING},
        {"never_started_reason": "worker_placement"},
    )):
        _nonce, rel = _run_setup_failure(f"turn-bad-{idx}", "prompt", record_change=bad)
        assert rel == [], (bad, rel)


@pytest.mark.parametrize(
    ("change", "released", "expected_disp", "expected_reason"),
    [
        ({}, True, "released", "settled"),  # terminal, a scope launch whose probe proves every descendant gone
        ({"status": "failed"}, True, "released", "settled"),
        ({"status": "timeout"}, True, "released", "settled"),
        ({"status": "rate_limited"}, True, "released", "settled"),
        ({"status": "cancelled"}, True, "released", "settled"),
        ({"status": "crashed"}, True, "released", "settled"),
        ({"status": "no_deliverable"}, True, "released", "settled"),
        ({"probe": True}, False, "held", "provider_processes_alive"),  # a process of the run lingers
        ({"probe": None}, False, "held", "provider_liveness_unknown"),  # liveness unknown
        ({"probe": "raise"}, False, "held", "proof_check_failed: ValueError"),  # a probe error is not proof
        ({"launch_mode": "popen-fallback"}, False, "held", "launch_mode_not_scope"),
        ({"launch_mode": None}, False, "held", "launch_mode_not_scope"),
        ({"status": "running"}, False, None, None),  # not terminal on disk
        ({"status": ["done"]}, False, None, None),
        ({"task_services": ["lu-task-x"]}, False, "held", "task_services_present: lu-task-x"),
        ({"task_services": "lu-task-x"}, False, "held", "task_services_unreadable"),
        ({"placement": {"server": "peer"}, "server": "main"}, False, "held", "placement_release_unproven"),
        ({"orchestrator": {"stream": "epic:8"}}, False, None, None),  # the published record names another stream
        ({"orchestrator": None}, False, None, None),
        ({"run_nonce": "f" * 32}, False, None, None),  # the published record is another run's
        ({"turn_lease": {"monitor": "http://127.0.0.1:9", "lease": {"stream_id": STREAM}}}, False, None, None),
    ],
)
def test_settlement_releases_the_lease_only_on_proof_the_run_is_gone(
    task_store, monkeypatch, change, released, expected_disp, expected_reason,
):
    """Defect class T4: settlement releases a stream's lease while a process or service of the turn may still write,
    or from a record that is not this run's terminal one; every terminal status releases once proven gone and records
    its release or withholding reason."""
    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM}}
    releases = []
    monkeypatch.setattr(host_admission, "release_turn", lambda lease, **kwargs: releases.append((lease, kwargs)))
    record = _orchestrator_record("turn-1", **{**_LAUNCHED, "status": "done", "launch_unit": "lu-worker-turn"},
                                  turn_lease=envelope)
    published = {**record, **{key: value for key, value in change.items() if key != "probe"}}
    store.record_path("turn-1").write_text(json.dumps(published))  # raw: the store's writer refuses some states

    def probe(seen):
        assert seen["run_nonce"] == published["run_nonce"]
        if change.get("probe") == "raise":
            raise ValueError("a damaged liveness field")
        return change.get("probe", False)

    monkeypatch.setattr(worker, "_provider_alive", probe)
    worker._release_stream(record, evidence_lost=True)  # the record had to be rebuilt at publication
    assert releases == []
    assert "turn_lease_disposition" not in record
    worker._release_stream(record, evidence_lost=False)
    expected = [(envelope, {"stream": STREAM, "task_id": "turn-1", "run_nonce": record["run_nonce"]})]
    assert releases == (expected if released else [])
    on_disk = json.loads(store.record_path("turn-1").read_text())
    assert on_disk.get("turn_lease_disposition") == expected_disp
    assert on_disk.get("turn_lease_disposition_reason") == expected_reason
    if change == {}:
        # A failed Monitor release records held with the exact release refusal reason.
        monkeypatch.setattr(
            host_admission, "release_turn",
            lambda *_a, **_k: "orchestrator_lease_release_unknown: (RemoteUnreachableError)",
        )
        worker._release_stream(record, evidence_lost=False)
        failed_disk = json.loads(store.record_path("turn-1").read_text())
        assert failed_disk["turn_lease_disposition"] == "held"
        assert failed_disk["turn_lease_disposition_reason"] == (
            "orchestrator_lease_release_unknown: (RemoteUnreachableError)"
        )


def test_a_release_is_exact_one_shot_and_fenced_from_a_successor(task_store, monitor, monkeypatch):
    """Defect class T4: a release reaches another Monitor, names another run's lease, retries or force-releases after
    an outage, or a late release frees the successor that an operator's force release let in."""
    hold = _reserve("turn-1", launch={"started": True})  # launched: only settlement releases it
    envelope, nonce = hold["turn_lease"], hold["run_nonce"]
    exact = dict(stream=STREAM, task_id="turn-1", run_nonce=nonce)
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    contacted = []
    with monkeypatch.context() as patch:
        patch.setattr(remote.RemoteEpicClient, "release", lambda self, *a, **k: contacted.append(self.base))
        for wrong in (dict(exact, task_id="turn-2"), dict(exact, run_nonce="f" * 32), dict(exact, stream="epic:8")):
            assert host_admission.release_turn(envelope, **wrong).startswith("orchestrator_lease_release_refused")
        for monitor_spelling in (monitor.base.replace("127.0.0.1", "localhost"), "", "http://example.invalid:80", 7):
            reason = host_admission.release_turn({**envelope, "monitor": monitor_spelling}, **exact)
            assert reason.startswith("orchestrator_lease_release_refused"), (monitor_spelling, reason)
        base_ack = {**envelope["lease"], "state": "released", "session_state": "closed",
                    "heartbeat_at": "1970-01-01T00:00:00Z", "expires_at": "1970-01-01T00:00:00Z",
                    "version": 1, "age_seconds": 0}
        valid_ack = {"schema": "remote-epic-lifecycle.v1", "outcome": "released", "lease": base_ack}
        patch.setattr(remote.RemoteEpicClient, "release", lambda self, *a, **k: valid_ack)
        assert host_admission.release_turn(envelope, **exact) is None
        for answer in ({"outcome": "released", "lease": base_ack},
                       {**valid_ack, "schema": "remote-epic-lifecycle.v2"},
                       {**valid_ack, "schema": True},
                       {"schema": "remote-epic-lifecycle.v1", "outcome": "released"},
                       {**valid_ack, "lease": {**base_ack, "session_state": "open"}},
                       {**valid_ack, "lease": {**base_ack, "state": "active"}},
                       {**valid_ack, "lease": {**base_ack, "ttl_seconds": True}},
                       {**valid_ack, "lease": {**base_ack, "expires_at": "soon"}},
                       {**valid_ack, "lease": {**base_ack, "heartbeat_at": "2099-01-01T00:00:00Z"}},
                       {**valid_ack, "lease": {**base_ack, "version": True}},
                       {**valid_ack, "session_state": "open"}):
            patch.setattr(remote.RemoteEpicClient, "release", lambda self, *a, answer=answer, **k: answer)
            assert host_admission.release_turn(envelope, **exact).startswith("orchestrator_lease_release_unknown")
    assert contacted == []
    # A 409 whose detail is not Monitor's recognized LEASE LOST is unknown, never fenced (exercising _request).
    import urllib.error
    import urllib.request

    for mode in ("status", "http_error"):
        reached = []

        def unrelated_409(request, timeout=0, mode=mode, reached=reached):
            reached.append(request.full_url)
            if mode == "http_error":
                raise urllib.error.HTTPError(request.full_url, 409, "Conflict", {},
                                             io.BytesIO(b'{"detail":"request refused"}'))
            return contextlib.nullcontext(SimpleNamespace(status=409, read=lambda: b'{"detail":"request refused"}'))

        with monkeypatch.context() as patch:
            patch.setattr(urllib.request, "urlopen", unrelated_409)
            reason = host_admission.release_turn(envelope, **exact)
            assert reason.startswith("orchestrator_lease_release_unknown: (RemoteSupervisorError)"), (mode, reason)
        assert len(reached) == 1, mode
    calls = []

    def unreachable(self, *args, **kwargs):
        calls.append(kwargs)
        raise remote.RemoteUnreachableError("Monitor API unreachable")

    with monkeypatch.context() as patch:
        patch.setattr(remote.RemoteEpicClient, "release", unreachable)
        assert host_admission.release_turn(envelope, **exact).startswith("orchestrator_lease_release_unknown")
    assert len(calls) == 1 and "force" not in calls[0]
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"  # the outage kept it
    # A next turn's refusal (both live claim and dry-run probe) explains why the holder kept the stream.
    # The claim re-checks the turn, so the live child has to be on disk or that check would replace the reason.
    store.replace({**hold, "status": "no_deliverable", "launch_mode": "scope", "provider_pgid": None,
                   "turn_lease_disposition": "held",
                   "turn_lease_disposition_reason": "children_unsettled: live=turn-1-child"})
    _write(dict(schema_version=2, task_id="turn-1-child", agent="claude", mode="workspace-write", status="running",
                run_nonce="a1b2c3d4e5f60718293a4b5c6d7e8f90", parent_task_id="turn-1",
                parent_run_nonce=hold["run_nonce"], parent_stream=STREAM))
    probe_refusal = host_admission.turn_lease_probe(STREAM)
    assert "holder_task=turn-1 status=no_deliverable held_reason=children_unsettled: live=turn-1-child" in probe_refusal
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    with pytest.raises(host_admission.Refused) as claim_refusal:
        _reserve("turn-blocked")
    assert ("holder_task=turn-1 status=no_deliverable held_reason=children_unsettled: live=turn-1-child"
            in str(claim_refusal.value))
    monitor.store.force_release_remote_session(stream_id=STREAM, actor_agent="claude-cto", actor_host_id="host-a",
                                               reason="the turn's scope is proven gone")
    store.replace({**hold, "status": "crashed"})
    successor = _legacy_claim(monitor.client)[0]
    before = monitor.store.dump_stream(STREAM)
    assert host_admission.release_turn(envelope, **exact).startswith("orchestrator_lease_release_fenced")
    assert monitor.store.dump_stream(STREAM) == before
    monitor.client.release(successor)
    assert _reserve("turn-2", launch={"started": False}) is not None  # pre-launch abort released it again
    assert host_admission.release_turn(_reserve("turn-3", launch={"started": True})["turn_lease"], stream=STREAM,
                                       task_id="turn-3", run_nonce=store.read("turn-3")["run_nonce"]) is None


def test_item_goes_to_the_turn_now_holding_its_lane(task_store, monitor, monkeypatch):
    """Defect class: a lane's item goes to the CTO, or to a turn that ended, while the lane has a live coordinator."""
    from lu_machinery.dispatcher import item_owner
    from lu_machinery.session_streams import db

    monkeypatch.setattr(db, "default_database_path", lambda *_: monitor.store.database.path)
    child = {"parent_task_id": "turn-gone", "parent_stream": STREAM}
    assert item_owner.at_dispatch("child", child, "claude-cto")["deputy"] == "claude-cto"
    turn = _reserve("turn-now", launch={"started": True})
    assert item_owner.at_dispatch("child", child, "claude-cto")["deputy"] == "turn-now"
    assert item_owner.at_dispatch("child", {**child, "parent_stream": OTHER_STREAM}, None)["deputy"] == "claude-cto"
    store.replace({**store.read("turn-now"), "status": "failed", "run_nonce": turn["run_nonce"]})
    assert item_owner.at_dispatch("child", child, "claude-cto")["deputy"] == "claude-cto"


def test_successor_rechecks_delayed_peer_release(task_store, monitor, monkeypatch):
    """A lost peer reply must neither free a charged turn nor strand it after reconciliation."""
    from lu_machinery.dispatcher import placement

    _reserve("turn-peer", launch={"started": True})
    parent = store.read("turn-peer")
    parent.update(status="failed", launch_mode="scope", launch_unit="lu-worker-turn-peer",
                  finished_at=store.now(), server="peer", placement={"server": "peer"})
    store.replace(parent)
    monkeypatch.setattr(worker, "_provider_alive", lambda rec: False)
    placement.reserve_slot(task_store, "peer", 1, "turn-peer", parent["run_nonce"], lambda: None)
    worker._release_stream(parent, evidence_lost=False)
    assert store.read("turn-peer")["turn_lease_disposition_reason"] == "placement_release_unproven"
    with pytest.raises(host_admission.Refused, match="orchestrator_stream_leased"):
        _reserve("turn-while-charged")
    index = placement.ChargeIndex(placement.state_directory(task_store))
    index.remove("peer", "turn-peer", parent["run_nonce"])
    assert _reserve("turn-successor", launch={"started": False})["task_id"] == "turn-successor"
    assert store.read("turn-peer")["turn_lease_disposition"] == "released"


def test_refused_child_with_stale_liveness_does_not_strand_stream(task_store, monitor, monkeypatch):
    """A managed launch refused before spawn cannot leave a permanent unknown child on re-admission."""
    _reserve("turn-refused", launch={"started": True})
    parent = store.read("turn-refused")
    parent.update(status="failed", launch_mode="scope", launch_unit="lu-worker-turn-refused",
                  finished_at=store.now(), unknown_child_tasks=["child-refused"])
    store.replace(parent)
    child = dict(schema_version=2, task_id="child-refused", agent="claude", mode="workspace-write",
                 run_nonce=uuid.uuid4().hex, parent_task_id=parent["task_id"], parent_run_nonce=parent["run_nonce"],
                 parent_stream=STREAM, status="failed", pid=None, process_start=None,
                 never_started_reason="placement", returncode_reason="dispatch_isolation_failed",
                 error="worker_memory_cap_unverified: dispatch isolation: user-manager unavailable",
                 worktree_disposition="retained", worktree_disposition_reason="provider_liveness_unknown")
    _write({**child, "task_services": ["pending"]})
    probe = worker._provider_alive
    monkeypatch.setattr(worker, "_provider_alive", lambda rec: False if rec["task_id"] == "turn-refused" else probe(rec))
    worker._release_stream(parent, evidence_lost=False)
    assert store.read("turn-refused")["turn_lease_disposition"] == "held"
    _write(child)
    assert _reserve("turn-successor", launch={"started": False})["task_id"] == "turn-successor"
    assert store.read("turn-refused")["turn_lease_disposition"] == "released"
    for changed in ({"launch_mode": "scope"}, {"task_services": ["pending"]},
                    {"worktree_disposition_reason": "task_record_damaged"}, {"provider_started_at": store.now()}):
        assert worker._terminal_child_unsettled_state({**child, **changed}) == "unknown"


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_terminal_scope_rechecks_unknown_child_without_ignoring_survivors(task_store, monkeypatch, status):
    """Stale retention evidence must yield only to current proof of whole-scope exit."""
    child = dict(task_id="scope-child", status=status, launch_mode="scope", launch_unit="lu-worker-scope-child",
                 worktree_disposition="retained",
                 worktree_disposition_reason="provider_liveness_unknown")
    for current, expected in ((None, "unknown"), (True, "live"), (False, None)):
        monkeypatch.setattr(worker, "_provider_alive", lambda _, alive=current: alive)
        assert worker._terminal_child_unsettled_state(child) == expected
    assert worker._terminal_child_unsettled_state({**child, "launch_mode": "popen-fallback"}) == "unknown"
    assert worker._terminal_child_unsettled_state({**child, "fallback_survivors": {"12": "boot:1"}}) == "live"


def test_settled_turn_releases_stream_claim_when_its_last_blocking_child_is_terminal(
    task_store, monitor, monkeypatch,
):
    """Defect class: a settled orchestrator turn keeps its exact stream claim after every live, unknown or
    unreadable child is terminal, so the next turn is refused until the claim's TTL.

    The turn's own settlement keeps the claim while any child still blocks (PR #1310). That settlement does
    not run again. A running turn keeps the claim. A settled turn with a sibling still blocking keeps it.
    Once nothing blocks, the next turn's admission releases the exact claim and starts, and the child's own
    terminal transition releases it without waiting for that next turn.
    """
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    parent_hold = _reserve("turn-parent", launch={"started": True})
    parent_nonce = parent_hold["run_nonce"]
    child_nonces: dict[str, str] = {}

    def child(task_id, status):
        row = dict(schema_version=2, task_id=task_id, agent="claude", mode="workspace-write", status=status,
                   run_nonce=child_nonces.setdefault(task_id, uuid.uuid4().hex), parent_task_id="turn-parent",
                   parent_run_nonce=parent_nonce, parent_stream=STREAM, pid=_DEAD_PID, process_start="boot:1")
        if status not in store.ACTIVE:
            row.update(launch_mode="scope", launch_unit=f"lu-worker-{task_id}", worktree_disposition="removed")
        _write(row)

    # A running turn keeps the claim even after its child is terminal.
    child("child-early", "done")
    with pytest.raises(host_admission.Refused, match=f"orchestrator_stream_leased: {STREAM}"):
        _reserve("turn-beside-running")
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"

    # Parent settles while a child is still live: the claim stays.
    child("child-live", "running")
    parent = store.read("turn-parent")
    parent.update(status="done", launch_mode="scope", launch_unit="lu-worker-turn-parent",
                  provider_pgid=None, finished_at=store.now(), error=None, orphaned_child_tasks=["child-live"])
    store.replace(parent)
    worker._release_stream(parent, evidence_lost=False)
    held = store.read("turn-parent")
    assert held["turn_lease_disposition"] == "held"
    assert held["turn_lease_disposition_reason"] == "children_unsettled: live=child-live"
    assert held["orphaned_child_tasks"] == ["child-live"]
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    with pytest.raises(host_admission.Refused, match="orchestrator_stream_leased"):
        _reserve("turn-while-live")

    # Settling one child while a sibling is still live does not free the stream.
    child("child-live", "done")
    child("child-still", "running")
    with pytest.raises(host_admission.Refused, match="orchestrator_stream_leased"):
        _reserve("turn-while-sibling")
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"

    # The incident state: every blocking child is already terminal, and the settlement snapshot
    # still names the child that was live. The next turn's admission releases the exact claim.
    child("child-still", "done")
    assert store.read("turn-parent")["orphaned_child_tasks"] == ["child-live"]
    successor = _reserve("turn-next", launch={"started": False})
    assert successor["task_id"] == "turn-next"
    assert store.read("turn-parent")["turn_lease_disposition"] == "released"
    assert store.read("turn-parent")["turn_lease_disposition_reason"] == "settled"
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"

    # The child's own terminal transition releases the claim before any later turn asks.
    later = _reserve("turn-later", launch={"started": True})
    later_nonce = later["run_nonce"]
    later_child_nonce = uuid.uuid4().hex
    _write(dict(schema_version=2, task_id="child-later", agent="claude", mode="workspace-write", status="running",
                run_nonce=later_child_nonce, parent_task_id="turn-later", parent_run_nonce=later_nonce,
                parent_stream=STREAM, pid=_DEAD_PID, process_start="boot:1"))
    later_rec = store.read("turn-later")
    later_rec.update(status="done", launch_mode="scope", launch_unit="lu-worker-turn-later",
                     provider_pgid=None, finished_at=store.now(), error=None, orphaned_child_tasks=["child-later"])
    store.replace(later_rec)
    worker._release_stream(later_rec, evidence_lost=False)
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    done = dict(schema_version=2, task_id="child-later", agent="claude", mode="workspace-write", status="done",
                run_nonce=later_child_nonce, parent_task_id="turn-later", parent_run_nonce=later_nonce,
                parent_stream=STREAM, pid=_DEAD_PID, process_start="boot:1", launch_mode="scope",
                launch_unit="lu-worker-child-later", worktree_disposition="removed")
    _write(done)
    worker._release_parent_stream_if_settled(done)
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert store.read("turn-later")["turn_lease_disposition"] == "released"
    assert store.read("turn-later")["turn_lease_disposition_reason"] == "settled"
    assert _reserve("turn-after", launch={"started": False})["task_id"] == "turn-after"
    # The pre-launch aborts stay active records. The live-turn cap is 2, so they have to finish
    # before another turn can be reserved.
    for aborted_id in ("turn-next", "turn-after"):
        aborted = store.read(aborted_id)
        if aborted.get("status") in store.ACTIVE:
            aborted.update(status="cancelled", finished_at=store.now())
            store.replace(aborted)

    # A settled turn that never recorded a children_unsettled hold keeps its claim. Lost evidence
    # and a supervisor that died before release leave no such reason.
    kept = _reserve("turn-kept", launch={"started": True})
    kept_nonce = kept["run_nonce"]
    _write(dict(schema_version=2, task_id="child-kept", agent="claude", mode="workspace-write", status="done",
                run_nonce=uuid.uuid4().hex, parent_task_id="turn-kept", parent_run_nonce=kept_nonce,
                parent_stream=STREAM, pid=_DEAD_PID, process_start="boot:1", launch_mode="scope",
                launch_unit="lu-worker-child-kept", worktree_disposition="removed"))
    kept_rec = store.read("turn-kept")
    kept_rec.update(status="no_deliverable", launch_mode="scope", launch_unit="lu-worker-turn-kept",
                    provider_pgid=None, finished_at=store.now(), orphaned_child_tasks=["child-kept"])
    store.replace(kept_rec)
    worker._release_parent_stream_if_settled(store.read("child-kept"))
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    with pytest.raises(host_admission.Refused, match="orchestrator_stream_leased"):
        _reserve("turn-after-kept")
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    # A settlement snapshot is not current state. A fresh empty scan clears it; a malformed snapshot does not.
    clear_scan = {"live": [], "unknown": [], "unreadable": []}
    assert worker._turn_lease_child_block_reason({"orphaned_child_tasks": ["child-gone"]}, clear_scan) is None
    assert worker._turn_lease_child_block_reason(
        {"orphaned_child_tasks": "not-a-list"}, clear_scan) == "children_unsettled: malformed_child_state"


@pytest.fixture
def turn_dispatch(task_store, monitor, cto_seat, dispatch_slice_probe, tmp_path, monkeypatch, capsys):
    from lu_machinery.dispatcher import checks, cli, headroom, pool_selector

    monkeypatch.setattr(worker, "_provider_alive", lambda record: record["status"] in store.ACTIVE)
    dispatch_slice_probe["ready"] = True
    # Keep the real dispatch command, claim, record and settlement. Git, the account meter and the turns' own
    # supervisors do not run.
    tree = tmp_path / "tree"
    tree.mkdir()
    info = {"key": "public", "github": "example/public"}
    monkeypatch.setattr(git, "resolve_repo", lambda _repo=None: (tmp_path, info))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tree, "claude/turn", "5" * 40))
    monkeypatch.setattr(git, "create_worktree", lambda *_a, **_k: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "_meter_budget", lambda *_a, **_k: (None, None, None))
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {}})
    monkeypatch.setattr(checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(worker.admission, "spawn_supervisor", lambda *_a, **_k: (
        SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), {"launch_mode": "scope"}))

    def dispatch(task_id, brief, *flags, stream=STREAM):
        code = cli.main(["dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "orchestrator",
                         "--stream", stream, "--initiator", "claude-cto", "--hard-timeout", "600",
                         "--task-id", task_id, "--prompt", brief, *flags])
        return code, capsys.readouterr().err

    def start(task_id, brief):
        code, error = dispatch(task_id, brief)
        assert code == 0, error
        store.replace(record := {**store.read(task_id), "status": "running"}, store.record_path(task_id))
        return record

    return dispatch, start


@pytest.fixture
def failed_turn(turn_dispatch, monitor):
    _, start = turn_dispatch

    def settle(status="no_deliverable", reason="orchestrator_handoff_receipt_missing", count=1):
        turn = start("turn-a1-lead3", "Drive the stream.\n")
        runs = []
        for index in range(count):
            run = {"task_id": f"worker-{index}", "run_nonce": uuid.uuid4().hex}
            _write(dict(schema_version=2, **run, agent="claude", mode="workspace-write", status="running",
                        parent_task_id=turn["task_id"], parent_run_nonce=turn["run_nonce"], parent_stream=STREAM,
                        pid=os.getpid(), process_start=worker._identity(os.getpid())))
            runs.append(run)
        turn.update(status=status, error=reason, finished_at=store.now(), launch_mode="scope",
                    launch_unit="lu-worker-turn-a1-lead3", provider_pgid=None)
        if status == "no_deliverable":
            turn["no_deliverable_reason"] = reason
        if reason.startswith("orchestrator_product_write"):
            turn["worktree_dirty_on_exit"] = True
        store.replace(turn)
        assert not worker._release_stream(turn, evidence_lost=False)
        assert turn["turn_lease_disposition_reason"].startswith("children_unsettled: live=")
        digest = monitor.client.stream(STREAM)["lease"]["lease_digest"]
        link = f"Successor-of: {turn['task_id']} {turn['run_nonce']} {digest}\n"
        return turn, runs, link

    return settle


@pytest.mark.parametrize(("status", "reason", "count"), [
    ("no_deliverable", "orchestrator_handoff_receipt_missing", 1),
    ("no_deliverable", "orchestrator_product_write: the turn's worktree left its start commit", 7),
    ("no_deliverable", "orchestrator_orphaned_children: child state blocks completion (live=worker-0)", 1),
    ("rate_limited", "allowance exhausted", 1),
    ("timeout", "process deadline exceeded", 1),
])
def test_failed_turn_successor_adopts_live_runs_without_erasing_fault(
    turn_dispatch, failed_turn, monitor, status, reason, count,
):
    """A failed lead strands live workers (turn-a1-lead3 had seven), or recovery certifies a false handoff."""
    from lu_machinery.dispatcher import lineage

    dispatch, start = turn_dispatch
    turn, runs, link = failed_turn(status, reason, count)
    for flags in ([], ["--dry-run"]):
        code, error = dispatch("turn-unlinked", "Continue.\n", *flags)
        assert code == 3 and link.strip() in error, error
    successor = start("turn-next", link + "Continue.\n")
    assert monitor.client.stream(STREAM)["lease"]["holder"]["task_id"] == successor["task_id"]
    assert successor[lineage.ADOPTED_CHILDREN_KEY] == runs
    assert lineage.adopter(turn["task_id"])["run_nonce"] == successor["run_nonce"]
    prior = store.read(turn["task_id"])
    for key in ("status", "error", "no_deliverable_reason", store.HANDOFF_RECEIPT_KEY):
        assert prior.get(key) == turn.get(key)
    assert prior["turn_lease_disposition_reason"] == "adopted"
    with pytest.raises(lineage.LineageRefusal):
        lineage.handed_off_by(link.encode(), STREAM)


@pytest.mark.parametrize(("case", "reason"), [
    ("running", "predecessor_not_terminal"),
    ("other_stream", "stream_binding_mismatch"),
    ("unreadable", "unreadable task record turn-a1-lead3.json"),
    ("wrong_digest", "predecessor_lease_mismatch"),
    ("live", "provider_processes_alive"),
    ("unknown", "provider_liveness_unknown"),
    ("worker", "orchestrator_entry_refused"),
    ("second", "predecessor_already_adopted"),
])
def test_failed_turn_successor_refuses_unproven_takeover(
    turn_dispatch, failed_turn, monitor, monkeypatch, case, reason,
):
    """A copied first line must never displace a holder without fresh authority and settlement proof."""
    dispatch, start = turn_dispatch
    turn, _, link = failed_turn()
    kwargs = {}
    if case == "running":
        store.replace({**turn, "status": "running"})
    elif case == "other_stream":
        kwargs["stream"] = OTHER_STREAM
    elif case == "unreadable":
        store.record_path(turn["task_id"]).write_text("{")
    elif case == "wrong_digest":
        link = link.replace(link.split()[-1], "0" * 64)
    elif case in ("live", "unknown"):
        monkeypatch.setattr(worker, "_provider_alive", lambda _record: True if case == "live" else None)
    elif case == "worker":
        monkeypatch.setenv(TASK_ENV, "worker-0")
    elif case == "second":
        start("turn-next", link)
    before = monitor.client.stream(STREAM)["lease"]["lease_digest"]
    code, error = dispatch("turn-refused", link, **kwargs)
    assert code in (2, 3) and reason in error, error
    assert monitor.client.stream(STREAM)["lease"]["lease_digest"] == before
    assert not store.record_path("turn-refused").exists()


def test_successor_refuses_a_claim_without_generation(turn_dispatch, failed_turn, monitor, monkeypatch):
    """A missing generation must neither crash admission nor let an unproven successor start."""
    dispatch, _ = turn_dispatch
    _, _, link = failed_turn()
    monkeypatch.setattr(host_admission, "claim_turn", lambda *a, **kw: {"lease": {"stream_id": STREAM}})
    code, error = dispatch("turn-unproven", link)
    assert code == 3 and "successor_lease_generation_invalid" in error, error
    assert not store.record_path("turn-unproven").exists()
    assert monitor.client.stream(STREAM)["lease"]["lease_digest"] == link.split()[-1]


@pytest.mark.parametrize("receipt", [False, True])
def test_refused_successor_can_retry_the_same_link(turn_dispatch, failed_turn, monitor, monkeypatch, receipt):
    """A refusal after lease release must not strand workers by treating the failed launch as adoption."""
    from lu_machinery.dispatcher import lineage
    from lu_machinery.orchestration.worktree_claims import WorktreeLockError

    dispatch, start = turn_dispatch
    turn, runs, link = failed_turn()
    if receipt:
        reason = "orchestrator_handoff: turn handed off (handoff_ref=note)"
        tid, nonce = turn["task_id"], turn["run_nonce"]
        receipt_id = store.handoff_receipt_id(STREAM, tid, nonce, "note", "handoff")
        turn[store.HANDOFF_RECEIPT_KEY] = dict(
            schema=store.HANDOFF_RECEIPT_SCHEMA, receipt_id=receipt_id, stream=STREAM, task_id=tid,
            run_nonce=nonce, handoff_ref="note", outcome="handoff", recorded_at=turn["finished_at"])
        store.replace({**turn, "no_deliverable_reason": reason, "error": reason})
        link = f"Successor-of: {tid} {nonce} {receipt_id}\n"

    claim = remote.RemoteEpicClient.claim

    def outage_after_release(client, **kwargs):
        if monitor.client.stream(STREAM)["lease"]["state"] == "released":
            raise remote.RemoteUnreachableError("Monitor unavailable before claim")
        return claim(client, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(remote.RemoteEpicClient, "claim", outage_after_release)
        code, error = dispatch("turn-outage", link)
        assert code == 3 and "orchestrator_lease_unknown" in error, error
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert lineage.adopter(turn["task_id"]) is None

    def busy(*args, **kwargs):
        raise WorktreeLockError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(git, "create_worktree", busy)
        code, error = dispatch("turn-abort", link)
        assert code and "busy" in error, error
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert lineage.adopter(turn["task_id"]) is None
    successor = start("turn-retry", link)
    assert successor[lineage.ADOPTED_CHILDREN_KEY] == runs
    assert lineage.adopter(turn["task_id"])["run_nonce"] == successor["run_nonce"]


def test_failed_turn_successor_cannot_replay_link_on_a_free_stream(turn_dispatch, failed_turn, monitor):
    """The first successor's release must not make an old takeover line reusable."""
    from lu_machinery.dispatcher import lineage

    dispatch, start = turn_dispatch
    turn, runs, link = failed_turn()
    successor = start("turn-next", link)
    child = store.read(runs[0]["task_id"])
    child.update(status="done", launch_mode="scope", launch_unit="lu-worker-child", worktree_disposition="removed")
    store.replace(child)
    successor.update(status="done", launch_mode="scope", launch_unit="lu-worker-turn-next", finished_at=store.now())
    store.replace(successor)
    assert worker._release_stream(successor, evidence_lost=False)
    code, error = dispatch("turn-replay", link)
    assert code == 3 and "predecessor_already_adopted" in error, error
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert lineage.adopter(turn["task_id"])["run_nonce"] == successor["run_nonce"]


def test_failed_turn_successor_cannot_skip_a_holder(turn_dispatch, failed_turn, monitor, monkeypatch):
    """Another claim can win and end between the predecessor release and this launcher's one retry."""
    from lu_machinery.dispatcher import lineage

    dispatch, _ = turn_dispatch
    turn, _, link = failed_turn()
    release = host_admission.release_turn

    def intervening_claim(envelope, **kwargs):
        result = release(envelope, **kwargs)
        if kwargs["task_id"] == turn["task_id"]:
            lease, _ = _legacy_claim(monitor.client)
            monitor.client.release(lease)
        return result

    monkeypatch.setattr(host_admission, "release_turn", intervening_claim)
    code, error = dispatch("turn-late", link)
    assert code == 3 and "predecessor_not_last_holder" in error, error
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert lineage.adopter(turn["task_id"]) is None


def test_a_verified_successor_starts_at_once_and_adopts_live_children(
    task_store, monitor, turn_dispatch, tmp_path, monkeypatch, request,
):
    """Defect class: a coordinator that handed off keeps its stream until its last worker ends, so its successor is
    refused for hours and the workers report to a settled turn that nobody reads (turn-kd-opus3); or a missing,
    misplaced, or invalid Successor-of first line is silently ignored without showing the exact line needed (#3494)."""
    from lu_machinery.dispatcher import lineage
    from lu_machinery.fleet_comms import authority
    from lu_machinery.orchestration import coordinator_handoff

    notes = {f"note-turn-{name}": _fresh_note(f"note-turn-{name}") for name in ("first", "second", "third")}
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(_fake_driver_state_cli(tmp_path, notes)))
    dispatch, start = turn_dispatch
    processes = {}
    for name in ("worker-a", "worker-b"):  # two workers that really run
        processes[name] = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        request.addfinalizer(processes[name].communicate)

    def child(task_id, parent, status="running"):
        pid = processes[task_id].pid
        fields = {"pid": pid, "process_start": worker._identity(pid)}
        if status in store.TERMINAL:
            fields.update(launch_mode="scope", launch_unit=f"lu-worker-{task_id}", worktree_disposition="removed")
        _write(dict(schema_version=2, task_id=task_id, agent="claude", mode="workspace-write", status=status,
                    run_nonce=uuid.uuid5(uuid.NAMESPACE_OID, task_id).hex, parent_task_id=parent["task_id"],
                    parent_run_nonce=parent["run_nonce"], parent_stream=STREAM, **fields))
        return store.read(task_id)

    def hand_off(turn):
        """End ``turn`` as its supervisor does; the first line its successor's brief needs."""
        note = f"note-{turn['task_id']}"
        receipt_id = store.handoff_receipt_id(STREAM, turn["task_id"], turn["run_nonce"], note, "handoff")
        turn.update(status="done", error=None, commits_ahead=0, worktree_dirty_on_exit=False, head_sha="5" * 40,
                    worktree_start_sha="5" * 40, launch_mode="scope", launch_unit=f"lu-worker-{turn['task_id']}",
                    provider_pgid=None)
        turn[store.HANDOFF_RECEIPT_KEY] = dict(
            schema=store.HANDOFF_RECEIPT_SCHEMA, receipt_id=receipt_id, stream=STREAM, task_id=turn["task_id"],
            run_nonce=turn["run_nonce"], handoff_ref=note, outcome="handoff", recorded_at=store.now())
        worker._enforce_delivery(turn)
        turn["finished_at"] = store.now()
        store.replace(turn)
        worker._release_stream(turn, evidence_lost=False)
        assert turn["no_deliverable_reason"].startswith("orchestrator_handoff:"), turn["no_deliverable_reason"]
        return f"Successor-of: {turn['task_id']} {turn['run_nonce']} {receipt_id}\n"

    def holder():
        lease = monitor.client.stream(STREAM)["lease"]
        return lease["holder"]["task_id"] if lease["state"] == "active" else None

    first = start("turn-first", "Drive the stream.\n")
    children = [child(name, first) for name in processes]
    runs = [{"task_id": row["task_id"], "run_nonce": row["run_nonce"]} for row in children]
    # A worker relaunched under its own task id also has the run that failed; only the live run is adopted.
    ended = {**children[0], "run_nonce": "e" * 32, "status": "failed", "launch_mode": "scope",
             "launch_unit": "lu-worker-worker-a", "worktree_disposition": "removed"}
    (task_store / "worker-a.20260101T000000000000Z.archived.json").write_text(json.dumps(ended), encoding="utf-8")
    link = hand_off(first)
    assert (holder(), store.read("turn-first")["turn_lease_disposition"]) == ("turn-first", "held")

    # Neither a brief without the link nor one naming another receipt takes the stream over, and the refusal names
    # what is missing or misplaced alongside the exact Successor-of line required first (#3494).
    expected_line = link.strip()
    cases = (
        ("Carry on.\n", "missing Successor-of first line"),
        (f"# Title\n{link}Carry on.\n", "Successor-of must be the first line"),
        (f"  {link}Carry on.\n", "Successor-of must be the first line"),
        (link.replace(link.split()[-1], "f" * 64), "invalid Successor-of first line (handoff_receipt_mismatch)"),
    )
    for brief, expected_reason in cases:
        for flags in (["--dry-run"], []):
            code, error = dispatch("turn-unlinked", brief, *flags)
            assert code == 3 and "children_unsettled: live=worker-a, worker-b" in error
            assert expected_line in error, error
            if not flags:
                assert expected_reason in error, error
    # Nor does the linked successor while a child cannot be read: only live children can be adopted,
    # and the refusal must not falsely blame a valid Successor-of line.
    (unreadable := task_store / "worker-c.json").write_text("{", encoding="utf-8")
    code, unreadable_err = dispatch("turn-second", link)
    assert code == 3 and "Successor-of" not in unreadable_err
    assert worker._release_stream(store.read("turn-first"), evidence_lost=False, adopted=True) is False
    unreadable.unlink()
    assert holder() == "turn-first"

    # The drill: with both workers live, the linked successor starts well inside a minute and takes both over.
    began = time.monotonic()
    second = start("turn-second", link + "Carry on.\n")
    assert time.monotonic() - began < 60
    assert (holder(), second[lineage.ADOPTED_CHILDREN_KEY]) == ("turn-second", runs)
    assert store.read("turn-first")["turn_lease_disposition_reason"] == "adopted"
    assert [store.read(row["task_id"])["status"] for row in runs] == ["running", "running"]
    assert worker._scan_turn_children(second)["live"] == ["worker-a", "worker-b"]
    # Its own next handoff hands them on as active wait handles.
    active, _settled, unproven = coordinator_handoff._child_inventory(second)
    assert ([row["task_id"] for row in active], unproven) == (["worker-a", "worker-b"], [])

    # The successor, and no other turn, reads the reply of a read-only child it adopted.
    (task_store / "worker-a.result").write_bytes(b"found it")
    ended = {**children[0], "mode": "read-only", "status": "done", "result_sha256": hashlib.sha256(b"found it").hexdigest(),
             **{key: second[key] for key in ("repository", "repository_id") if key in second}}
    for caller, reply in (("turn-second", {"result": "found it"}), ("turn-other", {"result_unavailable": "caller_not_parent"})):
        assert worker._direct_child_reply(ended, caller, "turn-first", ended["run_nonce"], ordinary=True) == reply

    # What a worker sends to the turn that started it reaches the successor.
    (plane := tmp_path / "plane").mkdir()

    def report(key):
        with authority.AuthorityService(root=plane) as service:
            return service.publish_message(sender="worker-a", body="done", recipients=("turn-first",),
                                           idempotency_key=key).recipient

    assert report("r1") == "turn-second"

    # A second hand-off passes the same runs on. The last worker to end frees the claim of the turn that holds it then.
    third = start("turn-third", hand_off(second) + "Carry on.\n")
    assert (third[lineage.ADOPTED_CHILDREN_KEY], report("r2")) == (runs, "turn-third")
    hand_off(third)
    for name, held in (("worker-a", "turn-third"), ("worker-b", None)):
        worker._release_parent_stream_if_settled(child(name, first, "done"))
        assert holder() == held
    with pytest.raises(authority.AuthorityRecipientRefused, match="recipient_settled"):
        report("r3")


def test_spawning_and_queued_children_count_as_live_for_handoff_receipt_and_adoption(
    task_store, monitor, tmp_path, monkeypatch,
):
    """Defect class (#3494): a spawning or admission-queued child masks a turn's valid handoff receipt with
    orchestrator_orphaned_children (breaking lineage.handed_off_by with predecessor_handoff_not_verified_at_settlement)
    or is missed during successor adoption."""
    from lu_machinery.dispatcher import lineage, queue
    from lu_machinery.orchestration import coordinator_handoff

    monkeypatch.setenv(
        store.DRIVER_STATE_CLI_ENV,
        str(_fake_driver_state_cli(tmp_path, {
            "note-h1": _fresh_note("note-h1"),
            "note-h2": _fresh_note("note-h2"),
        })),
    )
    monkeypatch.setattr(worker, "_provider_alive", lambda _rec: False)
    monkeypatch.setattr(worker.git, "snapshot_delivery", lambda _spec, _rec: {})
    monkeypatch.setattr(worker.git, "merged_delivery", lambda _rec: None)
    monkeypatch.setattr(worker, "_record_opened_prs", lambda _rec: None)
    monkeypatch.setattr(queue, "_alive", lambda _ticket: True)

    releases: list[dict] = []
    monkeypatch.setattr(host_admission, "release_turn", lambda env, **_kw: (releases.append(env), None)[1])
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    envelope = {"monitor": monitor.base, "lease": {"stream_id": STREAM, "session_id": "s1", "lease_id": "l1",
                                                   "generation": 1, "fencing_token": 1,
                                                   "holder": {"agent": "claude", "harness": "orchestrator-turn",
                                                              "instance_id": "turn-run", "task_id": "turn-first",
                                                              "process_id": 12345, "holder_kind": "process",
                                                              "host_id": None},
                                                   "expires_at": expires, "ttl_seconds": 3600}}

    turn_nonce = "1" * 32
    turn = _orchestrator_record(
        "turn-first", run_nonce=turn_nonce, status="running",
        started_at="2026-01-01T00:00:00+00:00",
        worktree_base_sha="a" * 40, worktree_start_sha="a" * 40, head_sha="a" * 40,
        commits_ahead=0, worktree_dirty_on_exit=False,
        launch_mode="scope", launch_unit="lu-worker-turn-first", turn_lease=envelope,
    )
    _write(turn)
    monkeypatch.setenv(TASK_ENV, "turn-first")
    receipt = store.record_handoff_receipt("turn-first", turn_nonce, STREAM, "note-h1", outcome="handoff")

    spawn_nonce = "2" * 32
    queue_nonce = "3" * 32
    _write(dict(
        schema_version=2, task_id="child-spawning", agent="codex", mode="workspace-write",
        status="spawning", run_nonce=spawn_nonce, parent_task_id="turn-first",
        parent_run_nonce=turn_nonce, parent_stream=STREAM,
    ))
    qdir = task_store / queue.DIRECTORY
    qdir.mkdir(parents=True, exist_ok=True)
    (qdir / "queued-child.json").write_text(json.dumps({
        "file": "queued-child.json", "task_id": "child-queued", "run_nonce": queue_nonce,
        "agent": "codex", "model": "gpt-6.2-sol", "mode": "workspace-write", "repo": "machinery",
        "pr": None, "pinned_head": None, "limits": ["write_workers"], "tries": 1,
        "turn": turn_nonce, "review": False, "queued_at": "2026-01-01T00:05:00+00:00",
        "pid": os.getpid(), "process_start": "boot:1", "cancelling": False,
    }), encoding="utf-8")

    # Settlement must preserve the verified orchestrator_handoff disposition and hold the lease for both children.
    settled = store.read("turn-first")
    settled.update(status="done", finished_at=store.now())
    worker._enforce_delivery(settled)
    store.replace(settled)
    assert worker._release_stream(settled, evidence_lost=False) is False

    assert settled["status"] == "no_deliverable"
    assert settled["no_deliverable_reason"] == "orchestrator_handoff: turn handed off (handoff_ref=note-h1)"
    assert settled["orphaned_child_tasks"] == ["child-queued", "child-spawning"]
    assert [(row["task_id"], row["status"]) for row in settled["child_tasks"]] == [
        ("child-queued", "queued"),
        ("child-spawning", "spawning"),
    ]
    assert settled["turn_lease_disposition"] == "held"
    assert settled["turn_lease_disposition_reason"] == "children_unsettled: live=child-queued, child-spawning"
    assert releases == []

    # A verified successor adopts both children and frees the predecessor's lease.
    prompt = f"Successor-of: turn-first {turn_nonce} {receipt['receipt_id']}\nCarry on.\n".encode()
    assert lineage.handed_off_by(prompt, STREAM)["task_id"] == "turn-first"
    successor = _orchestrator_record("turn-second", run_nonce="4" * 32, status="running")
    adopted_from = lineage.adopt(successor, prompt)
    assert adopted_from is not None and adopted_from["task_id"] == "turn-first"
    expected_adopted = [
        {"task_id": "child-queued", "run_nonce": queue_nonce},
        {"task_id": "child-spawning", "run_nonce": spawn_nonce},
    ]
    assert sorted(successor[lineage.ADOPTED_CHILDREN_KEY], key=lambda r: r["task_id"]) == expected_adopted
    assert worker._release_stream(store.read("turn-first"), evidence_lost=False, adopted=True) is True
    assert len(releases) == 1

    # The successor sees both adopted children in its live scan and child inventory.
    assert worker._scan_turn_children(successor)["live"] == ["child-queued", "child-spawning"]
    active, _settled_c, unproven = coordinator_handoff._child_inventory(successor)
    assert active == [{"task_id": "child-queued", "run_nonce": queue_nonce, "status": "queued"}]
    assert unproven == [{"task_id": "child-spawning", "run_nonce": spawn_nonce, "status": "spawning", "reason": "not_started"}]

    # F2: Cancelling an adopted queued child via real queue.cancel settles it as pre-launch terminal
    # so the successor verifies its own handoff receipt and releases the stream lease once the remaining
    # spawning child settles (never stuck in unknown).
    cancelled_rec = queue.cancel("child-queued", queue_nonce)
    assert cancelled_rec is not None and cancelled_rec["status"] == "cancelled"
    _write(dict(
        schema_version=2, task_id="child-spawning", agent="codex", mode="workspace-write",
        status="done", run_nonce=spawn_nonce, parent_task_id="turn-first",
        parent_run_nonce=turn_nonce, parent_stream=STREAM,
        launch_mode="scope", launch_unit="lu-worker-child-spawning", pid=os.getpid(), process_start="boot:1",
    ))
    succ_env = {**envelope, "lease": {**envelope["lease"], "lease_id": "l2",
                                      "holder": {**envelope["lease"]["holder"], "task_id": "turn-second"}}}
    successor.update(
        started_at="2026-01-01T00:00:00+00:00",
        worktree_base_sha="a" * 40, worktree_start_sha="a" * 40, head_sha="a" * 40,
        commits_ahead=0, worktree_dirty_on_exit=False,
        launch_mode="scope", launch_unit="lu-worker-turn-second", turn_lease=succ_env,
    )
    _write(successor)
    monkeypatch.setenv(TASK_ENV, "turn-second")
    store.record_handoff_receipt("turn-second", successor["run_nonce"], STREAM, "note-h2", outcome="handoff")
    succ_settled = store.read("turn-second")
    succ_settled.update(status="done", finished_at=store.now())
    worker._enforce_delivery(succ_settled)
    store.replace(succ_settled)
    assert succ_settled["status"] == "no_deliverable"
    assert succ_settled["no_deliverable_reason"] == "orchestrator_handoff: turn handed off (handoff_ref=note-h2)"
    assert "unknown_child_tasks" not in succ_settled
    assert worker._release_stream(succ_settled, evidence_lost=False) is True
    assert len(releases) == 2

    # F3: Truncated ticket JSON or unreadable admission-queue directory fails closed into unreadable.
    (qdir / "truncated.json").write_text("{", encoding="utf-8")
    assert f"{queue.DIRECTORY}/truncated.json" in worker._scan_turn_children(successor)["unreadable"]
    (qdir / "truncated.json").unlink()
    if os.geteuid() != 0:
        qdir.chmod(0o000)
        try:
            assert queue.DIRECTORY in worker._scan_turn_children(successor)["unreadable"]
        finally:
            qdir.chmod(0o700)


# --- the turn's bounds --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hard_timeout", "timing"),
    [
        (7200, (7800, 8490)),
        (1.5, (602, 1292)),  # fractions round up, never down
        (85110, (85710, 86400)),  # the largest deadline whose lease fits Monitor's limit
        (85110.5, None),
        (86400, None),
        (0, None),
        (-1, None),
        (float("nan"), None),
        (float("inf"), None),
        (True, None),
        ("7200", None),
    ],
)
def test_a_turn_needs_a_finite_deadline_its_lease_covers(hard_timeout, timing):
    """Defect class T5: a zero, negative, non-finite, fractional or oversized --hard-timeout gives a turn an unbounded
    scope or a lease TTL shorter than its run and stop, or one Monitor refuses."""
    if timing is None:
        with pytest.raises(ValueError, match=r"^orchestrator_timeout_refused: "):
            host_admission.turn_timing(hard_timeout)
    else:
        assert host_admission.turn_timing(hard_timeout) == timing
        runtime, ttl = timing
        assert ttl - runtime == (host_admission.TURN_SETUP_BUDGET_S + host_admission.TURN_STOP_TIMEOUT_S
                                 + host_admission.TURN_TTL_MARGIN_S)


@pytest.mark.parametrize(("remaining", "refused"), [
    (8490, None), (7891, None), (7889, "orchestrator_lease_budget_short"), (-60, "orchestrator_lease_budget_short"),
    (None, "orchestrator_lease_budget_unknown")])
def test_a_delayed_setup_never_starts_a_turn_its_lease_cannot_outlast(remaining, refused):
    """Defect class T5: a setup that ran past its budget (a slow worktree) starts a turn whose lease expires before its
    run and the scope's stop end."""
    expires = None if remaining is None else (datetime.now(UTC) + timedelta(seconds=remaining)).isoformat()
    reason = host_admission.turn_launch_refusal({"lease": {"expires_at": expires}}, 7800)
    assert (reason or "").startswith(refused or ""), reason
    assert (reason is None) is (refused is None)


def test_a_turn_launch_passes_its_bounds_and_refuses_fallback(monkeypatch, tmp_path):
    """Defect class T5: the turn's scope bounds never reach systemd-run, or a turn's supervisor starts as a plain
    process when its scope cannot start."""
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    seen = []

    def spawn(cmd, **kwargs):
        seen.append(kwargs)
        raise dispatch_isolation.DispatchIsolationError("forced: no scope")

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    for limits in ((7800, 30, 1234.5), None):
        with pytest.raises(admission.LaunchRefused) as refused:
            admission.spawn_supervisor(["true"], task_id="turn-1", run_nonce="n", cwd=tmp_path, stderr=None,
                                       stderr_log=tmp_path / "log", env={}, scope_limits=limits)
        assert refused.value.never_started is False
    bounded, ordinary = seen
    assert (bounded["allow_fallback"], bounded["runtime_max_s"], bounded["stop_timeout_s"], bounded["start_by"]) == (
        False, 7800, 30, 1234.5)
    assert not {"allow_fallback", "runtime_max_s", "stop_timeout_s", "start_by"} & set(ordinary)  # others unchanged


# --- writers ------------------------------------------------------------------------------------------------------


def test_no_task_borrows_a_turn_tree(task_store, tmp_path, monkeypatch):
    """Defect class T6: a --cwd task attaches to an orchestrator turn's tree because the turn's record is missing,
    archived, damaged or lost its orchestrator key, so the turn's tree changes after it was judged."""
    trees = tmp_path / "trees"
    assert host_admission.turn_tree_refusal(trees / "turn-1").startswith("orchestrator_turn_writer_refused")  # no record
    for alias in (trees / "turn-1" / "sub" / "..", trees / "turn-1" / "."):  # any spelling of the turn's tree
        assert host_admission.turn_tree_refusal(alias).startswith("orchestrator_turn_writer_refused"), alias
    _write(_orchestrator_record("turn-1"))
    assert host_admission.turn_tree_refusal(trees / "turn-1").startswith("orchestrator_turn_writer_refused")
    _write(_orchestrator_record("legacy-turn"))  # a turn from before the reserved prefix
    assert f"orchestrator turn on {STREAM}" in host_admission.turn_tree_refusal(trees / "legacy-turn")
    store.record_path("damaged").write_text("{")
    assert "cannot be read" in host_admission.turn_tree_refusal(trees / "damaged")
    archive = task_store / "archive"
    archive.mkdir()
    store._write(archive / "archived-turn.json", _orchestrator_record("archived-turn"))
    assert f"orchestrator turn on {STREAM}" in host_admission.turn_tree_refusal(trees / "archived-turn")
    real_lstat = os.lstat

    def denied(path, *args, **kwargs):  # what an unreadable store directory answers (3.14 is_file() hides it)
        if os.fspath(path).endswith("hidden-turn.json"):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", denied)
        assert "cannot be read" in host_admission.turn_tree_refusal(trees / "hidden-turn")
    ordinary = _orchestrator_record("masked")
    ordinary.pop("orchestrator")
    store._write(archive / "masked.json", ordinary)
    store.record_path("masked").mkdir()  # a hot entry that is no record: the archived one never stands in
    assert "cannot be read" in host_admission.turn_tree_refusal(trees / "masked")
    store.record_path("mismatch").write_text(json.dumps({**ordinary, "task_id": "other"}))  # names another task
    assert "cannot be read" in host_admission.turn_tree_refusal(trees / "mismatch")
    store.record_path("invalid-schema").write_text(json.dumps({"task_id": "invalid-schema", "schema_version": True,
                                                               "status": "running"}))  # damaged record fails closed
    assert "cannot be read" in host_admission.turn_tree_refusal(trees / "invalid-schema")
    # A record observed in the hot store that is gone when read never lets an older archived copy decide.
    store._write(store.record_path("moving-turn"), _orchestrator_record("moving-turn"))
    stale = _orchestrator_record("moving-turn")
    stale.pop("orchestrator")
    store._write(archive / "moving-turn.json", stale)
    real_read_bytes = Path.read_bytes

    def vanishing(path, *args, **kwargs):
        if path == store.record_path("moving-turn"):
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_read_bytes(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", vanishing)
        assert "cannot be read" in host_admission.turn_tree_refusal(trees / "moving-turn")
    # Archive and restore move records under the archive lock, which the lookup holds across both names.
    from lu_machinery.orchestration import task_record_store

    taken = []
    real_lock = task_record_store.task_archive_lock

    def lock(tasks_dir, **kwargs):
        taken.append((tasks_dir, kwargs))
        return real_lock(tasks_dir, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(task_record_store, "task_archive_lock", lock)
        host_admission.turn_tree_refusal(trees / "worker-0")
    assert taken == [(task_store, {})]
    plain = _orchestrator_record("worker-1")
    plain.pop("orchestrator")
    _write(plain)
    for ordinary in ("worker-1", "prior-round", "-not-a-task-id"):  # an ordinary task's, or a tree no record names
        assert host_admission.turn_tree_refusal(trees / ordinary) is None


@pytest.mark.skipif(not os.path.exists("/sys/fs/cgroup/cgroup.controllers"), reason="needs cgroup v2")
def test_the_scope_probe_proves_exit_only_for_a_leaf_scope(task_store, monkeypatch):
    """Defect class: a process moved into a child cgroup of the turn's scope is missing from its cgroup.procs, so
    the probe reports the scope empty and settlement frees the stream."""
    from lu_machinery.orchestration import dispatch_isolation as iso

    own = next(line.split("::", 1)[1] for line in Path("/proc/self/cgroup").read_text().splitlines()
               if line.startswith("0::"))
    parent = own.rpartition("/")[0]  # holds the test's own cgroup as a child, and no process of its own
    procs = Path(f"/sys/fs/cgroup{parent}/cgroup.procs")
    if not parent or not procs.is_file() or procs.read_text().split():
        pytest.skip("the test's cgroup has no parent that holds only child cgroups")
    nonce = "0123456789abcdef0123456789abcdef"
    unit = iso.scope_unit_name("turn", nonce)
    monkeypatch.setattr(worker, "_run_scope_cgroups", lambda *_args: [parent])
    launch = {"task_id": "turn", "run_nonce": nonce, "launch_mode": "scope", "launch_unit": unit,
              "launch_cgroup": iso.scope_cgroup(unit, uid=os.getuid())}
    assert worker._provider_alive(launch) is None


# --- handoff receipt -----------------------------------------------------------------------------------------------


def test_the_receipt_is_written_once_by_the_turn_and_survives_stale_writers(task_store, tmp_path, monkeypatch):
    """Defect class: a second, foreign or late receipt is accepted, or a stale record copy erases it."""
    cli = _fake_driver_state_cli(tmp_path, {"note-1": _fresh_note("note-1"), "note-2": _fresh_note("note-2")})
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(cli))
    record = _orchestrator_record("turn")
    _write(record)
    args = ("turn", record["run_nonce"], STREAM, "note-1")
    with pytest.raises(ValueError, match="only the orchestrator turn itself"):
        store.record_handoff_receipt(*args)
    monkeypatch.setenv(TASK_ENV, "turn")
    with pytest.raises(ValueError, match="not an orchestrator turn on this stream"):
        store.record_handoff_receipt("turn", record["run_nonce"], OTHER_STREAM, "note-1")
    with pytest.raises(ValueError, match="run nonce mismatch"):
        store.record_handoff_receipt("turn", "other-nonce", STREAM, "note-1")
    with pytest.raises(ValueError, match="--handoff-ref"):
        store.record_handoff_receipt("turn", record["run_nonce"], STREAM, "note 1")
    receipt = store.record_handoff_receipt(*args)
    assert receipt["receipt_id"] == store.handoff_receipt_id(STREAM, "turn", record["run_nonce"], "note-1", "done")
    assert receipt["outcome"] == "done"
    assert store.record_handoff_receipt(*args) == receipt  # an identical retry
    with pytest.raises(ValueError, match="handoff_receipt_conflict"):
        store.record_handoff_receipt("turn", record["run_nonce"], STREAM, "note-2")
    store.replace(record)  # the supervisor's stale in-memory copy has no receipt
    assert store.read("turn")[store.HANDOFF_RECEIPT_KEY] == receipt
    plain = _orchestrator_record("worker")
    plain.pop("orchestrator")
    _write(plain)
    monkeypatch.setenv(TASK_ENV, "worker")
    with pytest.raises(ValueError, match="not an orchestrator turn"):
        store.record_handoff_receipt("worker", plain["run_nonce"], STREAM, "note-1")
    late = _orchestrator_record("late", settling_at=store.now())  # an active record whose settlement began
    _write(late)
    monkeypatch.setenv(TASK_ENV, "late")
    with pytest.raises(ValueError, match="settlement has started"):
        store.record_handoff_receipt("late", late["run_nonce"], STREAM, "note-1")
    # A stored receipt that fails validation is never returned as an identical retry.
    partial = _orchestrator_record("partial")
    partial[store.HANDOFF_RECEIPT_KEY] = {key: value for key, value in receipt.items() if key != "recorded_at"}
    partial[store.HANDOFF_RECEIPT_KEY].update(task_id="partial", run_nonce=partial["run_nonce"], receipt_id=
                                              store.handoff_receipt_id(STREAM, "partial", partial["run_nonce"], "note-1", "done"))
    _write(partial)
    monkeypatch.setenv(TASK_ENV, "partial")
    with pytest.raises(ValueError, match="handoff_receipt_conflict"):
        store.record_handoff_receipt("partial", partial["run_nonce"], STREAM, "note-1")


def _settled(**fields):
    record = _orchestrator_record("turn", status="done", error=None, commits_ahead=0, worktree_dirty_on_exit=False,
                                  head_sha="5" * 40, worktree_start_sha="5" * 40)
    outcome = fields.get("receipt.outcome", "done")
    record[store.HANDOFF_RECEIPT_KEY] = dict(
        schema=store.HANDOFF_RECEIPT_SCHEMA,
        receipt_id=store.handoff_receipt_id(STREAM, "turn", record["run_nonce"], "n1",
                                            outcome if isinstance(outcome, str) else "done"),
        stream=STREAM, task_id="turn", run_nonce=record["run_nonce"], handoff_ref="n1", outcome="done",
        recorded_at=store.now(),
    )
    for key, value in fields.items():
        if key.startswith("receipt."):  # one receipt field changed, or dropped with _MISSING
            record[store.HANDOFF_RECEIPT_KEY][key.removeprefix("receipt.")] = value
            if value is _MISSING:
                record[store.HANDOFF_RECEIPT_KEY].pop(key.removeprefix("receipt."))
        else:
            record[key] = value
    return record


@pytest.mark.parametrize(
    ("change", "status", "reason"),
    [
        ({}, "done", None),
        ({store.HANDOFF_RECEIPT_KEY: None}, "no_deliverable", "orchestrator_handoff_receipt_missing"),
        ({"run_nonce": "replaced"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"orchestrator": {"stream": OTHER_STREAM}}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"worktree_dirty_on_exit": True}, "no_deliverable", "orchestrator_product_write"),
        ({"worktree_dirty_on_exit": None}, "no_deliverable", "orchestrator_product_write"),
        ({"commits_ahead": 1}, "no_deliverable", "orchestrator_product_write"),
        ({"commits_ahead": None}, "no_deliverable", "orchestrator_product_write"),
        ({"head_sha": "a" * 40}, "no_deliverable", "orchestrator_product_write"),  # checked out another commit
        ({"head_sha": None}, "no_deliverable", "orchestrator_product_write"),
        ({"receipt.recorded_at": _MISSING}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "soon"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "2026-11-22T20:00:00+02:00"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "2026-11-22\x0020:00:00+00:00"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "2026-11-22x20:00:00+00:00"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "２026-11-22T20:00:00+00:00"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "2026-13-22T20:00:00+00:00"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"receipt.recorded_at": "2026-11-22T20:00:00Z"}, "done", None),
        ({"receipt.extra": "field"}, "no_deliverable", "orchestrator_handoff_receipt_invalid"),
        ({"status": "failed", "error": "provider exited unsuccessfully"}, "failed", None),
    ],
)
def test_a_turn_settles_done_only_on_its_receipt_with_an_untouched_tree(task_store, tmp_path, monkeypatch, change, status, reason):
    """Defect class: a turn settles done without its handoff, with product writes, or through a merged PR."""
    cli = _fake_driver_state_cli(tmp_path, {"n1": _fresh_note("n1")})
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(cli))
    monkeypatch.setattr(git, "merged_delivery", lambda _record: pytest.fail("merged delivery consulted"))
    record = _settled(**change)
    if change.get(store.HANDOFF_RECEIPT_KEY, ...) is None:
        record.pop(store.HANDOFF_RECEIPT_KEY)
    worker._enforce_delivery(record)
    assert record["status"] == status
    assert (record.get("no_deliverable_reason") or "").startswith(reason or "")
    assert record["owned_path_grants_used"] == []


# --- product writes ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["staged", "push"])
def test_the_commit_and_push_hooks_refuse_every_write_by_a_turn(task_store, tmp_path, monkeypatch, capsys, stage):
    """Defect class: an orchestrator turn (empty owned paths: 'unrestricted') commits or pushes a product change."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    with AuthorityService(root=tmp_path / "plane"):
        pass
    tree = tmp_path / "turn-tree"
    tree.mkdir()
    run_git(tree, "init", "-q", "-b", "main")
    elsewhere = tmp_path / "child-tree"
    elsewhere.mkdir()
    run_git(elsewhere, "init", "-q", "-b", "main")
    _write(_orchestrator_record("turn", worktree_path=str(tree)))
    monkeypatch.setenv(TASK_ENV, "turn")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    for root in (tree, elsewhere):  # its own tree, and any other tree its processes reach
        assert ownership.main(["--worktree", str(root), stage]) == 1
        assert "orchestrator turn writes no product change" in capsys.readouterr().err
    plain = _orchestrator_record("worker", worktree_path=str(tree))
    plain.pop("orchestrator")
    _write(plain)
    monkeypatch.setenv(TASK_ENV, "worker")
    assert ownership.main(["--worktree", str(tree), stage]) == 0  # unchanged: empty owned paths stay unrestricted


def test_cleanup_never_salvages_or_publishes_a_rejected_turn(monkeypatch):
    """Defect class: scheduled cleanup commits and pushes the edits settlement refused (salvage, merged delivery)."""
    seen = {}
    monkeypatch.setattr(worker, "_stop_task_services", lambda _record: None)
    monkeypatch.setattr(worker.scratch, "settleable", lambda _record: False)
    monkeypatch.setattr(worker, "_reap_worktree", lambda _record, patience=0, salvage=False, **kwargs: seen.update(
        salvage=salvage, **kwargs))
    monkeypatch.setattr(git, "merged_delivery", lambda _record: pytest.fail("merged delivery consulted"))
    worker._reap_settled(_settled(status="no_deliverable", worktree_dirty_on_exit=True), salvage=True)
    assert seen == {"salvage": False, "verified_merged_head": None, "keep_reason": None}  # never kept for a recheck
    monkeypatch.setattr(git, "merged_delivery", lambda _record: None)
    plain = _settled(status="no_deliverable")
    plain.pop("orchestrator")
    worker._reap_settled(plain, salvage=True)
    assert seen["salvage"] is True  # unchanged for every other task


@pytest.mark.parametrize(
    ("launch_mode", "service_stop", "alive", "unproven"),
    [
        ("scope", None, False, False),  # services and processes ended and proven gone: the snapshot is final
        ("scope", None, True, True),
        ("scope", None, None, True),
        ("scope", "false", False, True),  # a service the turn started is its own unit, not in the scope probe
        ("popen-fallback", None, False, True),  # a descendant can leave the fallback launch's process group
        (None, None, False, True),
    ],
)
def test_a_turn_tree_is_judged_only_once_its_processes_are_proven_gone(task_store, monkeypatch, launch_mode,
                                                                        service_stop, alive, unproven):
    """Defect class: a leftover process or service writes the tree after delivery's snapshot, and the turn is done."""
    monkeypatch.setattr(worker, "SETTLE_PATIENCE", 0)
    monkeypatch.setattr(worker, "_end_own_scope", lambda _record: None)
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: alive)

    def stop_services(record):
        if service_stop is not None:
            record["task_service_stops"] = [{"unit": "lu-task-x.service", "postcondition": service_stop}]

    monkeypatch.setattr(worker, "_stop_task_services", stop_services)
    assert worker._turn_tree_unproven(_settled(launch_mode=launch_mode)) is unproven


def test_a_turn_gets_no_path_grant(task_store, tmp_path, monkeypatch):
    """Defect class: a coordinator grant gives an orchestrator turn product scope."""
    _write(_orchestrator_record("turn", worktree_path=str(tmp_path)))
    monkeypatch.delenv(TASK_ENV, raising=False)
    with pytest.raises(ValueError, match="refused for orchestrator turns"):
        store.grant_paths("turn", "nonce-turn", ["docs/x.md"], "reason", "approval")


# --- the turn end to end: lease, child linkage, receipt, settlement -----------------------------------------------


# Loaded by the sandbox interpreter's site (a .pth import), so the dispatcher subprocess sees it: a turn's bounded
# launch is recorded and started as a plain process that claims to be its scope (CI has no user manager). Every
# other launch keeps the sandbox's forced fallback. The double cannot prove the turn's processes gone, which is the
# point: settlement then keeps the lease.
_SCOPE_DOUBLE = '''
import json, os
if os.environ.get("TURN_SCOPE_DOUBLE_LOG"):
    from lu_machinery.orchestration import dispatch_isolation as iso

    _real_spawn = iso.spawn_detached_worker
    iso._probe_uncached = lambda *_a, **_k: iso.ProbeResult(ready=True)

    def _spawn(cmd, *, task_id, run_nonce, popen, env=None, stdin=None, stdout=None, stderr=None, **kwargs):
        if kwargs.get("runtime_max_s") is None:
            return _real_spawn(cmd, task_id=task_id, run_nonce=run_nonce, popen=popen, env=env, stdin=stdin,
                               stdout=stdout, stderr=stderr, probe_env={"LU_DISPATCH_ISOLATION": "fallback"}, **kwargs)
        with open(os.environ["TURN_SCOPE_DOUBLE_LOG"], "a") as log:
            log.write(json.dumps(dict(task_id=task_id, run_nonce=run_nonce, allow_fallback=kwargs["allow_fallback"],
                                      argv=iso.build_scope_argv(["worker"], unit="u", runtime_max_s=kwargs["runtime_max_s"],
                                                                stop_timeout_s=kwargs["stop_timeout_s"]))) + "\\n")
        proc = popen(list(cmd), env=env, stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True,
                     close_fds=True)
        return proc, iso.WorkerLaunch(mode=iso.LAUNCH_SCOPE, unit=iso.scope_unit_name(task_id, run_nonce))

    iso.spawn_detached_worker = _spawn
'''


@pytest.fixture
def turn_box(sandbox, monitor, tmp_path):
    for name in (TASK_ENV, "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC"):
        sandbox.env.pop(name, None)
    sandbox.env["LU_MONITOR_LOOPBACK"] = monitor.base
    cli = _fake_driver_state_cli(tmp_path, {"note-41": _fresh_note("note-41")})
    sandbox.env[store.DRIVER_STATE_CLI_ENV] = str(cli)
    # A turn takes no write slot: no write worker could start at this cap.
    sandbox.env["DISPATCH_MAX_LIVE_WRITE_WORKERS"] = "0"
    # A turn's launch paces its meter, which would defer the duplicate turn before its stream is checked.
    sandbox.env["DISPATCH_MIN_METER_LAUNCH_INTERVAL_S"] = "0"
    site = next(Path(sandbox.python).parent.parent.glob("lib/python*/site-packages"))
    (site / "_turn_scope_double.py").write_text(_SCOPE_DOUBLE)
    (site / "turn-scope-double.pth").write_text("import _turn_scope_double\n")
    launches = sandbox.tasks.parent / "turn-launches.jsonl"

    def run(*args, task_env=None, expected=0, isolated=False):
        env = {**sandbox.env, **({TASK_ENV: task_env} if task_env else {})}
        if isolated:  # the turn's own dispatcher: a host that can isolate it, through the double
            env.pop("LU_DISPATCH_ISOLATION", None)
            env["TURN_SCOPE_DOUBLE_LOG"] = str(launches)
        result = subprocess.run([sandbox.python, "lu_machinery/dispatch.py", *args], cwd=sandbox.repo, env=env,
                                text=True, capture_output=True, timeout=60)
        assert result.returncode == expected, (result.stdout, result.stderr)
        return result

    def turn(task_id, expected=0, stream=STREAM, isolated=True):
        return run("dispatch", "--agent", "sol", "--model", "blocked", "--mode", "orchestrator", "--stream", stream,
                   "--initiator", "claude-cto", "--task-id", task_id, "--prompt", "drive one wave",
                   "--hard-timeout", "600", expected=expected, isolated=isolated)

    sandbox.run, sandbox.turn, sandbox.monitor, sandbox.launches = run, turn, monitor, launches
    return sandbox


def test_a_turn_end_to_end_holds_its_lease_links_children_and_never_shares_its_tree(turn_box):
    """Defect classes T1, T4, T5, T6: a duplicate turn or a legacy launcher shares the stream, the scope runs unbounded
    or as a fallback, a child or another task borrows the turn's tree, a late child of a settled turn starts, or a
    turn whose processes are not proven gone frees its stream."""
    box = turn_box
    # A host that cannot isolate a turn refuses it before its lease is claimed.
    assert "orchestrator_isolation_unavailable" in box.turn("turn-0", expected=3, isolated=False).stderr
    assert box.monitor.store.lease_projection(STREAM) is None
    task_id, nonce = box.turn("turn-1").stdout.splitlines()
    record = store.read("turn-1", tasks_root=box.tasks)
    assert record["orchestrator"] == {"stream": STREAM} and record["mode"] == "workspace-write"
    assert record["research_role"] == "driver"  # role policy sees a driving turn, not only authoring
    lease = box.monitor.client.stream(STREAM)["lease"]
    assert (lease["state"], lease["holder"]["harness"], lease["holder"]["task_id"]) == ("active", "dispatch-turn", "turn-1")
    # Status publishes the envelope only as its digest; the turn record keeps the exact envelope it claimed.
    assert record["turn_lease"]["lease"]["holder"]["instance_id"] == nonce
    assert lease["lease_digest"] == remote.envelope_digest(record["turn_lease"]["lease"])
    assert not {"session_id", "lease_id"} & set(lease) and not {"instance_id", "process_id"} & set(lease["holder"])
    [launch] = [json.loads(line) for line in box.launches.read_text().splitlines()]
    assert (launch["task_id"], launch["run_nonce"], launch["allow_fallback"]) == ("turn-1", nonce, False)
    assert {"--property=RuntimeMaxSec=1200", "--property=TimeoutStopSec=30",
            "--property=KillMode=control-group"} <= set(launch["argv"])
    turn2_err = box.turn("turn-2", expected=3).stderr
    assert f"orchestrator_stream_leased: {STREAM}" in turn2_err and "holder_task=turn-1 status=" in turn2_err
    with pytest.raises(remote.RemoteClaimConflictError, match="turn_lease_uncleared"):
        _legacy_claim(box.monitor.client)
    await_file(box.tasks / "turn-1.started")  # the turn's provider runs, as when it dispatches
    attach = box.run("dispatch", "--agent", "sol", "--model", "echo", "--task-id", "borrower", "--prompt", "edit",
                     "--cwd", record["worktree_path"], task_env="turn-1", expected=2)
    assert "orchestrator_turn_writer_refused: a task an orchestrator turn dispatches cannot borrow" in attach.stderr
    orphan = box.run("dispatch", "--agent", "sol", "--model", "echo", "--task-id", "orphan", "--prompt", "edit",
                     "--cwd", record["worktree_path"], task_env="turn-9", expected=2)  # turn-9 has no record
    assert "orchestrator_turn_writer_refused: a task an orchestrator turn dispatches cannot borrow" in orphan.stderr
    outsider = box.run("dispatch", "--agent", "sol", "--model", "echo", "--task-id", "outsider", "--prompt", "edit",
                       "--cwd", record["worktree_path"], expected=2)
    assert "orchestrator_turn_writer_refused: turn-1 is an orchestrator turn's tree" in outsider.stderr
    child = box.run("dispatch", "--agent", "sol", "--model", "echo", "--task-id", "child-1",
                    "--prompt", "map the flags", task_env="turn-1").stdout.splitlines()
    linked = json.loads(box.run("wait", *child[:1], "--run-nonce", child[1], "--timeout", "15").stdout)
    assert (linked["parent_task_id"], linked["parent_run_nonce"], linked["parent_stream"]) == ("turn-1", nonce, STREAM)
    receipt = json.loads(box.run("handoff-receipt", "turn-1", "--run-nonce", nonce, "--stream", STREAM,
                                 "--handoff-ref", "note-41", task_env="turn-1").stdout)
    assert receipt["schema"] == store.HANDOFF_RECEIPT_SCHEMA and receipt["handoff_ref"] == "note-41"
    _release(box, "turn-1")
    settled = json.loads(box.run("wait", task_id, "--run-nonce", nonce, "--timeout", "60", expected=1).stdout)
    # The double's processes are not in the scope it names, so they are never proven gone before the tree is judged.
    assert (settled["status"], settled["no_deliverable_reason"].split(":")[0]) == (
        "no_deliverable", "orchestrator_tree_unproven"), settled
    assert settled[store.HANDOFF_RECEIPT_KEY] == receipt
    assert settled["child_tasks"] == [{
        "task_id": "child-1", "run_nonce": child[1], "status": "done",
        "started_at": linked["started_at"], "finished_at": linked["finished_at"],
    }]
    assert settled["first_child_dispatched_at"] == linked["started_at"]
    late = box.run("dispatch", "--agent", "sol", "--model", "echo", "--task-id", "child-late", "--prompt", "late",
                   task_env="turn-1", expected=2)
    assert "orchestrator_parent_not_running" in late.stderr
    # Nor afterwards: the settled turn keeps its stream's lease until an operator releases it.
    assert box.monitor.client.stream(STREAM)["lease"]["state"] == "active"
    turn3_err = box.turn("turn-3", expected=3).stderr
    assert "orchestrator_stream_leased" in turn3_err and "holder_task=turn-1 status=no_deliverable" in turn3_err
    box.monitor.store.force_release_remote_session(
        stream_id=STREAM, actor_agent="claude-cto", actor_host_id="host-a", reason="turn-1 scope proven gone"
    )
    assert box.turn("turn-4").stdout.splitlines()[0] == "turn-4"
    _release(box, "turn-4")


# --- DRIVERS-1122 PR 3 lifecycle tests (one CTO-approved test per numbered item) ----------------------------------


def test_live_unknown_or_unreadable_child_blocks_turn_done_keeps_lease_and_records_child_nonces(
    task_store, tmp_path, monkeypatch
):
    """Item 1 defect class: an unknown, unreadable or never-started child lets an orchestrator turn settle done, a
    running child it hands on fails a receipted turn, its stream lease is released while children remain, an AGY
    turn waits out its deadline on children it hands on, or full child nonces are dropped (#1757)."""
    from lu_machinery.dispatcher.types import ParsedResult, TaskSpec

    cli = _fake_driver_state_cli(tmp_path, {"n1": _fresh_note("n1")})
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(cli))
    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM}}
    releases: list[tuple] = []
    monkeypatch.setattr(host_admission, "release_turn", lambda lease, **kwargs: releases.append((lease, kwargs)))
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)

    from lu_machinery.dispatcher import queue

    def _run_case(child_setup):
        for p in task_store.glob("*.json"):
            p.unlink()
        if (qdir := task_store / queue.DIRECTORY).is_dir():
            for p in qdir.glob("*.json"):
                p.unlink()
        releases.clear()
        turn = _settled(**{**_LAUNCHED, "launch_unit": "lu-worker-turn", "turn_lease": envelope})
        _write(turn)
        child_setup(turn)
        worker._enforce_delivery(turn)
        store.replace(turn)
        worker._release_stream(turn, evidence_lost=False)
        return turn, list(releases)

    # 1. Running child of a receipted turn: the turn settles done, lists the child with its full nonce in
    # child_tasks and orphaned_child_tasks, and keeps the lease held for it (#1757).
    full_nonce = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    turn, rel = _run_case(
        lambda t: _write(dict(schema_version=2, task_id="child-live", agent="claude", mode="workspace-write",
                              status="running", run_nonce=full_nonce, parent_task_id=t["task_id"],
                              parent_run_nonce=t["run_nonce"], parent_stream=STREAM))
    )
    assert (turn["status"], turn["error"]) == ("done", None)
    assert "no_deliverable_reason" not in turn
    assert turn["orphaned_child_tasks"] == ["child-live"]
    assert turn["child_tasks"] == [{
        "task_id": "child-live", "run_nonce": full_nonce, "status": "running",
        "started_at": None, "finished_at": None,
    }]
    assert turn["turn_lease_disposition"] == "held"
    assert turn["turn_lease_disposition_reason"] == "children_unsettled: live=child-live"
    assert rel == []
    # A child still spawning or queued counts like a running child: done is allowed and the lease stays held (#3494).
    turn, rel = _run_case(
        lambda t: _write(dict(schema_version=2, task_id="child-spawning", agent="claude", mode="workspace-write",
                              status="spawning", run_nonce=full_nonce, parent_task_id=t["task_id"],
                              parent_run_nonce=t["run_nonce"], parent_stream=STREAM))
    )
    assert (turn["status"], turn["error"]) == ("done", None)
    assert "no_deliverable_reason" not in turn
    assert turn["orphaned_child_tasks"] == ["child-spawning"]
    assert turn["turn_lease_disposition"] == "held"
    assert turn["turn_lease_disposition_reason"] == "children_unsettled: live=child-spawning"
    assert rel == []

    monkeypatch.setattr(queue, "_alive", lambda _ticket: True)
    turn, rel = _run_case(
        lambda t: (
            (task_store / queue.DIRECTORY).mkdir(parents=True, exist_ok=True),
            (task_store / queue.DIRECTORY / "queued.json").write_text(json.dumps({
                "file": "queued.json", "task_id": "child-queued", "run_nonce": full_nonce,
                "turn": t["run_nonce"], "review": False, "queued_at": "2026-01-01T00:05:00+00:00",
                "pid": os.getpid(), "process_start": "boot:1", "cancelling": False,
            }), encoding="utf-8"),
        )
    )
    assert (turn["status"], turn["error"]) == ("done", None)
    assert "no_deliverable_reason" not in turn
    assert turn["orphaned_child_tasks"] == ["child-queued"]
    assert turn["turn_lease_disposition"] == "held"
    assert turn["turn_lease_disposition_reason"] == "children_unsettled: live=child-queued"
    assert rel == []

    # 2. Unknown-status child: blocks done and keeps stream held.
    turn, rel = _run_case(
        lambda t: store.record_path("child-unknown").write_text(json.dumps(dict(
            schema_version=2, task_id="child-unknown", status="mystery", run_nonce=full_nonce,
            parent_task_id=t["task_id"], parent_run_nonce=t["run_nonce"],
        )))
    )
    assert turn["status"] == "no_deliverable"
    assert turn["unknown_child_tasks"] == ["child-unknown"]
    assert turn["turn_lease_disposition"] == "held"
    assert turn["turn_lease_disposition_reason"] == "children_unsettled: unknown=child-unknown"
    assert rel == []

    # 3. Unreadable hot task record: fails closed, blocks done, keeps stream held.
    turn, rel = _run_case(lambda _t: store.record_path("child-corrupt").write_text("{"))
    assert turn["status"] == "no_deliverable"
    assert "child-corrupt.json" in turn["unreadable_child_records"]
    assert turn["turn_lease_disposition"] == "held"
    assert turn["turn_lease_disposition_reason"] == "children_unsettled: unreadable=child-corrupt.json"
    assert rel == []

    # 4. Terminal child still retaining live/unknown processes fails closed (F2); settled terminal child passes.
    turn, rel = _run_case(
        lambda t: _write(dict(schema_version=2, task_id="child-lingering", agent="claude", mode="workspace-write",
                              status="done", run_nonce=full_nonce, parent_task_id=t["task_id"],
                              parent_run_nonce=t["run_nonce"], parent_stream=STREAM,
                              launch_mode="scope", pid=_DEAD_PID, process_start="boot:1",
                              worktree_disposition="retained", worktree_disposition_reason="provider_processes_alive"))
    )
    assert turn["status"] == "done" and turn["orphaned_child_tasks"] == ["child-lingering"] and rel == []
    turn, rel = _run_case(
        lambda t: _write(dict(schema_version=2, task_id="child-liveness-unk", agent="claude", mode="workspace-write",
                              status="done", run_nonce=full_nonce, parent_task_id=t["task_id"],
                              parent_run_nonce=t["run_nonce"], parent_stream=STREAM,
                              launch_mode="scope", pid=_DEAD_PID, process_start="boot:1",
                              worktree_disposition="retained", worktree_disposition_reason="provider_liveness_unknown"))
    )
    assert turn["status"] == "no_deliverable" and turn["unknown_child_tasks"] == ["child-liveness-unk"] and rel == []
    # Malformed non-scalar terminal-child metadata classifies as unknown instead of raising TypeError (F2).
    for bad_field in ({"worktree_disposition_reason": ["bad"]}, {"launch_mode": ["bad"]}):
        turn, rel = _run_case(
            lambda t, bad=bad_field: _write(dict(
                schema_version=2, task_id="child-malformed-meta", agent="claude", mode="workspace-write",
                status="done", run_nonce=full_nonce, parent_task_id=t["task_id"],
                parent_run_nonce=t["run_nonce"], parent_stream=STREAM, **bad,
            ))
        )
        assert turn["status"] == "no_deliverable" and turn["unknown_child_tasks"] == ["child-malformed-meta"] and rel == []

    # Verified pre-launch terminal hold (dispatch_died_after_admission, no pid/launch) is cleared (F14).
    turn, rel = _run_case(
        lambda t: _write(dict(schema_version=2, task_id="child-prelaunch-died", agent="claude", mode="workspace-write",
                              status="crashed", pid=None, process_start=None,
                              returncode_reason="dispatch_died_after_admission", run_nonce=full_nonce,
                              parent_task_id=t["task_id"], parent_run_nonce=t["run_nonce"], parent_stream=STREAM))
    )
    assert turn["status"] == "done" and len(rel) == 1

    turn, rel = _run_case(
        lambda t: _write(dict(schema_version=2, task_id="child-done", agent="claude", mode="workspace-write",
                              status="done", run_nonce=full_nonce, parent_task_id=t["task_id"],
                              parent_run_nonce=t["run_nonce"], parent_stream=STREAM,
                              launch_mode="scope", pid=_DEAD_PID, process_start="boot:1",
                              launch_unit="lu-worker-child-done", worktree_disposition="removed"))
    )
    assert turn["status"] == "done"
    assert turn["child_tasks"] == [{
        "task_id": "child-done", "run_nonce": full_nonce, "status": "done",
        "started_at": None, "finished_at": None,
    }]
    assert turn["turn_lease_disposition"] == "released"
    assert turn["turn_lease_disposition_reason"] == "settled"
    assert len(rel) == 1

    # 5. _agy_follow_up never waits on an orchestrator turn's running children: the turn settles as its provider
    # ended and lists them, while genuine provider failures stay failed (F8, #1757).
    _write(dict(schema_version=2, task_id="child-agy-live", agent="claude", mode="workspace-write",
                status="running", run_nonce=full_nonce, parent_task_id=turn["task_id"],
                parent_run_nonce=turn["run_nonce"], parent_stream=STREAM))
    spec = TaskSpec(turn["task_id"], "agy", "gemini-4-neon-high", "high", "workspace-write",
                    tmp_path, tmp_path / "p.md", tmp_path / "r.md")
    conv, parsed = worker._agy_follow_up(spec, turn, ParsedResult("ok", None, None), started=0.0, hard_timeout=3600.0,
                                         resumes=0, checkpoint=lambda: None)
    assert conv is None and parsed == ParsedResult("ok", None, None)
    agy_done = {**turn, "status": "done", "error": None}
    worker._enforce_delivery(agy_done)
    assert agy_done["status"] == "done" and agy_done["orphaned_child_tasks"] == ["child-agy-live"]
    genuine_fail = {**turn, "status": "failed", "error": "provider exited unsuccessfully", "provider_terminal_failure": True}
    worker._enforce_delivery(genuine_fail)
    assert genuine_fail["status"] == "failed"
    # Terminal AGY provider failure with an active child is never overwritten by _agy_follow_up (F8).
    conv_err, parsed_err = worker._agy_follow_up(
        spec, turn, ParsedResult(None, None, "agy: provider error"), started=0.0, hard_timeout=0.0,
        resumes=0, checkpoint=lambda: None, exit_code=1,
    )
    assert conv_err is None and parsed_err.error == "agy: provider error" and parsed_err.incomplete is False
    conv_err0, parsed_err0 = worker._agy_follow_up(
        spec, turn, ParsedResult(None, None, "agy: missing final text"), started=0.0, hard_timeout=0.0,
        resumes=0, checkpoint=lambda: None, exit_code=0,
    )
    assert conv_err0 is None and parsed_err0.error == "agy: missing final text" and parsed_err0.incomplete is False

    # F15: AGY incomplete=True alongside nonzero exit (e.g. background-work diagnostic + exit 9) returns the
    # resumable conversation when time remains, without waiting on the turn's running children (#1757).
    from lu_machinery.dispatcher.providers import agy as agy_provider

    agy_conv_id = "11111111-2222-3333-4444-555555555555"
    agy_stdout = (
        '{"event":"init","init":{"model":"gemini-4-neon-high"}}\n'
        '{"event":"result","result":{"status":"SUCCESS","response":"Working."}}\n'
    )
    parsed_f15 = agy_provider.parse(agy_stdout, "terminating 1 background task(s)\n", 9, None)
    assert parsed_f15.incomplete is True and parsed_f15.error == "agy: exited with status 9"
    spec.final_file.with_suffix(".log").write_text(f"Created conversation {agy_conv_id}\n", encoding="utf-8")
    waited_children: list[str] = []

    def _finish_child_during_wait(rec, _deadline, _checkpoint):
        waited_children.extend(worker._running_children(rec))
        return []

    monkeypatch.setattr(worker, "_children_at", _finish_child_during_wait)
    conv_f15, out_f15 = worker._agy_follow_up(
        spec, turn, parsed_f15, started=time.monotonic(), hard_timeout=60.0,
        resumes=0, checkpoint=lambda: None, exit_code=9,
    )
    assert waited_children == []
    assert conv_f15 == agy_conv_id and out_f15.incomplete is True

    # Non-regular FIFO symlink in the hot task store fails closed in _scan_turn_children without blocking (F16 class).
    hot_fifo = tmp_path / "hot.fifo"
    os.mkfifo(hot_fifo)
    hot_fifo_link = task_store / "child-fifo.json"
    hot_fifo_link.symlink_to(hot_fifo)
    scan_fifo = worker._scan_turn_children(turn)
    assert "child-fifo.json" in scan_fifo["unreadable"]
    hot_fifo_link.unlink()

    # PR1304-F3: archived and hot runs sharing a task_id with distinct run_nonces are both recorded in child_tasks,
    # while an identical-nonce archive copy deduplicates cleanly.
    reuse_turn = _orchestrator_record("turn-reuse-child", run_nonce="parent-nonce-reuse")
    _write(reuse_turn)
    _write(dict(schema_version=2, task_id="child-reused", agent="claude", mode="workspace-write",
                status="done", run_nonce="nonce-hot-2", parent_task_id="turn-reuse-child",
                parent_run_nonce="parent-nonce-reuse", parent_stream=STREAM,
                launch_mode="scope", pid=_DEAD_PID, process_start="boot:1", worktree_disposition="removed"))
    arch_dir = task_store / "archive"
    arch_dir.mkdir(exist_ok=True)
    (arch_dir / "child-reused.20261123T000000Z.archived.json").write_text(json.dumps(dict(
        schema_version=2, task_id="child-reused", agent="claude", mode="workspace-write",
        status="done", run_nonce="nonce-arch-1", parent_task_id="turn-reuse-child",
        parent_run_nonce="parent-nonce-reuse", parent_stream=STREAM,
        launch_mode="scope", pid=_DEAD_PID, process_start="boot:1", worktree_disposition="removed",
    )), encoding="utf-8")
    (arch_dir / "child-reused.20261123T000001Z.archived.json").write_text(json.dumps(dict(
        schema_version=2, task_id="child-reused", agent="claude", mode="workspace-write",
        status="done", run_nonce="nonce-hot-2", parent_task_id="turn-reuse-child",
        parent_run_nonce="parent-nonce-reuse", parent_stream=STREAM,
        launch_mode="scope", pid=_DEAD_PID, process_start="boot:1", worktree_disposition="removed",
    )), encoding="utf-8")
    reuse_scan = worker._scan_turn_children(reuse_turn)
    assert [(c["task_id"], c["run_nonce"]) for c in reuse_scan["children"]] == [
        ("child-reused", "nonce-arch-1"),
        ("child-reused", "nonce-hot-2"),
    ]
    assert reuse_scan["live"] == [] and reuse_scan["unknown"] == [] and reuse_scan["unreadable"] == []
    # PR1306-F2 R2: a settled hot record never masks a conflicting/malformed archived copy of the same run.
    bad_dup_arch = arch_dir / "child-reused.20261123T000002Z.archived.json"
    bad_dup_arch.write_text(json.dumps(dict(
        schema_version=2, task_id="child-reused", agent="claude", mode="workspace-write",
        status="done", run_nonce="nonce-hot-2", parent_task_id="turn-reuse-child",
        parent_run_nonce="  ", parent_stream=STREAM,
        launch_mode="scope", pid=_DEAD_PID, process_start="boot:1", worktree_disposition="removed",
    )), encoding="utf-8")
    bad_dup_scan = worker._scan_turn_children(reuse_turn)
    assert "child-reused" in bad_dup_scan["unknown"]
    bad_dup_arch.unlink()
    bad_refusal_arch = arch_dir / "child-reused.20261123T000003Z.archived.json"
    bad_refusal_arch.write_text(json.dumps(dict(
        schema_version=2, task_id="child-reused", agent="claude", mode="workspace-write",
        status="failed", run_nonce="nonce-hot-2", never_started_reason="  ",
        parent_task_id="turn-reuse-child", parent_run_nonce="parent-nonce-reuse", parent_stream=STREAM,
    )), encoding="utf-8")
    bad_refusal_scan = worker._scan_turn_children(reuse_turn)
    assert "child-reused" in bad_refusal_scan["unknown"]
    bad_refusal_arch.unlink()
    # PR1306-F1: corrupt/unreadable archived record and unreadable archive dir fail closed in _scan_turn_children.
    corrupt_arch = arch_dir / "corrupt-archived.json"
    corrupt_arch.write_text("{", encoding="utf-8")
    corrupt_scan = worker._scan_turn_children(reuse_turn)
    assert "archive/corrupt-archived.json" in corrupt_scan["unreadable"]
    corrupt_arch.unlink()
    misnamed_arch = arch_dir / "renamed-archived.json"
    misnamed_arch.write_text(json.dumps(dict(
        schema_version=2, task_id="other-id", agent="claude", mode="workspace-write",
        status="done", run_nonce="nonce-other",
    )), encoding="utf-8")
    misnamed_scan = worker._scan_turn_children(reuse_turn)
    assert "archive/renamed-archived.json" in misnamed_scan["unreadable"]
    misnamed_arch.unlink()
    for p in arch_dir.glob("child-reused.*.json"):
        p.unlink()
    arch_dir.rmdir()
    arch_dir.symlink_to(tmp_path / "missing-archive-scan")
    dangling_arch_scan = worker._scan_turn_children(reuse_turn)
    assert "archive" in dangling_arch_scan["unreadable"]
    arch_dir.unlink()

    # PR1306-F2: whitespace in parent_run_nonce, run_nonce, or never_started_reason never hides a child.
    ws_turn = _orchestrator_record("turn-ws-child", run_nonce="parent-nonce-ws")
    _write(ws_turn)
    _write(dict(schema_version=2, task_id="child-ws-parent", agent="claude", mode="workspace-write",
                status="running", run_nonce="cn-ws-1", parent_task_id="turn-ws-child",
                parent_run_nonce="  ", parent_stream=STREAM))
    _write(dict(schema_version=2, task_id="child-ws-padded", agent="claude", mode="workspace-write",
                status="done", run_nonce="cn-ws-2", parent_task_id="turn-ws-child",
                parent_run_nonce=" parent-nonce-ws ", parent_stream=STREAM,
                launch_mode="scope", pid=_DEAD_PID, process_start="boot:1", worktree_disposition="removed"))
    _write(dict(schema_version=2, task_id="child-ws-nonce", agent="claude", mode="workspace-write",
                status="done", run_nonce="   ", parent_task_id="turn-ws-child",
                parent_run_nonce="parent-nonce-ws", parent_stream=STREAM,
                launch_mode="scope", pid=_DEAD_PID, process_start="boot:1", worktree_disposition="removed"))
    _write(dict(schema_version=2, task_id="child-ws-refusal", agent="claude", mode="workspace-write",
                status="failed", run_nonce="cn-ws-4", never_started_reason="   ",
                parent_task_id="turn-ws-child", parent_run_nonce="parent-nonce-ws", parent_stream=STREAM))
    ws_scan = worker._scan_turn_children(ws_turn)
    assert "child-ws-parent" in ws_scan["live"]
    assert {"child-ws-padded", "child-ws-nonce", "child-ws-refusal"}.issubset(set(ws_scan["unknown"]))


def test_handoff_receipt_verifies_driver_state_note_and_non_done_outcomes(task_store, tmp_path, monkeypatch):
    """Item 2 defect class: syntax-only handoff receipt certifies missing, wrong-kind, wrong-lane, dropped or reused
    notes, or settles blocked/handoff runs as done."""
    past = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
    future = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
    notes = {
        "note-wrong-kind": _fresh_note("note-wrong-kind", kind="task"),
        "note-wrong-lane": _fresh_note("note-wrong-lane", lane="atlas"),
        "note-dropped": _fresh_note("note-dropped", status="dropped"),
        "note-completed": _fresh_note("note-completed", status="done"),
        "note-bad-alias": _fresh_note("note-bad-alias", alias=["not-a-string"]),
        "note-old": _fresh_note("note-old", created_utc=past),
        "note-future": _fresh_note("note-future", created_utc=future),
        "note-done": _fresh_note("note-done"),
        "note-blocked": _fresh_note("note-blocked"),
        "note-handoff": _fresh_note("note-handoff"),
    }
    cli = _fake_driver_state_cli(tmp_path, notes)
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(cli))

    turn = _orchestrator_record("turn-verify")
    _write(turn)
    monkeypatch.setenv(TASK_ENV, "turn-verify")
    for bad_ref, expected_code in (
        ("note-missing", "orchestrator_handoff_note_missing"),
        ("note-wrong-kind", "orchestrator_handoff_note_wrong_kind"),
        ("note-wrong-lane", "orchestrator_handoff_note_wrong_lane"),
        ("note-dropped", "orchestrator_handoff_note_invalid"),
        ("note-completed", "orchestrator_handoff_note_invalid"),
        ("note-bad-alias", "orchestrator_handoff_note_invalid"),
        ("note-old", "orchestrator_handoff_note_reused"),
        ("note-future", "orchestrator_handoff_note_future"),
    ):
        with pytest.raises(ValueError, match=expected_code):
            store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, bad_ref, outcome="done")

    # Unreadable archived history (corrupt record, dangling archive symlink, dangling record symlink,
    # zero-filled record, or FIFO symlink target) fails closed in both handoff verification and
    # strict_task_inventory without blocking (F3, F11, F16). A non-object JSON file makes no record
    # claim: the record parser calls it foreign and the strict inventory skips it, as list_tasks does.
    archive_dir = task_store / "archive"
    archive_dir.mkdir(exist_ok=True)
    bad_archive = archive_dir / "corrupt-prior.json"
    bad_archive.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="orchestrator_handoff_note_unverified"):
        store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="done")
    bad_archive.unlink()
    dangling_rec = archive_dir / "dangling-child.json"
    dangling_rec.symlink_to(tmp_path / "missing-record.json")
    with pytest.raises(ValueError, match=r"unreadable task record dangling-child\.json"):
        store.strict_task_inventory(include_archive=True)
    with pytest.raises(ValueError, match="orchestrator_handoff_note_unverified"):
        store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="done")
    dangling_rec.unlink()
    array_rec = archive_dir / "array-child.json"
    array_rec.write_text("[]", encoding="utf-8")
    assert [r["task_id"] for r in store.strict_task_inventory(include_archive=True)] == ["turn-verify"]
    array_rec.unlink()
    zeroed_rec = archive_dir / "zeroed-child.json"
    zeroed_rec.write_bytes(b"\x00" * 64)
    with pytest.raises(ValueError, match=r"unreadable task record zeroed-child\.json"):
        store.strict_task_inventory(include_archive=True)
    with pytest.raises(ValueError, match="orchestrator_handoff_note_unverified"):
        store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="done")
    zeroed_rec.unlink()
    fifo_target = tmp_path / "handoff-check.fifo"
    os.mkfifo(fifo_target)
    fifo_link = archive_dir / "fifo-child.json"
    fifo_link.symlink_to(fifo_target)
    with pytest.raises(ValueError, match=r"unreadable task record fifo-child\.json"):
        store.strict_task_inventory(include_archive=True)
    with pytest.raises(ValueError, match="orchestrator_handoff_note_unverified"):
        store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="done")
    fifo_link.unlink()
    archive_dir.rmdir()
    archive_dir.symlink_to(tmp_path / "missing-archive-target")
    with pytest.raises(ValueError, match="orchestrator_handoff_note_unverified"):
        store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="done")
    with pytest.raises(OSError):
        store.strict_task_inventory(include_archive=True)
    archive_dir.unlink()
    assert [r["task_id"] for r in store.strict_task_inventory(include_archive=True)] == ["turn-verify"]

    with pytest.raises(ValueError, match="--outcome"):
        store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="bogus")

    # Record a valid done receipt, then prove a second turn cannot reuse the same handoff_ref.
    done_receipt = store.record_handoff_receipt("turn-verify", turn["run_nonce"], STREAM, "note-done", outcome="done")
    assert done_receipt["outcome"] == "done"
    turn2 = _orchestrator_record("turn-reuse")
    _write(turn2)
    monkeypatch.setenv(TASK_ENV, "turn-reuse")
    with pytest.raises(ValueError, match="orchestrator_handoff_note_reused"):
        store.record_handoff_receipt("turn-reuse", turn2["run_nonce"], STREAM, "note-done", outcome="done")

    # Blocked and handoff outcomes settle non-done with typed reasons; done settles done.
    for ref, outcome, expected_status, expected_prefix in (
        ("note-done", "done", "done", ""),
        ("note-blocked", "blocked", "no_deliverable", "orchestrator_blocked:"),
        ("note-handoff", "handoff", "no_deliverable", "orchestrator_handoff:"),
    ):
        rec = _settled(task_id=f"turn-{outcome}", run_nonce=f"nonce-{outcome}")
        rec[store.HANDOFF_RECEIPT_KEY] = dict(
            schema=store.HANDOFF_RECEIPT_SCHEMA,
            receipt_id=store.handoff_receipt_id(STREAM, rec["task_id"], rec["run_nonce"], ref, outcome),
            stream=STREAM, task_id=rec["task_id"], run_nonce=rec["run_nonce"],
            handoff_ref=ref, outcome=outcome, recorded_at=store.now(),
        )
        # Clear prior turn-verify receipt before testing note-done reuse check.
        if ref == "note-done":
            store.record_path("turn-verify").unlink(missing_ok=True)
        worker._enforce_delivery(rec)
        assert rec["status"] == expected_status
        if expected_prefix:
            assert rec["no_deliverable_reason"].startswith(expected_prefix)
            assert rec["error"].startswith(expected_prefix)


def test_orchestrator_turn_exports_unique_inbox_worker_registered_slot_and_session_epic(
    task_store, tmp_path, monkeypatch
):
    """Item 3 defect class: orchestrator turns omit LU_INBOX_WORKER, SESSION_HANDOFF_AGENT or SESSION_EPIC, reuse
    inbox worker ids across runs, or accept unregistered streams."""
    from lu_machinery.dispatcher import environment
    from lu_machinery.dispatcher.types import TaskSpec

    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    spec_a = TaskSpec(
        "turn-env-1", "claude", "claude-opus-5-5", "high", "workspace-write",
        tmp_path, tmp_path / "p", tmp_path / "r",
        options={"orchestrator_stream": STREAM, "orchestrator_run_nonce": "nonce-aaa"},
    )
    spec_b = TaskSpec(
        "turn-env-1", "claude", "claude-opus-5-5", "high", "workspace-write",
        tmp_path, tmp_path / "p", tmp_path / "r",
        options={"orchestrator_stream": STREAM, "orchestrator_run_nonce": "nonce-bbb"},
    )
    env_a = environment.child_env(spec_a)
    env_b = environment.child_env(spec_b)
    assert env_a["SESSION_HANDOFF_AGENT"] == "claude-practice"
    assert env_a["SESSION_EPIC"] == "practice"
    assert env_a["LU_INBOX_WORKER"] != env_b["LU_INBOX_WORKER"]
    assert "nonce-aaa" in env_a["LU_INBOX_WORKER"] and "nonce-bbb" in env_b["LU_INBOX_WORKER"]

    # Stream whose launcher alias lane ("core") differs from SESSION_EPIC ("curriculum-upgrade").
    core_stream = f"epic:{_STREAMS['curriculum-upgrade'][0]}"
    spec_core = TaskSpec(
        "turn-core", "agy", "gemini-4-neon-high", "high", "workspace-write",
        tmp_path, tmp_path / "p", tmp_path / "r",
        options={"orchestrator_stream": core_stream, "orchestrator_run_nonce": "nonce-core"},
    )
    env_core = environment.child_env(spec_core)
    assert env_core["SESSION_HANDOFF_AGENT"] == "gemini-core"
    assert env_core["SESSION_EPIC"] == "curriculum-upgrade"

    # Registered overflow epic resolves via its stream area even when omitted from taxonomy epic_to_area (F6).
    overflow_stream = f"epic:{_STREAMS['epics'][-1]}"
    spec_overflow = TaskSpec(
        "turn-overflow", "claude", "claude-opus-5-5", "high", "workspace-write",
        tmp_path, tmp_path / "p", tmp_path / "r",
        options={"orchestrator_stream": overflow_stream, "orchestrator_run_nonce": "nonce-overflow"},
    )
    env_overflow = environment.child_env(spec_overflow)
    assert env_overflow["SESSION_HANDOFF_AGENT"] == "claude-epics"
    assert env_overflow["SESSION_EPIC"] == "epics"

    # Monitor stream retains legacy provider aliases alongside dedicated slots (F7).
    monitor_stream = f"epic:{_STREAMS['monitor'][0]}"
    for agent_name, model_name, expected_slot in (
        ("claude", "claude-opus-5-5", "claude-monitor"),
        ("codex", "gpt-6.2-sol", "codex-monitor"),
        ("agy", "gemini-4-neon-high", "gemini-monitor"),
    ):
        spec_mon = TaskSpec(
            f"turn-mon-{agent_name}", agent_name, model_name, "high", "workspace-write",
            tmp_path, tmp_path / "p", tmp_path / "r",
            options={"orchestrator_stream": monitor_stream, "orchestrator_run_nonce": f"nonce-mon-{agent_name}"},
        )
        env_mon = environment.child_env(spec_mon)
        assert env_mon["SESSION_HANDOFF_AGENT"] == expected_slot
        assert env_mon["SESSION_EPIC"] == "monitor"

    # Provider without a registered slot on this stream refuses instead of falling back to another seat (F7).
    spec_wrong_slot = TaskSpec(
        "turn-agy-practice", "agy", "gemini-4-neon-high", "high", "workspace-write",
        tmp_path, tmp_path / "p", tmp_path / "r",
        options={"orchestrator_stream": STREAM, "orchestrator_run_nonce": "nonce-wrong-slot"},
    )
    with pytest.raises(ValueError, match="orchestrator_slot_unregistered"):
        environment.child_env(spec_wrong_slot)

    # Ordinary worker exports none of the orchestrator identity vars.
    plain = TaskSpec("worker-1", "claude", "claude-opus-5-5", "high", "workspace-write",
                     tmp_path, tmp_path / "p", tmp_path / "r")
    plain_env = environment.child_env(plain)
    for var in ("LU_INBOX_WORKER", "SESSION_HANDOFF_AGENT", "SESSION_EPIC"):
        assert var not in plain_env

    # Unregistered stream fails closed.
    bad = TaskSpec(
        "turn-bad", "claude", "claude-opus-5-5", "high", "workspace-write",
        tmp_path, tmp_path / "p", tmp_path / "r",
        options={"orchestrator_stream": "epic:999999", "orchestrator_run_nonce": "nonce-bad"},  # allow-hardcoded-epic: unregistered stream refusal
    )
    with pytest.raises(ValueError, match="orchestrator_stream_unregistered"):
        environment.child_env(bad)


def test_bounded_wait_keepalive_never_resets_stdout_silence(task_store, tmp_path):
    """Dispatch wait emits stderr keepalives and returns 124 with JSON; stderr-only noise never resets stdout silence (#1718).

    The silence budget starts at ``Popen``, so it also covers interpreter start-up and the dispatcher import before
    the first keepalive. It stays well below the wait's own ``--timeout``, so a keepalive that reset stdout silence
    would let the wait reach its exit-124 JSON instead of the silence deadline (#2067 merge-group ejection).
    """
    from lu_machinery.dispatcher import watchdog
    from lu_machinery.dispatcher.types import Invocation

    live_child = dict(
        schema_version=2, task_id="child-slow", agent="claude", mode="workspace-write", status="running",
        run_nonce="nonce-slow", pid=os.getpid(), process_start=worker._identity(os.getpid()),
        started_at=store.now(),
    )
    _write(live_child)
    stdout_path = tmp_path / "wait.stdout.log"
    stderr_path = tmp_path / "wait.stderr.log"
    runner_prefix = (
        "from pathlib import Path; from lu_machinery import host_context; "
        f"host_context.DEFAULT_PATH = Path({str(tmp_path / 'absent-host.json')!r}); "
        "from lu_machinery.dispatcher import cli; "
    )
    argv = [
        sys.executable, "-c",
        runner_prefix + "raise SystemExit(cli.main("
        "['wait', 'child-slow', '--run-nonce', 'nonce-slow', '--timeout', '6.0', "
        "'--poll-interval', '0.1', '--keepalive-interval', '0.2']))",
    ]
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"LU_HOST_CONTEXT", "LU_STATE_ROOT", "LEARN_UKRAINIAN_STATE_ROOT"}
    }
    env["LU_TASKS_DIR"] = str(task_store)
    with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
        proc = subprocess.Popen(argv, stdout=out, stderr=err, env=env)
        try:
            inv = Invocation(argv=argv, stdin=None, env=env, final_file=None)
            with pytest.raises(watchdog.DeadlineExpired) as expired:
                watchdog.communicate(
                    proc, inv, stdout_path,
                    hard_timeout=15.0, silence_timeout=3.0, initial_response_timeout=5.0,
                    activity=None, stdout_offset=0,
                )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    assert expired.value.kind == "stdout_silence_timeout"
    assert expired.value.last_output_at is None
    assert "wait keepalive: child-slow status=running" in stderr_path.read_text(encoding="utf-8")

    # Bounded wait itself still emits stderr keepalives and returns exit 124 + JSON when within its silence budget.
    short_argv = [
        sys.executable, "-c",
        runner_prefix + "raise SystemExit(cli.main("
        "['wait', 'child-slow', '--run-nonce', 'nonce-slow', '--timeout', '0.6', "
        "'--poll-interval', '0.1', '--keepalive-interval', '0.2']))",
    ]
    short_out = tmp_path / "wait-short.stdout.log"
    short_err = tmp_path / "wait-short.stderr.log"
    with short_out.open("wb") as out, short_err.open("wb") as err:
        proc = subprocess.Popen(short_argv, stdout=out, stderr=err, env=env)
        try:
            inv = Invocation(argv=short_argv, stdin=None, env=env, final_file=None)
            watchdog.communicate(
                proc, inv, short_out,
                hard_timeout=15.0, silence_timeout=5.0, initial_response_timeout=5.0,
                activity=None, stdout_offset=0,
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    assert proc.returncode == 124
    assert "wait keepalive: child-slow status=running" in short_err.read_text(encoding="utf-8")
    payload = json.loads(short_out.read_text(encoding="utf-8"))
    assert payload["task_id"] == "child-slow" and payload["status"] == "running"


def test_orchestrator_fleet_cap_and_per_turn_child_cap_refuse_excess_dispatches(task_store, tmp_path, monkeypatch):
    """Defect classes: admission counts settled children, overbooks live slots, or accepts an unreadable inventory."""
    # Packaged fleet and per-turn ceilings (PR1299-F1).
    defaults = dispatch_admission.load_thresholds({})
    assert (defaults.max_live_orchestrators, defaults.max_children_per_turn) == (4, 4)
    lower = dispatch_admission.load_thresholds({
        "DISPATCH_MAX_LIVE_ORCHESTRATORS": "1",
        "DISPATCH_MAX_CHILDREN_PER_TURN": "2",
    })
    assert (lower.max_live_orchestrators, lower.max_children_per_turn) == (1, 2)
    with pytest.raises(ValueError, match="DISPATCH_MAX_LIVE_ORCHESTRATORS"):
        dispatch_admission.load_thresholds({"DISPATCH_MAX_LIVE_ORCHESTRATORS": "5"})
    with pytest.raises(ValueError, match="DISPATCH_MAX_CHILDREN_PER_TURN"):
        dispatch_admission.load_thresholds({"DISPATCH_MAX_CHILDREN_PER_TURN": "5"})

    # The fourth turn fits. The fifth is refused even with force_reason.
    live_pid = os.getpid()
    live_ident = worker._identity(live_pid)
    streams = (STREAM, OTHER_STREAM, f"epic:{_STREAMS['devops'][0]}", f"epic:{_STREAMS['monitor'][0]}")
    for idx, stream in enumerate(streams, start=1):
        decision = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
        assert decision.admitted, (idx, decision.failures)
        _write(_orchestrator_record(f"turn-cap-{idx}", pid=live_pid, process_start=live_ident,
                                    orchestrator={"stream": stream}))
    refused = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    assert not refused.admitted and refused.orchestrator_cap_refused is True
    assert not host_admission.allows(refused, force_reason="operator override")  # F9: hard cap
    assert "live orchestrator turns 4/4 reached the cap (DISPATCH_MAX_LIVE_ORCHESTRATORS=4)" in refused.failures

    # PR1304-F2: truncating a live turn record or corrupting its PID (list/bool/None) keeps the
    # live-turn cap closed (outside --force-admission).
    cap2_path = store.record_path("turn-cap-2")
    cap2_saved = cap2_path.read_text(encoding="utf-8")
    cap2_path.write_text("{", encoding="utf-8")
    corrupt_refused = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    assert not corrupt_refused.admitted and corrupt_refused.orchestrator_cap_refused is True
    assert not host_admission.allows(corrupt_refused, force_reason="operator override")
    assert any("orchestrator_cap_unknown:" in f for f in corrupt_refused.failures), corrupt_refused.failures
    for bad_pid in ([123], True, None):
        bad_doc = json.loads(cap2_saved)
        bad_doc["pid"] = bad_pid
        cap2_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        pid_refused = host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
        assert not pid_refused.admitted and pid_refused.orchestrator_cap_refused is True
        assert not host_admission.allows(pid_refused, force_reason="operator override")
        assert any("orchestrator_cap_unknown:" in f for f in pid_refused.failures), pid_refused.failures
    cap2_path.write_text(cap2_saved, encoding="utf-8")

    monkeypatch.setenv("DISPATCH_MAX_LIVE_ORCHESTRATORS", "5")
    with pytest.raises(ValueError, match="DISPATCH_MAX_LIVE_ORCHESTRATORS"):
        host_admission.evaluate("workspace-write", sweep=False, orchestrator=True)
    monkeypatch.delenv("DISPATCH_MAX_LIVE_ORCHESTRATORS")

    # Sidecar-shaped child task IDs are refused before publishing any hold (F1).
    ro_decision = host_admission.evaluate("read-only", sweep=False)
    with (
        pytest.raises(ValueError, match="task_id_refused"),
        host_admission.reserve("child.write-boundary", "read-only", ro_decision, agent="claude",
                               disk_guard=lambda: False),
    ):
        pass

    parent_nonce = "nonce-turn-cap-1"
    linkage = {"parent_task_id": "turn-cap-1", "parent_run_nonce": parent_nonce, "parent_stream": STREAM}
    for i, status in enumerate(("done", "failed", "timeout")):
        _write(dict(schema_version=2, task_id=f"c-{i}", agent="claude", mode="workspace-write",
                    status=status, run_nonce=f"cn-{i}", **linkage))
    arch_dir = task_store / "archive"
    arch_dir.mkdir(exist_ok=True)
    distinct_arch_run = arch_dir / "c-0.20261123T000001Z.archived.json"
    distinct_arch_run.write_text(json.dumps(dict(
        schema_version=2, task_id="c-0", agent="claude", mode="workspace-write",
        status="no_deliverable", run_nonce="cn-0-prior", **linkage,
    )), encoding="utf-8")
    with host_admission.reserve("c-4", "read-only", ro_decision, agent="claude", disk_guard=lambda: False,
                                linkage=linkage) as hold:
        assert hold["status"] == "spawning"

    # Unreadable hot record (dangling symlink or FIFO symlink) fails closed at child admission (PR1299-F2).
    dangling = task_store / "dangling-cap.json"
    dangling.symlink_to(tmp_path / "missing-cap.json")
    with pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_unknown:.*dangling-cap\.json"):
        host_admission.check_turn_child_cap(linkage)
    dangling.unlink()
    cap_fifo = tmp_path / "cap.fifo"
    os.mkfifo(cap_fifo)
    fifo_link = task_store / "fifo-cap.json"
    fifo_link.symlink_to(cap_fifo)
    with pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_unknown:.*fifo-cap\.json"):
        host_admission.check_turn_child_cap(linkage)
    fifo_link.unlink()

    # A linked child with malformed identity, status or refusal evidence blocks admission.
    for bad_id, bad_fields in (
        ("c-ws-parent", {"parent_run_nonce": "  ", "run_nonce": "cn-ok-1"}),
        ("c-bad-status", {"status": "bogus", "run_nonce": "cn-ok-status"}),
        ("c-ws-nonce", {"parent_run_nonce": parent_nonce, "run_nonce": "  "}),
        ("c-ws-refusal", {"parent_run_nonce": parent_nonce, "run_nonce": "cn-ok-2", "never_started_reason": "  "}),
        ("c-ref-ws-parent", {"parent_run_nonce": "  ", "run_nonce": "cn-ok-3", "never_started_reason": "admission_capacity"}),
        ("c-ref-ws-nonce", {"parent_run_nonce": parent_nonce, "run_nonce": "  ", "never_started_reason": "admission_capacity"}),
    ):
        bad_path = task_store / f"{bad_id}.json"
        record = dict(schema_version=2, task_id=bad_id, agent="claude", mode="workspace-write",
                      status="running", parent_task_id="turn-cap-1", parent_stream=STREAM)
        _write({**record, **bad_fields})
        with pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_unknown:"):
            host_admission.check_turn_child_cap(linkage)
        bad_path.unlink()

    for i in range(4):
        _write(dict(schema_version=2, task_id=f"live-{i}", agent="claude",
                    mode="read-only" if i % 2 else "workspace-write",
                    status="spawning" if i % 2 else "running", run_nonce=f"live-nonce-{i}", **linkage))
    with pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_reached:.*4/4"):
        host_admission.check_turn_child_cap(linkage)
    ro_decision = host_admission.evaluate("read-only", sweep=False)
    with (
        pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_reached:.*4/4"),
        host_admission.reserve("c-5", "read-only", ro_decision, agent="claude", disk_guard=lambda: False,
                               force_reason="try override", linkage=linkage),
    ):
        pass
    monkeypatch.setenv("DISPATCH_MAX_CHILDREN_PER_TURN", "5")
    with pytest.raises(host_admission.Refused, match="orchestrator_child_cap_unknown"):
        host_admission.check_turn_child_cap(linkage)
    monkeypatch.delenv("DISPATCH_MAX_CHILDREN_PER_TURN")


@pytest.mark.parametrize(
    "case_name,record_overrides,expected_cap_error",
    [
        ("spawning", {"status": "spawning"}, "orchestrator_child_cap_unknown:"),
        ("active", {"status": "running"}, "orchestrator_child_cap_unknown:"),
        ("invalid_status", {"status": "bogus"}, "orchestrator_child_cap_unknown:"),
        ("terminal_non_refusal", {"status": "done"}, "orchestrator_child_cap_unknown:"),
        ("launch_fields_present", {"status": "failed", "launch_mode": "scope"}, None),
    ],
)
def test_turn_children_count_contradictory_never_started_reason(
    task_store, monkeypatch, case_name, record_overrides, expected_cap_error,
):
    """Defect class: a contradictory refusal marker lets an invalid child record pass admission or settlement."""
    parent_nonce = f"nonce-f5-{case_name}"
    linkage = {"parent_task_id": "turn-f5", "parent_run_nonce": parent_nonce, "parent_stream": STREAM}
    for i in range(3):
        _write(dict(schema_version=2, task_id=f"c-ok-{i}", agent="claude", mode="workspace-write",
                    status="running", run_nonce=f"cn-ok-{i}", **linkage))
    child = dict(
        schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
        run_nonce="cn-contra", never_started_reason="admission_capacity", **linkage,
        **record_overrides,
    )
    _write(child)

    if expected_cap_error is None:
        host_admission.check_turn_child_cap(linkage)
    else:
        with pytest.raises(host_admission.Refused, match=expected_cap_error):
            host_admission.check_turn_child_cap(linkage)
    assert worker._terminal_child_unsettled_state(child) == "unknown"

    if case_name == "invalid_status":
        for non_str_status in (None, 123, True):
            bad = {**child, "status": non_str_status}
            _write(bad)
            with pytest.raises(host_admission.Refused, match="orchestrator_child_cap_unknown:"):
                host_admission.check_turn_child_cap(linkage)
            assert worker._terminal_child_unsettled_state(bad) == "unknown"
    elif case_name == "terminal_non_refusal":
        turn = _orchestrator_record("turn-f5", run_nonce=parent_nonce)
        scan = worker._scan_turn_children(turn)
        assert "c-contra" in scan["unknown"]
    elif case_name == "launch_fields_present":
        for field, value in (
            ("pid", _DEAD_PID),
            ("process_start", "boot:1"),
            ("provider_pgid", _DEAD_PID),
            ("launch_unit", "lu-worker-c-contra"),
            ("launch_cgroup", "/user.slice/lu-worker-c-contra.scope"),
        ):
            other = dict(
                schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
                status="rate_limited", run_nonce="cn-contra", never_started_reason="headroom",
                **linkage, **{field: value},
            )
            _write(other)
            assert dispatch_admission.count_turn_children(task_store, "turn-f5", parent_nonce) == 3
            host_admission.check_turn_child_cap(linkage)
        settled_headroom = dict(
            schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
            status="rate_limited", run_nonce="cn-contra", never_started_reason="headroom",
            pid=_DEAD_PID, process_start="boot:1", launch_mode="scope",
            launch_unit="lu-worker-c-contra", worktree_disposition="removed", **linkage,
        )
        with monkeypatch.context() as mp:
            mp.setattr(worker, "_provider_alive", lambda _rec: False)
            assert worker._terminal_child_unsettled_state(settled_headroom) is None
        for refusal_status in ("failed", "rate_limited"):
            valid_refusal = dict(
                schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
                status=refusal_status, run_nonce="cn-contra", never_started_reason="admission_capacity",
                **linkage,
            )
            _write(valid_refusal)
            assert dispatch_admission.count_turn_children(task_store, "turn-f5", parent_nonce) == 3
            host_admission.check_turn_child_cap(linkage)
            assert worker._terminal_child_unsettled_state(valid_refusal) is None
        # PR1310-F1: an ambiguous terminal launch failure leaves the turn's settlement unknown.
        from lu_machinery.dispatcher import admission
        from lu_machinery.dispatcher.types import TaskSpec

        spec = TaskSpec("c-contra", "claude", "claude-opus-5-5", "high", "workspace-write",
                        task_store, task_store / "p", task_store / "r")
        rec_path = store.record_path("c-contra")
        for err_code in ("dispatch_isolation_failed", "dispatch_fallback_refused"):
            spawning = dict(
                schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
                status="spawning", pid=None, run_nonce="cn-contra", **linkage,
            )
            _write(spawning)
            worker._record_failed_launch(
                rec_path, spec, spawning,
                admission.LaunchRefused("ambiguous", {"status": "failed", "error": f"{err_code}: ambiguous"}, never_started=False),
            )
            ambig = store.read("c-contra")
            assert ambig["launch_mode"] == "scope"
            assert dispatch_admission.classify_never_started_refusal(ambig) == (False, None)
            assert dispatch_admission.count_turn_children(task_store, "turn-f5", parent_nonce) == 3
            host_admission.check_turn_child_cap(linkage)
            assert worker._terminal_child_unsettled_state(ambig) == "unknown"
        # dispatch_isolation_failed without never_started_reason is no longer cleared by _PRE_LAUNCH_TERMINAL_REASONS.
        assert worker._terminal_child_unsettled_state(dict(
            schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
            status="failed", pid=None, run_nonce="cn-contra",
            returncode_reason="dispatch_isolation_failed", **linkage,
        )) == "unknown"
        spawning_unstarted = dict(
            schema_version=2, task_id="c-contra", agent="claude", mode="workspace-write",
            status="spawning", pid=None, run_nonce="cn-contra", **linkage,
        )
        _write(spawning_unstarted)
        worker._record_failed_launch(
            rec_path, spec, spawning_unstarted,
            admission.LaunchRefused("not started", {"status": "failed", "error": "dispatch_isolation_failed: nothing started"}, never_started=True),
        )
        unstarted = store.read("c-contra")
        assert unstarted.get("launch_mode") is None
        assert worker._provider_alive(unstarted) is False
        assert dispatch_admission.classify_never_started_refusal(unstarted) == (True, None)
        assert dispatch_admission.count_turn_children(task_store, "turn-f5", parent_nonce) == 3
        host_admission.check_turn_child_cap(linkage)
        assert worker._terminal_child_unsettled_state(unstarted) is None


def test_unreadable_cgroup_in_fallback_is_never_started(task_store, tmp_path, monkeypatch, driver_scope_detection):
    """PR1310-F2 defect class: pre-launch fallback refusals in _fallback(..., never_started=True) escape as plain
    DispatchIsolationError (or raw UnicodeDecodeError / stderr write error), stamping launch_mode='scope' and
    burning a per-turn child cap slot on a launch that never started."""
    from lu_machinery.dispatcher import admission
    from lu_machinery.dispatcher.types import TaskSpec
    from lu_machinery.orchestration import dispatch_isolation

    parent_nonce = "nonce-pr1310-f2"
    linkage = {"parent_task_id": "turn-f2", "parent_run_nonce": parent_nonce, "parent_stream": STREAM}
    for idx in range(3):
        _write(dict(schema_version=2, task_id=f"c-ok-{idx}", agent="claude", mode="workspace-write",
                    status="running", run_nonce=f"cn-ok-{idx}", **linkage))

    monkeypatch.setattr(
        dispatch_isolation,
        "probe_isolation",
        lambda *_a, **_k: dispatch_isolation.ProbeResult(False, "bus unavailable"),
    )
    original_read_text = Path.read_text

    def _run_child(task_id: str) -> tuple[admission.LaunchRefused, dict, dict]:
        path = store.record_path(task_id)
        spec = TaskSpec(task_id, "claude", "claude-opus-5-5", "high", "workspace-write",
                        tmp_path, path.with_suffix(".prompt"), path.with_suffix(".result"))
        record = dict(
            schema_version=2, task_id=task_id, agent="claude", model="claude-opus-5-5",
            mode="workspace-write", status="spawning", pid=None, run_nonce=f"cn-{task_id}",
            prompt_file=str(spec.prompt_file), result_file=str(spec.final_file), **linkage,
        )
        progress = {"record": False, "started": False}
        with pytest.raises(admission.LaunchRefused) as raised:
            worker.start(spec, record, b"prompt", 60, progress=progress)
        return raised.value, progress, store.read(task_id)

    # 1-3: unreadable, empty, and non-UTF-8 /proc/self/cgroup through the real detector.
    monkeypatch.setattr(dispatch_isolation, "_caller_in_driver_scope", driver_scope_detection)
    for task_id, outcome, expected_fragment in (
        ("c-cg-perm", PermissionError("unavailable"), "caller-cgroup-unavailable"),
        ("c-cg-empty", "", "caller-cgroup-unverifiable"),
        ("c-cg-utf8", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "caller-cgroup-unverifiable"),
    ):
        def _fake_read(self: Path, *args, _outcome=outcome, **kwargs):
            if str(self) == "/proc/self/cgroup":
                if isinstance(_outcome, BaseException):
                    raise _outcome
                return _outcome
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _fake_read)
        exc, progress, saved = _run_child(task_id)
        assert exc.never_started is True, (task_id, exc)
        assert progress.get("refused_before_start") is True, (task_id, progress)
        assert saved["status"] == "failed" and saved["pid"] is None
        assert saved["returncode_reason"] == "dispatch_fallback_refused"
        assert saved["never_started_reason"] == "worker_placement"
        assert expected_fragment in saved["error"]
        assert saved.get("launch_mode") is None, saved
        assert dispatch_admission.classify_never_started_refusal(saved) == (True, None)
        assert dispatch_admission.count_turn_children(task_store, "turn-f2", parent_nonce) == 3
        host_admission.check_turn_child_cap(linkage)
        assert worker._terminal_child_unsettled_state(saved) is None
    monkeypatch.setattr(Path, "read_text", original_read_text)

    # 4: replaced _caller_in_driver_scope seam raising plain DispatchIsolationError.
    def _seam_raises() -> bool:
        raise dispatch_isolation.DispatchIsolationError("fallback-refused: custom-seam")

    monkeypatch.setattr(dispatch_isolation, "_caller_in_driver_scope", _seam_raises)
    exc, progress, saved = _run_child("c-cg-seam")
    assert exc.never_started is True and progress.get("refused_before_start") is True
    assert saved["returncode_reason"] == "dispatch_fallback_refused"
    assert "custom-seam" in saved["error"]
    assert saved.get("launch_mode") is None
    assert dispatch_admission.count_turn_children(task_store, "turn-f2", parent_nonce) == 3
    host_admission.check_turn_child_cap(linkage)
    assert worker._terminal_child_unsettled_state(saved) is None

    # 5: post-start _fallback(..., never_started=False) never upgrades to LaunchNotStarted (C-6991).
    for exc_cls in (dispatch_isolation.DispatchIsolationError, dispatch_isolation.LaunchNotStarted):
        def _post_start_seam(_cls=exc_cls) -> bool:
            raise _cls("fallback-refused: custom-seam")

        monkeypatch.setattr(dispatch_isolation, "_caller_in_driver_scope", _post_start_seam)
        with pytest.raises(dispatch_isolation.DispatchIsolationError, match="custom-seam") as post_start:
            dispatch_isolation._fallback(
                [sys.executable, "-c", "pass"],
                popen=lambda *_a, **_k: pytest.fail("popen must not run when fallback is refused"),
                env={}, stdin=None, stdout=None, stderr=None, reason="systemd-run exited 1",
                allow_fallback=True, user_bus=dispatch_isolation.UserBus(env={}), never_started=False,
            )
        assert not isinstance(post_start.value, dispatch_isolation.LaunchNotStarted)

    # 6: _warn failing on non-UTF-8 / broken sys.stderr never aborts a permitted fallback before popen.
    monkeypatch.setattr(dispatch_isolation, "_caller_in_driver_scope", lambda: False)

    class _BrokenStderr:
        def write(self, text: str) -> int:
            if not text.isascii():
                raise UnicodeEncodeError("ascii", text, 0, 1, "ordinal not in range(128)")
            raise BrokenPipeError("closed")

    monkeypatch.setattr(sys, "stderr", _BrokenStderr())
    seen: list[list[str]] = []
    fake_proc = SimpleNamespace(pid=42, stdin=None)
    proc, launch = dispatch_isolation._fallback(
        [sys.executable, "-c", "pass"],
        popen=lambda argv, **_k: (seen.append(list(argv)), fake_proc)[1],
        env={}, stdin=None, stdout=None, stderr=None, reason="bus unavailable",
        allow_fallback=True, user_bus=dispatch_isolation.UserBus(env={}), never_started=True,
    )
    assert proc is fake_proc and launch.mode == dispatch_isolation.LAUNCH_FALLBACK and len(seen) == 1


def test_scope_runtime_max_stop_labels_timeout_not_client_cancel(task_store, tmp_path, monkeypatch):
    """Item 7 defect class: systemd RuntimeMaxSec SIGTERM on a turn scope is mislabelled as status=cancelled
    'cancelled by client' instead of status=timeout."""
    import signal as _signal

    from lu_machinery.orchestration import dispatch_isolation
    from tests.dispatcher import stub_provider

    monkeypatch.setattr(worker.providers, "load", lambda _agent: stub_provider)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_release_stream", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_turn_tree_unproven", lambda *_a, **_k: False)
    real_scope_runtime_max_expired = dispatch_isolation.scope_runtime_max_expired
    (task_store / "logs").mkdir(exist_ok=True)
    work = tmp_path / "work"
    work.mkdir()

    def _run_with_sigterm(
        task_id: str,
        runtime_max_expired: bool,
        *,
        scope_runtime_max_s: int | None = 1200,
        mark_client_cancel: bool = False,
    ):
        def trigger_sigterm(*_args, **_kwargs):
            if mark_client_cancel:
                cur = store.read(task_id)
                worker._mark_client_cancel(task_id, cur["run_nonce"])
            _signal.raise_signal(_signal.SIGTERM)

        monkeypatch.setattr(worker.headroom, "check_runtime", trigger_sigterm)
        monkeypatch.setattr(
            dispatch_isolation,
            "scope_runtime_max_expired",
            lambda _unit, *, runtime_max_s: runtime_max_expired and type(runtime_max_s) is int and runtime_max_s > 0,
        )
        spec = worker.TaskSpec(
            task_id, "codex", "echo", None, "read-only", work,
            work / f"{task_id}.prompt", task_store / f"{task_id}.result",
        )
        spec.prompt_file.write_bytes(b"prompt")
        record = store.new_record(spec, {"key": "public", "github": "example/public"}, "main",
                                  "a" * 40, {"research_owned_path": []})
        record["prompt_file"] = str(task_store / f"{task_id}.prompt")
        record.update(launch_mode="scope", launch_unit=f"lu-worker-{task_id}-abcd1234")
        if scope_runtime_max_s is not None:
            record["scope_runtime_max_s"] = scope_runtime_max_s
        path = store.create(record, b"prompt")
        worker.supervise(path, {}, 60)
        return json.loads(path.read_text(encoding="utf-8"))

    timed_out = _run_with_sigterm("turn-rmax-timeout", True)
    assert timed_out["status"] == "timeout"
    assert timed_out["kill_reason"] == "scope_runtime_max_timeout"
    assert timed_out["error"] == "scope RuntimeMaxSec exceeded"

    # Client SIGTERM without RuntimeMaxSec confirmation stays cancelled (PR1299-F3).
    client_cancel = _run_with_sigterm("turn-rmax-cancel", False, scope_runtime_max_s=1)
    assert (client_cancel["status"], client_cancel["error"]) == ("cancelled", "cancelled by client")
    assert client_cancel.get("kill_reason") != "scope_runtime_max_timeout"

    # PR1304-F5: ordinary worker scope without scope_runtime_max_s never labels RuntimeMaxSec, and an explicit
    # per-run client cancel marker preserves status=cancelled even if systemd reports timeout.
    ordinary_scope = _run_with_sigterm("worker-no-rmax", True, scope_runtime_max_s=None)
    assert (ordinary_scope["status"], ordinary_scope["error"]) == ("cancelled", "cancelled by client")
    assert ordinary_scope.get("kill_reason") != "scope_runtime_max_timeout"
    explicit_cancel = _run_with_sigterm("turn-explicit-cancel", True, scope_runtime_max_s=1200, mark_client_cancel=True)
    assert (explicit_cancel["status"], explicit_cancel["error"]) == ("cancelled", "cancelled by client")
    assert explicit_cancel.get("kill_reason") != "scope_runtime_max_timeout"

    # PR1304-F5: real scope_runtime_max_expired parser requires Result=timeout, finite RuntimeMaxUSec,
    # SubState=stop-sigterm, and elapsed >= runtime_max_s (rejecting TimeoutStopSec stop-sigkill and short stops).
    import subprocess as _subprocess

    def _probe_show(stdout: str, *, runtime_max_s: int = 1200) -> bool:
        monkeypatch.setattr(
            dispatch_isolation,
            "_run",
            lambda *_a, **_k: _subprocess.CompletedProcess([], 0, stdout, ""),
        )
        return real_scope_runtime_max_expired("lu-worker-x-abcd1234", runtime_max_s=runtime_max_s)

    assert _probe_show(
        "Result=timeout\nRuntimeMaxUSec=20min\nSubState=stop-sigterm\n"
        "ActiveEnterTimestampMonotonic=1000000000\nStateChangeTimestampMonotonic=2200000000\n"
    ) is True
    assert _probe_show(  # TimeoutStopSec escalation to stop-sigkill
        "Result=timeout\nRuntimeMaxUSec=20min\nSubState=stop-sigkill\n"
        "ActiveEnterTimestampMonotonic=1000000000\nStateChangeTimestampMonotonic=2200000000\n"
    ) is False
    assert _probe_show(  # Stopped before RuntimeMaxSec elapsed
        "Result=timeout\nRuntimeMaxUSec=20min\nSubState=stop-sigterm\n"
        "ActiveEnterTimestampMonotonic=1000000000\nStateChangeTimestampMonotonic=1500000000\n"
    ) is False
    assert _probe_show(  # No RuntimeMaxSec configured in systemd
        "Result=timeout\nRuntimeMaxUSec=infinity\nSubState=stop-sigterm\n"
        "ActiveEnterTimestampMonotonic=1000000000\nStateChangeTimestampMonotonic=2200000000\n"
    ) is False

    # Confirmed scope timeout with an active child preserves exact timeout error while recording child diagnostics (PR1299-F3).
    _write(dict(schema_version=2, task_id="child-during-rmax", agent="claude", mode="workspace-write",
                status="running", run_nonce="nonce-child-rmax", parent_task_id="turn-rmax-child"))
    timed_out_child = _run_with_sigterm("turn-rmax-child", True)
    assert timed_out_child["status"] == "timeout"
    assert timed_out_child["kill_reason"] == "scope_runtime_max_timeout"
    assert timed_out_child["error"] == "scope RuntimeMaxSec exceeded"
    assert timed_out_child["orphaned_child_tasks"] == ["child-during-rmax"]

    # PR1304-F5 (R2): if RuntimeMaxSec was confirmed first and a late client cancel marks the exact run before
    # final publication, kill_reason=scope_runtime_max_timeout is cleared and orphaned-child diagnostics apply.
    _write(dict(schema_version=2, task_id="child-during-late-cancel", agent="claude", mode="workspace-write",
                status="running", run_nonce="nonce-child-late-cancel", parent_task_id="turn-late-cancel-wins"))
    real_begin_settlement_r2 = store.begin_settlement

    def settle_with_late_client_cancel(record_arg):
        real_begin_settlement_r2(record_arg)
        worker._mark_client_cancel(record_arg["task_id"], record_arg["run_nonce"])

    monkeypatch.setattr(store, "begin_settlement", settle_with_late_client_cancel)
    late_cancel_wins = _run_with_sigterm("turn-late-cancel-wins", True, scope_runtime_max_s=1200)
    monkeypatch.setattr(store, "begin_settlement", real_begin_settlement_r2)
    assert late_cancel_wins["status"] == "cancelled"
    assert late_cancel_wins.get("kill_reason") is None
    assert late_cancel_wins["error"] == "orphaned_child_tasks: child-during-late-cancel; cancelled by client"

    # Late RuntimeMaxSec SIGTERM after provider watchdog already set status=timeout still records scope cause (F10).
    from lu_machinery.dispatcher.watchdog import DeadlineExpired

    real_begin_settlement = store.begin_settlement

    def raise_watchdog_timeout(*_args, **_kwargs):
        raise DeadlineExpired(["codex"], "stdout_silence_timeout", 60.0)

    def settle_with_late_sigterm(record_arg):
        real_begin_settlement(record_arg)
        _signal.raise_signal(_signal.SIGTERM)

    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "communicate", raise_watchdog_timeout)
    monkeypatch.setattr(store, "begin_settlement", settle_with_late_sigterm)
    monkeypatch.setattr(dispatch_isolation, "scope_runtime_max_expired", lambda _unit, *, runtime_max_s: True)
    spec = worker.TaskSpec(
        "turn-rmax-late", "codex", "echo", None, "read-only", work,
        work / "turn-rmax-late.prompt", task_store / "turn-rmax-late.result",
    )
    spec.prompt_file.write_bytes(b"prompt")
    rec = store.new_record(spec, {"key": "public", "github": "example/public"}, "main",
                           "a" * 40, {"research_owned_path": []})
    rec["prompt_file"] = str(task_store / "turn-rmax-late.prompt")
    rec.update(launch_mode="scope", launch_unit="lu-worker-turn-rmax-late-abcd1234", scope_runtime_max_s=1200)
    path = store.create(rec, b"prompt")
    worker.supervise(path, {}, 60)
    late = json.loads(path.read_text(encoding="utf-8"))
    assert late["status"] == "timeout" and late["kill_reason"] == "scope_runtime_max_timeout"
    assert "RuntimeMaxSec" in late["error"]


def test_scan_turn_children_skips_foreign_json_and_fails_closed_on_damaged_records(
    task_store, tmp_path, monkeypatch
):
    """Defect class: foreign non-record JSON objects (such as *-ac-policy.json, receipts, or []) in hot or
    archived task stores are counted as unreadable by _scan_turn_children, blocking turn completion and lease
    release; damaged, non-strict, non-object or invalid-identity files must still fail closed."""
    cli = _fake_driver_state_cli(tmp_path, {"n1": _fresh_note("n1")})
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(cli))
    envelope = {"monitor": "http://127.0.0.1:8765", "lease": {"stream_id": STREAM}}
    releases: list[tuple] = []
    monkeypatch.setattr(host_admission, "release_turn", lambda lease, **kwargs: releases.append((lease, kwargs)))
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)

    turn = _settled(**{**_LAUNCHED, "launch_unit": "lu-worker-turn", "turn_lease": envelope})
    _write(turn)
    full_nonce = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    _write(dict(
        schema_version=2, task_id="child-settled", agent="claude", mode="workspace-write",
        status="done", run_nonce=full_nonce, parent_task_id=turn["task_id"],
        parent_run_nonce=turn["run_nonce"], parent_stream=STREAM,
        launch_mode="scope", pid=_DEAD_PID, process_start="boot:1",
        launch_unit="lu-worker-child-settled", worktree_disposition="removed",
    ))

    # Foreign non-record JSON files in hot and archive stores must be skipped, not counted unreadable.
    (task_store / "child-ac-policy.json").write_text(
        json.dumps({"schema": "ac-policy.v1", "rules": []}), encoding="utf-8"
    )
    (task_store / "turn.review-state.json").write_text(
        json.dumps({"round": 1, "pr": 42}), encoding="utf-8"
    )
    (task_store / "other-receipt.json").write_text(
        json.dumps({"schema": "proof.v1", "task_id": "unrelated-task"}), encoding="utf-8"
    )
    (task_store / "review-findings.json").write_text(
        json.dumps({"schema_version": "code-review-findings.v1", "findings": []}), encoding="utf-8"
    )
    (task_store / "empty-list.json").write_text("[]", encoding="utf-8")
    arch_dir = task_store / "archive"
    arch_dir.mkdir()
    (arch_dir / "archived-ac-policy.json").write_text(
        json.dumps({"schema": "ac-policy.v1", "archived": True}), encoding="utf-8"
    )
    (arch_dir / "archived-empty-list.json").write_text("[]", encoding="utf-8")

    scan_clean = worker._scan_turn_children(turn)
    assert scan_clean == {
        "children": [{
            "task_id": "child-settled", "run_nonce": full_nonce, "status": "done",
            "started_at": None, "finished_at": None,
        }],
        "live": [],
        "unknown": [],
        "unreadable": [],
    }
    worker._enforce_delivery(turn)
    store.replace(turn)
    worker._release_stream(turn, evidence_lost=False)
    assert turn["status"] == "done"
    assert "unreadable_child_records" not in turn
    assert len(releases) == 1

    # Damaged, non-strict, non-object, symlinked, and invalid-identity/invalid-schema files fail closed.
    (task_store / "bad-truncated.json").write_text("{", encoding="utf-8")
    (task_store / "bad-blank.json").write_text("   \n", encoding="utf-8")
    (task_store / "bad-array.json").write_text("[1, 2]", encoding="utf-8")
    (task_store / "bad-scalar.json").write_text("123", encoding="utf-8")
    (task_store / "bad-foreign-nan.json").write_text('{"x": NaN}', encoding="utf-8")
    (task_store / "bad-legacy-no-id.json").write_text(
        json.dumps({"agent": "claude", "status": "running"}), encoding="utf-8"
    )
    # R1-F1 defect class: a .json symlink to a regular foreign JSON file must still fail closed.
    foreign_target = tmp_path / "external-foreign.json"
    foreign_target.write_text(json.dumps({"schema": "ac-policy.v1", "rules": []}), encoding="utf-8")
    (task_store / "bad-symlink-foreign.json").symlink_to(foreign_target)
    (arch_dir / "arch-symlink-foreign.json").symlink_to(foreign_target)
    # R1-F2 defect class: a partial child record with an invalid string schema_version and lifecycle fields
    # (missing task_id) must fail closed rather than being classified foreign.
    partial_bad_schema = json.dumps({
        "schema_version": "2", "parent_task_id": turn["task_id"], "status": "running", "run_nonce": "rn-partial",
    })
    (task_store / "bad-partial-schema.json").write_text(partial_bad_schema, encoding="utf-8")
    (arch_dir / "arch-partial-schema.json").write_text(partial_bad_schema, encoding="utf-8")
    (arch_dir / "arch-array-record.json").write_text('[{"task_id": "c1"}]', encoding="utf-8")
    (arch_dir / "arch-foreign-inf.json").write_text('{"x": Infinity}', encoding="utf-8")
    (arch_dir / "arch-legacy-no-id.json").write_text(
        json.dumps({"agent": "claude", "status": "done"}), encoding="utf-8"
    )

    scan_bad = worker._scan_turn_children(turn)
    assert scan_bad["unreadable"] == sorted([
        "bad-truncated.json",
        "bad-blank.json",
        "bad-array.json",
        "bad-scalar.json",
        "bad-foreign-nan.json",
        "bad-legacy-no-id.json",
        "bad-symlink-foreign.json",
        "bad-partial-schema.json",
        "archive/arch-symlink-foreign.json",
        "archive/arch-partial-schema.json",
        "archive/arch-array-record.json",
        "archive/arch-foreign-inf.json",
        "archive/arch-legacy-no-id.json",
    ])
    refusal = worker._child_state_refusal(scan_bad)
    assert refusal is not None and refusal.startswith("orchestrator_orphaned_children:")


def test_crashed_child_does_not_block_turn_release_or_mask_handoff_receipt(
    task_store, monitor, tmp_path, monkeypatch,
):
    """Defect class: a dead crashed child holds the parent turn's lease or hides its valid hand-off receipt (#2237)."""
    cli = _fake_driver_state_cli(tmp_path, {
        "note-done": _fresh_note("note-done"),
        "note-handoff": _fresh_note("note-handoff"),
    })
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(cli))
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    monkeypatch.setattr(worker.git, "snapshot_delivery", lambda _spec, _rec: {})
    monkeypatch.setattr(worker.git, "merged_delivery", lambda _rec: None)
    monkeypatch.setattr(worker, "_record_opened_prs", lambda _rec: None)

    # 1. Parent turn with 1 running child + 1 workspace-write crashed child whose dead supervisor is observed via
    # _observe: _observe records worktree_disposition, the crashed child neither masks the valid done receipt nor
    # blocks release once the running child finishes, and timing fields are recorded on the turn.
    parent_hold = _reserve("turn-crash-done", launch={"started": True})
    parent_nonce = parent_hold["run_nonce"]
    assert isinstance(parent_hold.get("turn_lease_held_at"), str)
    assert parent_hold.get("turn_lease_released_at") is None

    crashed_wt = tmp_path / "wt-crashed"
    crashed_wt.mkdir()
    crashed_nonce = uuid.uuid4().hex
    running_nonce = uuid.uuid4().hex
    t_crashed_start = "2026-12-07T08:05:00+00:00"
    t_running_start = "2026-12-07T08:12:00+00:00"
    t_running_finish = "2026-12-07T08:45:00+00:00"
    crashed_child = dict(
        schema_version=2, task_id="child-crashed-obs", agent="claude", provider="claude",
        model="claude-opus-5-5", effort="high", mode="workspace-write", status="running",
        run_nonce=crashed_nonce, parent_task_id="turn-crash-done", parent_run_nonce=parent_nonce,
        parent_stream=STREAM, started_at=t_crashed_start, finished_at=None,
        pid=_DEAD_PID, process_start="boot:dead-1", launch_mode="scope",
        launch_unit="lu-worker-child-crashed-obs", worktree_path=str(crashed_wt),
        prompt_file=str(tmp_path / "p.md"), result_file=str(tmp_path / "r.md"),
        claude_account=None, options={},
    )
    _write(crashed_child)
    observed = worker._observe(store.read("child-crashed-obs"))
    assert observed["status"] == "crashed"
    assert observed.get("worktree_disposition") is not None
    assert store.read("child-crashed-obs")["worktree_disposition"] == observed["worktree_disposition"]

    # A second dead scope workspace-write child without worktree_disposition (e.g. healed under admission lock)
    # is cleared by _terminal_child_unsettled_state, while non-scope fallback without disposition still fails closed.
    healed_nonce = uuid.uuid4().hex
    t_healed_start = "2026-12-07T08:08:00+00:00"
    t_healed_finish = "2026-12-07T08:09:00+00:00"
    healed_child = dict(
        schema_version=2, task_id="child-crashed-healed", agent="claude", mode="workspace-write",
        status="crashed", run_nonce=healed_nonce, parent_task_id="turn-crash-done",
        parent_run_nonce=parent_nonce, parent_stream=STREAM,
        started_at=t_healed_start, finished_at=t_healed_finish,
        pid=_DEAD_PID, process_start="boot:dead-2", launch_mode="scope",
        launch_unit="lu-worker-child-crashed-healed", worktree_path=str(tmp_path / "wt-healed"),
    )
    _write(healed_child)
    assert worker._terminal_child_unsettled_state(healed_child) is None
    assert worker._terminal_child_unsettled_state({**healed_child, "launch_mode": "popen-fallback",
                                                  "provider_pgid": None}) == "unknown"
    with monkeypatch.context() as mp:
        mp.setattr(worker, "_provider_alive", lambda _rec: True)
        assert worker._terminal_child_unsettled_state(healed_child) == "live"

    running_child = dict(
        schema_version=2, task_id="child-still-running", agent="claude", mode="workspace-write",
        status="running", run_nonce=running_nonce, parent_task_id="turn-crash-done",
        parent_run_nonce=parent_nonce, parent_stream=STREAM,
        started_at=t_running_start, finished_at=None, pid=_DEAD_PID, process_start="boot:3",
    )
    _write(running_child)

    parent = store.read("turn-crash-done")
    parent.update(
        status="done", launch_mode="scope", launch_unit="lu-worker-turn-crash-done",
        provider_pgid=None, started_at="2026-12-07T08:00:00+00:00", finished_at=store.now(),
        error=None, commits_ahead=0, worktree_dirty_on_exit=False,
        worktree_base_sha="a" * 40, worktree_start_sha="a" * 40, head_sha="a" * 40,
        **{store.HANDOFF_RECEIPT_KEY: dict(
            schema=store.HANDOFF_RECEIPT_SCHEMA,
            receipt_id=store.handoff_receipt_id(STREAM, "turn-crash-done", parent_nonce, "note-done", "done"),
            stream=STREAM, task_id="turn-crash-done", run_nonce=parent_nonce,
            handoff_ref="note-done", outcome="done", recorded_at=store.now(),
        )},
    )
    worker._enforce_delivery(parent)
    store.replace(parent)
    assert parent["status"] == "done"
    assert "no_deliverable_reason" not in parent
    assert parent["orphaned_child_tasks"] == ["child-still-running"]
    assert "unknown_child_tasks" not in parent
    assert parent["first_child_dispatched_at"] == t_crashed_start
    by_id = {row["task_id"]: row for row in parent["child_tasks"]}
    assert by_id["child-crashed-obs"]["started_at"] == t_crashed_start
    assert isinstance(by_id["child-crashed-obs"]["finished_at"], str)
    assert by_id["child-crashed-healed"]["started_at"] == t_healed_start
    assert by_id["child-crashed-healed"]["finished_at"] == t_healed_finish
    assert by_id["child-still-running"]["started_at"] == t_running_start
    assert by_id["child-still-running"]["finished_at"] is None

    worker._release_stream(parent, evidence_lost=False)
    held = store.read("turn-crash-done")
    assert held["turn_lease_disposition"] == "held"
    assert held["turn_lease_disposition_reason"] == "children_unsettled: live=child-still-running"
    assert held["turn_lease_held_at"] == parent_hold["turn_lease_held_at"]
    assert held["turn_lease_released_at"] is None
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"

    # Once the running child settles, the parent stream lease releases and final child timing is recorded.
    running_done = {
        **running_child, "status": "done", "finished_at": t_running_finish,
        "launch_mode": "scope", "launch_unit": "lu-worker-child-still-running",
        "worktree_disposition": "removed",
    }
    _write(running_done)
    worker._release_parent_stream_if_settled(running_done)
    released = store.read("turn-crash-done")
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert released["turn_lease_disposition"] == "released"
    assert released["turn_lease_disposition_reason"] == "settled"
    assert released["turn_lease_held_at"] == parent_hold["turn_lease_held_at"]
    assert isinstance(released["turn_lease_released_at"], str)
    assert store.parse_utc_timestamp(released["turn_lease_released_at"]) >= store.parse_utc_timestamp(
        released["turn_lease_held_at"]
    )
    released_by_id = {row["task_id"]: row for row in released["child_tasks"]}
    assert released_by_id["child-still-running"]["finished_at"] == t_running_finish
    assert released["first_child_dispatched_at"] == t_crashed_start

    # 2. Handoff-outcome turn with a dead crashed workspace-write child (worktree_disposition=None): keeps its
    # orchestrator_handoff disposition (never masked by orchestrator_orphaned_children) and releases immediately.
    handoff_hold = _reserve("turn-crash-handoff", launch={"started": True})
    handoff_nonce = handoff_hold["run_nonce"]
    _write(dict(
        schema_version=2, task_id="child-crashed-only", agent="claude", mode="workspace-write",
        status="crashed", run_nonce=uuid.uuid4().hex, parent_task_id="turn-crash-handoff",
        parent_run_nonce=handoff_nonce, parent_stream=STREAM,
        started_at="2026-12-07T09:05:00+00:00", finished_at="2026-12-07T09:06:00+00:00",
        pid=_DEAD_PID, process_start="boot:dead-3", launch_mode="scope",
        launch_unit="lu-worker-child-crashed-only", worktree_path=str(tmp_path / "wt-only"),
    ))
    handoff_turn = store.read("turn-crash-handoff")
    handoff_turn.update(
        status="done", launch_mode="scope", launch_unit="lu-worker-turn-crash-handoff",
        provider_pgid=None, started_at="2026-12-07T09:00:00+00:00", finished_at=store.now(),
        error=None, commits_ahead=0, worktree_dirty_on_exit=False,
        worktree_base_sha="a" * 40, worktree_start_sha="a" * 40, head_sha="a" * 40,
        **{store.HANDOFF_RECEIPT_KEY: dict(
            schema=store.HANDOFF_RECEIPT_SCHEMA,
            receipt_id=store.handoff_receipt_id(STREAM, "turn-crash-handoff", handoff_nonce, "note-handoff", "handoff"),
            stream=STREAM, task_id="turn-crash-handoff", run_nonce=handoff_nonce,
            handoff_ref="note-handoff", outcome="handoff", recorded_at=store.now(),
        )},
    )
    worker._enforce_delivery(handoff_turn)
    store.replace(handoff_turn)
    assert handoff_turn["status"] == "no_deliverable"
    assert handoff_turn["no_deliverable_reason"] == "orchestrator_handoff: turn handed off (handoff_ref=note-handoff)"
    assert handoff_turn["first_child_dispatched_at"] == "2026-12-07T09:05:00+00:00"
    worker._release_stream(handoff_turn, evidence_lost=False)
    handoff_final = store.read("turn-crash-handoff")
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert handoff_final["turn_lease_disposition"] == "released"
    assert isinstance(handoff_final["turn_lease_held_at"], str)
    assert isinstance(handoff_final["turn_lease_released_at"], str)

    # 3. Sibling settlement gates: _observe on an orphaned admission-hold child and _settle_left retrying a
    # provider_processes_alive child both release the parent turn's lease once the child clears.
    hold_turn = _reserve("turn-sibling-hold", launch={"started": True})
    hold_nonce = hold_turn["run_nonce"]
    orphan_nonce = uuid.uuid4().hex
    dead_hold = dispatch_admission.new_admission_hold(orphan_nonce)
    dead_hold["owner_pid"] = _DEAD_PID
    dead_hold["owner_identity"] = {**dead_hold["owner_identity"], "pid": _DEAD_PID}
    _write(dict(
        schema_version=2, task_id="child-orphan-hold", agent="claude", mode="workspace-write",
        status="spawning", pid=None, run_nonce=orphan_nonce, parent_task_id="turn-sibling-hold",
        parent_run_nonce=hold_nonce, parent_stream=STREAM,
        started_at="2026-12-07T09:20:00+00:00", finished_at=None,
        worktree_path=str(tmp_path / "wt-hold"),
        admission_hold=dead_hold,
    ))
    hold_rec = store.read("turn-sibling-hold")
    hold_rec.update(status="done", launch_mode="scope", launch_unit="lu-worker-turn-sibling-hold",
                    provider_pgid=None, finished_at=store.now(), error=None,
                    orphaned_child_tasks=["child-orphan-hold"])
    store.replace(hold_rec)
    worker._release_stream(hold_rec, evidence_lost=False)
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    healed_orphan = worker._observe(store.read("child-orphan-hold"))
    assert healed_orphan["status"] == "crashed"
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"

    retry_turn = _reserve("turn-sibling-retry", launch={"started": True})
    retry_nonce = retry_turn["run_nonce"]
    retry_wt = tmp_path / "wt-retry"
    retry_wt.mkdir()
    _write(dict(
        schema_version=2, task_id="child-retry-live", agent="claude", mode="workspace-write",
        status="crashed", run_nonce=uuid.uuid4().hex, parent_task_id="turn-sibling-retry",
        parent_run_nonce=retry_nonce, parent_stream=STREAM,
        started_at="2026-12-07T09:30:00+00:00", finished_at="2026-12-07T09:31:00+00:00",
        pid=_DEAD_PID, process_start="boot:dead-4", launch_mode="scope",
        launch_unit="lu-worker-child-retry-live", worktree_path=str(retry_wt),
        worktree_disposition="retained", worktree_disposition_reason="provider_processes_alive",
    ))
    retry_rec = store.read("turn-sibling-retry")
    retry_rec.update(status="done", launch_mode="scope", launch_unit="lu-worker-turn-sibling-retry",
                     provider_pgid=None, finished_at=store.now(), error=None,
                     orphaned_child_tasks=["child-retry-live"])
    store.replace(retry_rec)
    worker._release_stream(retry_rec, evidence_lost=False)
    assert monitor.client.stream(STREAM)["lease"]["state"] == "active"
    worker._settle_left(store.read("child-retry-live"), salvage=False)
    assert monitor.client.stream(STREAM)["lease"]["state"] == "released"
    assert store.read("turn-sibling-retry")["turn_lease_disposition"] == "released"

    # 4. Pre-deploy turn records lacking lease timing never get fabricated held_at or released_at=None on rewrite
    # (PR2239-F1): rewriting a legacy released turn leaves both absent, and releasing a legacy held turn records only
    # the real turn_lease_released_at without inventing turn_lease_held_at.
    legacy_released_path = store.record_path("turn-legacy-released")
    legacy_released = _orchestrator_record(
        "turn-legacy-released", status="done", launch_mode="scope", launch_unit="lu-worker-turn-legacy-released",
        started_at="2026-12-01T08:00:00+00:00", finished_at="2026-12-01T09:00:00+00:00",
        turn_lease={"monitor": monitor.base, "lease": {"stream_id": STREAM}},
        turn_lease_disposition="released", turn_lease_disposition_reason="settled",
    )
    legacy_released_path.write_text(json.dumps(legacy_released), encoding="utf-8")
    store.replace({**legacy_released, "worktree_disposition": "removed"}, legacy_released_path)
    rewritten_legacy = store.read("turn-legacy-released")
    assert "turn_lease_held_at" not in rewritten_legacy
    assert "turn_lease_released_at" not in rewritten_legacy

    legacy_held_hold = _reserve("turn-legacy-held", launch={"started": True})
    legacy_held_path = store.record_path("turn-legacy-held")
    legacy_held = {k: v for k, v in store.read("turn-legacy-held").items()
                   if k not in ("turn_lease_held_at", "turn_lease_released_at")}
    legacy_held.update(status="done", launch_mode="scope", launch_unit="lu-worker-turn-legacy-held",
                       provider_pgid=None, finished_at="2026-12-01T09:00:00+00:00", error=None,
                       turn_lease_disposition="held", turn_lease_disposition_reason="children_unsettled: live=c")
    legacy_held_path.write_text(json.dumps(legacy_held), encoding="utf-8")
    worker._release_stream(legacy_held, evidence_lost=False)
    released_legacy = store.read("turn-legacy-held")
    assert released_legacy["turn_lease_disposition"] == "released"
    assert "turn_lease_held_at" not in released_legacy
    assert isinstance(released_legacy["turn_lease_released_at"], str)
    assert legacy_held_hold["run_nonce"] == released_legacy["run_nonce"]


def _release(box, task_id):
    (box.tasks / f"{task_id}.release").write_text("go")


def test_per_turn_review_cap_allows_reviews_at_write_cap_and_keeps_admission_gates(task_store, tmp_path, monkeypatch):
    """Defect classes (#2983): read-only reviews are blocked by busy write-worker slots, bypass their own
    per-turn cap, allow write-worker smuggling, or skip memory, meter, and release-hold admission checks."""
    from lu_machinery.config_layer import CONFIG_DIR_ENV
    from lu_machinery.dispatcher import agy_sandbox, checks, cli, headroom, providers
    from lu_machinery.dispatcher.types import TaskSpec
    from lu_machinery.review import record_cf_verdict as recorder

    empty_cfg = tmp_path / "empty_cfg"
    empty_cfg.mkdir(mode=0o700)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(empty_cfg))
    monkeypatch.delenv(dispatch_admission.ENV_MAX_CHILDREN_PER_TURN, raising=False)
    monkeypatch.delenv(dispatch_admission.ENV_MAX_REVIEW_CHILDREN_PER_TURN, raising=False)

    parent_id = "turn-rev-slots"
    parent_nonce = "nonce-rev-slots"
    linkage = {"parent_task_id": parent_id, "parent_run_nonce": parent_nonce, "parent_stream": STREAM}
    _write(_orchestrator_record(parent_id, run_nonce=parent_nonce, status="running"))

    # Seed max_children_per_turn (4) live workspace-write workers on this turn.
    for idx in range(4):
        _write(dict(
            schema_version=2, task_id=f"write-{idx}", agent="claude", mode="workspace-write",
            status="running", run_nonce=f"wn-{idx}", **linkage,
        ))

    # Non-review children and write-worker smuggling attempts still hit turn_child_cap (4/4).
    for mode, review_flag in (
        ("workspace-write", False),
        ("workspace-write", True),
        ("read-only", False),
    ):
        with pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_reached:.*4/4") as exc_info:
            host_admission.check_turn_child_cap(linkage, mode=mode, review=review_flag)
        assert exc_info.value.refusal_reason is store.RefusalReason.TURN_CHILD_CAP

    ww_decision = host_admission.evaluate("workspace-write", sweep=False)
    with (
        pytest.raises(host_admission.Refused, match=r"orchestrator_child_cap_reached:.*4/4") as smuggle_exc,
        host_admission.reserve(
            "smuggled-writer", "workspace-write", ww_decision, agent="claude",
            disk_guard=lambda: False, linkage=linkage, review=True,
        ),
    ):
        pass
    assert smuggle_exc.value.refusal_reason is store.RefusalReason.TURN_CHILD_CAP

    # AC-01: verified read-only reviews succeed while all 4 write-worker slots are busy,
    # and published holds stamp turn_child_slot='review' so concurrent reviews count under the lock.
    ro_decision = host_admission.evaluate("read-only", sweep=False)
    active_holds: list[contextlib.AbstractContextManager] = []
    try:
        for idx in range(3):
            ctx = host_admission.reserve(
                f"rev-hold-{idx}", "read-only", ro_decision, agent="claude",
                disk_guard=lambda: False, linkage=linkage, review=True,
            )
            hold = ctx.__enter__()
            active_holds.append(ctx)
            assert hold[dispatch_admission.TURN_CHILD_SLOT_KEY] == dispatch_admission.TURN_CHILD_SLOT_REVIEW

        # AC-02: 4th read-only review exceeds max_review_children_per_turn (3) with TURN_REVIEW_CHILD_CAP.
        with pytest.raises(host_admission.Refused, match=r"orchestrator_review_child_cap_reached:.*3/3") as rev_exc:
            host_admission.check_turn_child_cap(linkage, mode="read-only", review=True)
        assert rev_exc.value.refusal_reason is store.RefusalReason.TURN_REVIEW_CHILD_CAP

        with (
            pytest.raises(host_admission.Refused, match=r"orchestrator_review_child_cap_reached:.*3/3") as rev_res_exc,
            host_admission.reserve(
                "rev-hold-overflow", "read-only", ro_decision, agent="claude",
                disk_guard=lambda: False, force_reason="try override", linkage=linkage, review=True,
            ),
        ):
            pass
        assert rev_res_exc.value.refusal_reason is store.RefusalReason.TURN_REVIEW_CHILD_CAP

        # Lowering DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN enforces the lower cap; exceeding ceiling fails closed.
        monkeypatch.setenv(dispatch_admission.ENV_MAX_REVIEW_CHILDREN_PER_TURN, "2")
        with pytest.raises(host_admission.Refused, match=r"orchestrator_review_child_cap_reached:.*3/2") as low_exc:
            host_admission.check_turn_child_cap(linkage, mode="read-only", review=True)
        assert low_exc.value.refusal_reason is store.RefusalReason.TURN_REVIEW_CHILD_CAP
        monkeypatch.setenv(dispatch_admission.ENV_MAX_REVIEW_CHILDREN_PER_TURN, "4")
        with pytest.raises(host_admission.Refused, match="orchestrator_child_cap_unknown") as bad_exc:
            host_admission.check_turn_child_cap(linkage, mode="read-only", review=True)
        assert bad_exc.value.refusal_reason is store.RefusalReason.TURN_CHILD_CAP_UNKNOWN
        monkeypatch.delenv(dispatch_admission.ENV_MAX_REVIEW_CHILDREN_PER_TURN)
    finally:
        for ctx in reversed(active_holds):
            ctx.__exit__(None, None, None)

    # AC-03: With 4 live write workers and 0/3 review slots used, memory, meter, and release-hold gates
    # still refuse read-only reviews unchanged.
    # 1) Memory PSI high refuses read-only review even with --force-admission.
    high_psi = dispatch_admission.MemoryPressureSample(
        avg10=30.0, avg60=20.0, avg300=10.0, total=100, sampled_at=time.monotonic(),
    )
    with monkeypatch.context() as mp:
        mp.setattr(dispatch_admission, "probe_memory_pressure", lambda: high_psi)
        with (
            pytest.raises(host_admission.Refused, match=dispatch_admission.MEMORY_PRESSURE_HIGH),
            host_admission.reserve(
                "rev-psi", "read-only", ro_decision, agent="claude",
                disk_guard=lambda: False, force_reason="try override", linkage=linkage, review=True,
            ),
        ):
            pass

    # 2) Shared lu.slice memory headroom refuses read-only review when pool is full.
    gib = 1024**3
    pool_dir = tmp_path / "lu.slice"
    pool_dir.mkdir()
    (pool_dir / "memory.current").write_text(f"{int(23.5 * gib)}\n", encoding="ascii")
    (pool_dir / "memory.high").write_text(f"{24 * gib}\n", encoding="ascii")
    (pool_dir / "memory.max").write_text(f"{24 * gib}\n", encoding="ascii")
    (pool_dir / "memory.stat").write_text("active_file 0\ninactive_file 0\n", encoding="ascii")
    with monkeypatch.context() as mp:
        mp.setenv("LU_SLICE_CGROUP", str(pool_dir))
        with (
            pytest.raises(host_admission.Refused, match="committed memory"),
            host_admission.reserve(
                "rev-pool", "read-only", ro_decision, agent="claude",
                disk_guard=lambda: False, linkage=linkage, review=True,
            ),
        ):
            pass

    # 3) Subscription meter conserve hold (grok+cursor) still refuses read-only review.
    grok_spec = TaskSpec(
        "rev-meter", "grok", "grok-4.7", "high", "read-only", tmp_path,
        tmp_path / "p.txt", tmp_path / "r.txt",
    )
    conserve_budget = {
        "generated_at": datetime.now(UTC).isoformat(),
        "pools": {"grok": {"pool": "grok", "conserve": True, "status": "near_cap", "target_reason": "plan"}},
    }
    held_to_line = []

    def meter_budget(_spec, *, placed, keeps_line):
        held_to_line.append(keeps_line)
        return "grok+cursor", conserve_budget, None

    with monkeypatch.context() as mp:
        mp.setattr(host_admission, "_meter_budget", meter_budget)
        with (
            pytest.raises(host_admission.Refused, match="subscription_meter_defer=conserve") as meter_exc,
            host_admission.reserve(
                "rev-meter", "read-only", ro_decision, agent="grok", spec=grok_spec,
                disk_guard=lambda: False, linkage=linkage, review=True,
            ),
        ):
            pass
    assert meter_exc.value.refusal_reason is store.RefusalReason.SUBSCRIPTION_CAPACITY
    assert held_to_line == [False]  # a review never waits for its account's even line

    # 4) Active release hold still refuses read-only review.
    hold_nonce = "c" * 32
    now_ts = time.time()
    dispatch_admission.write_release_hold(
        task_store, nonce=hold_nonce, head="d" * 40, expires_at=now_ts + 300.0, window_s=900.0, now=now_ts,
    )
    try:
        with (
            pytest.raises(host_admission.Refused, match=dispatch_admission.RELEASE_HOLD_ACTIVE),
            host_admission.reserve(
                "rev-release-hold", "read-only", ro_decision, agent="claude",
                disk_guard=lambda: False, linkage=linkage, review=True,
            ),
        ):
            pass
    finally:
        dispatch_admission.remove_release_hold(task_store, hold_nonce)

    # AC-04: Dry-run CLI dispatch of a read-only review from a turn holding 4 live write workers succeeds,
    # while non-review read-only recon and write-worker smuggling dry-runs refuse with turn_child_cap,
    # and a 4th review dry-run refuses with turn_review_child_cap.
    head = "a" * 40
    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
    monkeypatch.setenv(TASK_ENV, parent_id)
    monkeypatch.setattr(git, "resolve_repo", lambda _repo=None: (repo_dir, {"key": "public", "github": "example/public"}))
    monkeypatch.setattr(git, "review_branch_start", lambda *_a, **_k: head)
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt-dry", "review/pr-42", head))
    monkeypatch.setattr(git, "create_worktree",
                        lambda *_a, preview=False, **_k: preview or pytest.fail("dry-run must not create worktree"))
    monkeypatch.setattr(worker, "start", lambda *_a, **_k: pytest.fail("dry-run must not start worker"))
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(providers, "workspace_sources_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(checks, "check_branch_author_families", lambda *_a, **_k: None)
    monkeypatch.setattr(checks, "check_review_required_checks", lambda *_a, **_k: None)
    monkeypatch.setattr(recorder.GitHubAdapter, "pr_file_rows", lambda *_a: [])
    monkeypatch.setattr(recorder, "_pr", lambda *_a, **_k: {"headRefName": "review/pr-42", "headRefOid": head, "state": "OPEN"})

    dry_refusals: list[cli.DispatchRefusal] = []
    out_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf):
        rc_review = cli.main(
            [
                "dispatch", "--agent", "claude", "--model", "claude-opus-5-6", "--mode", "read-only",
                "--repo", "public", "--pr", "42", "--review-profile", "code", "--require-review-verdict",
                "--task-id", "dry-review-ok", "--prompt", "Review PR #42", "--dry-run",
            ],
            refusal_out=dry_refusals,
        )
    assert rc_review == 0, dry_refusals
    plan = json.loads(out_buf.getvalue())
    assert plan["start_sha"] == head

    recon_refusals: list[cli.DispatchRefusal] = []
    rc_recon = cli.main(
        [
            "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
            "--repo", "public", "--task-id", "dry-recon-refused", "--prompt", "Recon repo", "--dry-run",
        ],
        refusal_out=recon_refusals,
    )
    assert rc_recon == 3
    assert recon_refusals and recon_refusals[0].code == "turn_child_cap"

    smuggle_refusals: list[cli.DispatchRefusal] = []
    rc_smuggle = cli.main(
        [
            "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "workspace-write",
            "--repo", "public", "--pr", "42", "--review-profile", "code",
            "--task-id", "dry-smuggle-refused", "--prompt", "Implement change", "--dry-run",
        ],
        refusal_out=smuggle_refusals,
    )
    assert rc_smuggle == 3
    assert smuggle_refusals and smuggle_refusals[0].code == "turn_child_cap"

    # With 3 live read-only reviews, a 4th review dry-run refuses with turn_review_child_cap.
    for idx in range(3):
        _write(dict(
            schema_version=2, task_id=f"live-rev-{idx}", agent="claude", mode="read-only",
            status="running", pr=100 + idx, review_profile="code", require_review_verdict=True,
            run_nonce=f"lrn-{idx}", **linkage,
        ))
    rev_cap_refusals: list[cli.DispatchRefusal] = []
    rc_rev_cap = cli.main(
        [
            "dispatch", "--agent", "claude", "--model", "claude-opus-5-6", "--mode", "read-only",
            "--repo", "public", "--pr", "42", "--review-profile", "code", "--require-review-verdict",
            "--task-id", "dry-review-over-cap", "--prompt", "Review PR #42", "--dry-run",
        ],
        refusal_out=rev_cap_refusals,
    )
    assert rc_rev_cap == 3
    assert rev_cap_refusals and rev_cap_refusals[0].code == "turn_review_child_cap"


# --- active per-profile coordinator handoff enforcement (#2952) -----------------------------------------------------

_COORD_HARNESSES = [
    ("codex", "gpt-6.2-sol", 460_000, 470_000),
    ("claude", "claude-opus-5-5", 380_000, 390_000),
    ("agy", "gemini-4-neon-high", 400_000, 460_000),
]
_HANDOFF_THREAD = "019b2f00-1111-7222-8333-444455556666"


def _write_harness_session(tasks_dir: Path, home_dir: Path, task_id: str, agent: str, model: str, tokens: int) -> Path:
    at = datetime.now(UTC).isoformat()
    stdout = tasks_dir / "logs" / f"{task_id}.stdout.log"
    stdout.parent.mkdir(parents=True, exist_ok=True)
    if agent == "claude":
        events = [{
            "type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "timestamp": at,
            "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                                  "cache_read_input_tokens": tokens - 1000}},
        }]
    elif agent == "agy":
        events = [
            {"event": "init", "conversation_id": "c1", "init": {"model": model}},
            {"event": "step_update", "step_update": {
                "conversation_id": "c1", "step_index": 1, "state": "DONE", "step_type": "agent_response",
                "usage": {"input_tokens": 1000, "output_tokens": 5, "thinking_tokens": 1,
                          "cache_read_tokens": tokens - 1000, "total_tokens": 1005},
            }},
        ]
    else:
        events = [{"type": "thread.started", "thread_id": _HANDOFF_THREAD}]
        rollout = home_dir / ".codex/sessions/2026/12/19" / f"rollout-2026-12-19T00-00-00-{_HANDOFF_THREAD}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text("".join(json.dumps(row) + "\n" for row in [
            {"type": "session_meta", "payload": {"id": _HANDOFF_THREAD}},
            {"type": "event_msg", "timestamp": at, "payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": tokens}, "model_context_window": 500_000,
                "total_token_usage": {"input_tokens": 310_000_000}}}},
        ]), encoding="utf-8")
    stdout.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
    return stdout


@pytest.mark.parametrize(("agent", "model", "boundary", "_hard_ceiling"), _COORD_HARNESSES)
def test_child_dispatch_refused_with_coordinator_handoff_required_at_profile_boundary(
    task_store, tmp_path, monkeypatch, capsys, agent, model, boundary, _hard_ceiling
):
    """Defect class: a coordinator past its profile boundary can still spawn child workers instead of handing off (#2952)."""
    from lu_machinery.dispatcher import agy_sandbox, checks, cli, headroom, providers
    from lu_machinery.orchestration import coordinator_handoff

    home_dir = tmp_path / f"home-{agent}"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    parent_id = f"turn-gate-{agent}"
    parent_nonce = "d" * 32
    stdout = _write_harness_session(task_store, home_dir, parent_id, agent, model, boundary + 5_000)
    _write(_orchestrator_record(
        parent_id, run_nonce=parent_nonce, agent=agent, model=model, log_paths={"stdout": str(stdout)},
    ))

    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
    monkeypatch.setenv(TASK_ENV, parent_id)
    monkeypatch.setattr(git, "resolve_repo", lambda _repo=None: (repo_dir, {"key": "public", "github": "example/public"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt-child", "codex/child", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", lambda *_a, preview=False, **_k: (
        preview or pytest.fail("refused dispatch must not create worktree")))
    monkeypatch.setattr(worker, "start", lambda *_a, **_k: pytest.fail("refused dispatch must not start worker"))
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(coordinator_handoff, "notify_handoff", lambda *_a, **_k: {"delivered": True})

    # --dry-run refuses without creating context-handoff-<nonce>.json.
    rc_dry = cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-dry", "--prompt", "Inspect", "--dry-run",
    ])
    err_dry = capsys.readouterr().err
    assert rc_dry == 2
    assert "coordinator_handoff_required" in err_dry
    assert str(boundary) in err_dry
    assert not coordinator_handoff.request_path(parent_id, parent_nonce).exists()

    # Live child dispatch refuses, names the durable request path, and publishes the request once.
    rc_live = cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-blocked", "--prompt", "Inspect",
    ])
    err_live = capsys.readouterr().err
    req_path = coordinator_handoff.request_path(parent_id, parent_nonce)
    assert rc_live == 2
    assert "coordinator_handoff_required" in err_live
    assert str(req_path) in err_live
    assert req_path.is_file()
    assert not store.read("child-blocked", missing_ok=True)

    # status and handoff-receipt remain fully usable after refusal.
    fake_state_cli = _fake_driver_state_cli(tmp_path, {"9001": _fresh_note("9001")})
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(fake_state_cli))
    assert cli.main(["status", parent_id, "--run-nonce", parent_nonce]) == 0
    capsys.readouterr()
    assert cli.main([
        "handoff-receipt", parent_id, "--run-nonce", parent_nonce,
        "--stream", STREAM, "--handoff-ref", "9001", "--outcome", "handoff",
    ]) == 0
    capsys.readouterr()

    # Below threshold (including 205K and boundary - 1 for all harnesses) and unverified never refuse.
    req_path.unlink()
    _write(_orchestrator_record(
        parent_id, run_nonce=parent_nonce, agent=agent, model=model, log_paths={"stdout": str(stdout)},
    ))
    if boundary > 205_000:
        _write_harness_session(task_store, home_dir, parent_id, agent, model, 205_000)
        assert cli.main([
            "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
            "--task-id", "child-below-205k", "--prompt", "Inspect", "--dry-run",
        ]) == 0
        capsys.readouterr()

    _write_harness_session(task_store, home_dir, parent_id, agent, model, boundary - 1)
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-below", "--prompt", "Inspect", "--dry-run",
    ]) == 0
    capsys.readouterr()

    stdout.unlink()
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-unknown", "--prompt", "Inspect", "--dry-run",
    ]) == 0
    capsys.readouterr()

    # Ordinary worker parent and CTO caller are completely unaffected even above the profile boundary.
    worker_id = f"worker-plain-{agent}"
    w_stdout = _write_harness_session(task_store, home_dir, worker_id, agent, model, boundary + 50_000)
    _write(dict(
        schema_version=2, task_id=worker_id, run_nonce="e" * 32, agent=agent, model=model,
        mode="workspace-write", status="running", log_paths={"stdout": str(w_stdout)},
    ))
    monkeypatch.setenv(TASK_ENV, worker_id)
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-of-worker", "--prompt", "Inspect", "--dry-run",
    ]) == 0
    capsys.readouterr()

    monkeypatch.delenv(TASK_ENV, raising=False)
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-of-cto", "--prompt", "Inspect", "--dry-run",
    ]) == 0
    capsys.readouterr()


def test_watchdog_proactively_enforces_profile_handoff_and_backstop_without_touching_children(
    task_store, tmp_path, monkeypatch
):
    """Defect class: without manual coordinator-context calls, watchdog never alerts or terminates a runaway turn (#2952)."""
    from lu_machinery.dispatcher.types import Invocation
    from lu_machinery.dispatcher.watchdog import DeadlineExpired, communicate
    from lu_machinery.orchestration import coordinator_handoff

    home_dir = tmp_path / "home-wd"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    plane_root = tmp_path / "plane-wd"
    plane_root.mkdir()
    parent_id, parent_nonce = "turn-watchdog-2952", "f" * 32
    stdout = _write_harness_session(task_store, home_dir, parent_id, "claude", "claude-opus-5-5", 385_000)
    _write(_orchestrator_record(
        parent_id, run_nonce=parent_nonce, agent="claude", model="claude-opus-5-5",
        log_paths={"stdout": str(stdout)},
    ))
    # One active child and one settled child must survive untouched with handles/evidence preserved.
    _write(dict(
        schema_version=2, task_id="child-live-wd", run_nonce="1" * 32, agent="claude",
        mode="read-only", status="running", parent_task_id=parent_id, parent_run_nonce=parent_nonce,
        parent_stream=STREAM,
    ))
    _write(dict(
        schema_version=2, task_id="child-done-wd", run_nonce="2" * 32, agent="claude",
        mode="read-only", status="done", parent_task_id=parent_id, parent_run_nonce=parent_nonce,
        parent_stream=STREAM, result_sha256="9" * 64, finished_at="2026-12-19T00:00:00Z",
        launch_mode="scope", launch_unit="lu-worker-child-done-wd", pid=_DEAD_PID, process_start="boot:1",
    ))
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)

    ticks = {"count": 0}
    base_now = datetime.now(UTC).timestamp()

    def on_context_check() -> None:
        ticks["count"] += 1
        # Tick 1 crosses 600K (publishes + notifies); tick 2 advances past 600s grace without a receipt.
        now = base_now if ticks["count"] == 1 else base_now + 601.0
        decision = coordinator_handoff.enforce_running_turn(
            parent_id, parent_nonce, now=now, plane_root=plane_root,
        )
        if decision.get("action") == "terminate":
            raise DeadlineExpired(
                ["sleep"],
                str(decision["terminate_reason"]),
                float(decision["elapsed_seconds"]),
                diagnostic=str(decision["diagnostic"]),
            )

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        with pytest.raises(DeadlineExpired) as exc_info:
            communicate(
                proc, Invocation(["sleep"], None, {}, None), stdout,
                hard_timeout=30.0, silence_timeout=0, initial_response_timeout=0,
                on_context_check=on_context_check, context_check_interval_s=0.05,
            )
    finally:
        proc.kill()
        proc.wait(timeout=5)

    assert ticks["count"] == 2
    assert exc_info.value.kind == "coordinator_handoff_grace_timeout"
    req_path = coordinator_handoff.request_path(parent_id, parent_nonce)
    assert req_path.is_file()
    req = json.loads(req_path.read_text(encoding="utf-8"))
    assert req["active_children"] == [{"task_id": "child-live-wd", "run_nonce": "1" * 32, "status": "running"}]
    assert req["settled_children"][0]["task_id"] == "child-done-wd"
    assert store.read("child-live-wd")["status"] == "running"

    from lu_machinery.fleet_comms.authority import pending_delivery_snapshot

    assert pending_delivery_snapshot(parent_id, root=plane_root, limit=10)["count"] == 1


def test_coordinator_watch_proactively_publishes_and_notifies_profile_crossing_once(task_store, tmp_path, monkeypatch):
    """Defect class: coordinator_watch misses a live 400K crossing or sends duplicate notifications (#2952)."""
    from lu_machinery.fleet_comms.authority import AuthorityService
    from lu_machinery.fleet_comms.coordinator_watch import (
        PrTelemetrySnapshot,
        RegisteredStream,
        run_coordinator_watch_cycle,
    )
    from lu_machinery.orchestration import coordinator_handoff
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    home_dir = tmp_path / "home-cw"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    plane_root = tmp_path / "plane-cw"
    plane_root.mkdir()
    turn_id, turn_nonce = "turn-watch-2952", "8" * 32
    stdout = _write_harness_session(task_store, home_dir, turn_id, "agy", "gemini-4-neon-high", 405_000)
    _write(_orchestrator_record(
        turn_id, run_nonce=turn_nonce, agent="agy", model="gemini-4-neon-high",
        session_handoff_agent="gemini-infra",
        log_paths={"stdout": str(stdout)},
    ))

    now_dt = datetime.now(UTC)
    streams = {
        STREAM: RegisteredStream(
            anchor=STREAM, name="Practice", milestone="Practice", repository="public", stream_ids=(STREAM,),
        )
    }
    leases = [{
        "stream_id": STREAM, "state": "active",
        "expires_at": (now_dt + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        "heartbeat_at": now_dt.isoformat().replace("+00:00", "Z"),
        "holder_harness": TURN_HOLDER_HARNESS, "holder_task_id": turn_id, "holder_instance_id": turn_nonce,
    }]
    pr_snap = PrTelemetrySnapshot(
        available=True, state="fresh", reason=None,
        observed_at=now_dt.isoformat().replace("+00:00", "Z"), repositories=(),
    )

    for _ in range(2):
        _payload, ok = run_coordinator_watch_cycle(
            root=plane_root,
            tasks_dir=task_store,
            apply=True,
            publish_reports=False,
            file_routine_mail=False,
            roster_loader=lambda: (streams, True, True),
            lease_loader=lambda: leases,
            pr_snapshot_loader=lambda: pr_snap,
            utc_now=lambda: now_dt,
        )
        assert ok is True

    from lu_machinery.fleet_comms.authority import pending_delivery_snapshot

    assert coordinator_handoff.request_path(turn_id, turn_nonce).is_file()
    snap = pending_delivery_snapshot(turn_id, root=plane_root, limit=10)
    slot_snap = pending_delivery_snapshot("gemini-infra", root=plane_root, limit=10)
    assert snap["count"] == 1
    assert slot_snap["count"] == 1
    with AuthorityService(root=plane_root) as service:
        body = json.loads(service.read_message_body(snap["ids"][0]))
        slot_body = json.loads(service.read_message_body(slot_snap["ids"][0]))
    assert body["action"] == "handoff"
    assert slot_body["action"] == "handoff" and slot_body["urgent"] is True


def test_cli_child_dispatch_still_refused_at_profile_boundary_when_existing_child_is_spawning(
    task_store, tmp_path, monkeypatch, capsys
):
    """Defect class (F2): a spawning child lets a 605K coordinator bypass the CLI child-dispatch gate (#2952)."""
    from lu_machinery.dispatcher import agy_sandbox, checks, cli, headroom, providers
    from lu_machinery.orchestration import coordinator_handoff

    home_dir = tmp_path / "home-spawning-gate"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    parent_id, parent_nonce = "turn-spawning-gate", "e" * 32
    stdout = _write_harness_session(task_store, home_dir, parent_id, "claude", "claude-opus-5-5", 385_000)
    _write(_orchestrator_record(
        parent_id, run_nonce=parent_nonce, agent="claude", model="claude-opus-5-5",
        session_handoff_agent="claude-infra",
        log_paths={"stdout": str(stdout)},
    ))
    _write({
        "schema_version": 2, "task_id": "child-spawning-1", "run_nonce": "1" * 32,
        "agent": "claude", "status": "spawning", "mode": "read-only",
        "parent_task_id": parent_id, "parent_run_nonce": parent_nonce, "parent_stream": STREAM,
    })

    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
    monkeypatch.setenv(TASK_ENV, parent_id)
    monkeypatch.setattr(git, "resolve_repo", lambda _repo=None: (repo_dir, {"key": "public", "github": "example/public"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt-child", "codex/child", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", lambda *_a, **_k: pytest.fail("refused dispatch must not create worktree"))
    monkeypatch.setattr(worker, "start", lambda *_a, **_k: pytest.fail("refused dispatch must not start worker"))
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(coordinator_handoff, "notify_handoff", lambda *_a, **_k: {"delivered": True})

    rc = cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-new-blocked", "--prompt", "Inspect",
    ])
    err = capsys.readouterr().err
    req_path = coordinator_handoff.request_path(parent_id, parent_nonce)
    assert rc == 2
    assert "coordinator_handoff_required" in err
    assert str(req_path) in err
    assert req_path.is_file()
    published = json.loads(req_path.read_text(encoding="utf-8"))
    assert published["unproven_children"] == [
        {"task_id": "child-spawning-1", "run_nonce": "1" * 32, "status": "spawning", "reason": "not_started"}
    ]
    assert not store.read("child-new-blocked", missing_ok=True)


def test_codex_coordinator_refuses_child_dispatch_at_fourth_compaction_and_allows_three(
    task_store, tmp_path, monkeypatch, capsys
):
    """Defect class: Sol coordinator refuses before 4 compactions or still dispatches children after its 4th (#4272)."""
    from lu_machinery.dispatcher import agy_sandbox, checks, cli, headroom, providers
    from lu_machinery.orchestration import coordinator_handoff

    home_dir = tmp_path / "home-codex-compact"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    parent_id, parent_nonce = "turn-codex-compact4", "c" * 32
    at = datetime.now(UTC).isoformat()
    stdout = task_store / "logs" / f"{parent_id}.stdout.log"
    stdout.parent.mkdir(parents=True, exist_ok=True)
    stdout.write_text(json.dumps({"type": "thread.started", "thread_id": _HANDOFF_THREAD}) + "\n", encoding="utf-8")
    rollout = home_dir / ".codex/sessions/2026/12/19" / f"rollout-2026-12-19T00-00-00-{_HANDOFF_THREAD}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)

    def write_rollout(compactions: int, tokens: int | None) -> None:
        rows: list[dict] = [{"type": "session_meta", "payload": {"id": _HANDOFF_THREAD}}]
        for _ in range(compactions):
            rows.append({
                "type": "event_msg", "timestamp": at,
                "payload": {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": 449_000}, "model_context_window": 475_000,
                }},
            })
            rows.append({"type": "compacted", "payload": {"message": ""}})
        if tokens is not None:
            rows.append({
                "type": "event_msg", "timestamp": at,
                "payload": {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": tokens}, "model_context_window": 475_000,
                }},
            })
        rollout.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    _write(_orchestrator_record(
        parent_id, run_nonce=parent_nonce, agent="codex", model="gpt-6.2-sol",
        log_paths={"stdout": str(stdout)},
    ))

    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
    monkeypatch.setenv(TASK_ENV, parent_id)
    monkeypatch.setattr(git, "resolve_repo", lambda _repo=None: (repo_dir, {"key": "public", "github": "example/public"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt-child", "codex/child", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", lambda *_a, preview=False, **_k: (
        preview or pytest.fail("refused dispatch must not create worktree")))
    monkeypatch.setattr(worker, "start", lambda *_a, **_k: pytest.fail("refused dispatch must not start worker"))
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(coordinator_handoff, "notify_handoff", lambda *_a, **_k: {"delivered": True})

    # 3 compactions even above the post-4th threshold (455K): no handoff request, child dispatch allowed.
    write_rollout(3, 455_000)
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-after-3", "--prompt", "Inspect", "--dry-run",
    ]) == 0
    capsys.readouterr()
    assert not coordinator_handoff.request_path(parent_id, parent_nonce).exists()

    # 4 compactions below 425K (right after compaction and at 424,999): still allowed, no handoff request.
    for below_tokens in (None, 424_999):
        write_rollout(4, below_tokens)
        assert cli.main([
            "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
            "--task-id", "child-after-4-below", "--prompt", "Inspect", "--dry-run",
        ]) == 0
        capsys.readouterr()
        assert not coordinator_handoff.request_path(parent_id, parent_nonce).exists()

    # 4 compactions at 425K: refuses child dispatch and publishes one handoff request with 445K hard limit.
    write_rollout(4, 425_000)
    rc = cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-after-4", "--prompt", "Inspect",
    ])
    err = capsys.readouterr().err
    req_path = coordinator_handoff.request_path(parent_id, parent_nonce)
    assert rc == 2
    assert "coordinator_handoff_required" in err and "4-compaction" in err
    assert req_path.is_file()
    published = json.loads(req_path.read_text(encoding="utf-8"))
    assert (
        published["trigger"], published["boundary_compactions"], published["compaction_count"],
        published["boundary_tokens"], published["hard_tokens"],
    ) == ("compactions", 4, 4, 425_000, 445_000)
    assert not store.read("child-after-4", missing_ok=True)

    # 5th compaction (even before next token_count): refuses immediately.
    req_path.unlink()
    write_rollout(5, None)
    rc5 = cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only",
        "--task-id", "child-after-5", "--prompt", "Inspect", "--dry-run",
    ])
    err5 = capsys.readouterr().err
    assert rc5 == 2 and "coordinator_handoff_required" in err5 and "5 compactions" in err5


def test_codex_coordinator_passes_profile_auto_compact_limit_and_ordinary_worker_does_not(
    tmp_path, monkeypatch
):
    """Defect class: Sol coordinator relies on host account config instead of context_profiles.yaml, or ordinary Codex workers inherit the coordinator limit (#4272)."""
    from lu_machinery.dispatcher import checks, providers
    from lu_machinery.dispatcher.providers import codex
    from lu_machinery.dispatcher.types import TaskSpec

    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("Drive stream", encoding="utf-8")
    final_file = tmp_path / "final"
    monkeypatch.setattr(checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(codex, "load_product_sources_server", lambda *_a, **_k: None)
    monkeypatch.setattr(codex, "_sources_read_only_flags", lambda *_a, **_k: [])
    monkeypatch.setattr(providers, "load_product_sources_server", lambda *_a, **_k: None)

    coordinator_spec = TaskSpec(
        task_id="turn-sol-compact",
        agent="codex",
        model="gpt-6.2-sol",
        effort="high",
        mode="workspace-write",
        worktree=tmp_path,
        prompt_file=prompt_file,
        final_file=final_file,
        options={"orchestrator_stream": STREAM},
    )
    coordinator_argv = codex.build(coordinator_spec, {}).argv
    assert any(
        coordinator_argv[i] == "-c" and coordinator_argv[i + 1] == "model_auto_compact_token_limit=450000"
        for i in range(len(coordinator_argv) - 1)
    ), coordinator_argv

    worker_spec = TaskSpec(
        task_id="worker-sol-plain",
        agent="codex",
        model="gpt-6.2-sol",
        effort="high",
        mode="workspace-write",
        worktree=tmp_path,
        prompt_file=prompt_file,
        final_file=final_file,
        options={},
    )
    worker_argv = codex.build(worker_spec, {}).argv
    assert not any("model_auto_compact_token_limit=" in arg for arg in worker_argv), worker_argv


def test_claude_coordinator_passes_profile_auto_compact_window_and_ordinary_worker_does_not(
    tmp_path, monkeypatch
):
    """Defect class: Claude coordinator omits CLAUDE_CODE_AUTO_COMPACT_WINDOW or mutates --settings on default/labelled accounts, or ordinary workers inherit the coordinator window (#4272)."""
    from lu_machinery.dispatcher import providers
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.dispatcher.types import TaskSpec

    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("Drive stream", encoding="utf-8")
    final_file = tmp_path / "final"
    monkeypatch.setattr(claude, "_sources_mcp_config", lambda *_a, **_k: '{"mcpServers":{}}')
    monkeypatch.setattr(claude, "sources_tool_sets", lambda: ((), ()))
    monkeypatch.setattr(providers, "load_product_sources_server", lambda *_a, **_k: None)

    for account in (None, "b", "api"):
        for model in ("claude-opus-5-6", "opus[1m]", "Opus"):
            coord_spec = TaskSpec(
                task_id=f"turn-claude-{account or 'a'}",
                agent="claude",
                model=model,
                effort="high",
                mode="workspace-write",
                worktree=tmp_path,
                prompt_file=prompt_file,
                final_file=final_file,
                claude_account=account,
                options={"orchestrator_stream": STREAM, "dry_run": "True"},
            )
            coord_inv = claude.build(coord_spec, {})
            assert coord_inv.env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == "400000"
            assert coord_inv.argv[coord_inv.argv.index("--model") + 1] == model
            if account is not None:
                assert coord_inv.argv[coord_inv.argv.index("--settings") + 1] == claude._LABELLED_SETTINGS
                assert "--setting-sources" in coord_inv.argv
            else:
                assert "--settings" not in coord_inv.argv
                assert "--setting-sources" not in coord_inv.argv

        worker_spec = TaskSpec(
            task_id=f"worker-claude-{account or 'a'}",
            agent="claude",
            model="claude-opus-5-6",
            effort="high",
            mode="workspace-write",
            worktree=tmp_path,
            prompt_file=prompt_file,
            final_file=final_file,
            claude_account=account,
            options={"dry_run": "True"},
        )
        worker_inv = claude.build(worker_spec, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000"})
        assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in worker_inv.env


pytestmark = pytest.mark.usefixtures("sources_product_root")
