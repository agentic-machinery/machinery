"""Contract tests for live worker runtime limits injected at launch (AC-01, AC-02)."""

from __future__ import annotations

import json
import os
import stat
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.ai_agent_bridge.routing_guard import SAVANT_MODEL, SAVANT_PROVIDER
from lu_machinery.dispatcher import change_report, runtime_context, runtime_limits
from lu_machinery.dispatcher.providers import opencode
from lu_machinery.dispatcher.types import TaskSpec
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("sources_product_root")


def _write_executable(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    path.chmod(0o700)
    return path


def _make_fake_cgroup(
    root: Path,
    rel_path: str,
    *,
    memory_max: str | None = None,
    memory_current: str | None = None,
    cpu_max: str | None = None,
) -> tuple[Path, Path, Path]:
    mount = root / "cgroup"
    cg_dir = mount / rel_path.lstrip("/")
    cg_dir.mkdir(parents=True, exist_ok=True)
    # Real cgroup v2 enforces top-down controller delegation: ancestors below mount hold the same controllers.
    ancestor = cg_dir.parent
    while ancestor != mount and ancestor != ancestor.parent:
        if memory_max is not None and not (ancestor / "memory.max").exists():
            (ancestor / "memory.max").write_text("max\n", encoding="ascii")
        if cpu_max is not None and not (ancestor / "cpu.max").exists():
            (ancestor / "cpu.max").write_text("max 100000\n", encoding="ascii")
        ancestor = ancestor.parent
    if memory_max is not None:
        (cg_dir / "memory.max").write_text(f"{memory_max}\n", encoding="ascii")
    if memory_current is not None:
        (cg_dir / "memory.current").write_text(f"{memory_current}\n", encoding="ascii")
    if cpu_max is not None:
        (cg_dir / "cpu.max").write_text(f"{cpu_max}\n", encoding="ascii")
    proc_cgroup = root / "proc_cgroup"
    proc_cgroup.write_text(f"0::{rel_path}\n", encoding="utf-8")
    return mount, proc_cgroup, cg_dir


def _spec(tmp_path: Path, agent: str, *, model: str, options: dict[str, str] | None = None) -> TaskSpec:
    worktree = tmp_path / f"wt-{agent}"
    worktree.mkdir(parents=True, exist_ok=True)
    brief = tmp_path / f"brief-{agent}.md"
    brief.write_bytes(b"Do the assigned task.\n")
    return TaskSpec(
        task_id=f"task-{agent}",
        agent=agent,
        model=model,
        effort="high",
        mode="workspace-write",
        worktree=worktree,
        prompt_file=brief,
        final_file=tmp_path / f"final-{agent}",
        options=options or {},
    )


def _decoded_launch_text(invocation, agent: str) -> str:
    if agent == "agy":
        return json.loads(invocation.stdin)["message"]["content"][0]["text"]
    if agent == "claude":
        system = Path(invocation.argv[invocation.argv.index("--append-system-prompt-file") + 1]).read_text()
        return system + invocation.stdin.decode("utf-8")
    if agent == "codex":
        (setting,) = [arg for arg in invocation.argv if arg.startswith("developer_instructions=")]
        system = tomllib.loads(setting)["developer_instructions"]
        return system + invocation.stdin.decode("utf-8")
    raise AssertionError(f"unexpected agent: {agent}")


def _extract_limits_block(text: str) -> list[str]:
    assert runtime_limits.HEADER in text
    after = text.split(runtime_limits.HEADER, 1)[1]
    lines = [runtime_limits.HEADER]
    for line in after.splitlines()[1:]:
        if not line.startswith("- "):
            break
        lines.append(line)
    return lines


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("claude", "claude-opus-5-6"),
        ("codex", "gpt-6.3-astra"),
        ("agy", "gemini-4-neon-high"),
    ],
)
@pytest.mark.parametrize("use_start_page", [False, True])
def test_claude_codex_gemini_launches_include_cgroup_memory_and_bounded_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    model: str,
    use_start_page: bool,
) -> None:
    """Defect class (AC-01): a Claude, Codex or Gemini launch drops the limits block or reports wrong cgroup memory."""
    cap_bytes = 6 * 1024**3  # 6144 MiB
    used_bytes = 512 * 1024**2  # 512 MiB
    mount, proc_cgroup, _ = _make_fake_cgroup(
        tmp_path,
        "/lu.slice/lu-dispatch.slice/lu-worker-test.scope",
        memory_max=str(cap_bytes),
        memory_current=str(used_bytes),
        cpu_max="400000 100000",
    )
    monkeypatch.setattr(runtime_limits, "DEFAULT_CGROUP_MOUNT", mount)
    monkeypatch.setattr(runtime_limits, "DEFAULT_PROC_CGROUP", proc_cgroup)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3, 4, 5, 6, 7})

    tmp_dir = tmp_path / "scratch"
    tmp_dir.mkdir()
    fake_bin = tmp_path / "bin"
    _write_executable(fake_bin, "uv")
    _write_executable(fake_bin, "shfmt")

    options: dict[str, str] = {}
    if use_start_page:
        from lu_machinery.dispatcher import store

        options = {
            "start_page": "worker",
            "start_project": "machinery",
            "start_sender": "claude-cto",
            "start_time": "2027-01-01 18:00:00",
            "start_head": "4dd9c56de1d9",
        }
        start_text = runtime_context.start_block(f"task-{agent}", "workspace-write", options)
        options["start_page_sha256"] = store.digest(start_text.encode("utf-8"))

    spec = _spec(tmp_path, agent, model=model, options=options)
    _write_executable(spec.worktree / ".venv" / "bin", "pytest")
    _write_executable(spec.worktree / ".venv" / "bin", "ruff")

    env = {"PATH": str(fake_bin), "TMPDIR": str(tmp_dir)}
    invocation = runtime_context.build(spec, env)
    text = _decoded_launch_text(invocation, agent)

    lines = _extract_limits_block(text)
    assert len(lines) <= runtime_limits.MAX_LINES
    block = "\n".join(lines)
    assert "6144 MiB scope limit, 5632 MiB free now" in block
    assert "- Processors: 4" in block
    assert "- Worktree disk:" in block and "free (" in block
    assert "- Temp disk:" in block and "free (" in block
    assert "test=pytest, uv" in block
    assert "formatter=ruff, shfmt" in block
    assert "container=none" in block
    assert text.endswith("Do the assigned task.\n")
    assert spec.prompt_file.read_bytes() == b"Do the assigned task.\n"

    if use_start_page:
        from lu_machinery.dispatcher import store

        rules_block = text.split("</rules-core>", 1)[0] + "</rules-core>"
        assert store.digest(rules_block.encode("utf-8")) == options["start_page_sha256"]
        assert runtime_limits.HEADER not in rules_block


