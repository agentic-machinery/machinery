"""Context guard behavior against a fake tmux (#10814)."""

from __future__ import annotations

import datetime as dt
import json
import re
import shlex
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.ops import auto_mode_report
from lu_machinery.ops import context_guard as cg
from lu_machinery.ops.driver_lanes import EXIT_MARKER, PANE_SCRIPT, START_MARKER, load_registry
from lu_machinery.session_canary import handoff_select
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.ops._fake_tmux import BOOT, FakePane, FakeTmux

REPO = Path(__file__).resolve().parents[2]
START = dt.datetime(2026, 10, 16, 12, 0, tzinfo=dt.UTC)
ECHO = (
    "> HANDOFF NOW (CTO automated, 2026-10-16T12:00:00Z): your context is 70% (hand off at 70%). "
    "Finish the current step only, record a DB handoff_note for lane infra "
    "(in-flight workers with task ids, waits with nonces, PRs, holds, orders and their status, next actions), "
    "stop every background task you started (background Bash tasks and Monitor streams), "
    "post 'HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md' to Fleet Comms recipient claude-cto, then stop. "
    "The guard exits and relaunches your seat; running workers keep running and the fresh session adopts them."
)


# The exit dialog of Claude Code 2.1.357 on a pane of 50 lines; tmux keeps the empty lines below it.
EXIT_SCREEN = """
  Background work is running
  The following will stop when you exit:

  shell · Sleep 90 seconds in background

  ❯ 1. Exit and stop tasks
    2. Move to background and exit
    3. Stay

  enter to confirm · esc to cancel
""" + "\n" * 22


def claude_text(pct: int, *lines: str, busy: bool = False) -> str:
    status = "✻ Thinking… (esc to interrupt)" if busy else ">"
    return "\n".join([*lines, status, f"  ctx: {pct * 10}K/1000K ({pct}%)"])


def codex_text(pct: int, *lines: str, ready: bool = True) -> str:
    return "\n".join([*lines, "Ready" if ready else "Working (3s)", f"Context {pct}% used"])


UNKNOWN_BOUND_MINUTES = getattr(cg, "UNKNOWN_SCOPE_ALERT_SECONDS", 600) / 60 + 1
SCOPE = "lu-driver-claude-epics-05592eda-1b2c-4d3e-8f4a-5b6c7d8e9f01.scope"
CGROUP = f"0::/user.slice/user-1000.slice/user@1000.service/lu.slice/lu-driver.slice/{SCOPE}/tools\n"


@dataclass
class Pane(FakePane):
    pane_start: str = BOOT  # ps lstart of the pane's own shell
    scope: str | None = SCOPE  # the agent's lu-driver scope; None means it runs outside one
    exit_after_stop: float | None = 0  # seconds the agent outlives a scope stop; None means it never exits
    launcher_lag: float = 0  # seconds the pane's launcher keeps running after the agent has exited
    stop_age: float | None = None  # seconds since the scope stop was queued
    pane_id: str = "%0"  # explicit tmux pane ID for service-pane targeting
    service_pane: bool = True  # whether pane_start_command matches cto_service
    in_mode: int = 0  # tmux #{pane_in_mode}
    synchronized: bool = False  # tmux #{pane_synchronized}
    input_off: bool = False  # tmux #{pane_input_off}
    _pre_typed_text: str | None = None


@dataclass
class ShellTmux(FakeTmux):
    """The fake with each pane's own shell in the process table, as ``ps`` lists it.

    It also answers the systemd calls of a forced relaunch: the agent's cgroup, a scope's state
    and ``systemctl stop``. A stopped scope's agent survives ``exit_after_stop`` seconds of fake
    ``sleep`` (the 2026-11-02 sequence: the old process exits after the respawn used to start),
    and a respawn records whether a predecessor was still running at that moment.
    """

    live_scopes: set[str] = field(default_factory=set)  # scopes that stay active with no agent in a pane
    call_cost: float = 0  # seconds of the monotonic clock each runner call takes
    mono: float = 5_000.0
    stopped_at: list[float] = field(default_factory=list)  # monotonic time of each scope stop
    respawned_over_live_agent: list[bool] = field(default_factory=list)
    # Extra panes for list-panes: (session_name, pane_id, pane_dead_int, is_service_int)
    extra_panes: list[tuple[str, str, int, int]] = field(default_factory=list)
    # Atomic if-shell sends that actually executed: (target, "literal"|"enter", payload)
    delivered_if_shell_sends: list[tuple[str, str, str]] = field(default_factory=list)

    def _session_for_pane_id(self, pane_id: str) -> str | None:
        for name, pane in self.sessions.items():
            if getattr(pane, "pane_id", None) == pane_id:
                return name
        return None

    def typed(self, session: str | None = None) -> list[str]:
        if session is None:
            return super().typed() + [payload for _t, kind, payload in self.delivered_if_shell_sends if kind == "literal"]
        pane_id = getattr(self.sessions.get(session), "pane_id", None)
        out = []
        for call in self.calls:
            if call[:2] == ["tmux", "send-keys"] and "-l" in call:
                target = call[call.index("-t") + 1]
                if target == f"={session}:" or (pane_id is not None and target == pane_id):
                    out.append(call[call.index("-l") + 1])
        for target, kind, payload in self.delivered_if_shell_sends:
            if kind == "literal" and (target == f"={session}:" or (pane_id is not None and target == pane_id)):
                out.append(payload)
        return out

    def delivered_enters(self, session: str) -> list[str]:
        pane_id = getattr(self.sessions.get(session), "pane_id", None)
        out: list[str] = []
        for call in self.calls:
            if call[:2] == ["tmux", "send-keys"] and "Enter" in call:
                target = call[call.index("-t") + 1]
                if target == f"={session}:" or (pane_id is not None and target == pane_id):
                    out.append(target)
        for target, kind, _payload in self.delivered_if_shell_sends:
            if kind == "enter" and (target == f"={session}:" or (pane_id is not None and target == pane_id)):
                out.append(target)
        return out

    def _ps_rows(self, *, with_start: bool) -> list[str]:
        rows = super()._ps_rows(with_start=with_start)
        shells = {pane.pane_pid: getattr(pane, "pane_start", BOOT) for pane in self.sessions.values()}
        shell_rows = [f"{pid} 1 {start} bash" if with_start else f"{pid} 1 bash" for pid, start in shells.items()]
        return rows[:1] + shell_rows + rows[1:]

    def _scope_state(self, unit: str) -> str:
        if unit in self.live_scopes:
            return "active"
        for pane in self.sessions.values():
            if getattr(pane, "scope", None) == unit and pane.agent:
                return "active" if pane.stop_age is None else "deactivating"
        return "inactive"

    def monotonic(self) -> float:
        return self.mono

    def run(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.mono += self.call_cost
        self._age(self.call_cost)
        if argv[0] == "cat":
            self.calls.append(list(argv))
            if "cat" in self.override:
                return self.override["cat"]  # type: ignore[return-value]
            pid = argv[1].split("/")[2]
            for pane in self.sessions.values():
                if pane.agent and pane.agent_pid == pid:
                    return self._ok(
                        CGROUP if pane.scope == SCOPE else "0::/user.slice/user-1000.slice/session-3.scope\n"
                    )
            return self._fail("No such file or directory")
        if argv[0] == "systemctl":
            self.calls.append(list(argv))
            if argv[2] == "is-active":
                return subprocess.CompletedProcess(argv, 0, self._scope_state(argv[3]) + "\n", "")
            assert argv[2:4] == ["stop", "--no-block"], argv
            self.stopped_at.append(self.mono)
            for pane in self.sessions.values():
                if pane.scope == argv[4] and pane.agent and pane.stop_age is None:
                    pane.stop_age = 0.0
                    self._age(0.0)
            return self._ok("")
        if argv[:2] == ["tmux", "list-panes"]:
            self.calls.append(list(argv))
            if "list-panes" in self.override:
                injected = self.override["list-panes"]
                if isinstance(injected, Exception):
                    raise injected
                return injected
            filt = argv[argv.index("-f") + 1] if "-f" in argv else ""
            match = re.search(r"#\{==:#\{session_name\},([^}]+)\}", filt)
            wanted = match.group(1) if match else None
            rows: list[str] = []
            for name, pane in self.sessions.items():
                if wanted is not None and name != wanted:
                    continue
                pid_id = getattr(pane, "pane_id", "%0")
                is_svc = 1 if getattr(pane, "service_pane", True) else 0
                rows.append(f"{pid_id}\t0\t{is_svc}")
            for name, pid_id, dead, is_svc in self.extra_panes:
                if wanted is not None and name != wanted:
                    continue
                rows.append(f"{pid_id}\t{dead}\t{is_svc}")
            return self._ok("\n".join(rows) + ("\n" if rows else ""))
        if argv[:2] == ["tmux", "if-shell"]:
            self.calls.append(list(argv))
            for key in ("if-shell", "send-keys"):
                if key in self.override:
                    injected = self.override[key]
                    if isinstance(injected, Exception):
                        raise injected
                    return injected
            assert argv[2:4] == ["-F", "-t"] and len(argv) == 8, argv
            target, cond, true_cmd, false_cmd = argv[4], argv[5], argv[6], argv[7]
            assert cond == cg.PANE_SAFE_SEND_FORMAT, cond
            assert false_cmd == "display-message -p -l withheld", false_cmd
            session_name = (
                self._session_for_pane_id(target)
                if target.startswith("%")
                else target.strip("=").split(":")[0]
            )
            if session_name is None or session_name not in self.sessions:
                return self._fail(f"can't find pane: {target}")
            pane = self.sessions[session_name]
            safe = (
                getattr(pane, "in_mode", 0) == 0
                and not getattr(pane, "synchronized", False)
                and not getattr(pane, "input_off", False)
            )
            if not safe:
                return self._ok("withheld\n")
            suffix = " ; display-message -p -l sent"
            assert true_cmd.endswith(suffix), true_cmd
            tokens = shlex.split(true_cmd[: -len(suffix)])
            assert tokens[:2] == ["send-keys", "-t"] and tokens[2] == target, tokens
            if len(tokens) >= 6 and tokens[3:5] == ["-l", "--"]:
                payload = tokens[5]
                self.delivered_if_shell_sends.append((target, "literal", payload))
                self._apply_send_keys_echo(pane, ["tmux", "send-keys", "-t", target, "-l", payload])
            elif tokens[3:] == ["Enter"]:
                self.delivered_if_shell_sends.append((target, "enter", "Enter"))
                self._apply_send_keys_echo(pane, ["tmux", "send-keys", "-t", target, "Enter"])
            else:
                raise AssertionError(f"unexpected guarded send-keys command: {tokens}")
            return self._ok("sent\n")
        if argv[:2] == ["tmux", "display-message"] and "#{pane_in_mode}" in argv[-1]:
            self.calls.append(list(argv))
            if "display-message" in self.override:
                injected = self.override["display-message"]
                if isinstance(injected, Exception):
                    raise injected
                return injected
            target = argv[argv.index("-t") + 1]
            session_name = (
                self._session_for_pane_id(target)
                if target.startswith("%")
                else target.strip("=").split(":")[0]
            )
            if session_name is None or session_name not in self.sessions:
                return self._fail(f"can't find pane: {target}")
            pane = self.sessions[session_name]
            in_mode = getattr(pane, "in_mode", 0)
            synced = 1 if getattr(pane, "synchronized", False) else 0
            input_off = 1 if getattr(pane, "input_off", False) else 0
            return self._ok(f"{in_mode}\t{synced}\t{input_off}\n")
        if argv[0] == "tmux" and "-t" in argv:
            t_idx = argv.index("-t") + 1
            target = argv[t_idx]
            if target.startswith("%"):
                session_name = self._session_for_pane_id(target)
                if session_name is None:
                    self.calls.append(list(argv))
                    return self._fail(f"can't find pane: {target}")
                rewritten = list(argv)
                rewritten[t_idx] = f"={session_name}:"
                result = super().run(rewritten)
                self.calls[-1] = list(argv)  # preserve exact %pane target in recorded calls
                if argv[1] == "send-keys" and result.returncode == 0:
                    self._apply_send_keys_echo(self.sessions[session_name], argv)
                return result
        if argv[:2] == ["tmux", "send-keys"]:
            result = super().run(argv)
            if result.returncode == 0 and "-t" in argv:
                session_name = argv[argv.index("-t") + 1].strip("=").split(":")[0]
                if session_name in self.sessions:
                    self._apply_send_keys_echo(self.sessions[session_name], argv)
            return result
        if argv[:2] == ["tmux", "respawn-pane"]:
            result = super().run(argv)
            pane = self.sessions[argv[argv.index("-t") + 1].strip("=:")]
            alive = pane.agent is not None
            self.respawned_over_live_agent.append(alive)
            occurrence = next(a.split("=", 1)[1] for a in argv if a.startswith("LU_LANE_RELAUNCH_ID="))
            if alive:  # the successor's single-instance check meets the predecessor
                pane.agent, pane.stop_age = None, None
                pane.text = launcher_output(occurrence, 3, "refused: a CTO process is still running")
            else:
                pane.agent, pane.agent_pid, pane.agent_start = "claude", "400", "Fri Oct 16 12:30:00 2026"
                pane.text = claude_text(1)
            return result
        return super().run(argv)

    @staticmethod
    def _apply_send_keys_echo(pane: FakePane, argv: list[str]) -> None:
        if getattr(pane, "in_mode", 0) != 0 or getattr(pane, "input_off", False):
            return
        if "-l" in argv:
            text = argv[argv.index("-l") + 1]
            lines = pane.text.splitlines()
            for idx in range(len(lines) - 1, -1, -1):
                match = re.match(r"^(\s*(?:>|❯))\s*$", lines[idx])
                if match is not None:
                    if getattr(pane, "_pre_typed_text", None) is None:
                        pane._pre_typed_text = pane.text  # type: ignore[attr-defined]
                    lines[idx] = f"{match.group(1)} {text}"
                    pane.text = "\n".join(lines)
                    break
        elif "Enter" in argv and getattr(pane, "_pre_typed_text", None) is not None:
            pane.text = pane._pre_typed_text  # type: ignore[attr-defined]
            pane._pre_typed_text = None  # type: ignore[attr-defined]

    def _age(self, seconds: float) -> None:
        for pane in self.sessions.values():
            if pane.stop_age is not None and pane.agent:
                pane.stop_age += seconds
                if pane.exit_after_stop is not None and pane.stop_age >= pane.exit_after_stop:
                    pane.agent, pane.stop_age = None, None
                    pane.launcher_running = pane.launcher_lag > 0
            elif pane.launcher_running and pane.launcher_lag > 0:
                pane.launcher_lag -= seconds
                pane.launcher_running = pane.launcher_lag > 0

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self.mono += seconds
        self._age(seconds)


def launcher_output(occurrence: str, rc: int, tail: str) -> str:
    """What the fixed pane script prints around a launcher run (scripts/ops/driver_lanes.py)."""
    return f"\n{START_MARKER}{occurrence}\n{tail}\n\n{EXIT_MARKER}{rc} id={occurrence}\n"


class Harness:
    def __init__(self, tmp_path: Path, **panes: FakePane) -> None:
        self.fake = ShellTmux(sessions=dict(panes), now=START.timestamp())
        self.moment = START
        self.logs: list[str] = []
        self.sent: list[tuple[str, str]] = []
        self.kinds: list[tuple[str, str, str]] = []  # (recipient, key, kind) per send
        self.posted: dict[str, str] = {}  # sender -> created_at of a HANDOFF-DONE post
        self.unread: int | None = 0
        self.state: dict = {}
        self.proc_root = tmp_path / "proc"
        self.rollouts = tmp_path / "rollouts"
        self.rollouts.mkdir(exist_ok=True)
        for session, pane in panes.items():
            if pane.agent == "codex":
                self.compactions(session, 0)
        registry = load_registry()
        # Exercise the existing guard state machine on a fixture lead lane.
        legacy_lanes = tuple(replace(lane, restart_owner="lane-tools") for lane in registry.lanes)
        self.guard = cg.Guard(
            registry=replace(registry, lanes=legacy_lanes),
            repo_root=tmp_path / "repo",
            tmux=cg.Tmux(
                run=self.fake.run,
                sleep=self.fake.sleep,
                clock=lambda: self.moment.timestamp(),
                monotonic=self.fake.monotonic,
            ),
            log=self.logs.append,
            send=self.send,
            handoff_posts=lambda sender, since: {stamp} if (stamp := self.posted.get(sender, "")) >= since else set(),
            unread_count=lambda _recipient: self.unread,
            now=lambda: self.moment,
        )
        self.guard.tmux.proc_root = self.proc_root

    def send(self, recipient: str, body: str, key: str, kind: str) -> None:
        # The lane and CTO drains both process ordinary request mail.
        lane_seats = {lane.sender for lane in self.guard.registry.lanes}
        assert kind == (cg.HANDOFF_REQUEST if recipient in lane_seats else cg.ALERT), (recipient, kind, key)
        self.kinds.append((recipient, key, kind))
        self.sent.append((recipient, body))

    def tick(self, *only: str) -> None:
        self.guard.run(self.state, list(only))

    def advance(self, minutes: float) -> None:
        self.moment += dt.timedelta(minutes=minutes)

    def pane(self, session: str) -> FakePane:
        return self.fake.sessions[session]

    def compactions(self, session: str, count: int) -> Path:
        """The fake agent holds its own rollout open, independently of the pane percent."""
        pid = self.pane(session).agent_pid
        path = self.rollouts / f"rollout-{pid}.jsonl"
        records = [{"type": "session_meta", "payload": {"id": "01234567-89ab-4cde-8fab-0123456789ab"}}]
        records += [{"type": "compacted", "payload": {}} for _ in range(count)]
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        fd = self.proc_root / pid / "fd" / "3"
        fd.parent.mkdir(parents=True, exist_ok=True)
        if not fd.is_symlink():
            fd.symlink_to(path)
        return path


def claude_pane(pct: int, *lines: str, busy: bool = False) -> Pane:
    return Pane(text=claude_text(pct, *lines, busy=busy), agent="claude")


def codex_pane(pct: int, *lines: str, ready: bool = True) -> Pane:
    return Pane(text=codex_text(pct, *lines, ready=ready), agent="codex")


# ---- lane resolution ------------------------------------------------------------
def test_every_lane_is_resolved_by_session_name_never_by_pane_id(tmp_path: Path) -> None:
    panes = {lane.session: claude_pane(10) for lane in load_registry().lanes}
    h = Harness(tmp_path, **panes)
    h.tick()
    sessions = {lane.session for lane in load_registry().lanes}
    assert {t.strip("=").split(":")[0] for t in h.fake.targets()} == sessions
    assert all(t.startswith("=") and "%" not in t for t in h.fake.targets())
    for path in ("config/driver_lanes.json", "ops/context_guard.py", "ops/lane_relaunch.py"):
        text = machinery_path(path).read_text(encoding="utf-8")
        assert re.search(r"%\d", text) is None, path
        assert '"pane"' not in text, path
    lanes = json.loads(machinery_path("config/driver_lanes.json").read_text(encoding="utf-8"))
    for lane in lanes["lanes"]:
        if lane["kind"] == "codex":
            assert lane["account"] == "sub"
        else:
            assert "account" not in lane


def test_missing_session_is_logged_and_skipped(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.tick("infra-muse")
    assert h.logs == ["infra watch: tmux session infra-muse missing"]
    assert h.fake.typed() == []


def test_context_guard_never_touches_service_owned_cto(tmp_path: Path) -> None:
    """Defect class: the legacy three-compact guard races the CTO service."""
    h = Harness(tmp_path, cto=FakePane(agent="claude"))
    h.guard.registry = load_registry()
    h.state["cto"] = {"phase": "handoff", "compactions": 8}
    h.tick("cto")
    assert set(h.state.get("cto", {})) <= {"inbox_wake"}
    assert cg.sessions_in_handoff(h.state) == []
    assert h.fake.targets() == [] and h.sent == []


def missing_lead_alert_times(h: Harness, minutes: int) -> list[int]:
    """Tick every 5 minutes for ``minutes``; return the minutes at which claude-cto was alerted."""
    times = []
    for minute in range(0, minutes + 1, 5):
        before = len(h.sent)
        h.tick()
        times += [minute] * sum(recipient == "claude-cto" for recipient, _ in h.sent[before:])
        h.advance(5)
    return times


def test_missing_lead_lane_alerts_claude_cto_after_15_minutes_then_hourly(tmp_path: Path) -> None:
    """Defect class: silent dead seat. The CTO session was missing for 13 hours and the guard only logged it."""
    h = Harness(tmp_path)  # no session at all: every lane is missing
    assert missing_lead_alert_times(h, 135) == [15, 75, 135]
    assert {recipient for recipient, _ in h.sent} == {"claude-cto"}  # non-lead lanes only log
    assert "lead lane cto has no tmux session cto for 15 min" in h.sent[0][1]
    assert h.fake.typed() == []
    assert not any(call[:2] in (["tmux", "new-session"], ["tmux", "respawn-pane"]) for call in h.fake.calls)
    h.fake.sessions["cto"] = claude_pane(10)
    h.tick("cto")
    assert "missing_since" not in h.state["cto"]
    del h.fake.sessions["cto"]
    h.sent.clear()
    assert missing_lead_alert_times(h, 15) == [15]  # a fresh absence waits its own 15 minutes


def test_missing_lead_lane_alert_names_a_removed_socket_under_a_running_server(tmp_path: Path) -> None:
    """Defect class: unreachable live tmux server. The socket file was deleted, the server kept running and
    attached clients worked, but the guard's ``has-session`` could not connect and said only "missing"."""
    (tmp_path / "tmux").mkdir()  # an existing prefix of a path with a space must not hide the removed socket
    socket = tmp_path / "tmux space" / "tmux-1000" / "default"
    h = Harness(tmp_path)
    h.fake.servers = ["2793205 tmux new -s cto"]
    h.fake.override["has-session"] = subprocess.CompletedProcess(
        [], 1, "", f"error connecting to {socket} (No such file or directory)\n"
    )
    assert missing_lead_alert_times(h, 15) == [15]
    body = h.sent[-1][1]
    assert f"The socket file {socket} is gone while tmux server processes still run (2793205 tmux new -s cto)" in body
    assert "kill -USR1" in body and f"parent directory of {socket} is missing" in body
    assert "The guard sends no signal." in body
    assert not any(call[0] in ("kill", "systemd-run") for call in h.fake.calls)
    h.fake.override["pgrep"] = subprocess.CompletedProcess([], 2, "", "pgrep: cannot read the process table")
    h.state.clear()
    missing_lead_alert_times(h, 15)
    assert "tmux server processes unknown (pgrep rc=2)" in h.sent[-1][1]  # a failed probe is not "no server"
    del h.fake.override["pgrep"]
    socket.parent.mkdir(parents=True)
    socket.touch()  # a socket file that still exists is not the removed-socket case
    h.state.clear()
    h.sent.clear()
    missing_lead_alert_times(h, 15)
    assert "is gone" not in h.sent[-1][1] and str(socket) in h.sent[-1][1]


# ---- Claude threshold -------------------------------------------------------------
def test_claude_lanes_share_the_70_percent_threshold(tmp_path: Path) -> None:
    assert load_registry().settings["claude_handoff_pct"] == 70
    h = Harness(tmp_path, **{"infra-muse": claude_pane(69), "devops-muse": claude_pane(69), "cto": claude_pane(69)})
    h.tick()
    assert h.fake.typed() == []
    for session in ("infra-muse", "devops-muse", "cto"):
        h.pane(session).text = claude_text(70)
    h.tick()
    typed = {s: h.fake.typed(s) for s in ("infra-muse", "devops-muse", "cto")}
    assert all(len(v) == 1 and v[0].startswith("HANDOFF NOW") for v in typed.values()), typed
    for session, db_lane in (("infra-muse", "infra"), ("devops-muse", "devops"), ("cto", "cto")):
        assert f"record a DB handoff_note for lane {db_lane} (" in typed[session][0], (session, typed[session][0])
    assert "for lane epics" not in typed["cto"][0]
    assert {h.state[s]["phase"] for s in typed} == {"handoff"}
    assert len(h.sent) == 3


# ---- HANDOFF-DONE matching ---------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "count"),
    [
        (ECHO, 0),
        ("  'HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md' to Fleet Comms", 0),
        ("Handoff written; HANDOFF-DONE infra is next", 0),
        ("⏺ HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md", 1),
        ("• HANDOFF-DONE harness .claude/monitor-epic/DRIVER-STATE.md", 1),
        ("HANDOFF-DONE 0a1b2c3d .claude/epics-epic/DRIVER-STATE.md", 1),
        ("HANDOFF-DONEX", 0),
    ],
)
def test_handoff_done_counts_only_standalone_response_lines(text: str, count: int) -> None:
    assert cg.done_lines(text) == count


def test_prompt_echo_does_not_end_the_session(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"infra-muse": claude_pane(70)})
    h.tick()
    assert h.fake.typed("infra-muse") == [ECHO.removeprefix("> ")]
    h.pane("infra-muse").text = claude_text(71, ECHO)
    h.advance(5)
    h.tick()
    assert "/exit" not in h.fake.typed("infra-muse")
    h.pane("infra-muse").text = claude_text(72, ECHO, "⏺ HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md")
    h.advance(5)
    h.tick()
    assert h.fake.typed("infra-muse")[-1] == "/exit"


