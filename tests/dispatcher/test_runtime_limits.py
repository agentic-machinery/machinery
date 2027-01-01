"""Contract tests for live worker runtime limits injected at launch (AC-01, AC-02)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.ai_agent_bridge.routing_guard import SAVANT_MODEL, SAVANT_PROVIDER
from lu_machinery.dispatcher import change_report, runtime_context, runtime_limits, store
from lu_machinery.dispatcher.providers import opencode
from lu_machinery.dispatcher.types import TaskSpec
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("sources_product_root")


def _spec(tmp_path: Path, agent: str, model: str, *, mode: str = "workspace-write", options: dict[str, str] | None = None) -> TaskSpec:
    wt, brief = tmp_path / f"wt-{agent}", tmp_path / f"brief-{agent}.md"
    wt.mkdir(parents=True, exist_ok=True)
    brief.write_bytes(b"Do the assigned task.\n")
    return TaskSpec(f"task-{agent}", agent, model, "high", mode, wt, brief, tmp_path / f"final-{agent}", options=options or {})


def _decoded(inv, agent: str) -> str:
    if agent == "agy":
        return json.loads(inv.stdin)["message"]["content"][0]["text"]
    if agent == "claude":
        return Path(inv.argv[inv.argv.index("--append-system-prompt-file") + 1]).read_text() + inv.stdin.decode()
    (setting,) = [a for a in inv.argv if a.startswith("developer_instructions=")]
    return tomllib.loads(setting)["developer_instructions"] + inv.stdin.decode()


def _block(text: str) -> list[str]:
    assert runtime_limits.HEADER in text
    return [runtime_limits.HEADER, *[ln for ln in text.split(runtime_limits.HEADER, 1)[1].splitlines()[1:6] if ln.startswith("- ")]]


def _mem_bytes(text: str) -> int:
    amount, unit = next(ln for ln in _block(text) if ln.startswith("- Memory: ")).removeprefix("- Memory: ").split(" scope limit,", 1)[0].split()
    return int(amount) * {"B": 1, "KiB": 1024, "MiB": 1024 * 1024}[unit]


@pytest.mark.parametrize(("agent", "model"), [("claude", "claude-opus-5-6"), ("codex", "gpt-6.3-astra"), ("agy", "gemini-4-neon-high")])
@pytest.mark.parametrize("use_start_page", [False, True])
def test_claude_codex_gemini_launches_include_exact_cgroup_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, model: str, use_start_page: bool) -> None:
    """Defect class (AC-01): launches omit limits, truncate memory.max, spawn subprocesses, or break digests."""
    cg, proc, cap = tmp_path / "cgroup/lu.slice/worker.scope", tmp_path / "proc_cgroup", 3_435_970_560
    cg.mkdir(parents=True)
    for name, body in (("memory.max", f"{cap}\n"), ("memory.current", f"{512 * 1024 * 1024}\n"), ("cpu.max", "400000 100000\n")):
        (cg / name).write_text(body, encoding="ascii")
    proc.write_text("0::/lu.slice/worker.scope\n", encoding="utf-8")
    monkeypatch.setattr(runtime_limits, "DEFAULT_CGROUP_MOUNT", tmp_path / "cgroup")
    monkeypatch.setattr(runtime_limits, "DEFAULT_PROC_CGROUP", proc)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(8)))
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("limits probe must not spawn subprocesses"))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("pytest", "ruff"):
        (fake_bin / tool).write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        (fake_bin / tool).chmod(0o700)
    opts: dict[str, str] = {}
    if use_start_page:
        opts = {"start_page": "worker", "start_project": "machinery", "start_sender": "claude-cto", "start_time": "2027-01-01 18:00:00", "start_head": "4dd9c56de1d9"}
        opts["start_page_sha256"] = store.digest(runtime_context.start_block(f"task-{agent}", "workspace-write", opts).encode())
    text = _decoded(runtime_context.build(_spec(tmp_path, agent, model, options=opts), {"PATH": str(fake_bin), "TMPDIR": str(tmp_path)}), agent)
    lines = _block(text)
    assert len(lines) <= 8 and _mem_bytes(text) == cap and "- Processors: 4" in lines and "- Tools: pytest, ruff" in lines
    assert any(ln.startswith("- Worktree disk:") and ln.endswith(" free") and "(" not in ln for ln in lines) and text.endswith("Do the assigned task.\n")
    if use_start_page:
        rules = text.split("</rules-core>", 1)[0] + "</rules-core>"
        assert store.digest(rules.encode()) == opts["start_page_sha256"] and runtime_limits.HEADER not in rules


def test_live_cgroup_memory_matches_own_cgroup(tmp_path: Path) -> None:
    """Defect class (AC-01): launch text memory limit disagrees with this worker's live cgroup memory.max."""
    cg = runtime_limits.own_cgroup_path()
    try:
        raw = (cg / "memory.max").read_text(encoding="ascii").strip() if cg else ""
    except OSError:
        raw = ""
    if not raw.isdecimal():
        pytest.skip("no numeric live cgroup memory.max")
    for agent, model in (("claude", "claude-opus-5-6"), ("codex", "gpt-6.3-astra"), ("agy", "gemini-4-neon-high")):
        assert _mem_bytes(_decoded(runtime_context.build(_spec(tmp_path, agent, model), {"TMPDIR": str(tmp_path), "PATH": ""}), agent)) == int(raw)