def test_live_cgroup_memory_matches_own_cgroup_when_present(tmp_path: Path) -> None:
    """Defect class (AC-01): reported scope memory in Claude/Codex/Gemini launches disagrees with real cgroup memory.max."""
    own_cg = runtime_limits.own_cgroup_path()
    if own_cg is None:
        pytest.skip("host has no cgroup v2 hierarchy")
    try:
        raw_max = (own_cg / "memory.max").read_text(encoding="ascii").strip()
    except OSError:
        pytest.skip("own cgroup has no readable memory.max")
    if not raw_max.isdecimal():
        pytest.skip("own cgroup memory.max is not a numeric cap")

    expected_mib = int(raw_max) // (1024 * 1024)
    for agent, model in (
        ("claude", "claude-opus-5-6"),
        ("codex", "gpt-6.3-astra"),
        ("agy", "gemini-4-neon-high"),
    ):
        spec = _spec(tmp_path, agent, model=model)
        text = _decoded_launch_text(runtime_context.build(spec, {"TMPDIR": str(tmp_path), "PATH": ""}), agent)
        lines = _extract_limits_block(text)
        assert len(lines) <= runtime_limits.MAX_LINES
        assert f"- Memory: {expected_mib} MiB scope limit," in "\n".join(lines)


def test_unreadable_files_degrade_to_unknown_without_stopping_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (AC-02): unreadable cgroup/proc/disk/tool probes raise and abort worker launch."""
    missing = tmp_path / "does-not-exist"
    unreadable_dir = tmp_path / "no-read"
    unreadable_dir.mkdir()
    unreadable_file = unreadable_dir / "file"
    unreadable_file.write_text("0::/blocked\n", encoding="utf-8")
    unreadable_file.chmod(0o000)

    try:
        monkeypatch.setattr(runtime_limits, "DEFAULT_CGROUP_MOUNT", missing / "cgroup")
        monkeypatch.setattr(runtime_limits, "DEFAULT_PROC_CGROUP", unreadable_file)
        monkeypatch.setattr(runtime_limits, "DEFAULT_MEMINFO", missing / "meminfo")
        monkeypatch.setattr(runtime_limits, "DEFAULT_MOUNTINFO", missing / "mountinfo")
        monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: (_ for _ in ()).throw(OSError("denied")))
        monkeypatch.setattr(os, "cpu_count", lambda: None)
        monkeypatch.setattr(runtime_limits.shutil, "which", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("bad PATH")))

        spec = _spec(tmp_path, "claude", model="claude-opus-5-6")
        broken_spec = replace(spec, worktree=missing / "worktree")
        invocation = runtime_context.build(broken_spec, {"TMPDIR": str(missing / "tmp"), "PATH": ""})
        text = _decoded_launch_text(invocation, "claude")
    finally:
        unreadable_file.chmod(stat.S_IRUSR | stat.S_IWUSR)

    lines = _extract_limits_block(text)
    assert len(lines) <= runtime_limits.MAX_LINES
    block = "\n".join(lines)
    assert "- Memory: unknown scope limit, unknown free now" in block
    assert "- Processors: unknown" in block
    assert "- Worktree disk: unknown" in block
    assert "- Temp disk: unknown" in block
    assert "- Tools: test=unknown; formatter=unknown; container=unknown" in block
    assert text.endswith("Do the assigned task.\n")


def test_partial_unreadable_files_keep_other_readings_intact(tmp_path: Path) -> None:
    """Defect class (AC-02): one unreadable file (memory.current or mountinfo) blanks unrelated fields."""
    mount, proc_cgroup, cg_dir = _make_fake_cgroup(
        tmp_path,
        "/lu.slice/worker.scope",
        memory_max=str(4 * 1024**3),
    )
    # memory.current intentionally missing; mountinfo intentionally missing
    assert not (cg_dir / "memory.current").exists()
    fake_bin = tmp_path / "bin"
    _write_executable(fake_bin, "docker")

    block = runtime_limits.format_limits(
        worktree=tmp_path,
        tmp_dir=tmp_path,
        env={"PATH": str(fake_bin)},
        cgroup_mount=mount,
        proc_cgroup=proc_cgroup,
        mountinfo=tmp_path / "missing-mountinfo",
    )
    assert "- Memory: 4096 MiB scope limit, unknown free now" in block
    assert "free (unknown)" in block
    assert "container=docker" in block
    assert "test=none; formatter=none;" in block


def test_unbounded_child_cgroup_uses_ancestor_cap_or_meminfo(tmp_path: Path) -> None:
    """Defect class: memory.max='max' ignores enclosing slice cap or fails to report MemAvailable when uncapped."""
    mount, proc_cgroup, _ = _make_fake_cgroup(
        tmp_path,
        "/lu.slice/lu-dispatch.slice/child.scope",
        memory_max="max",
        memory_current="1048576",
    )
    parent = mount / "lu.slice" / "lu-dispatch.slice"
    (parent / "memory.max").write_text(f"{8 * 1024**3}\n", encoding="ascii")
    (parent / "memory.current").write_text(f"{2 * 1024**3}\n", encoding="ascii")

    capped = runtime_limits.format_limits(
        worktree=tmp_path,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        cgroup_mount=mount,
        proc_cgroup=proc_cgroup,
    )
    assert "- Memory: 8192 MiB scope limit, 6144 MiB free now" in capped

    (parent / "memory.max").write_text("max\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16777216 kB\nMemAvailable:   10485760 kB\n", encoding="ascii")
    uncapped = runtime_limits.format_limits(
        worktree=tmp_path,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        cgroup_mount=mount,
        proc_cgroup=proc_cgroup,
        meminfo=meminfo,
    )
    assert "- Memory: unlimited, 10240 MiB free now" in uncapped


def test_mountinfo_selects_longest_matching_mount_with_octal_escapes(tmp_path: Path) -> None:
    """Defect class: disk filesystem picks root '/' instead of a nested mount point or breaks on spaces."""
    nested = tmp_path / "my worktree"
    nested.mkdir()
    resolved_nested = os.path.realpath(nested)
    escaped_nested = resolved_nested.replace(" ", r"\040")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "42 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        f"55 42 0:30 / {escaped_nested} rw,relatime - btrfs /dev/nvme0n1p1 rw,subvol=/work\n",
        encoding="utf-8",
    )
    block = runtime_limits.format_limits(
        worktree=nested,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        mountinfo=mountinfo,
    )
    assert "- Worktree disk:" in block and "(btrfs)" in block
    assert "- Temp disk:" in block and "(ext4)" in block

    truncated = tmp_path / "truncated-mountinfo"
    truncated.write_text(
        "42 1 8:1 / / rw - ext4\n"
        "43 1 8:1 / / - ext4 /dev/sda1 rw\n",
        encoding="utf-8",
    )
    truncated_block = runtime_limits.format_limits(
        worktree=nested,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        mountinfo=truncated,
    )
    assert "- Worktree disk:" in truncated_block and "free (unknown)" in truncated_block
    assert "- Temp disk:" in truncated_block and "free (unknown)" in truncated_block


def test_inaccessible_parent_cgroup_or_malformed_cpu_quota_reports_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (AC-02): unreadable parent memory.max/cpu.max or malformed cpu.max claims unlimited/host CPUs."""
    mount, proc_cgroup, _ = _make_fake_cgroup(
        tmp_path,
        "/lu.slice/lu-dispatch.slice/child.scope",
        memory_max="max",
        memory_current="1048576",
        cpu_max="max 100000",
    )
    parent = mount / "lu.slice" / "lu-dispatch.slice"
    parent_mem = parent / "memory.max"
    parent_cpu = parent / "cpu.max"
    parent_mem.write_text(f"{1024 * 1024 * 1024}\n", encoding="ascii")
    (parent / "memory.current").write_text(f"{512 * 1024 * 1024}\n", encoding="ascii")
    parent_cpu.write_text("50000 100000\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable:   10485760 kB\n", encoding="ascii")
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(16)))

    readable = runtime_limits.format_limits(
        worktree=tmp_path,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        cgroup_mount=mount,
        proc_cgroup=proc_cgroup,
        meminfo=meminfo,
    )
    assert "- Memory: 1024 MiB scope limit, 512 MiB free now" in readable
    assert "- Processors: 0.5" in readable

    parent_mem.chmod(0o000)
    parent_cpu.chmod(0o000)
    try:
        denied = runtime_limits.format_limits(
            worktree=tmp_path,
            tmp_dir=tmp_path,
            env={"PATH": ""},
            cgroup_mount=mount,
            proc_cgroup=proc_cgroup,
            meminfo=meminfo,
        )
    finally:
        parent_mem.chmod(stat.S_IRUSR | stat.S_IWUSR)
        parent_cpu.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert "- Memory: unknown scope limit, unknown free now" in denied
    assert "- Processors: unknown" in denied

    parent_cpu.write_text("malformed-quota\n", encoding="ascii")
    malformed = runtime_limits.format_limits(
        worktree=tmp_path,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        cgroup_mount=mount,
        proc_cgroup=proc_cgroup,
        meminfo=meminfo,
    )
    assert "- Processors: unknown" in malformed