def test_handoff_done_in_watch_phase_starts_the_exit_without_waiting_for_the_threshold(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"cto": claude_pane(65)})
    h.tick("cto")
    h.pane("cto").text = claude_text(66, "⏺ HANDOFF-DONE 0a1b2c3d .claude/epics-epic/DRIVER-STATE.md")
    h.advance(5)
    h.tick("cto")
    assert h.state["cto"]["phase"] == "handoff"
    assert h.state["cto"]["done_seen"] is True
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == ["/exit"]  # no HANDOFF NOW: the lane had already handed off


def test_handoff_done_posted_to_fleet_in_watch_phase_is_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(handoff_select.DRIVER_STATE_CLI_ENV, "")
    monkeypatch.setattr(handoff_select, "load_stream_entries", lambda *_args, **_kwargs: [])
    h = Harness(tmp_path, **{"harness": codex_pane(40)})
    h.guard.tmux.proc_root = tmp_path / "unavailable-proc"
    h.tick("harness")
    assert h.state["harness"]["compactions"] is None
    h.advance(5)
    h.posted["codex-monitor"] = cg.iso(h.moment)
    h.tick("harness")
    assert h.state["harness"]["phase"] == "handoff"
    h.advance(5)
    h.tick("harness")
    assert h.fake.typed("harness") == ["/quit"]


def test_previous_sessions_handoff_done_does_not_end_a_fresh_session(tmp_path: Path) -> None:
    old = "⏺ HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md"
    h = Harness(tmp_path, **{"infra-muse": FakePane(text=claude_text(12, old), agent="claude", agent_pid="300")})
    h.posted["claude-infra"] = cg.iso(START - dt.timedelta(minutes=1))
    h.tick("infra-muse")
    h.advance(5)
    h.tick("infra-muse")
    assert h.state["infra-muse"]["phase"] == "watch"
    assert h.fake.typed() == []


def test_new_agent_process_resets_the_fleet_watch_window(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"infra-muse": claude_pane(30)})
    h.tick("infra-muse")
    h.advance(30)
    h.posted["claude-infra"] = cg.iso(h.moment)  # the old session's handoff post
    h.pane("infra-muse").agent_pid = "201"  # a human relaunched the lane before the guard ticked
    h.advance(1)
    h.tick("infra-muse")
    assert h.state["infra-muse"]["phase"] == "watch"
    assert h.fake.typed() == []


# ---- handoff phase ----------------------------------------------------------------
def test_handoff_now_is_resent_every_15_minutes_until_done(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"devops-muse": claude_pane(70)})
    h.tick("devops-muse")  # the other lanes are absent; the absent lead lane would alert at +15
    for minutes in (5, 5):  # +5, +10: no reminder yet
        h.advance(minutes)
        h.tick("devops-muse")
    assert len(h.fake.typed("devops-muse")) == 1
    h.advance(5)  # +15
    h.tick("devops-muse")
    typed = h.fake.typed("devops-muse")
    assert len(typed) == 2 and typed[1].startswith("HANDOFF NOW (reminder 2,")
    assert len(h.sent) == 2
    assert any("HANDOFF NOW re-sent (reminder 2)" in line for line in h.logs)


def test_lane_in_handoff_is_listed_for_keepalive_suppression(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"devops-muse": claude_pane(70), "infra-muse": claude_pane(20)})
    h.tick()
    assert cg.sessions_in_handoff(h.state) == ["devops-muse"]
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cg.save_state(state_dir / "state.json", h.state)
    result = subprocess.run(
        [sys.executable, str(machinery_path("ops/context_guard.py")), "handoff-sessions", "--state-dir", str(state_dir)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(result.stdout) == ["devops-muse"]


def test_codex_quit_is_retried_when_the_first_is_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(handoff_select.DRIVER_STATE_CLI_ENV, "")
    monkeypatch.setattr(handoff_select, "load_stream_entries", lambda *_args, **_kwargs: [])
    h = Harness(tmp_path, **{"codex-atlas": codex_pane(40)})
    h.tick("codex-atlas")
    h.posted["codex-atlas"] = cg.iso(h.moment)
    h.advance(5)
    h.tick("codex-atlas")  # watch: HANDOFF-DONE posted -> handoff (done)
    h.advance(5)
    h.tick("codex-atlas")
    assert h.fake.typed("codex-atlas") == ["/quit"]
    h.advance(5)
    h.tick("codex-atlas")
    assert h.fake.typed("codex-atlas") == ["/quit"]  # 5 minutes: not yet
    h.advance(5)
    h.tick("codex-atlas")
    assert h.fake.typed("codex-atlas") == ["/quit", "/quit"]
    assert h.state["codex-atlas"]["quit_attempts"] == 2


def test_agent_surviving_two_exits_after_handoff_done_is_relaunched(tmp_path: Path) -> None:
    """Defect class: a swallowed Claude /exit leaves a completed handoff stuck forever."""
    h = Harness(tmp_path, **{"cto": claude_pane(70)})
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto")[-1].startswith("HANDOFF NOW")
    assert respawns(h) == []

    secret = "sk-" + "testcredential" * 4
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto", "exit stayed open", f"API_KEY={secret}")
    h.tick("cto")
    assert h.fake.typed("cto")[-1] == "/exit"
    assert respawns(h) == []

    # The timer tick can be 299 seconds after a command typed a second into the previous tick.
    h.advance(299 / 60)
    h.tick("cto")
    assert h.fake.typed("cto").count("/exit") == 2
    assert any("exit stayed open" in line for line in h.logs)
    assert secret not in "\n".join(h.logs)
    assert respawns(h) == []  # the second attempt gets its own tick to exit

    h.advance(5)
    h.fake.clients = [("cto", int(h.moment.timestamp()))]
    h.tick("cto")
    assert respawns(h) == []
    h.fake.clients.clear()
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto", busy=True)
    h.tick("cto")
    assert respawns(h) == []
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto", "exit stayed open", f"API_KEY={secret}")
    h.tick("cto")
    assert len(respawns(h)) == 1
    assert respawns(h)[0][respawns(h)[0].index("-t") + 1] == "=cto:"
    assert "./start-claude-cto.sh" in respawns(h)[0]
    assert h.state["cto"]["phase"] == "watch"
    alerts = [body for recipient, body in h.sent if recipient == "claude-cto"]
    assert len(alerts) == 1 and "exit stayed open" in alerts[0]
    assert secret not in alerts[0]
    h.tick("cto")
    assert len(respawns(h)) == 1
    assert len([body for recipient, body in h.sent if recipient == "claude-cto"]) == 1


def stuck_exit_harness(tmp_path: Path, **pane_fields: object) -> Harness:
    """A cto lane whose idle agent has swallowed two ``/exit`` after HANDOFF-DONE: the next tick is the forced relaunch."""
    h = Harness(tmp_path, **{"cto": Pane(text=claude_text(70), agent="claude", **pane_fields)})
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto")
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto").count("/exit") == 2
    assert respawns(h) == []
    h.advance(5)
    return h


def systemctl(h: Harness, verb: str) -> list[list[str]]:
    return [call for call in h.fake.calls if call[:2] == ["systemctl", "--user"] and verb in call]


def cto_alerts(h: Harness) -> list[str]:
    return [body for recipient, body in h.sent if recipient == "claude-cto"]


def test_forced_relaunch_stops_the_scope_and_waits_for_the_agent_before_respawning(tmp_path: Path) -> None:
    """AC-01/AC-03: the 2026-11-02 agent outlives its pane by seconds; the successor must not start before it is gone."""
    h = stuck_exit_harness(tmp_path, exit_after_stop=8, launcher_lag=3)
    h.tick("cto")
    assert systemctl(h, "stop") == [["systemctl", "--user", "stop", "--no-block", SCOPE]]
    assert h.fake.calls.index(systemctl(h, "stop")[0]) < h.fake.calls.index(respawns(h)[0])
    assert h.fake.respawned_over_live_agent == [False]  # nothing of the predecessor was running at the respawn
    pane = h.pane("cto")
    assert pane.agent == "claude" and pane.agent_pid == "400"  # the successor started
    assert "refused" not in pane.text
    assert h.state["cto"]["phase"] == "watch" and h.state["cto"]["predecessor_scope"] == SCOPE
    assert len(cto_alerts(h)) == 1 and "survived two /exit attempts" in cto_alerts(h)[0]


def test_old_scope_leftover_that_never_exits_blocks_the_respawn_and_alerts_once(tmp_path: Path) -> None:
    h = stuck_exit_harness(tmp_path, exit_after_stop=None)
    h.tick("cto")
    assert respawns(h) == []
    assert h.state["cto"]["phase"] == "handoff"
    assert len(systemctl(h, "stop")) == 1
    alerts = cto_alerts(h)
    assert len(alerts) == 1 and "relaunch held" in alerts[0] and SCOPE in alerts[0] and "60s" in alerts[0]
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == [] and len(cto_alerts(h)) == 1  # one alert per handoff phase, still no respawn
    h.pane("cto").agent = None  # it finally exits: the ordinary relaunch takes over
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1 and h.fake.respawned_over_live_agent == [False]


def test_forced_relaunch_never_stops_an_agent_it_cannot_place_in_a_driver_scope(tmp_path: Path) -> None:
    h = stuck_exit_harness(tmp_path, scope=None)
    h.tick("cto")
    assert systemctl(h, "stop") == [] and respawns(h) == []
    assert len(cto_alerts(h)) == 1 and "not in a lu-driver scope" in cto_alerts(h)[0]


def test_forced_relaunch_waits_while_the_launcher_is_still_exiting_after_the_agent_is_gone(tmp_path: Path) -> None:
    h = stuck_exit_harness(tmp_path, launcher_lag=70)
    h.tick("cto")
    assert respawns(h) == [] and len(cto_alerts(h)) == 1 and "launcher is still exiting" in cto_alerts(h)[0]


def test_unreadable_agent_cgroup_never_stops_or_respawns(tmp_path: Path) -> None:
    h = stuck_exit_harness(tmp_path)
    h.fake.override["cat"] = subprocess.CompletedProcess([], 1, "", "No such file or directory")
    h.tick("cto")
    assert systemctl(h, "stop") == [] and respawns(h) == []
    assert any("telemetry unavailable" in line and "agent cgroup" in line for line in h.logs)


def test_human_activity_blocks_the_scope_stop(tmp_path: Path) -> None:
    """AC-04: the human-activity guard also covers the new stop."""
    h = stuck_exit_harness(tmp_path)
    h.fake.clients = [("cto", int(h.moment.timestamp()))]
    h.tick("cto")
    assert systemctl(h, "stop") == [] and respawns(h) == []


def test_agent_is_never_stopped_before_handoff_done(tmp_path: Path) -> None:
    """AC-04: no forced kill without HANDOFF-DONE, however long the handoff takes."""
    h = Harness(tmp_path, **{"cto": claude_pane(70)})
    h.tick("cto")
    for _ in range(30):
        h.advance(5)
        h.tick("cto")
    assert systemctl(h, "stop") == [] and respawns(h) == []


def test_replaced_agent_during_the_wait_is_never_respawned_over(tmp_path: Path) -> None:
    h = stuck_exit_harness(tmp_path, exit_after_stop=None)
    original_sleep = h.fake.sleep

    def replace_then_sleep(seconds: float) -> None:
        h.pane("cto").agent_pid, h.pane("cto").agent_start = "555", "Fri Oct 16 12:20:00 2026"  # a human relaunch
        original_sleep(seconds)

    h.guard.tmux.sleep = replace_then_sleep
    h.tick("cto")
    assert respawns(h) == []
    assert any("replaced while waiting for the predecessor" in line for line in h.logs)


def test_a_scope_kept_alive_by_background_tasks_still_blocks_the_next_ticks_respawn(tmp_path: Path) -> None:
    """The recorded scope outlives the agent: an empty pane is not proof that the predecessor is gone."""
    h = stuck_exit_harness(tmp_path)
    h.fake.live_scopes.add(SCOPE)
    h.tick("cto")  # the agent exits on the stop, the scope stays active: the wait expires
    assert respawns(h) == [] and h.pane("cto").agent is None
    assert h.state["cto"]["predecessor_scope"] == SCOPE and len(cto_alerts(h)) == 1
    h.advance(5)
    h.tick("cto")  # agent gone and pane idle, but the recorded scope is still active
    assert respawns(h) == [] and len(cto_alerts(h)) == 1
    h.fake.live_scopes.clear()
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1 and h.fake.respawned_over_live_agent == [False]


class Killed(BaseException):
    """The service timeout ending the pass: not an ``Exception``, so no lane handler catches it."""


def test_the_scope_is_saved_before_its_stop_so_a_killed_pass_still_holds_the_next_tick(tmp_path: Path) -> None:
    """The service timeout can end a pass before the end-of-run save; the next process must still hold."""
    state_path = tmp_path / "state.json"
    h = stuck_exit_harness(tmp_path)
    h.guard.checkpoint = lambda state: cg.save_state(state_path, state)
    h.fake.live_scopes.add(SCOPE)  # background tasks keep the scope active after the agent exits

    def killed(_seconds: float) -> None:
        raise Killed

    h.guard.tmux.sleep = killed
    with pytest.raises(Killed):
        h.tick("cto")  # killed mid-wait: the end-of-run save never ran
    assert systemctl(h, "stop") != [] and respawns(h) == []
    assert cg.load_state(state_path)["cto"]["predecessor_scope"] == SCOPE

    h.guard.tmux.sleep = h.fake.sleep
    h.state = cg.load_state(state_path)  # a new process starts from disk
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == []  # the agent is gone and the pane idle, but the scope is not
    h.fake.live_scopes.clear()
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1 and h.fake.respawned_over_live_agent == [False]


def test_nothing_is_stopped_when_the_scope_record_cannot_be_saved(tmp_path: Path) -> None:
    h = stuck_exit_harness(tmp_path)

    def refuse_to_save(_state: dict) -> None:
        raise OSError("disk full")

    h.guard.checkpoint = refuse_to_save
    h.tick("cto")
    assert systemctl(h, "stop") == [] and respawns(h) == []
    assert any("error OSError" in line for line in h.logs)


def test_a_reused_pid_never_lends_its_scope_to_the_predecessor(tmp_path: Path) -> None:
    """The agent exits between the snapshot and the cgroup read and another process takes its pid."""
    h = stuck_exit_harness(tmp_path)

    def reuse_pid() -> None:
        h.pane("cto").agent_start = "Fri Oct 16 12:20:00 2026"  # same pid, a different process

    before_call(h.guard.tmux, "cat", reuse_pid)
    h.tick("cto")
    assert systemctl(h, "stop") == [] and respawns(h) == []
    assert "predecessor_scope" not in h.state["cto"]
    assert any("pid was reused" in line for line in h.logs)


def test_scope_that_stays_active_at_the_pending_retry_blocks_it(tmp_path: Path) -> None:
    h = relaunched(tmp_path)
    refuse(h)
    h.advance(5)
    h.tick("cto")  # a refusal with nothing of the predecessor left: the retry is scheduled
    h.fake.live_scopes.add(SCOPE)
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1


def test_pending_retry_is_cancelled_when_a_person_replaces_the_pane(tmp_path: Path) -> None:
    h = relaunched(tmp_path)
    refuse(h)
    h.advance(5)
    h.tick("cto")
    pane = h.pane("cto")
    pane.pane_pid, pane.text = "777", "$ "  # a person opens their own shell in the lane
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1
    assert "relaunch_retry" not in h.state["cto"]
    assert any("pending retry cancelled" in line for line in h.logs)
    for _ in range(2):
        h.advance(5)
        h.tick("cto")
    assert len(respawns(h)) == 1


def test_the_wait_is_bounded_by_the_clock_including_slow_telemetry(tmp_path: Path) -> None:
    """Each runner call takes 5 s: the deadline still ends the wait 60 s after the stop, plus at most one polling pass."""
    h = stuck_exit_harness(tmp_path, exit_after_stop=None)
    h.fake.call_cost = 5
    alerted_at: list[float] = []
    h.guard.send = lambda recipient, body, key, kind: alerted_at.append(h.fake.mono)
    h.tick("cto")
    assert respawns(h) == [] and len(alerted_at) == 1
    polling_pass = 5 * 5 + 1  # the snapshot (3 reads), the scope state and the process table, plus the sleep
    assert alerted_at[0] - h.fake.stopped_at[0] <= cg.PREDECESSOR_EXIT_SECONDS + polling_pass + 5


def exits_by_itself(tmp_path: Path) -> Harness:
    """A cto lane with HANDOFF-DONE posted whose agent then exits on its own, before the next tick (#12569)."""
    h = Harness(tmp_path, **{"cto": claude_pane(70)})
    h.tick("cto")  # watch -> handoff
    h.advance(5)
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto")
    h.tick("cto")
    h.pane("cto").agent = None
    h.advance(5)
    return h


def test_an_ordinary_exit_whose_scope_outlives_the_agent_is_relaunched_only_after_the_scope_exits(
    tmp_path: Path,
) -> None:
    """AC-01: background tasks keep the scope active after the agent leaves; the successor would refuse (rc=3)."""
    state_path = tmp_path / "state.json"
    saved_before_exit: list[bool] = []
    h = Harness(tmp_path, **{"cto": claude_pane(70)})
    h.guard.checkpoint = lambda state: (
        cg.save_state(state_path, state),
        saved_before_exit.append("/exit" not in h.fake.typed("cto")),
    )[0]
    h.tick("cto")
    h.advance(5)
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto")
    h.tick("cto")
    assert h.fake.typed("cto")[-1] == "/exit"
    # The scope was saved with the agent's pid and start time before /exit was typed.
    assert saved_before_exit == [True]
    assert cg.load_state(state_path)["cto"]["exit_evidence"] == {"agent": h.state["cto"]["agent_id"], "scope": SCOPE}

    h.pane("cto").agent = None  # the agent exits; its background tasks keep the scope active
    h.fake.live_scopes.add(SCOPE)
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == [] and h.state["cto"]["phase"] == "handoff"
    assert systemctl(h, "stop") == []  # the agent left by itself: its leftover tasks are held for, not killed
    assert len(cto_alerts(h)) == 1 and "relaunch held" in cto_alerts(h)[0] and SCOPE in cto_alerts(h)[0]
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == [] and len(cto_alerts(h)) == 1
    h.fake.live_scopes.clear()
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1 and h.fake.respawned_over_live_agent == [False]
    assert h.state["cto"]["phase"] == "watch"

    # An agent in no driver scope still has to be gone: a process outside the pane keeps its pid and start time.
    detached = tmp_path / "detached"
    detached.mkdir()
    h = Harness(detached, **{"cto": Pane(text=claude_text(70), agent="claude", scope=None)})
    h.tick("cto")
    h.advance(5)
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto")
    h.tick("cto")
    assert h.fake.typed("cto")[-1] == "/exit"
    h.pane("cto").agent = None
    outlives = [True]
    run = h.guard.tmux.run

    def ps_with_detached_agent(argv: list[str]) -> subprocess.CompletedProcess:
        result = run(argv)
        if "ps" in argv[:3] and outlives[0]:
            return subprocess.CompletedProcess(argv, 0, result.stdout + "\n200 1 Fri Oct 16 11:00:00 2026 claude", "")
        return result

    h.guard.tmux.run = ps_with_detached_agent
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == [] and len(cto_alerts(h)) == 1 and "is still running" in cto_alerts(h)[0]
    outlives[0] = False
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 1


def test_a_failed_scope_lookup_holds_the_ordinary_relaunch_and_alerts_after_the_bound(tmp_path: Path) -> None:
    """AC-02: an agent whose scope was never read, or a scope whose state cannot be read, is unknown, not gone."""
    h = Harness(tmp_path, **{"cto": claude_pane(70)})
    h.fake.override["cat"] = subprocess.CompletedProcess([], 1, "", "No such file or directory")
    h.tick("cto")
    h.advance(5)
    h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto")
    h.tick("cto")
    assert "/exit" not in h.fake.typed("cto") and cto_alerts(h) == []  # no evidence on disk: no exit, held quietly
    h.advance(UNKNOWN_BOUND_MINUTES)
    h.tick("cto")  # still alive and done, still unreadable: the hold alerts instead of stalling in silence
    assert "/exit" not in h.fake.typed("cto")
    assert len(cto_alerts(h)) == 1 and "could not be recorded" in cto_alerts(h)[0]
    h.pane("cto").agent = None  # it exits on its own
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == [] and len(cto_alerts(h)) == 1

    for index, output in enumerate(("", "0::\n", "0::not-a-path\n")):  # successful reads that name no usable cgroup
        third = tmp_path / f"third-{index}"
        third.mkdir()
        h = Harness(third, **{"cto": claude_pane(70)})
        h.fake.override["cat"] = subprocess.CompletedProcess([], 0, output, "")
        h.tick("cto")
        h.posted["claude-epics"] = cg.iso(h.moment)
        h.pane("cto").text = claude_text(71, "HANDOFF-DONE cto") + EXIT_SCREEN
        h.advance(5)
        h.tick("cto")  # an exit dialog is on screen, but nothing says which scope this agent holds
        assert "exit_evidence" not in h.state["cto"] and "1" not in h.fake.typed("cto")
        h.advance(UNKNOWN_BOUND_MINUTES)
        h.tick("cto")
        assert "1" not in h.fake.typed("cto") and len(cto_alerts(h)) == 1 and "exit dialog" in cto_alerts(h)[0]

    second = tmp_path / "second"
    second.mkdir()
    h = exits_by_itself(second)
    run = h.guard.tmux.run
    h.guard.tmux.run = lambda argv: (
        subprocess.CompletedProcess(argv, 3, "unknown\n", "")
        if argv[:3] == ["systemctl", "--user", "is-active"]
        else run(argv)
    )
    h.tick("cto")
    assert respawns(h) == [] and cto_alerts(h) == []
    h.advance(UNKNOWN_BOUND_MINUTES)
    h.tick("cto")
    assert respawns(h) == [] and len(cto_alerts(h)) == 1 and "scope state unknown" in cto_alerts(h)[0]


def test_a_reused_pid_never_lends_its_scope_to_the_ordinary_relaunch(tmp_path: Path) -> None:
    """AC-03: the agent exits as its cgroup is read and another process, in no driver scope, takes its pid."""
    h = Harness(tmp_path, **{"cto": claude_pane(70)})

    def reuse_pid() -> None:
        pane = h.pane("cto")
        pane.agent_start, pane.scope = "Fri Oct 16 12:20:00 2026", None  # same pid, a different process

    before_call(h.guard.tmux, "cat", reuse_pid)
    h.tick("cto")
    assert "exit_evidence" not in h.state["cto"]  # nothing was attributed to the exited agent
    assert any("pid was reused" in line for line in h.logs)
    assert "/exit" not in h.fake.typed("cto")

    # The original agent is gone but its tasks keep the scope active. Had the other process's "no scope"
    # been attributed to it, the relaunch would now pass blind.
    pane = h.pane("cto")
    pane.agent = None
    h.fake.live_scopes.add(SCOPE)
    h.posted["claude-epics"] = cg.iso(h.moment)
    h.advance(5)
    h.tick("cto")
    assert respawns(h) == []


def relaunched(tmp_path: Path) -> Harness:
    """A cto lane relaunched by the forced path, with the successor's launcher then reporting its output."""
    h = stuck_exit_harness(tmp_path)
    h.tick("cto")
    assert len(respawns(h)) == 1
    return h


def refuse(h: Harness, rc: int = 3, tail: str = "refused: a CTO process is still running") -> None:
    pane = h.pane("cto")
    pane.agent = None
    pane.text = launcher_output(h.state["cto"]["relaunch_id"], rc, tail)


def launcher_exit_alerts(h: Harness) -> list[str]:
    """The CTO alerts for a failed relaunch; other CTO alerts (lead missing, relaunch held) are not these."""
    return [body for recipient, body in h.sent if recipient == "claude-cto" and " launcher exited rc=" in body]


def test_single_instance_refusal_is_retried_exactly_once_on_the_next_tick(tmp_path: Path) -> None:
    """AC-02: one retry, a tick later; the second refusal alerts and stays down."""
    h = relaunched(tmp_path)
    refuse(h)
    h.advance(5)
    h.tick("cto")  # the refusal is seen; the retry waits for the next tick
    assert len(respawns(h)) == 1
    assert launcher_exit_alerts(h) == []
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 2 and h.state["cto"]["relaunch_retried"] is True
    refuse(h)
    h.advance(5)
    h.tick("cto")
    alerts = launcher_exit_alerts(h)
    assert len(alerts) == 1 and "rc=3" in alerts[0] and "still running" in alerts[0]
    for _ in range(3):
        h.advance(5)
        h.tick("cto")
    assert len(respawns(h)) == 2 and len(launcher_exit_alerts(h)) == 1


def test_a_successful_retry_clears_the_retry_marker(tmp_path: Path) -> None:
    h = relaunched(tmp_path)
    refuse(h)
    h.advance(5)
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert len(respawns(h)) == 2  # the fake's new launcher starts an agent
    h.advance(5)
    h.tick("cto")
    state = h.state["cto"]
    assert not any(key in state for key in ("relaunch_retried", "relaunch_retry", "relaunch_hold", "predecessor_scope"))


@pytest.mark.parametrize(
    ("rc", "tail"),
    [
        (1, "refused: a CTO process is still running"),  # another rc
        (3, "project interpreter not found: /x/.venv/bin/python"),  # rc 3 for another reason
        (6, "DRIVER_SCOPE_REFUSED reason=slice-not-installed"),
    ],
)
def test_any_other_launcher_failure_stays_terminal(tmp_path: Path, rc: int, tail: str) -> None:
    h = relaunched(tmp_path)
    refuse(h, rc, tail)
    for _ in range(3):
        h.advance(5)
        h.tick("cto")
    assert len(respawns(h)) == 1
    assert len(launcher_exit_alerts(h)) == 1


def test_refusal_with_the_predecessor_scope_still_active_is_terminal(tmp_path: Path) -> None:
    h = relaunched(tmp_path)
    h.fake.live_scopes.add(SCOPE)
    refuse(h)
    for _ in range(3):
        h.advance(5)
        h.tick("cto")
    assert len(respawns(h)) == 1
    assert len(launcher_exit_alerts(h)) == 1
    assert any("the predecessor may remain" in line for line in h.logs)


def test_retry_is_deferred_not_spent_while_a_human_is_active(tmp_path: Path) -> None:
    h = relaunched(tmp_path)
    refuse(h)
    h.advance(5)
    h.tick("cto")
    h.advance(5)
    h.fake.clients = [("cto", int(h.moment.timestamp()))]
    h.tick("cto")
    assert len(respawns(h)) == 1
    h.advance(5)
    h.fake.clients.clear()
    h.tick("cto")
    assert len(respawns(h)) == 2


def tmux_with(answers: dict[str, subprocess.CompletedProcess]) -> cg.Tmux:
    return cg.Tmux(run=lambda argv: answers[argv[0] if argv[0] == "cat" else argv[2]])


def ok(stdout: str, rc: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout, "")


def test_agent_scope_is_the_unit_under_lu_driver_slice_even_from_a_sub_cgroup() -> None:
    assert tmux_with({"cat": ok(CGROUP)}).agent_scope("200@x") == SCOPE
    direct = CGROUP.replace("/tools", "")
    assert tmux_with({"cat": ok(direct)}).agent_scope("200@x") == SCOPE


@pytest.mark.parametrize(
    "line",
    [
        "0::/user.slice/user-1000.slice/session-3.scope\n",
        "0::/user.slice/user-1000.slice/user@1000.service/lu.slice/lu-dispatch.slice/lu-dispatch-x.scope\n",
        "0::/user.slice/user-1000.slice/user@1000.service/lu.slice/lu-driver.slice/lu-driver-x.service\n",
        "1:name=systemd:/user.slice\n",
    ],
)
def test_agent_outside_a_driver_scope_has_none(line: str) -> None:
    assert tmux_with({"cat": ok(line)}).agent_scope("200@x") is None


def test_unreadable_agent_cgroup_is_unknown() -> None:
    with pytest.raises(cg.TelemetryUnavailable):
        tmux_with({"cat": ok("", 1)}).agent_scope("200@x")


@pytest.mark.parametrize(
    ("state", "active"), [("active", True), ("deactivating", True), ("inactive", False), ("failed", False)]
)
def test_scope_state_reads_systemctl_is_active(state: str, active: bool) -> None:
    assert tmux_with({"is-active": ok(state + "\n", 0 if active else 3)}).scope_active(SCOPE) is active


@pytest.mark.parametrize("answer", [ok("", 1), ok("unknown\n", 4), ok("Failed to connect to bus\n", 1)])
def test_unknown_scope_state_is_never_read_as_gone(answer: subprocess.CompletedProcess) -> None:
    with pytest.raises(cg.TelemetryUnavailable):
        tmux_with({"is-active": answer}).scope_active(SCOPE)


def test_process_exists_requires_the_same_start_time() -> None:
    rows = "1 0 Fri Oct 16 06:00:00 2026 systemd\n200 100 Fri Oct 16 11:00:00 2026 claude\n"
    tmux = cg.Tmux(run=lambda argv: ok(rows))
    start = dt.datetime(2026, 10, 16, 11, 0).isoformat()
    assert tmux.process_exists(f"200@{start}") is True
    assert tmux.process_exists("200@" + dt.datetime(2026, 10, 16, 11, 5).isoformat()) is False  # a reused pid
    assert tmux.process_exists(f"201@{start}") is False


def test_ctx_pct_is_logged_on_every_handoff_tick(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"infra-muse": claude_pane(70, busy=True)})
    h.tick("infra-muse")
    h.logs.clear()
    for pct in (73, 76):
        h.pane("infra-muse").text = claude_text(pct, busy=True)
        h.advance(5)
        h.tick("infra-muse")
    assert [line.split()[2] for line in h.logs] == ["ctx_pct=73", "ctx_pct=76"]


def test_no_input_while_a_human_is_typing_in_the_session(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"cto": claude_pane(75)})
    h.fake.clients = [("cto", int(START.timestamp()) - 30)]
    h.tick()
    assert h.fake.typed() == []
    assert h.state["cto"]["phase"] == "watch"
    h.fake.clients = [("cto", int(START.timestamp()) - 600)]
    h.tick()
    assert len(h.fake.typed("cto")) == 1


