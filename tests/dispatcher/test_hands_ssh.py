"""Step 0b C1: SSH hands for a peer server (card #2279). Each test names the defect class it fails for.

The SSH tests run an unprivileged ``sshd`` on loopback with throwaway keys made under ``tmp_path``; the key line is
the one ``hands_serve.authorized_key_line`` renders. The unit tests put fake ``systemd-run`` and ``systemctl`` first
on ``PATH``; the fakes run the unit's real ``ExecStartPre`` (gate) and ``ExecStopPost`` (seal) commands.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.dispatcher import hands_serve as hs
from lu_machinery.dispatcher import placement as pl
from lu_machinery.dispatcher.hands_ssh import HELLO_FIELDS, SshHands
from tests.wait_helpers import wait_until

TASK = "cto-test-run"
NONCE = "0123456789abcdef0123456789abcdef"
SERVER = "server2"
H = pl.run_hash(TASK, NONCE)
WHEEL = "ab" * 32
ORIGIN = "https://example.invalid/org/repo.git"
LOOPBACK = "127.0.0.1"


# ------------------------------------------------------------------------------------------- fake systemd

FAKE_SYSTEMD = """\
import json, os, pathlib, subprocess, sys, uuid

state = pathlib.Path(os.environ["FAKE_SYSTEMD_STATE"])
tool, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with open(state / "calls.jsonl", "a") as log:
    log.write(json.dumps([tool, *args]) + "\\n")
assert args[0] == "--user", args


def cgroup():
    for line in open("/proc/self/cgroup"):
        if line.startswith("0::/"):
            return pathlib.Path(os.environ["FAKE_CGROUP_ROOT"]) / line[4:].strip()


def unit_file(name):
    return state / "units" / (name + ".json")


def finish(name, env):
    # The main process is gone: systemd runs ExecStopPost, then the cgroup empties and --collect drops the unit.
    doc = json.loads(unit_file(name).read_text())
    subprocess.run(doc["props"]["ExecStopPost"].split(), env={**os.environ, "INVOCATION_ID": doc["invocation"], **env},
                   timeout=60)
    if doc["active"] == "active" and not (state / "hold-cgroup").exists():
        cgroup().rmdir()
    unit_file(name).unlink()


if tool == "systemd-run":
    split = args.index("--")
    options, main = args[1:split], args[split + 1:]
    unit = next(opt.split("=", 1)[1] for opt in options if opt.startswith("--unit="))
    props = dict(opt.split("=", 1)[1].split("=", 1) for opt in options if opt.startswith("--property="))
    doc = {"props": props, "main": main, "invocation": uuid.uuid4().hex, "active": "activating"}
    unit_file(unit).parent.mkdir(exist_ok=True)
    unit_file(unit).write_text(json.dumps(doc))
    env = {**os.environ, "INVOCATION_ID": doc["invocation"]}
    if subprocess.run(props["ExecStartPre"].split(), env=env, timeout=60).returncode != 0:
        finish(unit, {"SERVICE_RESULT": "exit-code"})  # the main process never started
        sys.exit(1)
    cgroup().mkdir(parents=True, exist_ok=True)
    unit_file(unit).write_text(json.dumps({**doc, "active": "active"}))
elif args[1] == "show":
    found = unit_file(args[-1]).exists()
    active = json.loads(unit_file(args[-1]).read_text())["active"] if found else "inactive"
    print("LoadState=" + ("loaded" if found else "not-found"))
    print("ActiveState=" + active)
elif args[1] == "stop":
    if not unit_file(args[2]).exists():
        sys.exit(5)
    finish(args[2], {"SERVICE_RESULT": "signal", "EXIT_CODE": "killed", "EXIT_STATUS": "TERM"})
elif args[1] == "x-main-exit":  # test-only: the provider's main process exits by itself
    finish(args[2], {"SERVICE_RESULT": "success", "EXIT_CODE": "exited", "EXIT_STATUS": args[3]})
else:
    sys.exit(f"fake systemd: unsupported {args}")