def test_smaller_cpu_affinity_caps_effective_processor_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: effective processor count ignores a tighter CPU affinity mask than cgroup cpu.max."""
    mount, proc_cgroup, _ = _make_fake_cgroup(
        tmp_path,
        "/lu.slice/worker.scope",
        memory_max=str(4 * 1024**3),
        memory_current="0",
        cpu_max="400000 100000",
    )
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1})
    block = runtime_limits.format_limits(
        worktree=tmp_path,
        tmp_dir=tmp_path,
        env={"PATH": ""},
        cgroup_mount=mount,
        proc_cgroup=proc_cgroup,
    )
    assert "- Processors: 2" in block


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("claude", "claude-opus-5-6"),
        ("codex", "gpt-6.3-astra"),
        ("agy", "gemini-4-neon-high"),
    ],
)
@pytest.mark.parametrize("placed", [False, True])
def test_readonly_launch_probes_boundary_scratch_backing_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    model: str,
    placed: bool,
) -> None:
    """Defect class: read-only launches probe an uncreated task/lease temp path instead of the boundary backing root."""
    backing_root = tmp_path / "boundary-backing"
    backing_root.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(backing_root))

    uncreated_task_scratch = tmp_path / "never-created-write-scratch"
    uncreated_codex_lease = tmp_path / "never-created-codex-lease"
    assert not uncreated_task_scratch.exists() and not uncreated_codex_lease.exists()

    spec = replace(_spec(tmp_path, agent, model=model), mode="read-only")
    placed_tasks = tmp_path / "placed-tasks" if placed else None
    if placed_tasks is not None:
        placed_tasks.mkdir()

    env = {"LU_TASK_SCRATCH": str(uncreated_task_scratch), "PATH": ""}
    if agent == "codex":
        env["TMPDIR"] = str(uncreated_codex_lease)
    invocation = runtime_context.build(spec, env, placed_tasks=placed_tasks)
    text = _decoded_launch_text(invocation, agent)
    lines = _extract_limits_block(text)
    temp_line = next(line for line in lines if line.startswith("- Temp disk:"))
    assert "free (" in temp_line
    assert temp_line != "- Temp disk: unknown"
    assert not uncreated_task_scratch.exists() and not uncreated_codex_lease.exists()


def test_unreadable_venv_directory_reports_unknown_tools_without_stopping_launch(
    tmp_path: Path,
) -> None:
    """Defect class (AC-02): denying traversal of .venv or a PATH dir reports 'none' instead of 'unknown'."""
    spec = _spec(tmp_path, "codex", model="gpt-6.3-astra")
    _write_executable(spec.worktree / ".venv" / "bin", "pytest")
    _write_executable(spec.worktree / ".venv" / "bin", "ruff")

    readable_text = _decoded_launch_text(runtime_context.build(spec, {"PATH": "", "TMPDIR": str(tmp_path)}), "codex")
    readable_tools = next(line for line in _extract_limits_block(readable_text) if line.startswith("- Tools:"))
    assert "test=pytest" in readable_tools and "formatter=ruff" in readable_tools

    venv_dir = spec.worktree / ".venv"
    venv_dir.chmod(0o000)
    try:
        denied_text = _decoded_launch_text(runtime_context.build(spec, {"PATH": "", "TMPDIR": str(tmp_path)}), "codex")
    finally:
        venv_dir.chmod(stat.S_IRWXU)

    lines = _extract_limits_block(denied_text)
    tools_line = next(line for line in lines if line.startswith("- Tools:"))
    assert tools_line == "- Tools: test=unknown; formatter=unknown; container=none"
    assert any(line.startswith("- Worktree disk:") and "free (" in line for line in lines)
    assert denied_text.endswith("Do the assigned task.\n")

    denied_path_dir = tmp_path / "denied-bin"
    denied_path_dir.mkdir()
    denied_path_dir.chmod(0o000)
    try:
        path_denied = runtime_limits.format_limits(
            worktree=tmp_path,
            tmp_dir=tmp_path,
            env={"PATH": str(denied_path_dir)},
        )
    finally:
        denied_path_dir.chmod(stat.S_IRWXU)
    assert "- Tools: test=unknown; formatter=unknown; container=unknown" in path_denied


def test_readonly_agy_launch_projects_sandbox_path_and_boundary_venv_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: read-only Gemini launches list host-only PATH tools and omit boundary-linked pytest."""
    from lu_machinery.dispatcher import agy_sandbox

    primary = tmp_path / "primary-repo"
    (primary / ".git" / "worktrees" / "review-wt").mkdir(parents=True)
    _write_executable(primary / ".venv" / "bin", "pytest")
    worktree = tmp_path / "review-wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {primary / '.git' / 'worktrees' / 'review-wt'}\n", encoding="utf-8")

    host_only_bin = tmp_path / "host-only-bin"
    _write_executable(host_only_bin, "uv")

    monkeypatch.setattr(agy_sandbox, "_review_binding", lambda _repo: (None, "product-demo"))
    spec = replace(_spec(tmp_path, "agy", model="gemini-4-neon-high"), mode="read-only", worktree=worktree)
    text = _decoded_launch_text(
        runtime_context.build(spec, {"PATH": str(host_only_bin), "TMPDIR": str(tmp_path)}),
        "agy",
    )
    tools_line = next(line for line in _extract_limits_block(text) if line.startswith("- Tools:"))
    test_part = tools_line.split("test=", 1)[1].split(";", 1)[0]
    found_tests = {item.strip() for item in test_part.split(",")}
    assert "pytest" in found_tests
    assert "uv" not in found_tests
    assert not (worktree / ".venv").exists()

    # Machinery read-only launches stage --all-extras --group test --group typecheck (pytest, not lint-only ruff).
    machinery_wt = tmp_path / "machinery-wt"
    machinery_wt.mkdir()
    (machinery_wt / "pyproject.toml").write_text(
        '[project.optional-dependencies]\npytest = ["pytest>=9.0"]\n'
        '[dependency-groups]\ntest = ["pip==26.3"]\ntypecheck = ["mypy==2.4"]\nlint = ["ruff==0.15"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(agy_sandbox, "_review_binding", lambda _repo: (None, "machinery"))
    mach_spec = replace(_spec(tmp_path, "agy", model="gemini-4-neon-high"), mode="read-only", worktree=machinery_wt)
    mach_text = _decoded_launch_text(
        runtime_context.build(mach_spec, {"PATH": str(host_only_bin), "TMPDIR": str(tmp_path)}),
        "agy",
    )
    mach_tools = next(line for line in _extract_limits_block(mach_text) if line.startswith("- Tools:"))
    mach_tests = {item.strip() for item in mach_tools.split("test=", 1)[1].split(";", 1)[0].split(",")}
    mach_fmts = {item.strip() for item in mach_tools.split("formatter=", 1)[1].split(";", 1)[0].split(",")}
    assert "pytest" in mach_tests and "uv" not in mach_tests
    assert "ruff" not in mach_fmts


def test_savant_sealed_packet_and_standalone_prompt_reader_stay_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (Non-goal): limits injection alters sealed Savant packets or breaks SimpleNamespace prompt reads."""
    raw = runtime_context.prompt(SimpleNamespace(), b"")
    assert runtime_limits.HEADER.encode("utf-8") in raw
    context = json.loads(raw.split(b"<dispatch-context>\n", 1)[1].split(b"\n</dispatch-context>", 1)[0])
    assert isinstance(context["skills"], list)

    key_file = tmp_path / "savant.key"
    key_file.write_text("fixture-key\n", encoding="ascii")
    key_file.chmod(0o600)
    monkeypatch.setenv("LU_SUBQ_API_KEY_FILE", str(key_file))
    monkeypatch.setattr(opencode, "_savant_runtime_refusal", lambda _env: None)

    spec = replace(
        _spec(
            tmp_path,
            "opencode",
            model=SAVANT_MODEL,
            options={"data_class": "private-code", "research_role": "advisory"},
        ),
        mode="read-only",
        provider=SAVANT_PROVIDER,
    )
    invocation = runtime_context.build(spec, {})
    assert invocation.stdin == change_report.TEXT.encode("utf-8") + b"Do the assigned task.\n"
    assert runtime_limits.HEADER.encode("utf-8") not in invocation.stdin


def test_unexpected_probe_exception_never_blocks_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (AC-02): an unexpected internal error in limits formatting aborts runtime_context.build."""
    monkeypatch.setattr(
        runtime_limits,
        "own_cgroup_path",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )
    spec = _spec(tmp_path, "codex", model="gpt-6.3-astra")
    invocation = runtime_context.build(spec, {})
    text = _decoded_launch_text(invocation, "codex")
    lines = _extract_limits_block(text)
    assert len(lines) <= runtime_limits.MAX_LINES
    assert "unknown" in "\n".join(lines)
    assert text.endswith("Do the assigned task.\n")