def test_unreadable_client_telemetry_fails_closed() -> None:
    fake = FakeTmux()
    fake.run = lambda argv: subprocess.CompletedProcess(argv, 1, "", "permission denied")  # type: ignore[method-assign]
    assert cg.Tmux(run=fake.run).human_activity("cto", 120) == "client telemetry unavailable (rc=1)"


def test_exited_codex_lane_is_respawned_with_shims_first(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"open-model-data": codex_pane(40)})
    h.tick()
    h.posted["codex-open-model-data"] = cg.iso(h.moment)
    h.advance(5)
    h.tick()
    h.pane("open-model-data").agent = None
    h.advance(5)
    h.tick()
    respawn = next(call for call in h.fake.calls if call[:2] == ["tmux", "respawn-pane"])
    assert respawn[respawn.index("-t") + 1] == "=open-model-data:"
    assert respawn[respawn.index("-c") + 1] == str(tmp_path / "repo")
    path = respawn[respawn.index("-e") + 1]
    assert path.startswith(f"PATH={tmp_path / 'repo' / 'lu_machinery/agent_runtime/shims'}:")
    command = respawn[respawn.index("bash") :]
    assert command[:4] == ["bash", "-c", PANE_SCRIPT, "lane-launch"]
    assert command[4:7] == ["./start-codex-driver.sh", "--epic", "open-model-data"]
    assert ["tmux", "clear-history", "-t", "=open-model-data:"] in h.fake.calls
    assert h.state["open-model-data"]["phase"] == "watch"


def test_relaunch_waits_until_the_launcher_has_exited(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"harness": codex_pane(40)})
    h.tick("harness")
    h.posted["codex-monitor"] = cg.iso(h.moment)
    h.advance(5)
    h.tick("harness")
    pane = h.pane("harness")
    pane.agent, pane.launcher_running = None, True
    h.advance(5)
    h.tick("harness")
    assert not any(call[:2] == ["tmux", "respawn-pane"] for call in h.fake.calls)
    assert h.logs[-1].endswith("agent gone, launcher still exiting; relaunch next tick")
    pane.launcher_running = False
    h.advance(5)
    h.tick("harness")
    assert any(call[:2] == ["tmux", "respawn-pane"] for call in h.fake.calls)


def test_codex_compactions_counted_from_session_record_not_percent_drops(tmp_path: Path) -> None:
    """Defect class: compactions missed when the context percent does not drop between ticks."""
    h = Harness(tmp_path, **{"harness": codex_pane(55)})
    h.tick("harness")
    assert h.fake.typed() == []
    h.compactions("harness", 9)
    h.advance(5)
    h.tick("harness")  # context refilled to the same percent between ticks
    assert h.state["harness"]["compactions"] == 9
    assert h.state["harness"]["phase"] == "handoff"
    assert len(h.fake.typed("harness")) == 1
    assert "HANDOFF NOW" in h.fake.typed("harness")[0]
    assert "compacted 9 times" in h.sent[0][1]


def test_codex_compactions_trigger_handoff(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"harness": codex_pane(60)})
    h.tick("harness")
    h.pane("harness").text = codex_text(20)  # a percent drop is not a compaction
    h.advance(5)
    h.tick("harness")
    assert h.state["harness"]["compactions"] == 0
    assert h.fake.typed() == []
    threshold = h.guard.setting("codex_max_compactions")
    path = h.compactions("harness", threshold)
    h.pane("harness").text = codex_text(20, "Compacting context")
    h.advance(5)
    h.tick("harness")
    assert h.state["harness"]["compactions"] == threshold
    assert h.fake.typed() == []
    path.write_text(path.read_text(encoding="utf-8") + '{"type":', encoding="utf-8")
    h.pane("harness").text = codex_text(20)
    h.advance(5)
    h.tick("harness")
    assert h.state["harness"]["compactions"] is None
    assert h.fake.typed() == [] and h.sent == []
    assert "compactions unknown" in h.logs[-1]
    h.compactions("harness", threshold)
    h.advance(5)
    h.tick("harness")
    assert h.fake.typed("harness")[0].startswith("HANDOFF NOW")


@pytest.mark.usefixtures("configured_roots")
def test_tick_main_writes_state_and_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTmux()
    real = cg.Tmux
    monkeypatch.setattr(cg, "Tmux", lambda: real(run=fake.run, sleep=fake.sleep, clock=fake.clock))
    monkeypatch.setenv("LU_DRIVER_LANES_LOCAL", str(tmp_path / "absent.json"))
    assert cg.main(["tick", "--state-dir", str(tmp_path / "s")]) == 0
    assert (tmp_path / "s" / "state.json").is_file()
    assert "cto: restart owned by service" in (tmp_path / "s" / "guard.log").read_text(encoding="utf-8")


# ---- Fleet Comms adapters ----------------------------------------------------------
def test_comms_reader_counts_only_standalone_posts_from_the_lane(tmp_path: Path) -> None:
    db = tmp_path / "comms.sqlite3"
    with sqlite3.connect(db) as con:
        con.execute("create table comms_messages (sender text, created_at text, body_inline text, message_id text)")
        con.executemany(
            "insert into comms_messages values (?, ?, ?, ?)",
            [
                ("codex-devops", "2026-10-16T12:05:00Z", "will post HANDOFF-DONE soon", "echo"),
                ("claude-infra", "2026-10-16T11:00:00Z", "HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md", "old"),
                (
                    "claude-devops",
                    "2026-10-16T12:06:00Z",
                    "status\nHANDOFF-DONE devops .claude/devops-epic/DRIVER-STATE.md",
                    "done",
                ),
            ],
        )
    logs: list[str] = []
    posted = cg.comms_reader(db, logs.append)
    assert posted("codex-devops", "2026-10-16T12:00:00Z") == {"done"}  # claude-devops alias, standalone line
    assert posted("codex-devops", "2026-10-16T12:07:00Z") == set()
    assert posted("claude-infra", "2026-10-16T12:00:00Z") == set()  # before the window
    assert cg.comms_reader(tmp_path / "absent.sqlite3", logs.append)("x", "y") is None
    assert logs and logs[-1].startswith("comms read error")
    assert cg.comms_reader(None, logs.append)("x", "y") is None


def test_fleet_sender_uses_the_data_file_identity_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from lu_machinery.fleet_comms import authority

    calls: list[dict] = []

    class FakeAuthority:
        def __init__(self, root=None) -> None:
            pass

        def publish_message(self, **kwargs):
            calls.append(kwargs)
            if kwargs["recipients"] == ("down",):
                raise RuntimeError("store unavailable")
            return type("Msg", (), {"message_id": "m-2"})()

    monkeypatch.setattr(authority, "AuthorityService", FakeAuthority)
    logs: list[str] = []
    send = cg.fleet_sender(load_registry().guard_sender, logs.append)
    send("claude-infra", "body", "key-1", cg.HANDOFF_REQUEST)
    send("down", "body", "key-2", cg.HANDOFF_REQUEST)
    send("claude-cto", "body", "key-3", cg.ALERT)
    send("down", "body", "key-4", cg.ALERT)
    send("claude-cto", "body", "key-5", "status")
    assert all(call["sender"] == load_registry().guard_sender for call in calls)
    assert [call["idempotency_key"] for call in calls] == ["key-1", "key-2", "key-3", "key-4"]
    assert logs == [
        "send claude-infra ok m-2",
        "send down failed RuntimeError: store unavailable",
        "send claude-cto ok m-2",
        "send down failed RuntimeError: store unavailable",
        "send claude-cto failed ValueError: unknown guard message kind 'status'",
    ]


@pytest.fixture
def temp_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary Fleet Comms authority store; fleet_sender resolves it through FLEET_COMMS_ROOT."""
    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused-legacy.db"))
    return root


def guard_sends(root: Path) -> dict[str, str]:
    """Send one handoff and two CTO alerts through fleet_sender; idempotency key -> message id."""
    logs: list[str] = []
    send = cg.fleet_sender(load_registry().guard_sender, logs.append)
    keys = ("claude-handoff-infra-1", "relaunch-held-infra-1", "handoff-alert-infra-1")
    send("claude-infra", "HANDOFF NOW body", keys[0], cg.HANDOFF_REQUEST)
    send("claude-cto", "CTO-ALERT relaunch held", keys[1], cg.ALERT)
    send("claude-cto", "CTO-ALERT handoff incomplete", keys[2], cg.ALERT)
    assert all(" ok message_" in line for line in logs), logs
    return {key: line.split()[3] for key, line in zip(keys, logs, strict=True)}


def test_fleet_sender_stores_the_handoff_and_alerts_as_ordinary_requests(temp_plane: Path) -> None:
    """A guard request addressed to a lane or the CTO must be ordinary mail."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    sent = guard_sends(temp_plane)
    recipients = {
        "claude-handoff-infra-1": "claude-infra",
        "relaunch-held-infra-1": "claude-cto",
        "handoff-alert-infra-1": "claude-cto",
    }
    with AuthorityService(root=temp_plane) as service:
        stored = {key: service.get_message(message_id) for key, message_id in sent.items()}
        keyed = dict(
            service.store.connection.execute(
                "SELECT idempotency_key, subject_id FROM authority_idempotency WHERE namespace = 'message'"
            ).fetchall()
        )
    assert {key: message.kind for key, message in stored.items()} == {
        "claude-handoff-infra-1": "request",
        "relaunch-held-infra-1": "request",
        "handoff-alert-infra-1": "request",
    }
    for key, message in stored.items():
        assert (message.sender, message.recipient, message.correlation_id) == (
            load_registry().guard_sender,
            recipients[key],
            key,
        )
        assert keyed[key] == message.message_id


def test_an_alert_delivery_is_claimed_and_acked_by_an_agent_seat(
    temp_plane: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class (#12837): the CTO's ack of a guard alert refused with supervisory_consumption_required."""
    from lu_machinery.fleet_comms.cli import EXIT_OK, main

    sent = guard_sends(temp_plane)
    capsys.readouterr()

    def deliveries(*args: str, expected: int) -> dict:
        assert main(["deliveries", *args]) == expected
        payload: dict = json.loads(capsys.readouterr().out)
        return payload

    def claim_and_ack(recipient: str, expected: int) -> tuple[str, dict]:
        lease = deliveries("claim", "--recipient", recipient, "--worker-id", recipient, expected=EXIT_OK)
        fence = ["--worker-id", recipient, "--fence-token", str(lease["fence_token"])]
        return lease["message_id"], deliveries("ack", lease["delivery_id"], *fence, expected=expected)

    # Both CTO alerts share a creation second, so their claim order is not fixed.
    cto_claims = [claim_and_ack("claude-cto", EXIT_OK) for _ in range(2)]
    assert {message_id for message_id, _ack in cto_claims} == {
        sent["relaunch-held-infra-1"], sent["handoff-alert-infra-1"],
    }
    assert all(ack["state"] == "acknowledged" for _message_id, ack in cto_claims)
    handoff_id, acknowledged = claim_and_ack("claude-infra", EXIT_OK)
    assert handoff_id == sent["claude-handoff-infra-1"]
    assert acknowledged["state"] == "acknowledged"


def test_stuck_handoff_alerts_the_cto_once_without_killing(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"infra-muse": claude_pane(70, busy=True)})
    h.tick("infra-muse")
    for _ in range(7):  # 35 minutes, busy and never done
        h.advance(5)
        h.tick("infra-muse")
    alerts = [body for recipient, body in h.sent if recipient == "claude-cto" and "handoff still incomplete" in body]
    assert len(alerts) == 1 and alerts[0].startswith("CTO-ALERT") and "no forced kill" in alerts[0]
    assert "/exit" not in h.fake.typed("infra-muse")


@pytest.mark.parametrize(
    ("scenario", "sessions"),
    [
        ("next-tick", ("cto",)),
        ("same-tick", ("cto",)),
        ("delayed-dialog", ("cto",)),
        ("no-dialog", ("cto",)),
        ("no-dialog", ("infra-muse", "cto")),
        ("slow-capture", ("infra-muse", "cto")),
        ("agent-gone", ("cto",)),
        ("human-active", ("cto",)),
        ("client-unknown", ("cto",)),
        ("agent-replaced", ("cto",)),
        ("snapshot-unknown", ("cto",)),
        ("capture-unknown", ("cto",)),
    ],
)
def test_exit_dialog_is_answered_with_exit_and_stop_tasks(
    tmp_path: Path, scenario: str, sessions: tuple[str, ...]
) -> None:
    """Defect class: exit polling multiplies lane delays, waits after exit or bypasses a safety guard."""
    h = Harness(tmp_path, **{session: claude_pane(70) for session in sessions})
    h.tick(*sessions)
    dialog = claude_text(71) + EXIT_SCREEN
    waits: list[float] = []
    elapsed = 0.0
    h.guard.tmux.monotonic = lambda: elapsed
    if scenario != "next-tick":
        for session in sessions:
            h.pane(session).text = claude_text(71, "⏺ HANDOFF-DONE cto .claude/epics-epic/DRIVER-STATE.md")

        def wait(seconds: float) -> None:
            nonlocal elapsed
            waits.append(seconds)
            elapsed += seconds

        h.guard.tmux.sleep = wait

        def show_dialog() -> None:
            h.pane("cto").text = dialog
            if scenario == "human-active":
                h.fake.clients = [("cto", int(h.moment.timestamp()))]
            elif scenario == "client-unknown":
                h.fake.override["list-clients"] = subprocess.CompletedProcess([], 1, "", "clients unavailable")
            elif scenario == "agent-replaced":
                h.pane("cto").agent_pid = "201"
            elif scenario == "snapshot-unknown":
                h.fake.override["ps"] = subprocess.CompletedProcess([], 1, "", "ps unavailable")
            elif scenario == "capture-unknown":
                h.fake.override["capture-pane"] = subprocess.CompletedProcess([], 1, "", "capture unavailable")

        if scenario == "slow-capture":

            def slow_capture() -> None:
                nonlocal elapsed
                elapsed += 10
                h.pane(sessions[0]).text = dialog

            before_call(h.guard.tmux, "capture-pane", slow_capture, nth=4)
        elif scenario == "agent-gone":
            before_call(h.guard.tmux, "ps", lambda: setattr(h.pane("cto"), "agent", None), nth=3)
        elif scenario != "no-dialog":
            # Captures of a tick: the pane, the checks for an open question before /exit and its Enter, then the polls.
            before_call(h.guard.tmux, "capture-pane", show_dialog, nth=6 if scenario == "delayed-dialog" else 4)
    else:
        h.pane("cto").text = dialog
    h.advance(5)
    h.tick(*sessions)
    answered = scenario in {"next-tick", "same-tick", "delayed-dialog"}
    expected = [] if scenario == "next-tick" else ["/exit"]
    for session in sessions:
        assert h.fake.typed(session)[1:] == [*expected, *(["1"] if answered else [])]
        assert len(h.fake.delivered_enters(session)) == 1 + len(expected) + int(answered)
    if answered:
        assert h.logs[-1] == "cto handoff ctx_pct=71: exit dialog -> chose Exit and stop tasks"
    if scenario != "next-tick":
        # Each command submission sleeps once; only the additional polling shares ten seconds.
        poll_wait = sum(waits) - len(sessions) - int(answered)
        assert 0 <= poll_wait <= 10
        if scenario == "agent-gone":
            assert poll_wait == 0
        elif scenario == "slow-capture":
            assert poll_wait == 1
            h.tick(*sessions)
            assert h.fake.typed(sessions[0])[-1] == "1"  # budget spent: answer on the next tick


# ---- unknown telemetry never acts (review of 69264fbb, #10814) ---------------------
def handoff_with_agent_gone(tmp_path: Path, *, launcher_running: bool) -> Harness:
    """The harness lane in the handoff phase (done) whose agent has just exited."""
    h = Harness(tmp_path, **{"harness": codex_pane(40)})
    h.tick("harness")
    h.posted["codex-monitor"] = cg.iso(h.moment)
    h.advance(5)
    h.tick("harness")  # watch -> handoff (done)
    pane = h.pane("harness")
    pane.agent, pane.launcher_running = None, launcher_running
    h.advance(5)
    return h


def respawns(h: Harness) -> list[list[str]]:
    return [call for call in h.fake.calls if call[:2] == ["tmux", "respawn-pane"]]


@pytest.mark.parametrize(
    ("command", "answer"),
    [
        ("ps", subprocess.CompletedProcess([], 1, "", "process table unavailable")),
        ("ps", subprocess.TimeoutExpired(["ps"], 30)),
        ("ps", FileNotFoundError("ps")),
        ("ps", subprocess.CompletedProcess([], 0, "", "")),
        ("ps", subprocess.CompletedProcess([], 0, "garbage\n", "")),
        ("ps", subprocess.CompletedProcess([], 0, "1 0 Fri Oct 16 06:00:00 2026 systemd\n300 100 bash\n", "")),
        ("ps", subprocess.CompletedProcess([], 0, "1 0 Xyz Oct 16 06:00:00 2026 systemd\n", "")),
        ("display-message", subprocess.CompletedProcess([], 1, "", "can't find pane")),
        ("display-message", subprocess.CompletedProcess([], 0, "\n", "")),
        ("capture-pane", subprocess.CompletedProcess([], 1, "", "can't find pane")),
    ],
)
def test_unknown_process_telemetry_never_respawns(tmp_path: Path, command: str, answer: object) -> None:
    h = handoff_with_agent_gone(tmp_path, launcher_running=True)
    h.fake.override[command] = answer  # type: ignore[assignment]
    h.logs.clear()
    h.tick("harness")
    assert respawns(h) == []
    assert h.fake.typed() == []
    assert h.state["harness"]["phase"] == "handoff"
    assert len(h.logs) == 1 and "telemetry unavailable" in h.logs[0] and h.logs[0].endswith("retry next tick")
    # Readable telemetry again: the launcher has exited, so the pane is respawned on the next tick.
    del h.fake.override[command]
    h.pane("harness").launcher_running = False
    h.advance(5)
    h.tick("harness")
    assert len(respawns(h)) == 1


def test_unknown_process_telemetry_in_watch_types_nothing(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"cto": claude_pane(80)})
    h.fake.override["ps"] = subprocess.CompletedProcess([], 1, "", "process table unavailable")
    h.tick("cto")
    assert h.fake.typed() == [] and h.sent == []
    assert h.state["cto"]["phase"] == "watch"