def test_unreadable_sources_degrade_to_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (AC-02): unreadable/missing cgroup/disk/PATH or unexpected errors stop launch, fake values, or read mountinfo."""
    denied_dir, denied_file = tmp_path / "denied-bin", tmp_path / "denied-cg"
    denied_dir.mkdir()
    denied_file.write_text("0::/blocked\n", encoding="utf-8")
    denied_dir.chmod(0o000)
    denied_file.chmod(0o000)
    try:
        monkeypatch.setattr(runtime_limits, "DEFAULT_PROC_CGROUP", denied_file)
        text = _decoded(runtime_context.build(replace(_spec(tmp_path, "claude", "claude-opus-5-6"), worktree=tmp_path / "missing"), {"TMPDIR": str(tmp_path), "PATH": str(denied_dir)}), "claude")
    finally:
        denied_dir.chmod(stat.S_IRWXU)
        denied_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    lines = _block(text)
    assert {"- Memory: unknown scope limit, unknown free now", "- Processors: unknown", "- Worktree disk: unknown", "- Tools: unknown"} <= set(lines)
    assert any(ln.startswith("- Temp disk:") and ln.endswith(" free") and "(" not in ln for ln in lines) and not hasattr(runtime_limits, "DEFAULT_MOUNTINFO") and text.endswith("Do the assigned task.\n")
    no_cpu, proc_nocpu = tmp_path / "cg-nocpu/lu.slice/worker.scope", tmp_path / "proc_nocpu"
    no_cpu.mkdir(parents=True)
    for name, body in (("memory.max", f"{512 * 1024 * 1024}\n"), ("memory.current", f"{128 * 1024 * 1024}\n")):
        (no_cpu / name).write_text(body, encoding="ascii")
    proc_nocpu.write_text("0::/lu.slice/worker.scope\n", encoding="utf-8")
    monkeypatch.setattr(runtime_limits, "DEFAULT_CGROUP_MOUNT", tmp_path / "cg-nocpu")
    monkeypatch.setattr(runtime_limits, "DEFAULT_PROC_CGROUP", proc_nocpu)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(8)))
    nocpu_text = _decoded(runtime_context.build(_spec(tmp_path, "codex", "gpt-6.3-astra"), {"TMPDIR": str(tmp_path), "PATH": ""}), "codex")
    assert {"- Memory: 512 MiB scope limit, 384 MiB free now", "- Processors: unknown"} <= set(_block(nocpu_text)) and nocpu_text.endswith("Do the assigned task.\n")
    (no_cpu / "cpu.max").write_text("1000 1000000\n", encoding="ascii")
    assert "- Processors: 0.001" in _block(_decoded(runtime_context.build(_spec(tmp_path, "codex", "gpt-6.3-astra"), {"TMPDIR": str(tmp_path), "PATH": ""}), "codex"))
    monkeypatch.setattr(runtime_limits, "own_cgroup_path", lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "- Memory: unknown scope limit, unknown free now" in _block(_decoded(runtime_context.build(_spec(tmp_path, "codex", "gpt-6.3-astra"), {}), "codex"))


def test_relative_and_empty_path_entries_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: empty or relative PATH entries resolve tools from supervisor cwd instead of being ignored."""
    rel_dir, abs_bin, denied_rel = tmp_path / "tools", tmp_path / "abs-bin", tmp_path / "denied-rel"
    for d in (rel_dir, abs_bin, denied_rel):
        d.mkdir()
    for exe in (tmp_path / "python", rel_dir / "ruff", abs_bin / "pytest"):
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        exe.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    denied_rel.chmod(0o000)
    try:
        only_rel = _block(_decoded(runtime_context.build(_spec(tmp_path, "codex", "gpt-6.3-astra"), {"PATH": ":tools", "TMPDIR": str(tmp_path)}), "codex"))
        mixed = _block(_decoded(runtime_context.build(_spec(tmp_path, "codex", "gpt-6.3-astra"), {"PATH": f":tools:denied-rel:{abs_bin}", "TMPDIR": str(tmp_path)}), "codex"))
    finally:
        denied_rel.chmod(stat.S_IRWXU)
    assert "- Tools: none" in only_rel and "- Tools: pytest" in mixed