"""


class PeerHost:
    """One peer server under ``tmp_path``: settings, state root, a primary checkout, fake systemd on PATH."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        bin_dir, self.systemd = root / "bin", root / "systemd"
        self.cgroups = root / "cgroup"
        for directory in (bin_dir, self.systemd, self.cgroups):
            directory.mkdir(parents=True)
        for tool in ("systemd-run", "systemctl"):
            script = bin_dir / tool
            script.write_text(f"#!{sys.executable} -I\n{FAKE_SYSTEMD}", encoding="utf-8")
            script.chmod(0o700)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_SYSTEMD_STATE", str(self.systemd))
        monkeypatch.setenv("FAKE_CGROUP_ROOT", str(self.cgroups))
        self.primary = root / "primary"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.primary)]
        self.primary.mkdir()
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True, timeout=60)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True, timeout=60)
        subprocess.run([*git, "remote", "add", "origin", ORIGIN], check=True, timeout=60)
        self.head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                                   timeout=60).stdout.strip()
        state = root / "state"
        state.mkdir(mode=0o700)
        self.settings_path = root / "settings.json"
        self.settings_path.write_text(json.dumps({
            "server": SERVER, "state_root": str(state), "wheel_sha256": WHEEL,
            "repositories": {ORIGIN: str(self.primary)}, "cgroup_root": str(self.cgroups),
        }), encoding="utf-8")
        self.host = hs.Host(hs.ServeSettings.load(self.settings_path), self.settings_path)

    def call(self, verb: str, stdin: bytes = b"", **fields: Any) -> tuple[dict[str, Any], bytes]:
        out = io.BytesIO()
        hs.serve(self.host, json.dumps({"v": 1, "verb": verb, **fields}), io.BytesIO(stdin), out)
        line, _, data = out.getvalue().partition(b"\n")
        return json.loads(line), data

    def calls(self) -> list[list[str]]:
        path = self.systemd / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def launch(self, n: int, *, inputs: dict[str, bytes]) -> dict[str, Any]:
        """Prepare, upload ``inputs`` and start launch ``n`` with the digest main would send."""
        spec = {"branch": "review/x", "origin_url": ORIGIN, "head": self.head, "base": self.head}
        prepared, _ = self.call("prepare", h=H, task_id=TASK, nonce=NONCE, spec=spec)
        assert prepared["ok"], prepared
        pl.check_prepare(prepared["report"], spec)
        digests = {}
        for name, data in inputs.items():
            digests[name] = hashlib.sha256(data).hexdigest()
            put, _ = self.call("put", data, h=H, name=name, sha256=digests[name], total=len(data), offset=0,
                               length=len(data))
            assert put == {"ok": True, "committed": len(data)}
        digest = pl.launch_digest(TASK, NONCE, SERVER, n, hs.inputs_digest(digests))
        return self.call("start", h=H, n=n, launch_digest=digest)[0]

    def main_exits(self, n: int, status: int) -> None:
        subprocess.run([str(self.root / "bin" / "systemctl"), "--user", "x-main-exit", pl.unit_name(H, n),
                        str(status)], check=True, timeout=60)

    def seal_step(self, n: int, env: dict[str, str]) -> int:
        """Run the unit's seal command as systemd would, with ``env`` as the service manager's variables."""
        return subprocess.run([sys.executable, "-I", "-m", "lu_machinery.dispatcher.hands_serve", "--settings",
                               str(self.settings_path), "seal", H, str(n)], env={**os.environ, **env},
                              timeout=60).returncode


@pytest.fixture
def peer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PeerHost:
    return PeerHost(tmp_path / "peer", monkeypatch)