def test_snapshot_reads_pane_pid_then_the_table_once_then_pane_pid_again() -> None:
    fake = ShellTmux(sessions={"cto": Pane(agent="claude", agent_pid="4242", agent_start="Fri Oct  2 09:05:01 2026")})
    tmux = cg.Tmux(run=fake.run)
    shell = "100@2026-10-16T06:00:00"
    assert tmux.snapshot("=cto:", "claude") == cg.PaneSnapshot(shell, "4242@2026-10-02T09:05:01", busy=True)
    assert tmux.snapshot("=cto:", "codex") == cg.PaneSnapshot(shell, None, busy=True)
    assert [call[1] if call[0] == "tmux" else call for call in fake.calls] == [
        "display-message",
        ["env", "LC_ALL=C", "ps", "-eo", "pid=,ppid=,lstart=,comm="],
        "display-message",
    ] * 2


# ---- a changed agent gets none of its predecessor's handoff ---------------------
@pytest.mark.parametrize(
    "replace",
    [
        {"agent_pid": "201"},  # a human relaunched the lane
        {"agent_start": "Fri Oct 16 12:07:00 2026"},  # same pid reused by a new process
    ],
)
def test_replacement_agent_gets_no_exit_from_the_previous_handoff(tmp_path: Path, replace: dict[str, str]) -> None:
    done = "⏺ HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md"
    h = Harness(tmp_path, **{"infra-muse": claude_pane(70)})
    h.tick("infra-muse")
    h.pane("infra-muse").text = claude_text(72, ECHO, done)
    h.advance(5)
    h.posted["claude-infra"] = cg.iso(h.moment)
    h.tick("infra-muse")
    assert h.fake.typed("infra-muse")[-1] == "/exit"
    pane = h.pane("infra-muse")
    for key, value in replace.items():
        setattr(pane, key, value)
    pane.text = claude_text(10, ECHO, done)  # the old session's lines are still in the scrollback
    h.advance(10)
    h.tick("infra-muse")
    state = h.state["infra-muse"]
    assert state["phase"] == "watch"
    assert not {"done_seen", "quit_sent", "quit_attempts", "since", "last_nudge", "nudges", "alerted"} & set(state)
    assert "agent changed" in h.logs[-1]
    for _ in range(6):  # 30 more minutes at low context: no input of any kind
        h.advance(5)
        h.tick("infra-muse")
    assert h.fake.typed("infra-muse").count("/exit") == 1
    assert len(h.fake.typed("infra-muse")) == 2  # the first HANDOFF NOW and the first /exit only
    assert h.state["infra-muse"]["phase"] == "watch"


# ---- malformed client telemetry counts as a human present -------------------------
@pytest.mark.parametrize("rows", ["cto\tUNKNOWN", "cto", "cto\t", "infra-muse\tsoon", "cto\t12a"])
def test_unparseable_client_activity_types_nothing(tmp_path: Path, rows: str) -> None:
    h = Harness(tmp_path, **{"cto": claude_pane(75)})
    h.fake.override["list-clients"] = subprocess.CompletedProcess([], 0, rows + "\n", "")
    h.tick("cto")
    assert h.fake.typed() == [] and h.sent == []
    assert h.state["cto"]["phase"] == "watch"
    assert "client telemetry unparseable" in h.logs[-1] and h.logs[-1].endswith("retry next tick")
    del h.fake.override["list-clients"]
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto")[0].startswith("HANDOFF NOW")


def test_client_telemetry_timeout_counts_as_a_human() -> None:
    fake = FakeTmux(override={"list-clients": subprocess.TimeoutExpired(["tmux"], 30)})
    assert cg.Tmux(run=fake.run).human_activity("cto", 120) == "client telemetry unavailable (TimeoutExpired)"


def test_refused_local_wrapper_blocks_only_that_relaunch(tmp_path: Path) -> None:
    from lu_machinery.ops.driver_lanes import load_local_config

    local = tmp_path / "local.json"
    local.write_text(json.dumps({"lanes": {"harness": {"wrapper": "printf expected; printf INJECTED"}}}))
    local.chmod(0o600)
    h = handoff_with_agent_gone(tmp_path, launcher_running=False)
    h.guard.local = load_local_config(local)
    h.tick("harness")
    assert respawns(h) == []
    assert h.state["harness"]["phase"] == "handoff"
    assert "relaunch refused" in h.logs[-1] and "shell syntax" in h.logs[-1]


# ---- respawn or type only on one consistent pane + process snapshot (review of 0b9a61a7, #10814) ----
REPLACED = "Fri Oct 16 12:09:00 2026"  # ps lstart of a pane shell started during the handoff


def before_call(tmux: cg.Tmux, command: str, change: Callable[[], None], nth: int = 1) -> None:
    """Run ``change`` right before the ``nth`` ``command`` call (``ps``, ``cat``, ``systemctl`` or a tmux command) from now on."""
    run, seen = tmux.run, [0]

    def wrapped(argv: list[str]) -> subprocess.CompletedProcess:
        if (argv[1] if argv[0] == "tmux" else ("ps" if "ps" in argv[:3] else argv[0])) == command:
            seen[0] += 1
            if seen[0] == nth:
                change()
        return run(argv)

    tmux.run = wrapped


def replace_pane(pane: FakePane, *, launcher: bool) -> Callable[[], None]:
    """A new pane shell (a human respawn), optionally already running a launcher."""

    def change() -> None:
        pane.pane_pid, pane.launcher_running = "101", launcher
        pane.pane_start = REPLACED  # type: ignore[attr-defined]

    return change


def test_snapshot_of_a_pane_replaced_between_the_reads_is_unknown() -> None:
    fake = ShellTmux(sessions={"cto": Pane(agent="claude")})
    tmux = cg.Tmux(run=fake.run)
    before_call(tmux, "display-message", replace_pane(fake.sessions["cto"], launcher=False), nth=2)
    with pytest.raises(cg.TelemetryUnavailable, match="pane pid changed 100 -> 101 while reading the process table"):
        tmux.snapshot("=cto:", "claude")


def test_snapshot_of_a_pane_missing_from_the_process_table_is_unknown() -> None:
    fake = FakeTmux(sessions={"cto": FakePane(agent="claude")})  # lists the agent but not the pane's shell
    with pytest.raises(cg.TelemetryUnavailable, match="pane pid 100 not in the process table"):
        cg.Tmux(run=fake.run).snapshot("=cto:", "claude")


def test_a_tick_reads_the_process_table_once(tmp_path: Path) -> None:
    h = handoff_with_agent_gone(tmp_path, launcher_running=True)
    h.fake.calls.clear()
    h.tick("harness")
    assert h.logs[-1].endswith("agent gone, launcher still exiting; relaunch next tick")
    assert [call for call in h.fake.calls if call[0] == "env"] == [cg.PS_ARGV]


@pytest.mark.parametrize("launcher", [False, True], ids=["bare-shell", "launcher"])
@pytest.mark.parametrize(
    ("command", "nth"), [("ps", 1), ("display-message", 2)], ids=["before-table", "before-second-pid"]
)
def test_pane_replaced_during_the_snapshot_is_never_respawned(
    tmp_path: Path, command: str, nth: int, launcher: bool
) -> None:
    h = handoff_with_agent_gone(tmp_path, launcher_running=False)
    before_call(h.guard.tmux, command, replace_pane(h.pane("harness"), launcher=launcher), nth)
    h.logs.clear()
    h.tick("harness")
    assert respawns(h) == []
    assert "telemetry unavailable (pane pid changed 100 -> 101" in h.logs[0]
    h.advance(5)
    h.tick("harness")  # a consistent read now shows a pane the handoff never saw
    assert h.state["harness"]["phase"] == "watch" and "pane changed" in h.logs[-1]
    for _ in range(3):
        h.advance(5)
        h.tick("harness")
    assert respawns(h) == []


@pytest.mark.parametrize("replace", [{"pane_pid": "101"}, {"pane_start": REPLACED}], ids=["new-pid", "reused-pid"])
def test_replaced_pane_resets_the_handoff_and_is_never_respawned(tmp_path: Path, replace: dict[str, str]) -> None:
    h = handoff_with_agent_gone(tmp_path, launcher_running=False)
    pane = h.pane("harness")
    for key, value in replace.items():
        setattr(pane, key, value)
    h.tick("harness")
    assert respawns(h) == []
    state = h.state["harness"]
    assert state["phase"] == "watch" and state["agent_id"] is None
    assert state["pane_id"] == f"{pane.pane_pid}@{dt.datetime.strptime(pane.pane_start, cg.LSTART_FORMAT).isoformat()}"  # type: ignore[attr-defined]
    assert not {"done_seen", "quit_sent", "quit_attempts", "since", "nudges"} & set(state)
    assert "pane changed 100@2026-10-16T06:00:00 -> " in h.logs[-1]
    for _ in range(3):
        h.advance(5)
        h.tick("harness")
    assert respawns(h) == []


@pytest.mark.parametrize("change", ["pane-replaced", "launcher-started"])
def test_pane_changed_after_the_snapshot_is_not_respawned(tmp_path: Path, change: str) -> None:
    h = handoff_with_agent_gone(tmp_path, launcher_running=False)
    pane = h.pane("harness")
    if change == "pane-replaced":
        perturb = replace_pane(pane, launcher=True)
    else:
        perturb = lambda: setattr(pane, "launcher_running", True)  # noqa: E731
    before_call(h.guard.tmux, "list-clients", perturb)  # the human check, after the snapshot and before the re-check
    h.tick("harness")
    assert respawns(h) == []
    assert "pane changed before respawn-pane -k" in h.logs[-1] and h.logs[-1].endswith("retry next tick")
    assert h.state["harness"]["phase"] == "handoff"
    pane.launcher_running = False
    h.advance(5)
    h.tick("harness")
    if change == "pane-replaced":  # a pane the handoff never saw is a new session, never respawned
        assert h.state["harness"]["phase"] == "watch" and "pane changed" in h.logs[-1]
        assert respawns(h) == []
    else:  # the same pane, once its launcher has exited, is relaunched
        assert len(respawns(h)) == 1


def test_exit_dialog_answer_is_not_typed_into_a_replaced_agent(tmp_path: Path) -> None:
    h = Harness(tmp_path, **{"cto": claude_pane(70)})
    h.tick("cto")
    pane = h.pane("cto")
    pane.text = claude_text(71) + EXIT_SCREEN
    h.advance(5)
    before_call(h.guard.tmux, "list-clients", lambda: setattr(pane, "agent_pid", "201"))
    h.tick("cto")
    assert h.fake.typed("cto") == [h.fake.typed("cto")[0]]  # the HANDOFF NOW only
    assert "pane changed before the exit-dialog answer" in h.logs[-1]
    assert "agent 200@2026-10-16T11:00:00 -> 201@2026-10-16T11:00:00" in h.logs[-1]


@pytest.mark.parametrize("change", ["agent-replaced", "telemetry-unavailable"])
def test_exit_is_not_typed_into_an_agent_the_tick_did_not_snapshot(tmp_path: Path, change: str) -> None:
    done = "⏺ HANDOFF-DONE infra .claude/infra-epic/DRIVER-STATE.md"
    h = Harness(tmp_path, **{"infra-muse": claude_pane(70)})
    h.tick("infra-muse")
    pane = h.pane("infra-muse")
    pane.text = claude_text(72, ECHO, done)
    h.advance(5)
    h.posted["claude-infra"] = cg.iso(h.moment)
    if change == "agent-replaced":
        perturb = lambda: setattr(pane, "agent_pid", "201")  # noqa: E731
    else:
        perturb = lambda: h.fake.override.update(ps=subprocess.CompletedProcess([], 1, "", "ps failed"))  # noqa: E731
    before_call(h.guard.tmux, "list-clients", perturb)
    h.tick("infra-muse")
    assert "/exit" not in h.fake.typed("infra-muse")
    assert h.state["infra-muse"].get("quit_sent") is None
    expected = "pane changed before /exit" if change == "agent-replaced" else "telemetry unavailable (process table"
    assert expected in h.logs[-1]


def _write_claude_session_proc(
    h: Harness,
    session_name: str,
    claude_session_id: str,
    events: list[dict[str, object]],
) -> Path:
    """Bind a Claude pane process in fake ``/proc`` to a session record and JSONL transcript."""
    from lu_machinery.lib.session_record import update_session

    transcript = h.rollouts / f"{claude_session_id}.jsonl"
    transcript.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    h.guard.repo_root.mkdir(parents=True, exist_ok=True)
    update_session(
        claude_session_id,
        transcript_path=str(transcript),
        observed_model="claude-opus-5-5",
        profile_id="native_claude",
        provenance="SessionStart",
        state_root=h.guard.repo_root,
    )
    pid = h.pane(session_name).agent_pid
    env_file = h.proc_root / pid / "environ"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_bytes(f"LEARN_UKRAINIAN_SESSION_ID={claude_session_id}\x00".encode())
    return transcript


def test_claude_post_compact_base_and_backstop_warn_once_without_spam_or_handoff(tmp_path: Path) -> None:
    """Defect class: context_guard misses or spams post-compaction base (>150K) and compact_count_backstop warnings."""
    import yaml

    from lu_machinery.lib.context_profiles import CONFIG_PATH, load_registry

    h = Harness(tmp_path, **{"infra-muse": claude_pane(20)})
    sid = "claude-post-compact-warn"
    boundary_1: dict[str, object] = {
        "type": "system",
        "subtype": "compact_boundary",
        "sessionId": sid,
        "timestamp": "2026-12-18T17:00:00Z",
        "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
    }
    # Pending post-compaction request -> stays quiet (unknown base never warns).
    transcript = _write_claude_session_proc(h, "infra-muse", sid, [boundary_1])
    h.tick("infra-muse")
    assert h.sent == []
    assert h.state["infra-muse"]["post_compact_base_tokens"] is None

    # First post-compaction request below 150K (119,873 tokens) -> stays quiet.
    below_req: dict[str, object] = {
        "type": "assistant",
        "sessionId": sid,
        "parent_tool_use_id": None,
        "message": {
            "usage": {
                "input_tokens": 1_200,
                "cache_creation_input_tokens": 98_673,
                "cache_read_input_tokens": 20_000,
            }
        },
    }
    transcript.write_text(json.dumps(boundary_1) + "\n" + json.dumps(below_req) + "\n", encoding="utf-8")
    h.advance(5)
    h.tick("infra-muse")
    assert h.sent == []
    assert h.state["infra-muse"]["post_compact_base_tokens"] == 119_873
    assert h.state["infra-muse"]["phase"] == "watch"

    # Second compaction with post-compaction base 162,500 (> 150,000 provisional threshold) -> warns ONCE only.
    boundary_2: dict[str, object] = {
        "type": "system",
        "subtype": "compact_boundary",
        "sessionId": sid,
        "timestamp": "2026-12-18T17:20:00Z",
        "compactMetadata": {"trigger": "auto", "preTokens": 385_000, "postTokens": 51_000},
    }
    above_req: dict[str, object] = {
        "type": "assistant",
        "sessionId": sid,
        "parent_tool_use_id": None,
        "message": {
            "usage": {
                "input_tokens": 2_500,
                "cache_creation_input_tokens": 120_000,
                "cache_read_input_tokens": 40_000,
            }
        },
    }
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(boundary_2) + "\n" + json.dumps(above_req) + "\n")
    h.advance(5)
    h.tick("infra-muse")
    assert len(h.sent) == 1
    assert h.sent[0][0] == "claude-cto"
    assert "post-compaction base is 162500 tokens" in h.sent[0][1]
    assert h.fake.typed("infra-muse") == []
    assert h.state["infra-muse"]["phase"] == "watch"

    # Subsequent ticks do not spam repeated warnings for the same threshold.
    h.advance(5)
    h.tick("infra-muse")
    h.advance(5)
    h.tick("infra-muse")
    assert len(h.sent) == 1

    # Enabling compact_count_backstop=2 warns once for the count backstop and does not repeat on later ticks.
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles["native_claude"]["compact_count_backstop"] = 2
    custom_profiles = tmp_path / "context_profiles.yaml"
    custom_profiles.write_text(
        yaml.safe_dump({"version": 1, "profiles": profiles}, sort_keys=False),
        encoding="utf-8",
    )
    h.guard.context_profiles_path = custom_profiles
    h.advance(5)
    h.tick("infra-muse")
    assert len(h.sent) == 2
    assert "compaction count reached 2" in h.sent[1][1]
    assert h.fake.typed("infra-muse") == []
    assert h.state["infra-muse"]["phase"] == "watch"

    h.advance(5)
    h.tick("infra-muse")
    assert len(h.sent) == 2


def test_raw_claude_used_percentage_for_400k_autocompact_cannot_trigger_70pct_handoff_on_1m_model(
    tmp_path: Path,
) -> None:
    """Defect class: raw Claude used_percentage relative to the ~400K auto-compact window triggers a 725K/70% handoff on a 1M model."""
    # Native Claude reports 70% at 280K and 92% at 367K relative to its ~400K auto-compact window,
    # while the model's real 1M window is only 28% / 36% full.
    pane_at_280k = ">\n  ctx: 280K/1000K (70%)"
    pane_at_367k = ">\n  ctx: 367K/1000K (92%)"
    pane_at_725k = ">\n  ctx: 725K/1000K (73%)"

    assert cg.context_pct("claude", pane_at_280k) == 28
    assert cg.context_pct("claude", pane_at_367k) == 36
    assert cg.context_pct("claude", pane_at_725k) == 72

    h = Harness(tmp_path, **{"infra-muse": Pane(text=pane_at_280k, agent="claude")})
    h.tick("infra-muse")
    assert h.state["infra-muse"]["phase"] == "watch"
    assert h.fake.typed("infra-muse") == []
    assert h.sent == []

    h.pane("infra-muse").text = pane_at_367k
    h.advance(5)
    h.tick("infra-muse")
    assert h.state["infra-muse"]["phase"] == "watch"
    assert h.fake.typed("infra-muse") == []
    assert h.sent == []

    # True 725K usage on the 1M model still triggers the 70% handoff threshold normally.
    h.pane("infra-muse").text = pane_at_725k
    h.advance(5)
    h.tick("infra-muse")
    assert h.state["infra-muse"]["phase"] == "handoff"
    assert len(h.fake.typed("infra-muse")) == 1
    assert h.fake.typed("infra-muse")[0].startswith("HANDOFF NOW")