def test_readonly_temp_backing_root_and_savant_sealed_packet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: read-only launch probes uncreated/inaccessible scratch path or pre-boundary PATH tools, or alters sealed Savant / SimpleNamespace reads."""
    import shutil

    from lu_machinery.common import scratch

    cold_default, cold_override, denied_parent, key, host_bin = tmp_path / "cold-default", tmp_path / "cold-override/nested", tmp_path / "denied-scratch", tmp_path / "savant.key", tmp_path / "host-bin"
    host_bin.mkdir()
    denied_parent.mkdir()
    for tool in ("pytest", "ruff"):
        (host_bin / tool).write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        (host_bin / tool).chmod(0o700)
    key.write_text("fixture-key\n", encoding="ascii")
    key.chmod(0o600)
    monkeypatch.delenv("LU_SCRATCH_ROOT", raising=False)
    monkeypatch.setattr(scratch, "DEFAULT_SCRATCH_ROOT", cold_default)
    monkeypatch.setenv("LU_SUBQ_API_KEY_FILE", str(key))
    monkeypatch.setattr(opencode, "_savant_runtime_refusal", lambda _env: None)
    with monkeypatch.context() as mp:
        mp.setattr(shutil, "which", lambda *_a, **_kw: pytest.fail("read-only launch must not probe PATH tools"))
        for agent, model, extra_env, uncreated in (
            ("codex", "gpt-6.3-astra", {"PATH": ""}, cold_default),
            ("claude", "claude-opus-5-6", {"PATH": str(host_bin), "LU_SCRATCH_ROOT": str(cold_override)}, cold_override),
            ("agy", "gemini-4-neon-high", {"PATH": str(host_bin)}, tmp_path / "absent"),
        ):
            ro = _decoded(runtime_context.build(_spec(tmp_path, agent, model, mode="read-only"), {"TMPDIR": str(tmp_path / "absent"), **extra_env}), agent)
            lines = _block(ro)
            assert any(ln.startswith("- Temp disk:") and ln.endswith(" free") and "(" not in ln for ln in lines) and "- Tools: unknown" in lines and not uncreated.exists()
        denied_parent.chmod(0o000)
        try:
            denied_ro = _block(_decoded(runtime_context.build(_spec(tmp_path, "codex", "gpt-6.3-astra", mode="read-only"), {"TMPDIR": str(tmp_path), "PATH": str(host_bin), "LU_SCRATCH_ROOT": str(denied_parent / "sub")}), "codex"))
        finally:
            denied_parent.chmod(stat.S_IRWXU)
        assert {"- Temp disk: unknown", "- Tools: unknown"} <= set(denied_ro) and not (tmp_path / "absent").exists()
    raw = runtime_context.prompt(SimpleNamespace(), b"")
    assert runtime_limits.HEADER.encode() in raw and isinstance(json.loads(raw.split(b"<dispatch-context>\n", 1)[1].split(b"\n</dispatch-context>", 1)[0])["skills"], list)
    savant = replace(_spec(tmp_path, "opencode", SAVANT_MODEL, mode="read-only", options={"data_class": "private-code", "research_role": "advisory"}), provider=SAVANT_PROVIDER)
    assert runtime_context.build(savant, {}).stdin == change_report.TEXT.encode() + b"Do the assigned task.\n"
