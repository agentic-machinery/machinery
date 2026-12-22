"""Contract tests for fleet taxonomy alias resolution and entry point wiring."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration.fleet_taxonomy import (
    EpicInfo,
    ResolvedArea,
    UnknownAreaError,
    resolve_area,
    resolve_area_by_epic,
)
from lu_machinery.session_streams.inventory import (
    _handoff_candidates_for,
)
from tests.helpers.monitor import UNREACHABLE_MONITOR_URL
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.launcher_sandbox import (
    bind_launcher_environment,
    copy_interactive_launcher_checkout,
    launcher_environment,
)

pytestmark = pytest.mark.usefixtures("_configured_launcher_roots")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HANDOFF_IDENTITY_SH = machinery_path('lib/handoff_identity.sh')
_ISSUE_STREAMS = machinery_path('config/issue_streams.yaml')
_LAUNCHER_ALIASES = machinery_path('config/launcher_stream_aliases.tsv')


def _infra_harness_stream_id() -> str:
    epics = yaml.safe_load(_ISSUE_STREAMS.read_text(encoding="utf-8"))["streams"]["infra-harness"]["epics"]
    assert epics
    return f"epic:{int(epics[0])}"


INFRA_STREAM_ID = _infra_harness_stream_id()


# ---------------------------------------------------------------------------
# 1. Helper Unit Tests (lu_machinery/orchestration/fleet_taxonomy.py)
# ---------------------------------------------------------------------------


def test_resolve_area_canonical_ids() -> None:
    infra = resolve_area("infra")
    assert isinstance(infra, ResolvedArea)
    assert infra.id == "infra"
    assert "infra-harness" in infra.aliases
    assert EpicInfo(number=6943, name="Infra & fleet reliability (hooks, dispatch, routing)") in infra.epics

    harness = resolve_area("harness")
    assert harness.id == "harness"
    assert "corpus-channels" in harness.aliases

    devops = resolve_area("devops")
    assert devops.id == "devops"

    monitor = resolve_area("monitor")
    assert monitor.id == "monitor"
    assert monitor.epics == (EpicInfo(7919, "Ops API + UI — operator API & dashboards"),)

    open_model_data = resolve_area("open-model-data")
    assert open_model_data.id == "open-model-data"
    assert open_model_data.epics == (EpicInfo(6321, "Ukrainian open-model data infrastructure"),)


def test_resolve_area_aliases() -> None:
    # infra-harness -> infra
    area1 = resolve_area("infra-harness")
    assert area1.id == "infra"

    # corpus-channels -> harness
    area2 = resolve_area("corpus-channels")
    assert area2.id == "harness"

    # atlas-practice -> atlas
    area3 = resolve_area("atlas-practice")
    assert area3.id == "atlas"

    # seminars-folk -> seminars
    area4 = resolve_area("seminars-folk")
    assert area4.id == "seminars"

    # hramatka -> hramatka
    area5 = resolve_area("hramatka")
    assert area5.id == "hramatka"


def test_resolve_area_by_epic_number() -> None:
    # int epic lookup
    infra = resolve_area(6943)
    assert infra.id == "infra"

    devops = resolve_area(5703)
    assert devops.id == "devops"

    harness = resolve_area(4706)
    assert harness.id == "harness"

    # string epic lookup
    assert resolve_area("6943").id == "infra"
    assert resolve_area("epic:6943").id == "infra"  # allow-hardcoded-epic: taxonomy alias reverse lookup
    assert resolve_area_by_epic(6943).id == "infra"
    assert resolve_area_by_epic("epic:5703").id == "devops"  # allow-hardcoded-epic: taxonomy alias reverse lookup
    assert resolve_area(7919).id == "monitor"
    assert resolve_area(6321).id == "open-model-data"


def test_curriculum_upgrade_stream_has_isolated_handoffs() -> None:
    stream, epic = "curriculum-upgrade", 7994
    assert resolve_area(stream).id == "core"
    assert resolve_area(epic).id == "core"
    candidates = _handoff_candidates_for(stream, epic)
    assert candidates == (
        f".claude/{stream}-epic/CLAUDE-DRIVER-HANDOFF.md",
        f".claude/{stream}-epic/INTERIM-DRIVER-HANDOFF.md",
        f"docs/session-state/current.claude-{stream}.md",
    )
    assert all("core-epic" not in path for path in candidates)


def test_resolve_area_unknown_raises_typed_error() -> None:
    with pytest.raises(UnknownAreaError) as exc_info:
        resolve_area("invalid_area_xyz")

    err_msg = str(exc_info.value)
    assert "Unknown area name, alias, or epic 'invalid_area_xyz'" in err_msg
    assert "infra" in err_msg
    assert "harness" in err_msg


# ---------------------------------------------------------------------------
# 2. Per-Python-Entry-Point Wiring Tests
# ---------------------------------------------------------------------------


def test_inventory_session_streams_wiring() -> None:
    """Verify session_streams inventory uses fleet_taxonomy resolution."""
    # infra-harness is keyed by stream name so succession keeps harness-epic paths
    cands_infra = _handoff_candidates_for("infra-harness", 6943)
    assert any("harness-epic" in path for path in cands_infra)
    cands_successor = _handoff_candidates_for("infra-harness", 888001)
    assert any("harness-epic" in path for path in cands_successor)

    # A non-overridden stream name should use resolve_area to determine directory slug
    cands_core = _handoff_candidates_for("core-quality", 4274)
    assert any("core-epic" in path for path in cands_core)


# ---------------------------------------------------------------------------
# 3. Per-Launcher Spelling-Acceptance & Resolver Contract Tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("selector", "expected_lane", "expected_stream"),
    [
        ("infra", "infra", INFRA_STREAM_ID),
        ("harness", "infra", INFRA_STREAM_ID),
        ("infra.fleet-comms", "infra", INFRA_STREAM_ID),
        ("devops", "devops", "epic:5703"),
        ("infra.devops", "devops", "epic:5703"),
        ("monitor", "monitor", "epic:7919"),
        ("infra.monitor", "monitor", "epic:7919"),
        ("ops-api", "monitor", "epic:7919"),
        ("ops.api", "monitor", "epic:7919"),
        ("operator-api", "monitor", "epic:7919"),
        ("atlas", "atlas", "epic:4387"),
        ("practice", "practice", "epic:11151"),
        ("practice-hub", "atlas", "epic:4387"),
        ("atlas.practice", "atlas", "epic:4387"),
        ("hramatka", "hramatka", "epic:4542"),
        ("hramatka.lessons", "hramatka", "epic:4542"),
        ("folk", "folk", "epic:2836"),
        ("seminars-folk", "folk", "epic:2836"),
        ("bio", "bio", "epic:4431"),
        ("seminars-bio", "bio", "epic:4431"),
        ("curriculum-upgrade", "core", "epic:7994"),
        ("core-quality", "core-quality", "epic:4274"),
        ("corpus", "corpus", "epic:4706"),
        ("corpus-channels", "corpus", "epic:4706"),
    ],
)
def test_handoff_identity_shell_selector_contract(
    selector: str,
    expected_lane: str,
    expected_stream: str,
) -> None:
    """Pin the current shell selector table in lu_machinery/lib/handoff_identity.sh."""
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; launcher_selector_resolve "$2"',
            "bash",
            str(_HANDOFF_IDENTITY_SH),
            selector,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        env=launcher_environment(),
    )
    assert result.returncode == 0, f"Failed for selector '{selector}': {result.stderr}"
    assert result.stdout.strip() == f"{expected_lane}\t{expected_stream}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    "unknown_selector",
    [
        "invalid_selector_xyz",
        "unknown_lane_abc",
        "epic:999999",
    ],
)
def test_handoff_identity_shell_resolver_unknown_selector_fails_closed(
    unknown_selector: str,
) -> None:
    """Hermetic resolver contract test: verify launcher_selector_resolve in handoff_identity.sh fails closed (rc=1) for unknown selectors."""
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; launcher_selector_resolve "$2"',
            "bash",
            str(_HANDOFF_IDENTITY_SH),
            unknown_selector,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        env=launcher_environment(),
    )
    assert result.returncode != 0, f"Expected non-zero returncode for unknown selector '{unknown_selector}'"
    assert result.stdout.strip() == ""


def test_handoff_identity_shell_resolver_fails_closed_without_alias_map(tmp_path: Path) -> None:
    """A missing alias map must reject `atlas`, not resolve it as a raw registry key."""
    lib = tmp_path / "lu_machinery" / "lib"
    lib.mkdir(parents=True)
    shutil.copy2(_HANDOFF_IDENTITY_SH, lib / "handoff_identity.sh")
    config = tmp_path / "lu_machinery" / "config"
    config.mkdir()
    shutil.copy2(_ISSUE_STREAMS, config / "issue_streams.yaml")
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; launcher_selector_resolve atlas', "bash", str(lib / "handoff_identity.sh")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        env=launcher_environment(),
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "launcher alias map missing or malformed" in result.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("launcher", "unknown_arg", "expected_rc"),
    [
        # Drivers validate selectors before provider preflight or CLI invocation.
        ("start-claude-driver.sh", "invalid_selector_xyz", 2),
        ("start-codex-driver.sh", "invalid_selector_xyz", 2),
        ("start-gemini-driver.sh", "invalid_selector_xyz", 2),
    ],
)
def test_hermetic_launcher_unknown_selector_fails_closed_contract(
    launcher: str,
    unknown_arg: str,
    expected_rc: int,
) -> None:
    """Verify hermetic launchers (which validate selectors early without external CLI/checkout requirements) fail closed on unknown selectors."""
    script_path = _REPO_ROOT / launcher
    assert script_path.is_file(), f"Launcher missing: {launcher}"

    clean_env = bind_launcher_environment(_REPO_ROOT, launcher_environment())

    result = subprocess.run(
        ["bash", str(script_path), unknown_arg],
        cwd=_REPO_ROOT,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == expected_rc, (
        f"Launcher {launcher} with arg {unknown_arg} returned rc={result.returncode}, expected {expected_rc}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    assert "unknown lane selector" in result.stderr.lower() or "invalid" in result.stderr.lower()


def test_inventory_handoff_candidates_survive_missing_resolver(monkeypatch):
    """#5857 r3: deployed/sandbox copies lack the repo-root ``scripts`` package.

    The thread-restart e2e sandbox materializes ``inventory.py`` without
    ``lu_machinery/orchestration`` — a module-level resolver import crashed the whole
    session supervisor there (ModuleNotFoundError). The resolver import must be
    lazy and degrade to the legacy map. Mutation check: with the import hoisted
    back to module level, the blocked-module fallback below is unreachable and
    the resolved slug ('infra') breaks this assertion.
    """
    import sys

    from lu_machinery.session_streams import inventory

    monkeypatch.setitem(sys.modules, "lu_machinery.orchestration.fleet_taxonomy", None)
    candidates = inventory._handoff_candidates_for("infra-harness", 99999)
    # Legacy-map answer ('harness'); the resolver would give 'infra' — so a hoisted
    # module-level import makes this assertion fail, keeping the mutation detectable.
    assert candidates[0] == ".claude/harness-epic/CLAUDE-DRIVER-HANDOFF.md"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("session_epic", "expected_mode", "expected_token", "handoff_path"),
    [
        ("hramatka", "valid", "ASSIGNED EPIC: hramatka.epic", "lu-driver-state render --lane hramatka"),
        (
            "curriculum-upgrade",
            "valid",
            "ASSIGNED EPIC: curriculum-upgrade.epic",
            "lu-driver-state render --lane curriculum-upgrade",
        ),
        ("invalid_selector_xyz", "unknown", "ERROR: unknown SESSION_EPIC 'invalid_selector_xyz'", ""),
        ("", "empty", "NO EPIC ASSIGNED (launcher had no --epic flag)", ""),
    ],
)
def test_session_setup_hook_epic_validation_contract(
    tmp_path: Path,
    session_epic: str,
    expected_mode: str,
    expected_token: str,
    handoff_path: str,
) -> None:
    context = _run_session_setup_hook(tmp_path, session_epic)
    _assert_epic_contract(context, expected_mode, expected_token, handoff_path)


def _run_session_setup_hook(tmp_path: Path, session_epic: str, driver_state: str | None = None) -> str:
    """Verify SessionStart hook validates SESSION_EPIC against launcher_selector_resolve."""
    import json

    hook_path = machinery_path("agents_extensions/shared/hooks") / "session-setup.sh"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(project_dir)],
        check=True, capture_output=True,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    )

    if driver_state is not None:
        state = project_dir / ".claude" / f"{session_epic}-epic" / "DRIVER-STATE.md"
        state.parent.mkdir(parents=True)
        state.write_text(driver_state, encoding="utf-8")

    venv_bin = project_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\necho 'Python 3.12.15'\n", encoding="utf-8")
    (venv_bin / "python").chmod(0o755)

    scripts_lib = project_dir / "lu_machinery" / "lib"
    scripts_lib.mkdir(parents=True)
    shutil.copy2(_HANDOFF_IDENTITY_SH, scripts_lib / "handoff_identity.sh")
    registry = project_dir / "lu_machinery" / "config" / "issue_streams.yaml"
    registry.parent.mkdir(parents=True)
    shutil.copy2(_ISSUE_STREAMS, registry)
    shutil.copy2(_LAUNCHER_ALIASES, registry.with_name("launcher_stream_aliases.tsv"))

    env = {
        "CLAUDE_PROJECT_DIR": str(project_dir),
        "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS": "32000",
        "HOME": str(tmp_path / "home"),
        # Hermetic PATH: stub python first, then a minimal system bin set.
        # A hang here must surface as TimeoutExpired, not empty-stdout JSONDecodeError.
        "PATH": f"{venv_bin}:/usr/bin:/bin",
        "SESSION_EPIC": session_epic,
        "CLAUDE_PROFILE_RESOLVER_SH": str(machinery_path('lib/profile_resolver.sh')),
        "CLAUDE_PROFILE_RESOLVER_PY": str(machinery_path('lib/context_profiles.py')),
        "LU_PRODUCT_ROOT": str(project_dir),
        "CLAUDE_SESSION_RECORD_SCRIPT": str(machinery_path('lib/session_record.py')),
        "CLAUDE_SESSION_RECORD_PYTHON": sys.executable,
        "SESSION_BOUNDED_RUNNER": str(machinery_path('agent_runtime/bounded_command.py')),
        "LEARN_UKRAINIAN_REQUESTED_PROFILE_ID": "native_claude",
        "CODEX_CANONICAL_REPO_ROOT": str(project_dir),
        # Explicit env bypasses the autouse Monitor pin; keep the live Monitor out (#9711).
        "LU_MONITOR_LOOPBACK": UNREACHABLE_MONITOR_URL,
    }

    try:
        result = subprocess.run(
            ["bash", str(hook_path)],
            env=bind_launcher_environment(project_dir, env),
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(
            f"SessionStart hook hung under hermetic env after {exc.timeout}s "
            f"(expected a bounded degrade, not a hang). "
            f"stdout={exc.stdout!r} stderr={exc.stderr!r}"
        )
    assert result.returncode == 0, f"hook failed: {result.stderr}\n{result.stdout}"
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        pytest.fail(f"SessionStart hook stdout was not JSON ({exc}); stdout={result.stdout!r} stderr={result.stderr!r}")
    return data.get("hookSpecificOutput", {}).get("additionalContext", "")


def _assert_epic_contract(context: str, expected_mode: str, expected_token: str, handoff_path: str) -> None:
    assert expected_token in context

    if expected_mode == "valid":
        assert handoff_path in context
        assert "DRIVER-HANDOFF.md" not in context
        assert "ERROR: unknown SESSION_EPIC" not in context
    elif expected_mode == "unknown":
        assert "Valid lane selectors:" in context
        assert "infra | harness | infra.fleet-comms" in context
        assert "ASSIGNED EPIC: invalid_selector_xyz.epic" not in context
        assert ".claude/invalid_selector_xyz-epic" not in context
        assert "lu-driver-state render --lane invalid_selector_xyz" not in context
    elif expected_mode == "empty":
        assert "ERROR: unknown SESSION_EPIC" not in context
        assert "ASSIGNED EPIC:" not in context


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_session_setup_hook_names_the_db_note_as_handoff_authority(tmp_path: Path) -> None:
    """The lane's DB note is the handoff authority; DRIVER-STATE.md is only a pointer (#511)."""
    context = _run_session_setup_hook(tmp_path, "curriculum-upgrade", "# state\n")
    assert "ASSIGNED EPIC: curriculum-upgrade.epic" in context
    assert "Handoff content: the lane's DB note" in context
    assert "lu-driver-state render --lane curriculum-upgrade" in context
    assert "DRIVER-STATE.md is a pinned-facts pointer" in context
    assert "AUTHORITATIVE" not in context