def test_truncated_utf8_in_claude_transcript_does_not_abort_guard_handoff(tmp_path: Path) -> None:
    """Defect class: an undecodable truncated UTF-8 byte in a live Claude transcript aborts the guard tick before handoff."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(70)})
    sid = "claude-truncated-utf8"
    boundary: dict[str, object] = {
        "type": "system",
        "subtype": "compact_boundary",
        "sessionId": sid,
        "timestamp": "2026-12-18T17:00:00Z",
        "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
    }
    first_req: dict[str, object] = {
        "type": "assistant",
        "sessionId": sid,
        "parent_tool_use_id": None,
        "message": {
            "usage": {
                "input_tokens": 1_200,
                "cache_creation_input_tokens": 98_673,
                "cache_read_input_tokens": 20_000,
            }
        },
    }
    transcript = _write_claude_session_proc(h, "infra-muse", sid, [boundary, first_req])
    # Simulate an active append interrupted mid-character on a non-ASCII (e.g. Cyrillic) byte sequence.
    with transcript.open("ab") as handle:
        handle.write(b'{"type":"assistant","message":{"usage":{"input_tokens":10}},"text":"\xd0')

    h.tick("infra-muse")
    assert h.state["infra-muse"]["claude_compactions"] == 1
    assert h.state["infra-muse"]["post_compact_base_tokens"] == 119_873
    assert h.state["infra-muse"]["phase"] == "handoff"
    assert len(h.fake.typed("infra-muse")) == 1
    assert h.fake.typed("infra-muse")[0].startswith("HANDOFF NOW")


# ---- lead Claude inbox-wake backstop (#3091 AC-02) ---------------------------------
def test_lead_claude_inbox_wake_types_after_two_idle_ticks_and_rate_limits_to_15_minutes(tmp_path: Path) -> None:
    """Defect class: idle service-owned Claude CTO sits with unread mail unwoken, wakes on one tick, or spams inside 15 minutes."""
    state_path = tmp_path / "state.json"
    h = Harness(tmp_path, cto=claude_pane(25))
    h.guard.registry = load_registry()  # service-owned lead Claude CTO lane
    h.guard.checkpoint = lambda current: cg.save_state(state_path, current)
    h.unread = 3

    # Tick 1 (12:00): first idle tick with unread mail records state and does not type yet.
    h.fake.extra_panes.append(("cto", "%1", 0, 0))  # sibling non-service pane in the same session
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.sent == []
    wake = h.state["cto"]["inbox_wake"]
    assert wake["recipient"] == "claude-cto"
    assert wake["unread_count"] == 3
    assert wake["idle"] is True
    assert wake["idle_with_unread_since"] == "2026-10-16T12:00:00Z"
    assert wake["idle_with_unread_ticks"] == 1
    assert wake["last_wake_at"] is None
    assert wake["wake_count"] == 0

    # Tick 2 (12:05): second consecutive idle tick with unread mail types one wake line into pinned pane %0 and checkpoints it.
    h.advance(5)
    h.tick("cto")
    typed = h.fake.typed("cto")
    assert len(typed) == 1
    assert "\n" not in typed[0]
    assert typed[0].startswith("INBOX WAKE (2026-10-16T12:05:00Z):")
    assert "3 unread" in typed[0] and "seat-wait" in typed[0]
    assert cg.done_lines(typed[0]) == 0 and "HANDOFF NOW" not in typed[0]
    send_targets = [target for target, _kind, _payload in h.fake.delivered_if_shell_sends]
    assert send_targets == ["%0", "%0"]  # explicit service pane ID, independent of active focus via atomic if-shell
    assert h.sent == []
    wake = h.state["cto"]["inbox_wake"]
    assert wake["idle_with_unread_since"] == "2026-10-16T12:00:00Z"
    assert wake["idle_with_unread_ticks"] == 2
    assert wake["last_wake_at"] == "2026-10-16T12:05:00Z"
    assert wake["wake_count"] == 1
    assert wake["last_wake_unread"] == 3
    assert cg.load_state(state_path)["cto"]["inbox_wake"]["last_wake_at"] == "2026-10-16T12:05:00Z"

    # Ticks 3 & 4 (12:10, 12:15): cooldown holds under 15 minutes while preserving idle_with_unread_since for #3112.
    h.advance(5)
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == 1
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_since"] == "2026-10-16T12:00:00Z"
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 4

    # Tick 5 (12:20): 15 minutes after 12:05 wake -> types one more wake line; since stays 12:00 (20 min idle).
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == 2
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] == "2026-10-16T12:20:00Z"
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 2
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_since"] == "2026-10-16T12:00:00Z"

    # Tick 6 (12:25): inbox drained -> streak resets, last_wake_at stays so rapid re-arrival still respects 15m cooldown.
    h.unread = 0
    h.advance(5)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["unread_count"] == 0
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_since"] is None
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] == "2026-10-16T12:20:00Z"

    # Mail returns at 12:26 and 12:31 (11 min after 12:20 wake): two idle ticks still respect the 15m cooldown.
    h.unread = 1
    h.advance(1)
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == 2
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 2
    assert cg.sessions_in_handoff(h.state) == []


def test_lead_claude_inbox_wake_ignores_busy_non_claude_non_lead_and_agent_restart(tmp_path: Path) -> None:
    """Defect class: inbox wake interrupts a busy turn, exit dialog, empty pane, Codex CTO, non-lead lane, handoff, or new session."""
    for sub in ("nonlead", "codex", "busy", "handoff"):
        (tmp_path / sub).mkdir()

    # Non-lead Claude lane is never woken or tracked for CTO inbox wake.
    h_nonlead = Harness(tmp_path / "nonlead", **{"infra-muse": claude_pane(20)})
    h_nonlead.unread = 4
    h_nonlead.tick("infra-muse")
    h_nonlead.advance(5)
    h_nonlead.tick("infra-muse")
    assert h_nonlead.fake.typed("infra-muse") == []
    assert "inbox_wake" not in h_nonlead.state["infra-muse"]

    # Service-owned CTO running Codex has no claude process -> never woken.
    h_codex = Harness(tmp_path / "codex", cto=codex_pane(20))
    h_codex.guard.registry = load_registry()
    h_codex.unread = 4
    h_codex.tick("cto")
    h_codex.advance(5)
    h_codex.tick("cto")
    assert h_codex.fake.typed("cto") == []
    assert h_codex.state["cto"]["inbox_wake"]["idle"] is None
    assert h_codex.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0

    # Lead Claude lane already in handoff phase (legacy lane-tools mode) is never woken with INBOX WAKE.
    h_handoff = Harness(tmp_path / "handoff", cto=claude_pane(75))
    h_handoff.unread = 4
    h_handoff.tick("cto")
    assert h_handoff.state["cto"]["phase"] == "handoff"
    h_handoff.advance(5)
    h_handoff.tick("cto")
    assert not any(line.startswith("INBOX WAKE") for line in h_handoff.fake.typed("cto"))

    # Busy pane, exit dialog, single-line or multiline operator draft, non-prompt output, and empty pane reset the streak and never wake.
    rule = "─" * 40
    h = Harness(tmp_path / "busy", cto=claude_pane(20))
    h.guard.registry = load_registry()
    h.unread = 2
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    for pane_text in (
        claude_text(20, busy=True),
        claude_text(20, "1. Exit and stop tasks", "2. Move to background and exit"),
        "> draft message from operator\n  ctx: 200K/1000K (20%)",
        "❯ draft with unicode prompt\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ \n  second line of multiline draft\n{rule}\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ \n\n  third line after blank newline\n{rule}\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ \n{rule}\n  more draft text after divider\n{rule}\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ first line of draft\n{rule}\n>\n{rule}\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ \n{rule}\n❯ \n{rule}\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ draft line 1\n" + "\n".join(f"  line {n}" for n in range(2, 16)) + f"\n{rule}\n>\n{rule}\n  ctx: 200K/1000K (20%)",
        f"{rule}\n❯ first line of draft\n>\n{rule}\n  ctx: 200K/1000K (20%)",
        ">\n  unbordered multiline continuation\n  ctx: 200K/1000K (20%)",
        "plain output with no prompt line\n  ctx: 200K/1000K (20%)",
        "   \n\n",
    ):
        h.pane("cto").text = pane_text
        h.advance(5)
        h.tick("cto")
        assert h.state["cto"]["inbox_wake"]["idle"] is False
        assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
        h.advance(5)
        h.tick("cto")  # two consecutive ticks on the draft shape still emit zero send-keys
        assert h.state["cto"]["inbox_wake"]["idle"] is False
        assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
        h.pane("cto").text = f"{rule}\n❯ \n{rule}\n  ctx: 200K/1000K (20%)\n\n"
        h.advance(5)
        h.tick("cto")
        assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    assert h.fake.typed("cto") == []
    assert not any(call[:2] in (["tmux", "send-keys"], ["tmux", "if-shell"]) for call in h.fake.calls)

    # Missing or ambiguous service pane defers and resets the streak without typing.
    h.pane("cto").service_pane = False
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is None
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
    h.pane("cto").service_pane = True
    h.advance(5)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    h.fake.extra_panes.append(("cto", "%2", 0, 1))  # second live service pane -> ambiguous
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is None
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
    h.fake.extra_panes.clear()
    h.advance(5)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1

    # Restarted Claude process (new agent_pid) starts a fresh tick 1 instead of inheriting the predecessor's tick 1.
    h.pane("cto").agent_pid = "999"
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1

    # Stale gap (> 15 min without a tick) starts a fresh tick 1; a reply Markdown divider above an empty box still wakes on tick 2.
    h.pane("cto").text = f"Summary done.\n{'─' * 20}\nWaiting for workers.\n{rule}\n❯ \n{rule}\n  ctx: 200K/1000K (20%)\n\n"
    h.advance(20)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == 1
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 1


def test_lead_claude_inbox_wake_fails_closed_on_unknown_human_race_and_send_failure(tmp_path: Path) -> None:
    """Defect class: inbox wake types on unknown state, late human activity, failed re-check, partial Enter failure, or short submission cooldown."""
    h = Harness(tmp_path, cto=claude_pane(20))
    h.guard.registry = load_registry()

    # Unknown unread count fails closed without touching tmux.
    h.unread = None
    h.tick("cto")
    assert h.fake.targets() == []
    assert h.state["cto"]["inbox_wake"]["unread_count"] is None

    # Tick 1 idle with unread mail, then tick 2 with a human active defers without losing idle_with_unread_since.
    h.unread = 2
    h.advance(5)
    h.tick("cto")
    since = h.state["cto"]["inbox_wake"]["idle_with_unread_since"]
    h.advance(5)
    h.fake.clients = [("cto", int(h.moment.timestamp()) - 10)]
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_since"] == since

    # Human becomes active between the initial check and final re-check -> second human check blocks send-keys.
    h.fake.clients = []
    real_run = h.fake.run
    list_client_calls = 0

    def late_human_activity(argv: list[str]) -> subprocess.CompletedProcess:
        nonlocal list_client_calls
        if argv[:2] == ["tmux", "list-clients"]:
            list_client_calls += 1
            if list_client_calls == 2:
                return subprocess.CompletedProcess(argv, 0, f"cto\t{int(h.moment.timestamp())}\n", "")
        return real_run(argv)

    h.guard.tmux.run = late_human_activity
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert list_client_calls == 2

    # Failed final confirmation capture resets the unverified streak so the next valid tick starts at tick 1.
    captures = 0

    def fail_on_recheck(argv: list[str]) -> subprocess.CompletedProcess:
        nonlocal captures
        if argv[:2] == ["tmux", "capture-pane"]:
            captures += 1
            if captures == 2:
                return subprocess.CompletedProcess(argv, 1, "", "capture failed")
        return real_run(argv)

    h.guard.tmux.run = fail_on_recheck
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is None
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0

    # Recovery tick after the failed confirmation capture counts as tick 1 and does not wake immediately.
    h.guard.tmux.run = real_run
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1

    # Literal send-keys failure keeps no last_wake_at; literal success + Enter failure resets streak and blocks duplicate retry on buffered prompt.
    h.fake.override["send-keys"] = subprocess.CompletedProcess([], 1, "", "can't find session: cto")
    h.advance(5)
    h.tick("cto")  # tick 2 -> literal write fails
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] is None
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 0
    del h.fake.override["send-keys"]

    def fail_enter_only(argv: list[str]) -> subprocess.CompletedProcess:
        if argv[:2] == ["tmux", "if-shell"] and " Enter " in argv[6]:
            return subprocess.CompletedProcess(argv, 1, "", "enter timeout")
        return real_run(argv)

    h.guard.tmux.run = fail_enter_only
    h.advance(5)
    h.tick("cto")  # literal succeeds, Enter fails
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] is None
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 0
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
    # Next tick sees buffered prompt text and refuses to append a second wake.
    h.guard.tmux.run = real_run
    typed_before = len(h.fake.typed("cto"))
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == typed_before
    assert h.state["cto"]["inbox_wake"]["idle"] is False

    # Cooldown is measured from post-submission time (not tick start) so read/send latency never shortens 15 minutes.
    h.pane("cto").text = claude_text(20)
    h.pane("cto")._pre_typed_text = None
    h.advance(5)
    h.tick("cto")  # tick 1

    def slow_send(argv: list[str]) -> subprocess.CompletedProcess:
        result = real_run(argv)
        if argv[:2] == ["tmux", "if-shell"] and " Enter " in argv[6]:
            h.moment += dt.timedelta(seconds=4)
        return result

    h.guard.tmux.run = slow_send
    h.advance(5)
    tick_start = cg.iso(h.moment)
    h.tick("cto")  # tick 2 -> submits 4s after tick_start
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 1
    assert h.state["cto"]["inbox_wake"]["checked_at"] == tick_start
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] == cg.iso(h.moment)
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] != tick_start
    # 896s after submission (900s after tick_start): cooldown still holds; 4s later (900s after submission): wakes.
    h.guard.tmux.run = real_run
    h.moment += dt.timedelta(seconds=896)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 1
    h.moment += dt.timedelta(seconds=4)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 2

    # Corrupted last_wake_at in state fails closed instead of crashing or spamming.
    h.state["cto"]["inbox_wake"]["last_wake_at"] = "not-an-iso-timestamp"
    h.advance(5)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 2
    assert any("unreadable last_wake_at" in line for line in h.logs)

    # Legacy lane-tools path also clears an existing inbox_wake streak when capture fails.
    legacy_dir = tmp_path / "legacy-telemetry"
    legacy_dir.mkdir()
    h_legacy = Harness(legacy_dir, cto=claude_pane(20))
    h_legacy.unread = 2
    h_legacy.tick("cto")
    assert h_legacy.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    h_legacy.fake.override["capture-pane"] = subprocess.CompletedProcess([], 1, "", "capture failed")
    h_legacy.advance(5)
    h_legacy.tick("cto")
    assert h_legacy.state["cto"]["inbox_wake"]["idle"] is None
    assert h_legacy.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0


def test_unread_reader_reads_authority_plane_and_fails_closed_on_missing_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: unread_reader misreports an unreadable Fleet Comms store as zero or misreads pending_delivery_snapshot."""
    from lu_machinery.fleet_comms import authority

    logs: list[str] = []
    assert cg.unread_reader(None, logs.append)("claude-cto") is None
    assert cg.unread_reader(tmp_path / "missing-plane", logs.append)("claude-cto") is None
    assert any("unread count unknown" in line for line in logs)

    # Real SQLite authority plane end-to-end: empty -> 0, published delivery -> 1, acknowledged -> 0.
    plane = tmp_path / "fleet-plane"
    with authority.AuthorityService(root=plane) as service:
        assert cg.unread_reader(plane, logs.append)("claude-cto") == 0
        service.publish_message(
            sender="claude-infra",
            recipients=("claude-cto",),
            body="hello",
            kind="request",
            idempotency_key="unread-reader-test-1",
        )
        assert cg.unread_reader(plane, logs.append)("claude-cto") == 1
        claimed = service.claim_next_delivery(recipient="claude-cto", worker_id="claude-cto-test")
        assert claimed is not None
        service.acknowledge_delivery(
            claimed.delivery.delivery_id,
            worker_id="claude-cto-test",
            fence_token=claimed.fence_token,
        )
        assert cg.unread_reader(plane, logs.append)("claude-cto") == 0

    # Explicit unknown probe fails closed to None.
    monkeypatch.setattr(
        authority,
        "pending_delivery_snapshot",
        lambda *_args, **_kwargs: {"count": None, "ids": [], "probe": "unknown", "reason": "db_locked"},
    )
    assert cg.unread_reader(plane, logs.append)("claude-cto") is None
    assert any("db_locked" in line for line in logs)


def test_lead_claude_inbox_wake_defers_synchronized_panes_and_copy_mode(tmp_path: Path) -> None:
    """Defect class: inbox wake broadcasts to synchronized sibling panes, types into tmux copy mode, or acts on unreadable pane flags."""
    h = Harness(tmp_path, cto=claude_pane(20))
    h.guard.registry = load_registry()
    h.unread = 2

    # Pane in copy mode with an empty underlying Claude prompt must NOT count as idle or send keys.
    h.pane("cto").in_mode = 1
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is False
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0

    # Leaving copy mode starts a fresh tick 1 (no immediate wake).
    h.pane("cto").in_mode = 0
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is True
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    since = h.state["cto"]["inbox_wake"]["idle_with_unread_since"]

    # Synchronized panes enabled on tick 2 defers the wake without send-keys while keeping idle_with_unread_since.
    h.pane("cto").synchronized = True
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert not any(c[:2] in (["tmux", "send-keys"], ["tmux", "if-shell"]) for c in h.fake.calls)
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_since"] == since
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 0

    # Disabled input resets the streak without typing.
    h.pane("cto").synchronized = False
    h.pane("cto").input_off = True
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is False
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0

    # Unreadable pane input flags fail closed before send-keys and reset the streak.
    h.pane("cto").input_off = False
    h.advance(5)
    h.tick("cto")
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    real_run = h.fake.run
    flag_reads = 0

    def fail_second_flag_read(argv: list[str]) -> subprocess.CompletedProcess:
        nonlocal flag_reads
        if argv[:2] == ["tmux", "display-message"] and "#{pane_in_mode}" in argv[-1]:
            flag_reads += 1
            if flag_reads == 2:
                return subprocess.CompletedProcess(argv, 0, "malformed\n", "")
        return real_run(argv)

    h.guard.tmux.run = fail_second_flag_read
    h.advance(5)
    h.tick("cto")
    assert h.fake.typed("cto") == []
    assert h.state["cto"]["inbox_wake"]["idle"] is None
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0

    # Once clean again, two ticks wake normally.
    h.guard.tmux.run = real_run
    h.advance(5)
    h.tick("cto")
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == 1
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 1