def test_unit_names_are_deterministic_and_stop_and_check_use_them(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: non-deterministic unit name (a unit main cannot address by name after a restart).

    Two independent peers start the same run's launch under one name, ``placement.unit_name(h, n)``; check and
    stop address it by that name only, with no process ID anywhere; a launch whose digest the gate cannot
    recompute is refused before its main process starts.
    """
    names = []
    for label in ("one", "two"):
        peer = PeerHost(tmp_path / label, monkeypatch)
        started = peer.launch(1, inputs={"spec": b"{}"})
        assert started["ok"] and len(started["invocation_id"]) == 32, started
        runs = [call for call in peer.calls() if call[0] == "systemd-run"]
        assert len(runs) == 1
        names.append(next(arg for arg in runs[0] if arg.startswith("--unit=")))
        launch = peer.call("check", h=H)[0]["launches"]["1"]
        assert launch == {"loaded": True, "cgroup_present": True, "gate": "passed", "seal_present": False}
        assert peer.call("stop", h=H, linger=False)[0] == {"ok": True}
        checked = peer.call("check", h=H)[0]
        assert checked["fence"] is True
        assert checked["launches"]["1"] == {"loaded": False, "cgroup_present": False, "gate": "passed",
                                            "seal_present": True}
        unit = pl.unit_name(H, 1)
        systemctl = [call for call in peer.calls() if call[0] == "systemctl"]
        assert ["systemctl", "--user", "stop", unit] in systemctl
        assert all(call[-1] == unit for call in systemctl), systemctl
        assert not any("pid" in arg.lower() or arg == "kill" for call in peer.calls() for arg in call)
        wrong = peer.call("start", h=H, n=2, launch_digest="0" * 64)[0]
        assert wrong == {"ok": False, "code": "fenced"}
    assert names == [f"--unit={pl.unit_name(H, 1)}"] * 2 == [f"--unit=lu-hand-r{H}-1"] * 2

    # A digest the gate cannot recompute (another server's) is refused before any main process starts.
    other = PeerHost(tmp_path / "three", monkeypatch)
    other.call("prepare", h=H, task_id=TASK, nonce=NONCE,
               spec={"branch": "review/x", "origin_url": ORIGIN, "head": other.head, "base": other.head})
    refused = other.call("start", h=H, n=1, launch_digest=pl.launch_digest(TASK, NONCE, "server3", 1,
                                                                            hs.inputs_digest({})))[0]
    assert refused == {"ok": False, "code": "gate_refused"}
    assert other.call("check", h=H)[0]["launches"]["1"]["gate"] == "refused"


def test_no_seal_before_the_main_process_exits(peer: PeerHost) -> None:
    """Defect class: seal before main process exit (main would import files the provider is still writing).

    The seal is registered only as ``ExecStopPost``; run while the main process lives (systemd's variables do
    not prove its exit), it writes nothing, and ``get`` refuses the launch until the unit is quiet.
    """
    assert peer.launch(1, inputs={"spec": b"{}"})["ok"]
    run = next(call for call in peer.calls() if call[0] == "systemd-run")
    props = {arg.split("=", 2)[1]: arg.split("=", 2)[2] for arg in run if arg.startswith("--property=Exec")}
    assert set(props) == {"ExecStartPre", "ExecStopPost"} and props["ExecStopPost"].endswith(f" seal {H} 1")
    invocation = peer.call("check", h=H)[0]
    assert invocation["launches"]["1"]["seal_present"] is False
    gate = json.loads((peer.host.launch_dir(H, 1) / "gate.json").read_text())
    out = peer.host.launch_dir(H, 1) / "out"
    (out / "stdout").write_bytes(b"partial")

    # ExecStop-style variables while the main process runs: no EXIT_CODE, so nothing proves the exit.
    assert peer.seal_step(1, {"INVOCATION_ID": gate["invocation_id"], "SERVICE_RESULT": "success"}) == 1
    assert peer.seal_step(1, {"INVOCATION_ID": gate["invocation_id"]}) == 1
    assert peer.seal_step(1, {"INVOCATION_ID": gate["invocation_id"], "SERVICE_RESULT": "success",
                              "EXIT_CODE": "exited", "EXIT_STATUS": "0", "MAINPID": "4242"}) == 1
    assert not (peer.host.launch_dir(H, 1) / "seal").exists()
    assert peer.call("get", h=H, n=1, name="seal", offset=0, limit=1024)[0] == {"ok": False, "code": "not_collected"}

    (out / "stdout").write_bytes(b"done\n")
    peer.main_exits(1, 0)
    assert peer.call("check", h=H)[0]["launches"]["1"] == {"loaded": False, "cgroup_present": False,
                                                          "gate": "passed", "seal_present": True}
    header, data = peer.call("get", h=H, n=1, name="seal", offset=0, limit=1 << 20)
    seal = json.loads(data)
    assert header == {"ok": True, "len": len(data)}
    assert seal["invocation_id"] == gate["invocation_id"] and seal["exit_status"] == 0
    assert seal["files"] == {"stdout": {"size": 5, "sha256": hashlib.sha256(b"done\n").hexdigest()}}
    assert peer.call("get", h=H, n=1, name="stdout", offset=1, limit=2)[1] == b"on"


def test_release_refused_while_the_cgroup_exists(peer: PeerHost) -> None:
    """Defect class: release while the cgroup exists (a leftover process would outlive its run's records).

    The unit is collected but a process holds its cgroup: check is not quiet and release is refused with every
    record intact; once the cgroup is gone, release tombstones the run and nothing can start in it again.
    """
    assert peer.launch(1, inputs={})["ok"]
    (peer.systemd / "hold-cgroup").touch()
    assert peer.call("stop", h=H, linger=False)[0] == {"ok": True}
    launch = peer.call("check", h=H)[0]["launches"]["1"]
    assert launch["loaded"] is False and launch["cgroup_present"] is True
    assert peer.call("release", h=H)[0] == {"ok": False, "code": "not_collected"}
    listed = peer.call("list")[0]["runs"]
    assert listed[H] == {"task_id": TASK, "nonce": NONCE, "units": [1], "run_dir": True, "fence": True}

    gate = json.loads((peer.host.launch_dir(H, 1) / "gate.json").read_text())
    (peer.cgroups / gate["cgroup"].lstrip("/")).rmdir()
    assert peer.call("release", h=H)[0] == {"ok": True}
    assert peer.call("list")[0] == {"ok": True, "runs": {}}
    assert peer.call("check", h=H)[0] == {"ok": True, "fence": True, "launches": {}}
    assert peer.call("start", h=H, n=2, launch_digest="0" * 64)[0] == {"ok": False, "code": "released"}
    worktrees = subprocess.run(["git", "-C", str(peer.primary), "worktree", "list", "--porcelain"], check=True,
                               capture_output=True, text=True, timeout=60).stdout
    assert worktrees.count("worktree ") == 1


# ----------------------------------------------------------------------------------------------- real sshd


def _keygen(path: Path) -> str:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)], check=True, timeout=60)
    return path.with_suffix(".pub").read_text().strip()


class Sshd:
    def __init__(self, root: Path) -> None:
        sshd = shutil.which("sshd", path="/usr/sbin:/usr/bin")
        assert sshd, "openssh-server is required (card #2279, acceptance criterion 2)"
        root.mkdir(mode=0o700)
        self.root = root
        self.host_key = _keygen(root / "host_key")
        self.other_host_key = _keygen(root / "other_host_key")
        client_key = _keygen(root / "client_key")
        state = root / "state"
        state.mkdir(mode=0o700)
        settings = root / "settings.json"
        cgroups = root / "cgroup"
        (cgroups / f"user.slice/user-{os.getuid()}.slice").mkdir(parents=True)
        (cgroups / f"user.slice/user-{os.getuid()}.slice/memory.current").write_text("4096\n")
        settings.write_text(json.dumps({"server": SERVER, "state_root": str(state), "wheel_sha256": WHEEL,
                                        "cgroup_root": str(cgroups)}))
        line = hs.authorized_key_line(" ".join(client_key.split()[:2]), python=sys.executable,
                                      settings=str(settings), main_address=LOOPBACK)
        (root / "authorized_keys").write_text(line + "\n")
        self.log = root / "sshd.log"
        self.sshd = sshd
        for _attempt in range(3):
            if self._start():
                break
        else:
            raise AssertionError("no free loopback port for sshd after three attempts")

    def _start(self) -> bool:
        """Start sshd on a port the kernel just handed out; False when another process bound it first.

        Ready means sshd's own log says it listens on this port, so a stranger's listener is never mistaken for it.
        """
        with socket.socket() as probe:
            probe.bind((LOOPBACK, 0))
            self.port = probe.getsockname()[1]
        config = self.root / "sshd_config"
        config.write_text(textwrap.dedent(f"""\
            Port {self.port}
            ListenAddress {LOOPBACK}
            HostKey {self.root / "host_key"}
            AuthorizedKeysFile {self.root / "authorized_keys"}
            PidFile {self.root / "sshd.pid"}
            StrictModes no
            UsePAM no
            PasswordAuthentication no
            KbdInteractiveAuthentication no
            AllowTcpForwarding yes
            PerSourcePenalties no
            LogLevel VERBOSE
            """))
        self.log.unlink(missing_ok=True)
        self.proc = subprocess.Popen([self.sshd, "-D", "-f", str(config), "-E", str(self.log)])
        listening = f"Server listening on {LOOPBACK} port {self.port}."
        wait_until(lambda: listening in self.log_text() or self.proc.poll() is not None, timeout=10,
                   message="sshd listening")
        if self.proc.poll() is None:
            return True
        assert "Address already in use" in self.log_text(), self.log_text() or "sshd exited"
        return False

    def hands(self, pinned_key: str) -> SshHands:
        known_hosts = self.root / f"known_hosts_{hashlib.sha256(pinned_key.encode()).hexdigest()[:8]}"
        known_hosts.write_text(f"peer-alias {' '.join(pinned_key.split()[:2])}\n")
        return SshHands(SERVER, address=LOOPBACK, host_key_alias="peer-alias", identity_file=self.root / "client_key",
                        known_hosts_file=known_hosts, bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8",
                        port=self.port, timeout_s=30.0)

    def log_text(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def close(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)


@pytest.fixture
def sshd(tmp_path: Path) -> Any:
    server = Sshd(tmp_path / "ssh")
    try:
        yield server
    finally:
        server.close()


def test_port_forward_refused(sshd: Sshd) -> None:
    """Defect class: port forward accepted (main's key would open a tunnel into the peer's network).

    The client never asks (``ClearAllForwardings``); a client that does ask is refused by the key line's
    ``restrict`` even though this sshd allows forwarding. The same key still answers its forced command.
    """
    hands = sshd.hands(sshd.host_key)
    argv = hands.argv("{}")
    for option in ("ClearAllForwardings=yes", "ForwardAgent=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                   "GlobalKnownHostsFile=/dev/null", "IdentitiesOnly=yes", "ControlMaster=no", "BatchMode=yes"):
        assert argv[argv.index(option) - 1] == "-o"
    assert argv[1:3] == ["-F", "none"] and argv[-3:-1] == ["--", LOOPBACK]

    hello = hands.hello()
    assert tuple(hello) == HELLO_FIELDS and (hello["protocol_version"], hello["wheel_sha256"]) == (1, WHEEL)
    assert (hello["ops_slice_memory_bytes"], hello["runner_slice_memory_bytes"]) == (4096, 0)
    assert hands.list() == {}
    with pytest.raises(pl.HandsRefused) as refused:
        hands.put(H, "spec", "0" * 64, 1, 0, b"x", timeout=30)
    assert refused.value.code == "released"

    options = argv[:-3]  # every option, without "--", the address and the request
    clear = options.index("ClearAllForwardings=yes")
    asking = options[:clear - 1] + options[clear + 1:]
    stdio = subprocess.run([*asking, "-W", f"{LOOPBACK}:{sshd.port}", LOOPBACK], capture_output=True, timeout=30,
                           stdin=subprocess.DEVNULL)
    assert stdio.returncode != 0 and b"administratively prohibited" in stdio.stderr, stdio.stderr
    remote = subprocess.run([*asking, "-N", "-o", "ExitOnForwardFailure=yes", "-R", f"0:{LOOPBACK}:{sshd.port}",
                             LOOPBACK], capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    assert remote.returncode == 255 and b"forwarding failed" in remote.stderr, remote.stderr


def test_wrong_host_key_refused_before_authentication(sshd: Sshd) -> None:
    """Defect class: wrong host key accepted (main would hand its request to an impostor).

    With another key pinned under the alias, ssh stops at key exchange: the call is ``HandsUnreachable`` and sshd
    never sees a public key offered. The right pin then authenticates, so the log check can see an offer.
    """
    with pytest.raises(pl.HandsUnreachable):
        sshd.hands(sshd.other_host_key).hello()
    assert "publickey" not in sshd.log_text() and "Accepted" not in sshd.log_text()
    assert sshd.hands(sshd.host_key).hello()["wheel_sha256"] == WHEEL
    wait_until(lambda: "Accepted publickey" in sshd.log_text(), timeout=10, message="sshd logs the accepted key")


def test_non_private_target_refused_without_opening_a_socket(tmp_path: Path) -> None:
    """Defect class: non-private target contacted (a hostname or public address would leave the private network).

    Each target is refused ``placement_address_not_private`` while the settings are built: no name lookup, no
    socket and no ``ssh`` process happens.
    """
    seen: list[str] = []
    watching = [True]

    def audit(event: str, _args: object) -> None:
        if watching[0] and event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                                     "subprocess.Popen", "os.posix_spawn"):
            seen.append(event)

    sys.addaudithook(audit)
    base: dict[str, Any] = {"address": "10.0.0.2", "host_key_alias": "peer", "identity_file": "/k/id",
                            "known_hosts_file": "/k/known_hosts", "bind_address": "10.0.0.1",
                            "private_network_subnet_cidr": "10.0.0.0/8"}
    try:
        assert SshHands(SERVER, **base).address == "10.0.0.2"
        for field, value in (("address", "peer.example"), ("address", "8.8.8.8"), ("address", "192.168.1.5"),
                             ("address", "localhost"), ("address", "10.0.0.2 "), ("bind_address", "8.8.4.4")):
            with pytest.raises(pl.PlacementError) as refused:
                SshHands(SERVER, **{**base, field: value})
            assert refused.value.code == "placement_address_not_private", (field, value)
        # A private network can hold a globally reachable exception (192.0.0.9, RFC 7723): still refused.
        with pytest.raises(pl.PlacementError) as reachable:
            SshHands(SERVER, **{**base, "address": "192.0.0.9", "bind_address": "192.0.0.1",
                                "private_network_subnet_cidr": "192.0.0.0/24"})
        assert reachable.value.code == "placement_address_not_private"
        with pytest.raises(pl.PlacementError) as wide:
            SshHands(SERVER, **{**base, "private_network_subnet_cidr": "0.0.0.0/0"})
        assert wide.value.code == "placement_settings_invalid"
    finally:
        watching[0] = False
    assert seen == []