@pytest.fixture
def _configured_launcher_roots(configured_roots, monkeypatch):
    """Use the shared hermetic product and primary trees for launcher calls."""
    root = configured_roots.primary.with_name(configured_roots.primary.name + "-launcher")
    copy_interactive_launcher_checkout(root)
    monkeypatch.setattr(sys.modules[__name__], "_REPO_ROOT", root)
    return configured_roots


def test_one_launch_looks_a_selector_up_once(tmp_path: Path) -> None:
    """Defect class: a launch that starts two interpreters for every repeated lookup of its own selector."""
    script = """
export _LAUNCHER_RESOLVED_FOR=planted _LAUNCHER_RESOLVED=planted
source "$1"
_handoff_python() {
  printf 'x\n' >> "$LOG"
  case "$*" in
    *load_launcher_bindings*) [ "${@: -1}" = unknown ] || printf 'stream\tlane\n' ;;
    *) [ "${@: -1}" = stream ] && printf '%s' "$EPIC" ;;
  esac
}
count() { wc -l < "$LOG" | tr -d ' '; }
EPIC=42
launcher_selector_resolve alias > /dev/null
echo "$(launcher_selector_lane alias) $(launcher_selector_stream alias) $(count)"
launcher_selector_resolve unknown > /dev/null || launcher_selector_resolve unknown || echo "refused $(count)"
EPIC=43 LU_PYTHON=/other launcher_selector_resolve alias
"""
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(_HANDOFF_IDENTITY_SH)],
        capture_output=True, text=True, check=False, timeout=30,
        env={"PATH": os.defpath, "LU_PYTHON": "/bound", "LOG": str(tmp_path / "log")},
    )
    assert result.stdout.splitlines() == ["lane epic:42 2", "refused 6", "lane\tepic:43"], result.stderr