def test_lead_claude_inbox_wake_withholds_enter_on_mid_pause_race_and_accepts_wrapped_draft(tmp_path: Path) -> None:
    """Defect class: inbox wake presses Enter after the 1s pause when human activity, extra draft text, sync, copy mode, or agent change occurs."""
    rule = "─" * 40
    # 1. Human activity during the 1s sleep between literal write and Enter withholds Enter.
    (tmp_path / "human-race").mkdir()
    h = Harness(tmp_path / "human-race", cto=claude_pane(20))
    h.guard.registry = load_registry()
    h.unread = 2
    h.tick("cto")
    real_sleep = h.fake.sleep

    def human_types_during_pause(seconds: float) -> None:
        real_sleep(seconds)
        h.fake.clients = [("cto", int(h.moment.timestamp()))]

    h.guard.tmux.sleep = human_types_during_pause
    h.advance(5)
    h.tick("cto")
    assert len(h.fake.typed("cto")) == 1
    assert h.fake.delivered_enters("cto") == []
    assert h.state["cto"]["inbox_wake"]["wake_count"] == 0
    assert h.state["cto"]["inbox_wake"]["last_wake_at"] is None
    assert h.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0

    # 2. Extra operator text typed into the prompt during the 1s pause (even without client activity) withholds Enter.
    (tmp_path / "draft-race").mkdir()
    h2 = Harness(tmp_path / "draft-race", cto=claude_pane(20))
    h2.guard.registry = load_registry()
    h2.unread = 2
    h2.tick("cto")

    def mutate_draft_during_pause(seconds: float) -> None:
        h2.fake.sleep(seconds)
        lines = h2.pane("cto").text.splitlines()
        lines[0] = lines[0] + " stop please"
        h2.pane("cto").text = "\n".join(lines)

    h2.guard.tmux.sleep = mutate_draft_during_pause
    h2.advance(5)
    h2.tick("cto")
    assert h2.fake.delivered_enters("cto") == []
    assert h2.state["cto"]["inbox_wake"]["wake_count"] == 0
    assert any("prompt draft does not match" in line for line in h2.logs)

    # 3. Synchronize-panes or copy mode enabled during the 1s pause withholds Enter.
    for flag_name in ("synchronized", "in_mode"):
        sub = tmp_path / f"pause-{flag_name}"
        sub.mkdir()
        h3 = Harness(sub, cto=claude_pane(20))
        h3.guard.registry = load_registry()
        h3.unread = 2
        h3.tick("cto")

        def flip_flag_during_pause(seconds: float, *, _h=h3, _flag=flag_name) -> None:
            _h.fake.sleep(seconds)
            setattr(_h.pane("cto"), _flag, 1 if _flag == "in_mode" else True)

        h3.guard.tmux.sleep = flip_flag_during_pause
        h3.advance(5)
        h3.tick("cto")
        assert h3.fake.delivered_enters("cto") == []
        assert h3.state["cto"]["inbox_wake"]["wake_count"] == 0

    # 4. Agent process restart during the 1s pause withholds Enter.
    (tmp_path / "agent-race").mkdir()
    h4 = Harness(tmp_path / "agent-race", cto=claude_pane(20))
    h4.guard.registry = load_registry()
    h4.unread = 2
    h4.tick("cto")

    def restart_agent_during_pause(seconds: float) -> None:
        h4.fake.sleep(seconds)
        h4.pane("cto").agent_pid = "999"

    h4.guard.tmux.sleep = restart_agent_during_pause
    h4.advance(5)
    h4.tick("cto")
    assert h4.fake.delivered_enters("cto") == []
    assert h4.state["cto"]["inbox_wake"]["wake_count"] == 0
    assert h4.state["cto"]["inbox_wake"]["idle"] is None

    # 5. Soft-wrapped bordered wake line (word-wrapped and hard-wrapped) matches cleanly; blank continuation or extra text fails.
    expected = cg.Guard._inbox_wake_line(3, "2026-10-16T12:05:00Z")
    split_at_space = expected.index("Fleet Comms")
    wrapped_space = (
        f"Done.\n{'─' * 20}\n{rule}\n"
        f"❯ {expected[:split_at_space].rstrip()}\n"
        f"  {expected[split_at_space:]}\n"
        f"{rule}\n  ctx: 200K/1000K (20%)"
    )
    wrapped_midword = (
        f"{rule}\n❯ {expected[:35]}\n  {expected[35:]}\n{rule}\n  ctx: 200K/1000K (20%)"
    )
    extra_text = (
        f"{rule}\n❯ {expected} extra\n{rule}\n  ctx: 200K/1000K (20%)"
    )
    blank_continuation = (
        f"{rule}\n❯ {expected}\n\n{rule}\n  ctx: 200K/1000K (20%)"
    )
    leading_space_extra = (
        f"{rule}\n❯  {expected}\n{rule}\n  ctx: 200K/1000K (20%)"
    )
    assert cg.Guard._claude_wake_draft_matches(wrapped_space, expected, layout="bordered") is True
    assert cg.Guard._claude_wake_draft_matches(wrapped_midword, expected, layout="bordered") is True
    assert cg.Guard._claude_wake_draft_matches(extra_text, expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(blank_continuation, expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(leading_space_extra, expected, layout="bordered") is False
    # Layout change fails closed in both directions.
    assert cg.Guard._claude_wake_draft_matches(wrapped_space, expected, layout="unbordered") is False
    assert cg.Guard._claude_wake_draft_matches(f"> {expected}\n  ctx: 200K/1000K (20%)", expected, layout="bordered") is False


def test_lead_claude_inbox_wake_atomic_if_shell_blocks_post_check_sync_and_preserves_unbordered_transcript_divider(
    tmp_path: Path,
) -> None:
    """Defect class: synchronize-panes flipped after the last flag read broadcasts a wake keystroke, or an older transcript divider strands an unbordered wake."""
    # 1. synchronize-panes flips ON after the final before-Enter flag read and right before Enter hits the tmux server.
    (tmp_path / "sync-enter-toctou").mkdir()
    h_enter = Harness(tmp_path / "sync-enter-toctou", cto=claude_pane(20))
    h_enter.guard.registry = load_registry()
    h_enter.unread = 2
    h_enter.tick("cto")
    real_enter_run = h_enter.fake.run

    def flip_sync_right_before_enter_send(argv: list[str]) -> subprocess.CompletedProcess:
        if argv[:2] == ["tmux", "if-shell"] and " Enter " in argv[6]:
            h_enter.pane("cto").synchronized = True
        return real_enter_run(argv)

    h_enter.guard.tmux.run = flip_sync_right_before_enter_send
    h_enter.advance(5)
    h_enter.tick("cto")
    assert len(h_enter.fake.typed("cto")) == 1
    assert h_enter.fake.delivered_enters("cto") == []
    assert h_enter.state["cto"]["inbox_wake"]["wake_count"] == 0
    assert h_enter.state["cto"]["inbox_wake"]["last_wake_at"] is None
    assert h_enter.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 0
    assert any("tmux pane guard withheld Enter" in line for line in h_enter.logs)

    # 2. synchronize-panes flips ON after the preflight flag read and right before the literal write hits the tmux server.
    (tmp_path / "sync-write-toctou").mkdir()
    h_write = Harness(tmp_path / "sync-write-toctou", cto=claude_pane(20))
    h_write.guard.registry = load_registry()
    h_write.unread = 2
    h_write.tick("cto")
    since = h_write.state["cto"]["inbox_wake"]["idle_with_unread_since"]
    real_write_run = h_write.fake.run

    def flip_sync_right_before_literal_send(argv: list[str]) -> subprocess.CompletedProcess:
        if argv[:2] == ["tmux", "if-shell"] and " -l -- " in argv[6]:
            h_write.pane("cto").synchronized = True
        return real_write_run(argv)

    h_write.guard.tmux.run = flip_sync_right_before_literal_send
    h_write.advance(5)
    h_write.tick("cto")
    assert h_write.fake.typed("cto") == []
    assert h_write.fake.delivered_enters("cto") == []
    assert h_write.state["cto"]["inbox_wake"]["wake_count"] == 0
    assert h_write.state["cto"]["inbox_wake"]["idle_with_unread_since"] == since
    assert any("literal write withheld (pane synchronization enabled)" in line for line in h_write.logs)

    # 3. Unexpected stdout from if-shell fails closed (neither sent nor withheld).
    h_write.pane("cto").synchronized = False
    h_write.guard.tmux.run = real_write_run
    h_write.fake.override["if-shell"] = subprocess.CompletedProcess([], 0, "unexpected\n", "")
    h_write.advance(5)
    h_write.tick("cto")
    assert h_write.fake.typed("cto") == []
    assert h_write.state["cto"]["inbox_wake"]["wake_count"] == 0
    del h_write.fake.override["if-shell"]

    # 4. Transcript Markdown divider 14 rows above an unbordered prompt (inside the 16-row draft window, outside 12-row idle window) wakes cleanly on tick 2.
    (tmp_path / "unbordered-divider").mkdir()
    transcript_with_old_divider = "\n".join(
        [
            "Earlier summary",
            "─" * 20,
            *(f"reply line {i}" for i in range(1, 13)),
            ">",
            "  ctx: 200K/1000K (20%)",
        ]
    )
    h_div = Harness(tmp_path / "unbordered-divider", cto=Pane(text=transcript_with_old_divider, agent="claude"))
    h_div.guard.registry = load_registry()
    h_div.unread = 2
    h_div.tick("cto")
    assert h_div.state["cto"]["inbox_wake"]["idle_with_unread_ticks"] == 1
    assert h_div.fake.typed("cto") == []
    h_div.advance(5)
    h_div.tick("cto")
    assert len(h_div.fake.typed("cto")) == 1
    assert len(h_div.fake.delivered_enters("cto")) == 1
    assert h_div.state["cto"]["inbox_wake"]["wake_count"] == 1
    assert h_div.state["cto"]["inbox_wake"]["last_wake_at"] is not None

    # 5. _tmux_quote safely quotes embedded single quotes and semicolons for tmux if-shell.
    assert cg.Tmux._tmux_quote("a; b 'c'") == "'a; b '\"'\"'c'\"'\"''"


# ---- the seat wakes for work without mail (#3179) ------------------------------------
def _seat_target(h: Harness, target: str) -> None:
    environ = h.proc_root / h.pane("cto").agent_pid / "environ"
    environ.parent.mkdir(parents=True, exist_ok=True)
    environ.write_bytes(f"LU_DRIVER_MIN_WORKERS={target}\x00".encode())


@pytest.mark.parametrize(
    ("unread", "work", "target", "expected"),
    [
        (0, cg.SeatWork(settled=9, live=0), "", "9 settled tasks not yet reported by seat-wait"),
        (None, cg.SeatWork(settled=1, live=4), "4", "1 settled task not yet reported by seat-wait"),
        (0, cg.SeatWork(settled=0, live=2), "4", "2 live workers for a target of 4"),
        (0, cg.SeatWork(settled=None, live=0), "1", "0 live workers for a target of 1"),
        (0, cg.SeatWork(settled=0, live=4), "4", None),
        (0, cg.SeatWork(settled=0, live=0), "", None),
        (0, cg.SeatWork(settled=0, live=0), "many", None),
        (0, cg.SeatWork(), "4", None),
    ],
    ids=["settled", "settled-unknown-mail", "below-target", "below-target-unknown-settled",
         "nothing-pending", "no-target", "invalid-target", "unknown-store"],
)
def test_idle_seat_wakes_for_waiting_work_without_mail_and_never_for_nothing(
    tmp_path: Path, unread: int | None, work: cg.SeatWork, target: str, expected: str | None
) -> None:
    """Defect class: the seat idles for hours over settled tasks or empty worker slots, or is woken for nothing."""
    h = Harness(tmp_path, cto=claude_pane(25))
    h.guard.registry = load_registry()
    h.unread = unread
    h.guard.seat_work = lambda: work
    _seat_target(h, target)
    woken_at = []
    for minute in range(0, 61, 5):
        before = len(h.fake.typed("cto"))
        h.tick("cto")
        woken_at += [minute] * (len(h.fake.typed("cto")) - before)
        h.advance(5)
    if expected is None:
        assert woken_at == []
        return
    # Idle from minute 0; every wake starts a turn, so the idle time starts again at the next idle tick.
    assert woken_at == [15, 35, 55]
    assert expected in h.fake.typed("cto")[0]


@pytest.mark.parametrize("fresh", [cg.SeatWork(settled=1, live=4), cg.SeatWork(settled=0, live=3)],
                         ids=["settled", "below-target"])
def test_fresh_work_after_a_long_idle_is_left_to_seat_wait_for_one_tick(tmp_path: Path, fresh: cg.SeatWork) -> None:
    """Defect class: the first tick that sees work types over the turn seat-wait is starting and strands a draft."""
    h = Harness(tmp_path, cto=claude_pane(25))
    h.guard.registry = load_registry()
    _seat_target(h, "4")
    nothing = cg.SeatWork(settled=0, live=4)
    typed = []
    # A long idle, work that seat-wait takes within a tick (twice), then work that stays.
    for work in (*[nothing] * 5, fresh, nothing, fresh, nothing, fresh, fresh):
        h.guard.seat_work = lambda work=work: work
        h.tick("cto")
        typed.append(len(h.fake.typed("cto")))
        h.advance(5)
    assert typed == [0] * 10 + [1]


def test_work_wake_waits_while_the_seat_works_or_is_paused(tmp_path: Path) -> None:
    """Defect class: a wake interrupts a working seat, counts busy time as idle, or ignores the operator's pause."""
    h = Harness(tmp_path, cto=claude_pane(25))
    h.guard.registry = load_registry()
    h.guard.seat_work = lambda: cg.SeatWork(settled=3, live=0)
    for minute in range(0, 31, 5):
        h.pane("cto").text = claude_text(25, busy=minute == 10)
        h.tick("cto")
        assert (len(h.fake.typed("cto")) == 1) is (minute == 30), minute  # idle again from minute 15
        h.advance(5)
    h.unread = 5
    h.guard.wake_paused = lambda: True
    for _ in range(12):
        h.tick("cto")
        h.advance(5)
    assert len(h.fake.typed("cto")) == 1


def test_cto_lane_pause_is_read_and_an_unreadable_pause_counts_as_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: the documented pause does not stop the wake, or a damaged pause file resumes it."""
    from types import SimpleNamespace

    from lu_machinery import host_context

    pause = tmp_path / "pause.json"
    monkeypatch.setattr(host_context, "HostContext", SimpleNamespace)
    ctx = SimpleNamespace(cto=SimpleNamespace(lane_pause_file=pause))
    monkeypatch.setattr(host_context, "load_host_context", lambda **_kw: ctx)
    assert cg.cto_lane_paused() is False
    for hours, paused in ((1, True), (-1, False)):
        until = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=hours)).isoformat()
        pause.write_text(json.dumps({"lanes": {"cto": {"until": until}}}), encoding="utf-8")
        assert cg.cto_lane_paused() is paused
    pause.write_text("{", encoding="utf-8")
    assert cg.cto_lane_paused() is True


def test_seat_work_skips_only_unchanged_settled_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid rereading reported tasks without losing a changed owner, an unreported run or a late report."""
    import os

    from lu_machinery.fleet_comms import seat_wait

    plane, tasks = tmp_path / "plane", tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    state = seat_wait._worker_state_path(plane, cg.CTO_INBOX_RECIPIENT, tasks)

    def write(name: str, **fields: object) -> None:
        record = {"task_id": name, "status": "done", "initiator": "claude-cto", "run_nonce": "a" * 32}
        (tasks / f"{name}.json").write_text(json.dumps(record | fields), encoding="utf-8")

    write("reported")
    write("other", initiator="claude-infra")
    write("child", parent_task_id="reported")
    write("again")
    os.utime(tasks / "again.json", (1, 1))
    seat_wait._WorkerWatcher(tasks, state_path=state)
    write("again", run_nonce="b" * 32)
    write("other", status="running")
    read = cg.seat_work_reader(plane, pytest.fail)
    opened = []
    real_open = os.open

    def track(path, *args, **kwargs):
        if isinstance(path, Path) and path.parent == tasks:
            opened.append(path.name)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", track)
    assert read() == cg.SeatWork(settled=1, live=1)
    assert sorted(opened) == ["again.json", "other.json"]

    saved = json.loads(state.read_text(encoding="utf-8"))
    for older in (saved | {"version": 1}, saved | {"settled_fingerprints": {"child.json": [1]}}):
        state.write_text(json.dumps(older), encoding="utf-8")
        opened.clear()
        assert read() == cg.SeatWork(settled=1, live=1)
        assert len(opened) == 4

    state.write_text(json.dumps(saved), encoding="utf-8")

    def report_during_scan(path, *args, **kwargs):
        if path == tasks / "again.json" and ["again", "b" * 32] not in saved["reported"]:
            saved["reported"].append(["again", "b" * 32])
            state.write_text(json.dumps(saved), encoding="utf-8")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", report_during_scan)
    assert read() == cg.SeatWork(settled=0, live=1)


def test_seat_work_counts_settled_tasks_until_seat_wait_reports_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: settled CTO tasks are missed, counted after seat-wait reported them, or mixed with other seats' work."""
    from lu_machinery.fleet_comms import authority
    from lu_machinery.fleet_comms.seat_wait import run_seat_wait

    plane, tasks = tmp_path / "plane", tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    with authority.AuthorityService(root=plane):
        pass

    def task(name: str, status: str, **extra: object) -> None:
        record = {"schema_version": 2, "task_id": name, "run_nonce": "a" * 32, "status": status,
                  "initiator": "claude-cto", "mode": "workspace-write", "started_at": "2026-12-22T02:00:00+00:00"}
        (tasks / f"{name}.json").write_text(json.dumps(record | extra), encoding="utf-8")

    def wait() -> dict:
        payload, ok = run_seat_wait(recipient="claude-cto", timeout=0.0, watch_cto_tasks=True, root=plane, tasks_dir=tasks)
        assert ok, payload
        return payload

    logs: list[str] = []
    read = cg.seat_work_reader(plane, logs.append)
    task("one", "running")
    assert read() == cg.SeatWork(settled=None, live=1)  # seat-wait never ran here
    assert wait()["event"] == "timeout"
    task("two", "running")
    assert read() == cg.SeatWork(settled=0, live=2)
    task("one", "failed")
    task("two", "done")
    task("other-seat", "failed", initiator="claude-infra")
    task("child", "done", parent_task_id="two")
    task("no-nonce", "failed", run_nonce=None)  # seat-wait can never report it, so it must not wake the seat forever
    assert read() == cg.SeatWork(settled=2, live=0)
    assert wait()["event"] == "workers"
    assert read() == cg.SeatWork(settled=0, live=0)
    (tasks / "damaged.json").write_text("{", encoding="utf-8")
    assert read() == cg.SeatWork()
    assert cg.seat_work_reader(None, logs.append)() == cg.SeatWork()


FAKE_CLAUDE = r"""#!/bin/bash
while :; do
    printf '\033[2J\033[H> \n  ctx: 250K/1000K (25%%)\033[1;3H'
    IFS= read -r line || exit 0
    printf '%s\n' "$line" >> received
done
"""


def test_wake_reaches_an_idle_program_through_a_real_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the wake passes against a fake tmux, but no submitted line reaches the seat's program."""
    monkeypatch.delenv("TMUX", raising=False)
    claude = tmp_path / "claude"
    claude.write_text(FAKE_CLAUDE, encoding="utf-8")
    claude.chmod(0o700)
    received = tmp_path / "received"

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":  # a relative private socket: long pytest paths exceed the Unix socket limit
            argv = ["tmux", "-S", "socket", "-f", "/dev/null", *argv[1:]]
        return subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=10, check=False)

    h = Harness(tmp_path)
    h.guard.registry = load_registry()
    h.guard.tmux = cg.Tmux(run=run, clock=h.guard.tmux.clock)
    try:
        # The CTO service's own command shape, so that the guard must find the service pane itself.
        started = run(["tmux", "new-session", "-d", "-s", "cto", "-x", "250", "-y", "30", "env", "-i", "PATH=/usr/bin:/bin",
                       "LU_CTO_INVOCATION=drill", "bash", "--noprofile", "--norc", "-c", "./claude; :",
                       "cto", "package", "claude", "a"])
        assert started.returncode == 0, started.stderr
        run(["tmux", "split-window", "-t", "=cto:", "sleep", "60"])  # focus moves to a pane that is not the seat
        for _ in range(100):
            panes = run(["tmux", "list-panes", "-s", "-t", "=cto", "-F", "#{pane_id}"]).stdout.split()
            if "ctx:" in run(["tmux", "capture-pane", "-p", "-t", panes[0]]).stdout:
                break
            cg.time.sleep(0.05)
        for _ in range(13):  # one hour with nothing pending
            h.tick("cto")
            h.advance(5)
        assert not received.exists(), received.read_text(encoding="utf-8")
        assert h.state["cto"]["inbox_wake"]["unread_count"] == 0

        h.unread = 1
        minutes = 0
        while not received.exists() and minutes < 20:
            h.advance(5)
            minutes += 5
            h.tick("cto")
        for _ in range(100):
            # The shell creates the file before it writes, so wait for a whole line.
            if received.exists() and received.read_text(encoding="utf-8").endswith("\n"):
                break
            cg.time.sleep(0.05)
        assert minutes <= 20, h.logs
        lines = received.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1 and lines[0].startswith("INBOX WAKE (") and "1 unread" in lines[0], (lines, h.logs)
    finally:
        run(["tmux", "kill-server"])


# The end of a real Claude Code 2.1.357 pane after three blocked commands in a row.
BLOCKED_QUESTION = (
    " │ Auto mode needs your confirmation for this command.",
    " │ 3 consecutive actions were blocked. Please review the transcript before continuing.",
    " ⚠ Claude Code will automatically block this request in 1:50, to avoid holding up an unattended session",
    " Do you want to proceed?",
    " ❯ 1. Yes",
    "   2. Yes, and don’t ask again for: git push *",
    "   3. No",
    "",
    " tab to amend · ctrl+x r to report unwanted prompt · esc to cancel",
)


def test_an_open_question_alerts_claude_cto_at_once_then_hourly(tmp_path: Path) -> None:
    """A lane that waits for an answer nobody gives would stand still unseen."""
    h = Harness(tmp_path, **{"kube-dojo": claude_pane(20)})
    h.tick("kube-dojo")
    assert not cto_alerts(h)
    asked = h.pane("kube-dojo").text = "\n".join([claude_text(20), *BLOCKED_QUESTION])
    for _ in range(13):  # one hour of 5-minute ticks
        h.tick("kube-dojo")
        h.advance(5)
    alerts = cto_alerts(h)
    assert len(alerts) == 2 and "kube-dojo waits for an answer" in alerts[0] and "Do you want to proceed?" in alerts[0]
    h.pane("kube-dojo").text = claude_text(20)
    h.tick("kube-dojo")
    h.pane("kube-dojo").text = asked
    h.tick("kube-dojo")
    assert len(cto_alerts(h)) == 3  # a new question is a new alert


def test_a_question_alert_that_failed_is_sent_on_the_next_run(tmp_path: Path) -> None:
    """One Fleet error would hide a waiting lane for an hour."""
    h = Harness(tmp_path, **{"kube-dojo": claude_pane(20)})
    h.pane("kube-dojo").text = "\n".join([claude_text(20), *BLOCKED_QUESTION])
    h.guard.send = lambda *_message: False
    h.tick("kube-dojo")
    h.guard.send = h.send
    h.advance(5)
    h.tick("kube-dojo")
    assert len(cto_alerts(h)) == 1


def test_no_key_reaches_an_open_question(tmp_path: Path) -> None:
    """HANDOFF NOW plus Enter would choose the preselected Yes and run the blocked command."""
    h = Harness(tmp_path, **{"kube-dojo": claude_pane(75)})
    h.pane("kube-dojo").text = "\n".join([claude_text(75), *BLOCKED_QUESTION])
    h.tick("kube-dojo")
    h.advance(5)
    h.tick("kube-dojo")
    assert h.fake.typed("kube-dojo") == []
    h.pane("kube-dojo").text = claude_text(75)
    h.tick("kube-dojo")
    assert any("HANDOFF NOW" in text for text in h.fake.typed("kube-dojo"))


@pytest.mark.parametrize("opens_at", [1, 2, 3])
def test_a_message_gets_no_enter_once_a_question_opens(tmp_path: Path, opens_at: int) -> None:
    """A question that opens while the watch types would get its Enter as the answer."""
    h = Harness(tmp_path, **{"kube-dojo": claude_pane(20)})
    lane = next(lane for lane in h.guard.registry.lanes if lane.session == "kube-dojo")
    question = "\n".join([claude_text(20), *BLOCKED_QUESTION])
    # Capture 1 is the look before the text, capture 2 the look before Enter; there is no third.
    before_call(h.guard.tmux, "capture-pane", lambda: setattr(h.pane("kube-dojo"), "text", question), nth=opens_at)
    assert h.guard._type_message(lane, "ANCHOR CHECK", "text") is (opens_at == 3)
    assert any("Enter" in call for call in h.fake.calls) is (opens_at == 3)


def test_a_command_that_quotes_the_exit_dialog_is_still_a_question(tmp_path: Path) -> None:
    """The exit-dialog answer "1" would approve a command that names the dialog's choices."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(75)})
    h.tick("infra-muse")
    typed = list(h.fake.typed("infra-muse"))
    h.pane("infra-muse").text = "\n".join([
        claude_text(75), " 1. Exit and stop tasks", " 2. Move to background and exit", *BLOCKED_QUESTION[3:],
    ])
    h.advance(5)
    h.tick("infra-muse")
    assert h.fake.typed("infra-muse") == typed
    assert any("waits for an answer" in alert for alert in cto_alerts(h))


@pytest.mark.parametrize(
    "quote", [" 1. Exit and stop tasks\n 2. Move to background and exit\n\n", EXIT_SCREEN], ids=["choices", "screen"]
)
def test_a_quoted_exit_dialog_above_the_prompt_gets_no_answer(tmp_path: Path, quote: str) -> None:
    """A lane that writes about the exit dialog would receive a stray "1" as a message."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(75)})
    h.tick("infra-muse")
    typed = list(h.fake.typed("infra-muse"))
    h.pane("infra-muse").text = claude_text(75, quote) + "\n" * 22
    h.advance(5)
    h.tick("infra-muse")
    assert h.fake.typed("infra-muse") == typed


def test_a_quoted_dialog_does_not_turn_an_early_handoff_into_a_forced_relaunch(tmp_path: Path) -> None:
    """A finished lane that wrote about a dialog would lose its scope without an ordinary exit."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(20)})
    h.tick("infra-muse")
    lane = next(lane for lane in h.guard.registry.lanes if lane.session == "infra-muse")
    h.advance(1)
    h.posted[lane.sender] = cg.iso(h.moment)
    h.pane("infra-muse").text = claude_text(20, EXIT_SCREEN)
    for _ in range(2):
        h.advance(5)
        h.tick("infra-muse")
    assert h.fake.typed("infra-muse") == ["/exit"]
    assert not any("respawn-pane" in call for call in h.fake.calls)


def test_an_exit_dialog_closed_since_the_capture_gets_no_answer(tmp_path: Path) -> None:
    """A person who presses Escape would find a stray "1" sent to the lane."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(75)})
    h.tick("infra-muse")
    typed = list(h.fake.typed("infra-muse"))
    pane = h.pane("infra-muse")
    pane.text = claude_text(75) + EXIT_SCREEN
    h.advance(5)
    before_call(h.guard.tmux, "capture-pane", lambda: setattr(pane, "text", claude_text(75)), nth=2)
    h.tick("infra-muse")
    assert h.fake.typed("infra-muse") == typed


@pytest.mark.parametrize(
    "screen",
    [
        EXIT_SCREEN.replace("3. Stay", "1. Exit and stop tasks too"),
        EXIT_SCREEN.replace("❯ 1.", "1.").replace("2. Move", "❯ 2. Move"),
        "1. Exit and stop tasks\nesc to cancel",
    ],
    ids=["ambiguous", "other-selection", "fragment"],
)
def test_an_uncertain_exit_choice_gets_no_key(tmp_path: Path, screen: str) -> None:
    h = Harness(tmp_path, cto=claude_pane(75))
    h.tick("cto")
    h.pane("cto").text = screen
    h.tick("cto")
    assert h.fake.typed("cto")[1:] == []
    assert len(h.fake.delivered_enters("cto")) == 1


@pytest.mark.parametrize("when", ["before-write", "before-enter"])
@pytest.mark.parametrize(
    "change",
    [
        "dismissed", "question", "different-dialog", "ambiguous", "human", "agent", "pane",
        "list-clients", "ps", "capture-pane", "synchronized", "in_mode", "input_off",
    ],
)
def test_exit_answer_stops_at_the_first_interruption(tmp_path: Path, when: str, change: str) -> None:
    """A dismissed or unverified dialog must never lend its Enter to another prompt."""
    pane = claude_pane(75)
    h = Harness(tmp_path, cto=pane)
    h.tick("cto")
    pane.text = EXIT_SCREEN

    def interrupt() -> None:
        if change == "dismissed":
            pane.text = claude_text(75, EXIT_SCREEN)
        elif change == "question":
            pane.text = "\n".join([EXIT_SCREEN, *BLOCKED_QUESTION])
        elif change == "different-dialog":
            pane.text = EXIT_SCREEN.replace("Sleep 90 seconds", "Another task")
        elif change == "ambiguous":
            pane.text = EXIT_SCREEN.replace("3. Stay", "1. Exit and stop tasks too")
        elif change == "human":
            h.fake.clients = [("cto", int(h.moment.timestamp()))]
        elif change == "agent":
            pane.agent_start = REPLACED
        elif change == "pane":
            replace_pane(pane, launcher=True)()
        elif change in {"list-clients", "ps", "capture-pane"}:
            h.fake.override[change] = subprocess.CompletedProcess([], 1, "", "unavailable")
        else:
            setattr(pane, change, True)

    if when == "before-write":
        before_call(h.guard.tmux, "list-clients", interrupt)
    else:
        h.guard.tmux.sleep = lambda _seconds: interrupt()
    h.tick("cto")
    assert h.fake.typed("cto")[1:] == (["1"] if when == "before-enter" else [])
    assert h.fake.delivered_enters("cto") == ["=cto:"]  # only HANDOFF NOW
    assert not h.fake.stopped_at and not respawns(h)


@pytest.mark.parametrize("restart", [False, True])
def test_interrupted_exit_poll_leaves_the_draft_alone_until_cleared(tmp_path: Path, restart: bool) -> None:
    """A retry of /exit must not submit a partial answer left in the next prompt."""
    pane = claude_pane(75)
    h = Harness(tmp_path, cto=pane)
    h.guard.checkpoint = lambda st: cg.save_state(tmp_path / "state.json", st)
    h.tick("cto")
    pane.text = claude_text(75, "HANDOFF-DONE cto")
    before_call(h.guard.tmux, "capture-pane", lambda: setattr(pane, "text", EXIT_SCREEN), nth=4)
    draft = claude_text(75).replace(">", "> 1")

    def dismiss_after_digit(seconds: float) -> None:
        h.fake.sleep(seconds)
        if h.fake.typed("cto")[-1] == "1":
            pane.text = draft

    h.guard.tmux.sleep = dismiss_after_digit
    h.tick("cto")
    h.guard.tmux.sleep = h.fake.sleep
    if restart:  # no end-of-tick save while the answer was in flight
        h.state = cg.load_state(tmp_path / "state.json")
    h.tick("cto")
    assert pane.text == draft
    assert h.fake.typed("cto")[1:] == ["/exit", "1"]
    assert len(h.fake.delivered_enters("cto")) == 2  # HANDOFF NOW and /exit
    assert not h.fake.stopped_at and not respawns(h)
    pane.text = claude_text(75)
    h.tick("cto")
    assert h.fake.typed("cto").count("/exit") == 2
    assert len(h.fake.delivered_enters("cto")) == 3


@pytest.mark.parametrize("posted", [False, True])
def test_question_replacing_an_exit_dialog_keeps_the_no_key_relaunch(tmp_path: Path, posted: bool) -> None:
    """A partial answer cannot strand a posted handoff or authorize a relaunch on its own."""
    pane = claude_pane(75)
    h = Harness(tmp_path, cto=pane)
    h.tick("cto")
    pane.text = "HANDOFF-DONE cto\n" + EXIT_SCREEN
    if posted:
        h.posted["claude-epics"] = cg.iso(h.moment)
    h.guard.tmux.sleep = lambda _seconds: setattr(pane, "text", "\n".join(BLOCKED_QUESTION))
    h.tick("cto")
    h.guard.tmux.sleep = h.fake.sleep
    for _ in range(4):
        h.advance(5)
        h.tick("cto")
    assert h.fake.typed("cto")[1:] == ["1"]
    assert len(h.fake.delivered_enters("cto")) == 1
    assert len(respawns(h)) == int(posted)


@pytest.mark.parametrize("posted", [True, False])
def test_only_a_posted_handoff_behind_a_question_is_relaunched(tmp_path: Path, posted: bool) -> None:
    """Withheld exits must not strand a finished lane, and a pane line must not end an unfinished one."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(75)})
    h.tick("infra-muse")
    typed = list(h.fake.typed("infra-muse"))
    h.pane("infra-muse").text = "\n".join(["HANDOFF-DONE infra", claude_text(75), *BLOCKED_QUESTION])
    if posted:
        lane = next(lane for lane in h.guard.registry.lanes if lane.session == "infra-muse")
        h.posted[lane.sender] = cg.iso(h.moment)
    for _ in range(4):
        h.advance(5)
        h.tick("infra-muse")
    assert h.fake.typed("infra-muse") == typed
    assert any("respawn-pane" in call for call in h.fake.calls) is posted


@pytest.mark.parametrize("minutes", [1, 0, None], ids=["later", "same-second", "predecessor"])
def test_an_early_handoff_behind_a_question_is_relaunched(tmp_path: Path, minutes: int | None) -> None:
    """An early handoff would stand behind the question for good, or an old post would end a fresh agent."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(20)})
    if minutes is not None:
        h.tick("infra-muse")
        h.advance(minutes)
    h.posted["claude-infra"] = cg.iso(h.moment)
    h.pane("infra-muse").text = "\n".join([claude_text(20), *BLOCKED_QUESTION])
    for _ in range(4):
        h.tick("infra-muse")
        h.advance(5)
    assert h.fake.typed("infra-muse") == []
    assert len(respawns(h)) == (0 if minutes is None else 1)
    assert h.state["infra-muse"]["phase"] == "watch"


@pytest.mark.parametrize("existing", [False, True], ids=["empty", "predecessor"])
def test_first_second_handoff_behind_a_question_relaunches_once(tmp_path: Path, existing: bool) -> None:
    """An earlier post may share the second, but only a new message can authorize the no-key relaunch."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(20)})
    db = tmp_path / "comms.sqlite3"
    h.guard.handoff_posts = cg.comms_reader(db, h.logs.append)
    stamp = cg.iso(h.moment)
    with sqlite3.connect(db) as con:
        con.execute(
            "create table comms_messages (message_id text primary key, sender text, created_at text, body_inline text)"
        )
        if existing:
            con.execute("insert into comms_messages values ('old', 'codex-infra', ?, 'HANDOFF-DONE infra')", (stamp,))
    h.tick("infra-muse")
    assert h.state["infra-muse"]["phase"] == "watch"
    cg.save_state(tmp_path / "state.json", h.state)
    h.state = cg.load_state(tmp_path / "state.json")
    h.moment += dt.timedelta(milliseconds=500)
    with sqlite3.connect(db) as con:
        con.execute(
            "insert into comms_messages values ('new', 'claude-infra', ?, 'HANDOFF-DONE infra')", (cg.iso(h.moment),)
        )
    h.pane("infra-muse").text = "\n".join([claude_text(20), *BLOCKED_QUESTION])
    for _ in range(5):
        h.advance(5)
        h.tick("infra-muse")
    assert h.fake.typed("infra-muse") == []
    assert len(respawns(h)) == 1
    assert h.fake.respawned_over_live_agent == [False]


@pytest.mark.parametrize("case", ["predecessor", "replacement", "unreadable", "legacy"])
def test_ambiguous_first_second_post_never_ends_the_agent(tmp_path: Path, case: str) -> None:
    """Neither an existing post nor a post without a reliable first lookup may trigger even an ordinary exit."""
    h = Harness(tmp_path, **{"infra-muse": claude_pane(20)})
    if case == "replacement":
        h.tick("infra-muse")
        h.pane("infra-muse").agent_start = REPLACED
    elif case == "legacy":
        h.tick("infra-muse")
        state = h.state["infra-muse"]
        old_keys = ("phase", "watch_since", "agent_id", "pane_id", "done_marks")
        h.state["infra-muse"] = {key: state[key] for key in old_keys}
    elif case == "unreadable":
        reader = h.guard.handoff_posts
        h.guard.handoff_posts = cg.comms_reader(tmp_path / "missing.sqlite3", h.logs.append)
        h.tick("infra-muse")
        h.guard.handoff_posts = reader
    h.posted["claude-infra"] = cg.iso(h.moment)
    for _ in range(4):
        h.tick("infra-muse")
        h.advance(5)
    assert h.fake.typed("infra-muse") == []
    assert h.state["infra-muse"]["phase"] == "watch"
    assert not respawns(h)


# The table of the auto mode trial, which the watch above makes safe (#3456 AC-07).
CLASSIFIER = {"source": "config", "reasonType": "classifier"}


def _judged_call(minute: int, number: int, command: str, decision: dict, **extra: object) -> list[dict]:
    stamp = f"2026-12-28T10:{minute:02d}:00.000Z"
    use = {"type": "tool_use", "id": f"t{number}", "name": "Bash", "input": {"command": command}}
    result = {"type": "tool_result", "tool_use_id": f"t{number}", "content": "x"}
    return [
        {"type": "assistant", "timestamp": stamp, "message": {"content": [use]}},
        {"type": "user", "timestamp": stamp, "message": {"content": [result]}, "permissionDecision": decision, **extra},
    ]


def _write_transcript(path: Path, lane: str, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    start = {"type": "user", "timestamp": "2026-12-28T10:00:00.000Z",
             "message": {"content": f"The launcher already claimed the {lane} lease; go"}}
    path.write_text("".join(json.dumps(r) + "\n" for r in [start, *records]) + '{"cut', encoding="utf-8")


def test_the_table_separates_blocks_from_failed_checks_hooks_and_other_lanes(tmp_path: Path, capsys) -> None:
    """A miscount would keep or drop auto mode on wrong numbers."""
    accept, reject = {**CLASSIFIER, "decision": "accept"}, {**CLASSIFIER, "decision": "reject"}
    hook = {"decision": "reject", "source": "hook", "reasonType": "hook"}
    blocked = {**reject, "classifierCategory": "git_destructive"}
    push = _judged_call(2, 2, "git push --force", blocked, toolDenialKind="automode-blocked")
    push[1]["message"]["content"].append({"type": "text", "text": "a hook's note beside the result"})
    _write_transcript(tmp_path / "p" / "a.jsonl", "kube-dojo", [
        *_judged_call(1, 1, "make x", accept),
        *push,
        *_judged_call(3, 3, "make y", reject, toolDenialKind="other"),
        *_judged_call(4, 4, "gh pr merge 1 --admin", hook, toolDenialKind="permission-rule"),
        *_judged_call(34, 5, "ls", {"decision": "accept", "source": "config", "reasonType": "mode"}),
    ])
    _write_transcript(tmp_path / "p" / "a" / "subagents" / "s.jsonl", "none", _judged_call(5, 6, "make z", accept))
    quote = {"type": "tool_result", "tool_use_id": "t7", "content": "The launcher already claimed the kube-dojo lease"}
    _write_transcript(tmp_path / "p" / "b.jsonl", "practice", [
        {"type": "user", "timestamp": "2026-12-28T10:01:00.000Z", "message": {"content": [quote]}},
    ])
    args = ["--projects", str(tmp_path), "--lane", "kube-dojo", "--lane", "practice", "--wrong", "1",
            "--landed", "7", "--since", "2026-12-28", "--until", "2026-12-29"]

    assert auto_mode_report.main(args) == 0
    out = capsys.readouterr().out
    assert "| kube-dojo | 1 | 4 | 1 | 1 | 1 | 1 | 30 | 7 |" in out
    assert "| practice | 1 | 0 | 0 | 0 | 0 | 0 | 0 | not given |" in out
    assert "[git_destructive] Bash: git push --force" in out
    assert "By rule: git_destructive 1" in out

    assert auto_mode_report.main([*args[:-3], "2027-01-01", "--until", "2027-01-02"]) == 1  # an empty week is no result


def test_a_pause_over_the_edge_of_the_week_counts_only_inside_it(tmp_path: Path) -> None:
    """Whole or dropped edge pauses would make a lane look stiller or busier than it was."""
    _write_transcript(tmp_path / "p" / "a.jsonl", "kube-dojo", [
        {"type": "assistant", "timestamp": f"2026-12-28T{clock}:00.000Z", "message": {}} for clock in ("10:40", "11:20")
    ])
    since, until = (dt.datetime(2026, 12, 28, 10, 20, tzinfo=dt.UTC), dt.datetime(2026, 12, 28, 11, 0, tzinfo=dt.UTC))
    row = auto_mode_report.count(auto_mode_report.lane_sessions(tmp_path, "kube-dojo"), since, until)
    assert (row.sessions, row.still_seconds) == (1, 40 * 60)


# ---- labelled Claude top border (#4063) --------------------------------------------
def _real_cto_window(
    *,
    top: str | None = None,
    prompt: str | tuple[str, ...] = "\u276f\xa0",
    bottom: str = "\u2500" * 206,
    before: tuple[str, ...] = (),
    footer: str = "  \u23f5\u23f5 bypass permissions on (shift+tab to cycle) \u00b7 \u2190 1 agent" + " " * 22,
    after: tuple[str, ...] = (),
) -> str:
    """Exact 206-column Claude Code CTO capture shape (invented status numbers)."""
    top_line = "\u2500" * 200 + " cto \u2500" if top is None else top
    prompt_lines = prompt if isinstance(prompt, tuple) else (prompt,)
    lines = [
        "\u25cf Done with the step.",
        "",
        *before,
        top_line,
        *prompt_lines,
        bottom,
        "  [Opus 5.6] [acct: A] [7d: 88% left] [ctx: 12K/1000K (1%)] workspace [steps: 42] [compacts: 0]",
        footer,
        *after,
    ]
    return "\n".join(lines)


def test_claude_wake_idle_layout_accepts_real_labelled_top_border_and_rejects_unsafe_variants() -> None:
    """Defect class (AC-01): session label in top border makes an idle CTO look busy forever, or loose matching wakes a busy/draft/malformed pane."""
    # 1. Exact real IDLE captures (plain idle and idle with a background wait running) plus wide/combining terminal widths.
    idle_plain = _real_cto_window()
    idle_bg_wait = _real_cto_window(
        prompt="\u276f\xa0" + " " * 17,
        footer="  \u23f5\u23f5 bypass permissions on \u00b7 1 shell \u00b7 \u2190 1 agent \u00b7 \u2193 to manage" + " " * 19,
    )
    narrow_labelled = _real_cto_window(top="\u2500" * 67 + " my-session \u2500", bottom="\u2500" * 80)
    heavy_labelled = _real_cto_window(top="\u2501" * 34 + " ops \u2501", bottom="\u2501" * 40)
    cyrillic_labelled = _real_cto_window(top="\u2500" * 198 + " \u0441\u0435\u0441\u0456\u044f \u2500")
    wide_matching = _real_cto_window(top="\u2500" * 201 + " \u754c \u2500")  # 201 + 1 + 2 + 1 + 1 = 206 cells (205 code points)
    combining_matching = _real_cto_window(top="\u2500" * 202 + " e\u0301 \u2500")  # 202 + 1 + 1 + 1 + 1 = 206 cells (207 code points)
    for text in (
        idle_plain,
        idle_bg_wait,
        narrow_labelled,
        heavy_labelled,
        cyrillic_labelled,
        wide_matching,
        combining_matching,
    ):
        assert cg.Guard._claude_wake_idle_layout(text) == "bordered"

    # 2. Exact real RUNNING capture (same labelled top border and prompt row, with spinner + esc to interrupt).
    running = _real_cto_window(
        before=("\u2722 Thinking\u2026 (12s \u00b7 \u2193 1.2k tokens)",),
        prompt="\u276f\xa0" + " " * 17,
        footer="  \u23f5\u23f5 bypass permissions on \u00b7 1 shell \u00b7 esc to interrupt \u00b7 \u2190 1 agent \u00b7 \u2193 to manage",
    )
    assert cg.Guard._claude_wake_idle_layout(running) is None

    # 3. Every unsafe variant (including wide/combining width mismatches and indeterminate characters) stays strictly non-idle.
    unsafe_cases = [
        _real_cto_window(prompt="\u276f hello"),  # words in box
        _real_cto_window(prompt="\u276f\xa0draft"),  # words after NBSP
        _real_cto_window(prompt=("\u276f\xa0", "second line")),  # multiline draft
        _real_cto_window(before=("  \u00b7 Working\u2026 (esc to interrupt)",)),  # running turn
        _real_cto_window(after=BLOCKED_QUESTION),  # open question dialog
        _real_cto_window(after=("1. Exit and stop tasks", "2. Move to background and exit")),  # exit dialog
        _real_cto_window(top="\u2500" * 199 + " cto \u2500"),  # shorter width (205 vs 206)
        _real_cto_window(top="\u2500" * 201 + " cto \u2500"),  # longer width (207 vs 206)
        _real_cto_window(top="\u2500" * 202 + " \u754c \u2500"),  # wide char makes 207 cells despite 206 code points
        _real_cto_window(top="\u2500" * 201 + " e\u0301 \u2500"),  # combining mark makes 205 cells despite 206 code points
        _real_cto_window(top="\u2500" * 200 + " a\uffa0b \u2500"),  # U+FFA0 halfwidth Hangul filler is indeterminate width
        _real_cto_window(top="\u2500" * 202 + " \u2605 \u2500"),  # ambiguous-width non-letter fails closed
        _real_cto_window(top="\u2500" * 201 + " a\ufe0f \u2500"),  # variation selector fails closed
        _real_cto_window(top="\u2500" * 200 + " a\u200db \u2500"),  # ZWJ fails closed
        _real_cto_window(top="\u2500" * 202 + " \u0301a \u2500"),  # leading combining mark fails closed
        _real_cto_window(top="\u2501" * 200 + " cto \u2501"),  # mismatched rule char (━ vs ─)
        _real_cto_window(top="\u2500" * 100 + " a " + "\u2500" * 97 + " b \u2500"),  # two labels same line
        _real_cto_window(bottom="\u2500" * 200 + " cto \u2500"),  # two labels (both borders labelled)
        _real_cto_window(top="\u2500" * 206, bottom="\u2500" * 200 + " cto \u2500"),  # bottom labelled only
        _real_cto_window(top="\u2500" * 139 + " " + "x" * 65 + " \u2500"),  # label longer than 64 chars
        _real_cto_window(top="\u2500" * 137 + " " + "\u754c" * 33 + " \u2500"),  # label wider than 64 cells
        _real_cto_window(top="\u2500" * 198 + " a  b \u2500"),  # double space inside label
        _real_cto_window(before=("\u2500" * 200 + " cto \u2500", "\u276f\xa0", "\u2500" * 206)),  # two stacked boxes
        _real_cto_window(before=("\u2500" * 206, "\u276f draft start")),  # labelled border inside plain draft
        _real_cto_window(before=("\u2500" * 200 + " cto \u2500", "\u276f draft start"), top="\u2500" * 206),  # border in labelled draft
        _real_cto_window(before=("\u2500" * 200 + " cto \u2500", "\u276f draft start")),  # labelled draft + labelled box
        _real_cto_window(top="\u2500" * 206, prompt=("\u276f draft start", "\u2500" * 200 + " cto \u2500")),  # border inside draft
        _real_cto_window(before=("\u2500" * 200 + " cto \u2500",), top="  plain text"),  # labelled border not directly above prompt
        _real_cto_window(after=("l1", "l2", "l3", "l4", "l5")),  # bottom border scrolled too far up
        "\u2500" * 30 + " cto \u2500\n>\n  ctx: 200K/1000K (20%)",  # labelled border above unbordered prompt
    ]
    for case in unsafe_cases:
        assert cg.Guard._claude_wake_idle_layout(case) is None, case


def test_claude_wake_draft_matches_labelled_top_border_nbsp_and_rejects_unbordered_labelled_borders() -> None:
    """Defect class (AC-01): Enter is withheld after typing into a labelled NBSP box, wide/combining borders mismatch, or unbordered draft check misses a labelled border."""
    expected = cg.Guard._inbox_wake_line(4, "2026-12-30T04:05:00Z")
    split = expected.index("Fleet Comms")
    single_nbsp = _real_cto_window(prompt=f"\u276f\xa0{expected}")
    single_space = _real_cto_window(prompt=f"\u276f {expected}")
    wrapped_nbsp = _real_cto_window(prompt=(f"\u276f\xa0{expected[:split].rstrip()}", f"  {expected[split:]}"))
    wide_nbsp = _real_cto_window(top="\u2500" * 201 + " \u754c \u2500", prompt=f"\u276f\xa0{expected}")
    combining_nbsp = _real_cto_window(top="\u2500" * 202 + " e\u0301 \u2500", prompt=f"\u276f\xa0{expected}")
    for text in (single_nbsp, single_space, wrapped_nbsp, wide_nbsp, combining_nbsp):
        assert cg.Guard._claude_wake_draft_matches(text, expected, layout="bordered") is True

    # Extra space, extra words, mismatched cell width, labelled bottom border, or earlier labelled box must fail closed.
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(prompt=f"\u276f\xa0 {expected}"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(prompt=f"\u276f\xa0{expected} extra"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(top="\u2500" * 199 + " cto \u2500", prompt=f"\u276f\xa0{expected}"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(top="\u2500" * 202 + " \u754c \u2500", prompt=f"\u276f\xa0{expected}"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(top="\u2500" * 201 + " e\u0301 \u2500", prompt=f"\u276f\xa0{expected}"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(top="\u2500" * 200 + " a\uffa0b \u2500", prompt=f"\u276f\xa0{expected}"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(bottom="\u2500" * 200 + " cto \u2500", prompt=f"\u276f\xa0{expected}"), expected, layout="bordered") is False
    assert cg.Guard._claude_wake_draft_matches(_real_cto_window(before=("\u2500" * 200 + " cto \u2500", "\u276f prior"), prompt=f"\u276f\xa0{expected}"), expected, layout="bordered") is False

    # Place 3 (unbordered branch): a labelled border above or below an unbordered prompt must fail closed.
    above_labelled = f"{'─' * 34} cto ─\n> {expected}\n  ctx: 200K/1000K (20%)"
    below_labelled = f"> {expected}\n{'─' * 34} cto ─\n  ctx: 200K/1000K (20%)"
    assert cg.Guard._claude_wake_draft_matches(above_labelled, expected, layout="unbordered") is False
    assert cg.Guard._claude_wake_draft_matches(below_labelled, expected, layout="unbordered") is False


FAKE_LABELLED_CLAUDE = r"""#!/bin/bash
top=$(printf '%0.s─' $(seq 1 200))" cto ─"
bot=$(printf '%0.s─' $(seq 1 206))
if [ -f busy ]; then
    printf '\033[1;1H✢ Thinking… (12s · ↓ 1.2k tokens)\033[K\n%s\033[K\n❯\xc2\xa0                 \033[K\n%s\033[K\n  [Opus 5.6] [ctx: 250K/1000K (25%%)]\033[K\n  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ← 1 agent · ↓ to manage\033[K' "$top" "$bot"
    while [ -f busy ]; do
        sleep 0.05
    done
fi
while :; do
    printf '\033[1;1H%s\033[K\n❯\xc2\xa0\033[K\n%s\033[K\n  [Opus 5.6] [ctx: 250K/1000K (25%%)]\033[K\n  ⏵⏵ bypass permissions on · 1 shell · ← 1 agent · ↓ to manage                   \033[K\n\033[K\033[2;3H' "$top" "$bot"
    IFS= read -r line || exit 0
    printf '%s\n' "$line" >> received
done
"""


def test_wake_reaches_session_named_bordered_claude_once_and_never_when_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-02): a session-named bordered Claude pane is not woken once when idle, or is woken while busy."""
    monkeypatch.delenv("TMUX", raising=False)
    claude = tmp_path / "claude"
    claude.write_text(FAKE_LABELLED_CLAUDE, encoding="utf-8")
    claude.chmod(0o700)
    busy_flag = tmp_path / "busy"
    busy_flag.write_text("1", encoding="utf-8")
    received = tmp_path / "received"

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            argv = ["tmux", "-S", "socket", "-f", "/dev/null", *argv[1:]]
        return subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=10, check=False)

    h = Harness(tmp_path)
    h.guard.registry = load_registry()
    h.guard.tmux = cg.Tmux(run=run, clock=h.guard.tmux.clock)
    try:
        started = run([
            "tmux", "new-session", "-d", "-s", "cto", "-x", "220", "-y", "30",
            "env", "-i", "PATH=/usr/bin:/bin", "LC_ALL=C.UTF-8", "LU_CTO_INVOCATION=drill",
            "bash", "--noprofile", "--norc", "-c", "./claude; :", "cto", "package", "claude", "a",
        ])
        assert started.returncode == 0, started.stderr
        for _ in range(100):
            if "esc to interrupt" in run(["tmux", "capture-pane", "-p", "-t", "=cto:"]).stdout:
                break
            cg.time.sleep(0.05)

        # Busy with 4 waiting messages: never woken across multiple ticks.
        h.unread = 4
        for _ in range(3):
            h.tick("cto")
            h.advance(5)
        assert not received.exists()
        assert h.state["cto"]["inbox_wake"]["wake_count"] == 0

        # Switch to idle with the same session-named top border: woken once on tick 2, held by cooldown on tick 3.
        busy_flag.unlink()
        for _ in range(100):
            cap = run(["tmux", "capture-pane", "-p", "-t", "=cto:"]).stdout
            if "↓ to manage" in cap and "esc to interrupt" not in cap and "Thinking…" not in cap:
                break
            cg.time.sleep(0.05)
        h.tick("cto")  # tick 1 idle
        assert not received.exists()
        h.advance(5)
        h.tick("cto")  # tick 2 idle -> wakes once
        for _ in range(100):
            if received.exists() and received.read_text(encoding="utf-8").endswith("\n"):
                break
            cg.time.sleep(0.05)
        h.advance(5)
        h.tick("cto")  # tick 3 inside 15m cooldown -> no second wake
        assert received.exists(), (h.logs, h.state, run(["tmux", "capture-pane", "-p", "-t", "=cto:"]).stdout)
        lines = received.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1 and lines[0].startswith("INBOX WAKE (") and "4 unread" in lines[0], (lines, h.logs)
        assert h.state["cto"]["inbox_wake"]["wake_count"] == 1
    finally:
        run(["tmux", "kill-server"])


def _bind_claude_transcript(
    h: Harness, session: str, path: Path, rows: list[dict], *, trailing_nl: bool = True, append: bool = False
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(row) + "\n" for row in rows)
    if not trailing_nl and body.endswith("\n"):
        body = body[:-1]
    if append and path.exists():
        with path.open("a", encoding="utf-8") as handle:
            handle.write(body)
    else:
        path.write_text(body, encoding="utf-8")
    pid = h.pane(session).agent_pid
    environ = h.proc_root / pid / "environ"
    environ.parent.mkdir(parents=True, exist_ok=True)
    environ.write_bytes(f"LEARN_UKRAINIAN_TRANSCRIPT_PATH={path}\x00".encode())
    return path


def test_unreadable_window_crooked_borders_emails_owner_once_for_idle_cto_after_15_minutes(tmp_path: Path) -> None:
    """Defect class (AC-01): an empty box with crooked borders is misread as a draft, stays silent, or spams owner email."""
    from lu_machinery.fleet_comms.notify import _clean_email

    crooked_variants = (
        _real_cto_window(top="\u2500" * 199 + " cto \u2500"),  # mismatched top width (205 vs 206)
        _real_cto_window(top="\u2501" * 200 + " cto \u2501"),  # mismatched rule char (━ vs ─)
        _real_cto_window(bottom="\u2500" * 200 + " cto \u2500"),  # labelled bottom border
        _real_cto_window(top="\u2500" * 100 + " a " + "\u2500" * 97 + " b \u2500"),  # two labels on top
        _real_cto_window(prompt=("\u276f\xa0", "   ")),  # empty box with extra blank line
        _real_cto_window(
            before=("\u2500" * 206, "\u276f old prompt", "\u2500" * 206, "\u25cf Done."),
            top="\u2500" * 199 + " cto \u2500",
        ),  # older valid box in scrollback above crooked empty box
        _real_cto_window(
            before=("\u2500" * 206, "\u276f old prompt", "\u2500" * 206, "\u25cf Done."),
            top="\u2500" * 206,
            prompt="\u25b6 ",
        ),  # older valid box in scrollback above current box with new prompt glyph
        _real_cto_window(
            before=("\u25cf Checked `esc to interrupt` and `Working\u2026 (12s)` in the guard.",),
        ),  # completed reply quoting busy indicator above empty box blocks wake and must alert
        "\n".join([
            "\u256d" + "\u2500" * 30 + " cto \u256e",
            "\u276f\xa0",
            "\u2570" + "\u2500" * 35 + "\u256f",
            "  [Opus 5.6] [ctx: 12K/1000K (1%)]",
        ]),  # rounded borders around empty ❯ prompt
        "\n".join([
            "\u256d" + "\u2500" * 30 + " cto \u256e",
            "\u2502 \u25b6                           \u2502",
            "\u2570" + "\u2500" * 35 + "\u256f",
            "  [Opus 5.6] [ctx: 12K/1000K (1%)]",
        ]),  # completely redesigned prompt glyph
    )
    for pane_text in crooked_variants:
        assert cg.Guard._claude_window_unreadable(pane_text) is True, pane_text

    crooked_ui = crooked_variants[0]
    h = Harness(tmp_path, cto=Pane(text=crooked_ui, agent="claude"))
    h.guard.registry = load_registry()
    h.unread = 4
    emails: list[tuple[str, str, str]] = []
    h.guard.owner_alert = lambda subject, body, key: (emails.append((subject, body, key)), "sent")[1]
    transcript = _bind_claude_transcript(
        h,
        "cto",
        tmp_path / "cto.jsonl",
        [
            {"type": "user", "message": {"role": "user", "content": "check mail"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}},
            {"type": "system", "subtype": "turn_duration", "durationMs": 3200},
            {"type": "custom-title", "customTitle": "cto"},
        ],
    )

    # 0m, 5m, 10m: waiting, no report yet.
    for _ in range(3):
        h.tick("cto")
        assert emails == []
        h.advance(5)

    # 15m: reported once via owner email, never via Fleet Comms to the deaf CTO.
    h.tick("cto")
    assert len(emails) == 1
    assert h.sent == []
    assert set(h.state["cto"]) <= {"inbox_wake"}
    subject, body, _key = emails[0]
    assert "write one line in the CTO's window" in body
    assert _clean_email(subject, body) is True

    # 20m, 25m, ..., 60m (including trailing metadata appended later): no second report for this turn.
    _bind_claude_transcript(h, "cto", transcript, [{"type": "file-history-snapshot", "snapshot": {}}], append=True)
    for minute in range(20, 65, 5):
        h.advance(5)
        h.tick("cto")
        assert len(emails) == 1, f"unexpected repeat at {minute}m"

    # Unconfirmed SMTP DATA counts as already reported so no duplicate mail follows.
    unconfirmed_calls = 0

    def unconfirmed(subject: str, body: str, key: str) -> str:
        nonlocal unconfirmed_calls
        unconfirmed_calls += 1
        return "unconfirmed"

    h.guard.owner_alert = unconfirmed
    _bind_claude_transcript(
        h,
        "cto",
        transcript,
        [
            {"type": "user", "message": {"role": "user", "content": "next turn"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}},
        ],
        append=True,
    )
    for _ in range(6):
        h.advance(5)
        h.tick("cto")
    assert unconfirmed_calls == 1


def test_unreadable_window_unknown_reading_keeps_case_and_new_finished_turn_starts_new_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-02): a failed transcript/unread reading ends or starts a case, or a turn finished between ticks is missed."""
    crooked_ui = _real_cto_window(top="\u2500" * 199 + " cto \u2500")
    h = Harness(tmp_path, cto=Pane(text=crooked_ui, agent="claude"))
    h.guard.registry = load_registry()
    h.unread = 4
    emails: list[tuple[str, str, str]] = []
    h.guard.owner_alert = lambda subject, body, key: (emails.append((subject, body, key)), "sent")[1]

    # 1. Unknown reading never starts a case (missing transcript, then mid-write truncated transcript).
    for _ in range(4):
        h.tick("cto")
        h.advance(5)
    assert emails == []
    assert "unreadable_window" not in h.state["cto"]["inbox_wake"]

    transcript = _bind_claude_transcript(
        h,
        "cto",
        tmp_path / "cto.jsonl",
        [{"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}}],
        trailing_nl=False,
    )
    for _ in range(4):
        h.tick("cto")
        h.advance(5)
    assert emails == []
    assert "unreadable_window" not in h.state["cto"]["inbox_wake"]

    # 2. Case starts on Turn 1; one failed reading mid-wait neither ends nor delays the case.
    turn_1 = [
        {"type": "user", "message": {"role": "user", "content": "turn 1"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}},
        {"type": "system", "subtype": "turn_duration", "durationMs": 2000},
    ]
    _bind_claude_transcript(h, "cto", transcript, turn_1)
    h.tick("cto")  # t=0m: starts Turn 1 case
    assert emails == []
    h.advance(5)

    real_open = cg.os.open
    fail_once = {"fail": True}

    def flaky_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if fail_once["fail"] and Path(str(path)) == transcript:
            fail_once["fail"] = False
            raise OSError("transient read error")
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cg.os, "open", flaky_open)
    h.tick("cto")  # t=5m: transcript read fails once -> unknown, keeps case
    assert emails == []
    assert "unreadable_window" in h.state["cto"]["inbox_wake"]
    # Failed tmux has-session and unreadable pause check mid-wait also preserve the pending timer.
    h.fake.override["has-session"] = subprocess.CompletedProcess([], 1, "", "error connecting to /tmp/tmux (Connection refused)\n")
    h.advance(5)
    h.tick("cto")  # t=10m: failed session check -> unknown, keeps pending timer
    del h.fake.override["has-session"]
    assert emails == []
    assert "unreadable_window" in h.state["cto"]["inbox_wake"]
    paused_once = {"flag": True}
    h.guard.wake_paused = lambda: (paused_once.pop("flag", False))
    h.tick("cto")  # t=10m: unreadable pause check -> does not erase pending timer
    assert emails == []
    assert "unreadable_window" in h.state["cto"]["inbox_wake"]
    h.advance(5)
    h.tick("cto")  # t=15m: reports Turn 1 once without delay
    assert len(emails) == 1

    # 3. Failed transcript reading and unknown unread count AFTER report never end the case or bring a second mail.
    fail_once["fail"] = True
    h.advance(5)
    h.tick("cto")  # t=20m: transcript read fails once -> case stays alerted
    h.unread = None
    h.advance(5)
    h.tick("cto")  # t=25m: unread unknown -> case stays alerted
    h.unread = 4
    for _ in range(5):  # t=30m..50m (well past another 15m): still Turn 1 -> no second email
        h.advance(5)
        h.tick("cto")
    assert len(emails) == 1

    # 4. A new turn starts AND finishes completely between two ticks (same pane, same agent, same unread > 0):
    #    starts a brand new case and reports once after 15 minutes of new waiting.
    _bind_claude_transcript(h, "cto", transcript, turn_1, append=True)  # identical JSON at a new file offset
    h.advance(5)
    h.tick("cto")  # new 0m
    assert len(emails) == 1
    h.advance(5)
    h.tick("cto")  # new 5m
    h.advance(5)
    h.tick("cto")  # new 10m
    assert len(emails) == 1
    h.advance(5)
    h.tick("cto")  # new 15m -> second report for the new finished turn
    assert len(emails) == 2
    for _ in range(4):  # new 20m..35m -> no third report
        h.advance(5)
        h.tick("cto")
    assert len(emails) == 2


def test_unreadable_window_never_alerts_for_words_in_box_running_turn_or_readable_window(tmp_path: Path) -> None:
    """Defect class (AC-03): unreadable-window alarm fires for words in the box, a running turn, a readable window, or paused/empty mail."""
    crooked_ui = _real_cto_window(top="\u2500" * 199 + " cto \u2500")
    idle_rows = [
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}},
    ]
    plain_rule = "\u2500" * 40

    # 1. Words in the box, running turn in pane, readable window, or open dialog never alert.
    for name, pane_text in (
        ("labelled-idle", _real_cto_window()),
        ("plain-idle", f"{plain_rule}\n\u276f\xa0\n{plain_rule}\n  ctx: 200K/1000K (20%)"),
        ("unbordered-idle", ">\n  ctx: 200K/1000K (20%)"),
        ("draft-in-labelled-box", _real_cto_window(prompt="\u276f operator words")),
        ("draft-in-plain-box", f"{plain_rule}\n\u276f operator words\n{plain_rule}\n  ctx: 200K/1000K (20%)"),
        ("draft-in-mismatched-width-box", _real_cto_window(top="\u2500" * 199 + " cto \u2500", prompt="\u276f operator words")),
        ("draft-in-mismatched-char-box", _real_cto_window(top="\u2501" * 200 + " cto \u2501", prompt="\u276f operator words")),
        ("draft-in-rounded-box", "\u256d" + "\u2500" * 30 + " cto \u256e\n\u276f operator words\n\u2570" + "\u2500" * 35 + "\u256f\n  [Opus 5.6] [ctx: 12K/1000K (1%)]"),
        ("multiline-draft-in-mismatched-box", _real_cto_window(top="\u2500" * 199 + " cto \u2500", prompt=("\u276f\xa0", "  second line"))),
        ("multiline-bordered-draft", _real_cto_window(prompt=("\u276f\xa0", "  second line of draft"))),
        ("unbordered-draft", "> operator words\n  ctx: 200K/1000K (20%)"),
        ("unbordered-multiline-draft", ">\n  second line of draft\n  ctx: 200K/1000K (20%)"),
        ("running-turn", _real_cto_window(before=("\u2722 Working\u2026 (12s)",), footer="  esc to interrupt")),
        ("open-question", "\n".join(["output", *BLOCKED_QUESTION])),
        ("exit-dialog", _real_cto_window(after=("1. Exit and stop tasks", "2. Move to background and exit"))),
    ):
        sub = tmp_path / name
        sub.mkdir()
        h = Harness(sub, cto=Pane(text=pane_text, agent="claude"))
        h.guard.registry = load_registry()
        h.unread = 4
        emails: list[tuple[str, str, str]] = []
        h.guard.owner_alert = lambda s, b, k, _e=emails: (_e.append((s, b, k)), "sent")[1]
        _bind_claude_transcript(h, "cto", sub / "t.jsonl", idle_rows)
        for _ in range(6):
            h.tick("cto")
            h.advance(5)
        assert emails == [], name

    # 2. Crooked borders with active or unclear transcripts (user, tool_use, streaming null, progress, mid-write, missing) never alert.
    for name, rows, trailing_nl in (
        ("user-turn", [{"type": "user", "message": {"role": "user", "content": "hi"}}], True),
        ("tool-use", [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1"}], "stop_reason": "tool_use"}}], True),
        ("streaming-null", [{"type": "assistant", "message": {"content": [{"type": "text", "text": "..."}], "stop_reason": None}}], True),
        ("progress", [{"type": "progress", "data": {"type": "hook_progress"}}], True),
        ("mid-write", idle_rows, False),
        ("missing", None, True),
    ):
        sub = tmp_path / f"rec-{name}"
        sub.mkdir()
        h = Harness(sub, cto=Pane(text=crooked_ui, agent="claude"))
        h.guard.registry = load_registry()
        h.unread = 4
        emails = []
        h.guard.owner_alert = lambda s, b, k, _e=emails: (_e.append((s, b, k)), "sent")[1]
        if rows is not None:
            _bind_claude_transcript(h, "cto", sub / "t.jsonl", rows, trailing_nl=trailing_nl)
        for _ in range(6):
            h.tick("cto")
            h.advance(5)
        assert emails == [], name

    # 3. Crooked borders with no waiting mail or paused cto lane never alert.
    for name, unread, paused in (("no-mail", 0, False), ("paused", 4, True)):
        sub = tmp_path / f"gate-{name}"
        sub.mkdir()
        h = Harness(sub, cto=Pane(text=crooked_ui, agent="claude"))
        h.guard.registry = load_registry()
        h.unread = unread
        h.guard.wake_paused = lambda _p=paused: _p
        emails = []
        h.guard.owner_alert = lambda s, b, k, _e=emails: (_e.append((s, b, k)), "sent")[1]
        _bind_claude_transcript(h, "cto", sub / "t.jsonl", idle_rows)
        for _ in range(6):
            h.tick("cto")
            h.advance(5)
        assert emails == [], name


def test_unreadable_window_alerts_claude_cto_once_for_non_lead_claude_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a non-lead Claude lane with crooked borders sends owner email instead of CTO-ALERT, spams, or misses a new turn."""
    crooked_ui = _real_cto_window(top="\u2500" * 199 + " infra \u2500")
    h = Harness(tmp_path, **{"infra-muse": Pane(text=crooked_ui, agent="claude")})
    h.unread = 2
    emails: list[tuple[str, str, str]] = []
    h.guard.owner_alert = lambda s, b, k: (emails.append((s, b, k)), "sent")[1]
    transcript = _bind_claude_transcript(
        h,
        "infra-muse",
        tmp_path / "infra.jsonl",
        [{"type": "system", "subtype": "turn_duration", "durationMs": 900}],
    )
    for _ in range(3):
        h.tick("infra-muse")
        assert cto_alerts(h) == []
        h.advance(5)
    h.tick("infra-muse")  # 15m -> one CTO-ALERT to claude-cto, zero owner emails
    alerts = cto_alerts(h)
    assert len(alerts) == 1 and "infra" in alerts[0] and "cannot read its tmux window" in alerts[0]
    assert emails == []
    assert "inbox_wake" not in h.state["infra-muse"]

    # Transient read error + ticks through 60m do not repeat for the same turn.
    real_open = cg.os.open
    fail_once = {"fail": True}

    def flaky_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if fail_once["fail"] and Path(str(path)) == transcript:
            fail_once["fail"] = False
            raise OSError("transient")
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cg.os, "open", flaky_open)
    for _ in range(9):  # 20m..60m
        h.advance(5)
        h.tick("infra-muse")
    assert len(cto_alerts(h)) == 1

    # A new finished turn starts a new case and alerts once more after 15m.
    _bind_claude_transcript(
        h,
        "infra-muse",
        transcript,
        [{"type": "system", "subtype": "turn_duration", "durationMs": 1200}],
        append=True,
    )
    for _ in range(4):
        h.advance(5)
        h.tick("infra-muse")
    assert len(cto_alerts(h)) == 2
    assert emails == []


def test_owner_email_sender_delegates_to_standalone_notifier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: owner_email_sender fails to use StandaloneEmailNotifier or retries an unconfirmed SMTP send."""
    from lu_machinery.fleet_comms import notify

    logs: list[str] = []
    sent_alerts: list[notify.RenderedExternalAlert] = []

    class FakeNotifier:
        configured = True
        receipt = notify.DeliveryReceipt(True, "owner-email", "owner", "email:test", None)

        def is_configured(self) -> bool:
            return self.configured

        def send(
            self, *, alert: notify.RenderedExternalAlert, case_ref: str, idempotency_key: str
        ) -> notify.DeliveryReceipt:
            assert case_ref.startswith("SIG-")
            assert idempotency_key == "key-1"
            sent_alerts.append(alert)
            return self.receipt

    monkeypatch.setattr(notify, "StandaloneEmailNotifier", FakeNotifier)
    sender = cg.owner_email_sender(logs.append)
    assert sender("Action required: CTO window cannot be read", "Please write one line in the CTO's window.", "key-1") == "sent"
    assert len(sent_alerts) == 1

    FakeNotifier.receipt = notify.DeliveryReceipt(False, "owner-email", "owner", None, "smtp_unconfirmed")
    assert sender("Action required: CTO window cannot be read", "Please write one line in the CTO's window.", "key-1") == "unconfirmed"

    FakeNotifier.configured = False
    assert sender("Action required: CTO window cannot be read", "Please write one line in the CTO's window.", "key-1") == "failed"


FAKE_CROOKED_CLAUDE = r"""#!/bin/bash
top=$(printf '%0.s─' $(seq 1 199))" cto ─"
bot=$(printf '%0.s─' $(seq 1 206))
printf '\033[1;1H%s\033[K\n❯\xc2\xa0\033[K\n%s\033[K\n  [Opus 5.6] [ctx: 250K/1000K (25%%)]\033[K\n  ⏵⏵ bypass permissions on · ← 1 agent · ↓ to manage\033[K\n\033[2;3H' "$top" "$bot"
while IFS= read -r line; do
    printf '%s\n' "$line" >> received
done
"""


def test_unreadable_window_reports_once_with_private_socket_fake_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-01/AC-02): real tmux capture of a crooked-border Claude pane with a real transcript fails to report once or misses a new turn."""
    monkeypatch.delenv("TMUX", raising=False)
    claude = tmp_path / "claude"
    claude.write_text(FAKE_CROOKED_CLAUDE, encoding="utf-8")
    claude.chmod(0o700)
    transcript = tmp_path / "cto.jsonl"
    transcript.write_text(
        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn"}}) + "\n",
        encoding="utf-8",
    )
    received = tmp_path / "received"

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "tmux":
            argv = ["tmux", "-S", "socket", "-f", "/dev/null", *argv[1:]]
        return subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=10, check=False)

    h = Harness(tmp_path)
    h.guard.registry = load_registry()
    h.guard.tmux = cg.Tmux(run=run, clock=h.guard.tmux.clock)
    emails: list[tuple[str, str, str]] = []
    h.guard.owner_alert = lambda subject, body, key: (emails.append((subject, body, key)), "sent")[1]
    h.unread = 4
    try:
        started = run([
            "tmux", "new-session", "-d", "-s", "cto", "-x", "220", "-y", "30",
            "env", "-i", "PATH=/usr/bin:/bin", "LC_ALL=C.UTF-8", "LU_CTO_INVOCATION=drill",
            f"LEARN_UKRAINIAN_TRANSCRIPT_PATH={transcript}",
            "bash", "--noprofile", "--norc", "-c", "./claude; :", "cto", "package", "claude", "a",
        ])
        assert started.returncode == 0, started.stderr
        for _ in range(100):
            if "↓ to manage" in run(["tmux", "capture-pane", "-p", "-t", "=cto:"]).stdout:
                break
            cg.time.sleep(0.05)

        for _ in range(3):  # 0m, 5m, 10m
            h.tick("cto")
            assert emails == []
            h.advance(5)
        h.tick("cto")  # 15m -> reported once, nothing typed
        assert len(emails) == 1
        assert not received.exists()
        assert "write one line in the CTO's window" in emails[0][1]

        for _ in range(3):  # 20m, 25m, 30m -> still 1 report
            h.advance(5)
            h.tick("cto")
        assert len(emails) == 1

        # New finished turn appended between ticks -> second report after 15m.
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "system", "subtype": "turn_duration", "durationMs": 500}) + "\n")
        for _ in range(4):
            h.advance(5)
            h.tick("cto")
        assert len(emails) == 2
        assert not received.exists()
    finally:
        run(["tmux", "kill-server"])
