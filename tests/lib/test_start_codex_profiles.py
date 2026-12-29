"""Canonical-checkout and context-profile behavior for start-codex.sh."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import host_layout as host_layout
from tests.launcher_sandbox import (
    bind_driver_protocol_fixture,
    copy_launcher_sources,
    copy_slot_registry,
    launcher_environment,
)
from tests.lib.test_launcher_driver_scope import install_scope_sandbox
from tests.rules_core_view import install_loader_bypass

CURRENT_SOL = current_sol()
SOL_PATTERN = CURRENT_SOL.replace(".", r"\.")  # as context_profiles.yaml spells it

pytestmark = [pytest.mark.usefixtures("configured_roots"), pytest.mark.usefixtures("hermetic_monitor")]

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Tests spawn the same prescribed project interpreter that is running pytest;
# dispatch worktrees intentionally do not contain a private .venv.
_PROJECT_PYTHON = Path(sys.executable)
_LAUNCHER_FILES = (
    Path("start-codex.sh"),
    Path("start-codex-driver.sh"),
    Path("lu_machinery/config/context_profiles.yaml"),
    Path("lu_machinery/config/issue_streams.yaml"),
    Path("lu_machinery/config/launcher_stream_aliases.tsv"),
    Path("lu_machinery/launchers/codex.sh"),
    Path("lu_machinery/orchestration/thread_handoff.py"),
)


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _run(command: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = (env if env is not None else launcher_environment()).copy()
    for name in (
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_WORK_TREE",
    ):
        run_env.pop(name, None)
    return subprocess.run(
        command,
        cwd=cwd,
        env=run_env,
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )


def _prepare_repo(tmp_path: Path, *, separate_git_dir: bool = False) -> tuple[Path, Path]:
    primary = tmp_path / "repo"
    primary.mkdir()
    copy_launcher_sources(primary)
    install_scope_sandbox(primary)
    install_loader_bypass(primary)
    # The fixture has no deployment. Verification is exercised by the real launcher contract.
    (primary / "lu_machinery/lib/deploy_extensions.sh").write_text("verify_agent_extensions() { :; }\n", encoding="utf-8")
    # Driver launches check their handoff slot against the real roster (#8303).
    copy_slot_registry(primary)

    # Profile tests have no message service. Supply the idle watcher process
    # that the real launcher owns and must reap when the provider exits.
    _write_executable(
        primary / "lu_machinery/ai_agent_bridge/inbox_watch.sh",
        "#!/usr/bin/env bash\nexec sleep 300\n",
    )

    venv_bin = primary / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_executable(
        venv_bin / "python",
        f"""#!/usr/bin/env bash
printf '%s\\0' "$@" >> {str(primary / "python-argv.raw")!r}
if [[ "${{1:-}}" == "-I" && "${{2:-}}" == "-c" && "${{3:-}}" == *"module bootstrap:"* ]]; then shift 5; fi
if [[ ( "${{1:-}}" == */lu_machinery/orchestration/thread_handoff.py || "${{1:-}}:${{2:-}}" == -m:lu_machinery.orchestration.thread_handoff ) && "$*" == *" detect "* ]]; then
  if [[ -n "${{CODEX_LAUNCHER_TEST_ORDER:-}}" ]]; then
    printf '%s\n' 'prelease-scan' >> "$CODEX_LAUNCHER_TEST_ORDER"
  fi
  case "${{CODEX_LAUNCHER_TEST_ROLLOVER:-none}}" in
    none)
      printf '%s\\n' '{{"agent":"codex-test","status":"none"}}'
      exit 0
      ;;
    pending)
      cat <<'JSON'
{{"agent":"codex-devops","packet_agent":"codex-devops","lineage_id":"lineage-launcher-fresh","rollover_id":"rollover-launcher-fresh","status":"pending_start","identity":{{"replacement_task_id":null}},"title_transition":{{"native_title_supported":false,"state":"awaiting_replacement_binding"}}}}
JSON
      exit 0
      ;;
    resumed)
      cat <<'JSON'
{{"agent":"codex-devops","packet_agent":"codex-devops","lineage_id":"lineage-launcher-old","rollover_id":"rollover-launcher-old","status":"resumed","identity":{{"replacement_task_id":"old-task"}},"title_transition":{{"native_title_supported":false,"state":"fallback_recorded"}}}}
JSON
      exit 0
      ;;
    ambiguous)
      printf '%s\\n' '{{"error_code":"MULTIPLE_LIVE_PENDING_ROLLOVERS","status":"ambiguous","candidate_count":2}}'
      exit 2
      ;;
  esac
fi

if [[ "${{1:-}}" == "-m" && "${{2:-}}" == "lu_machinery.orchestration.codex_transport_health" ]]; then
  printf '%s\\n' '{{"status":"healthy","fresh":true}}'
  exit 0
fi
if [[ "${{1:-}}" == "-m" && "${{2:-}}" == "lu_machinery.session_supervisor" ]]; then
  if [[ -n "${{CODEX_LAUNCHER_TEST_ORDER:-}}" && "$*" == *" open "* ]]; then
    printf '%s\n' 'lease-claim' >> "$CODEX_LAUNCHER_TEST_ORDER"
  fi
  cat <<JSON
{{"identity":{{"lease":{{"session_id":"session-test","lease_id":"lease-test","generation":1,"fencing_token":1,"expires_at":"$(date -u -d '+15 minutes' +%FT%TZ)"}}}}}}
JSON
  exit 0
fi
if [[ "${{1:-}}" == "-m" && "${{2:-}}" == "lu_machinery.session_streams" ]]; then
  exit 0
fi
if [[ "${{1:-}}" == "-m" && "${{2:-}}" == "lu_machinery.session_canary.codex_lane" ]]; then
  exit 0
fi
exec {os.fspath(_PROJECT_PYTHON)!r} "$@"
""",
    )

    bind_driver_protocol_fixture(primary, venv_bin / "python")

    init_command = ["git", "init", "-b", "main"]
    if separate_git_dir:
        init_command.extend(["--separate-git-dir", os.fspath(tmp_path / "separate-git-dir")])
    assert _run(init_command, primary).returncode == 0
    assert _run(["git", "add", "."], primary).returncode == 0
    commit = _run(
        [
            "git",
            "-c",
            "user.name=Codex Launcher Test",
            "-c",
            "user.email=codex-launcher@example.invalid",
            "commit",
            "-m",
            "launcher fixture",
        ],
        primary,
    )
    assert commit.returncode == 0, commit.stderr

    linked = tmp_path / "linked"
    worktree = _run(["git", "worktree", "add", "--detach", os.fspath(linked), "HEAD"], primary)
    assert worktree.returncode == 0, worktree.stderr
    return primary, linked


def _launch(
    tmp_path: Path,
    arguments: list[str],
    *,
    driver: bool = False,
    separate_git_dir: bool = False,
    provide_canonical_root: bool = False,
    ambient_profile: tuple[str, str] | None = None,
    rollover: str = "none",
    order_capture: Path | None = None,
    expect_success: bool = True,
    stale_native_profile: bool = False,
) -> tuple[dict[str, str], list[str], subprocess.CompletedProcess[str], Path, Path]:
    primary, linked = _prepare_repo(tmp_path, separate_git_dir=separate_git_dir)
    if stale_native_profile:
        profile_path = linked / "lu_machinery/config/context_profiles.yaml"
        profile_path.write_text(profile_path.read_text().replace(f"'^({SOL_PATTERN}|gpt-6-luna)$'", "'^gpt-stale$'"))
    home_bin = tmp_path / "home" / ".local" / "bin"
    capture = tmp_path / "capture.txt"
    _write_executable(
        home_bin / "codex",
        """#!/usr/bin/env bash
{
    printf 'canonical=%s\n' "$CODEX_CANONICAL_REPO_ROOT"
    printf 'session=%s\n' "$CODEX_SESSION"
    printf 'profile=%s\n' "$LEARN_UKRAINIAN_PROFILE_ID"
    printf 'requested_profile=%s\n' "$LEARN_UKRAINIAN_REQUESTED_PROFILE_ID"
    printf 'transport=%s\n' "$LEARN_UKRAINIAN_TRANSPORT"
    printf 'main_model=%s\n' "$LEARN_UKRAINIAN_MAIN_MODEL_ID"
    printf 'main_window=%s\n' "$LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS"
    printf 'reason=%s\n' "$LEARN_UKRAINIAN_RESOLUTION_REASON"
    printf 'trusted=%s\n' "$LEARN_UKRAINIAN_TRUSTED"
    printf 'epic=%s\n' "${SESSION_EPIC:-}"
    printf 'handoff_agent=%s\n' "${SESSION_HANDOFF_AGENT:-}"
    printf 'rollover_agent=%s\n' "${CODEX_LAUNCHER_ROLLOVER_AGENT:-}"
    printf 'lineage=%s\n' "${CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID:-}"
    printf 'rollover=%s\n' "${CODEX_LAUNCHER_ROLLOVER_ID:-}"
    printf '\\0'
    printf '%s\\0' "$@"
} > "$CODEX_LAUNCHER_TEST_CAPTURE"
""",
    )

    env = launcher_environment()
    for name in tuple(env):
        if name.startswith("LEARN_UKRAINIAN_") or name in {
            "CODEX_CANONICAL_REPO_ROOT",
            "CODEX_SESSION",
            "CODEX_LAUNCHER_ROLLOVER_AGENT",
            "CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID",
            "CODEX_LAUNCHER_ROLLOVER_ID",
            "SESSION_EPIC",
            "SESSION_HANDOFF_AGENT",
        }:
            env.pop(name, None)
    env.update(
        {
            "HOME": os.fspath(tmp_path / "home"),
            "PATH": f"{home_bin}:{os.defpath}",
            "CODEX_LAUNCHER_TEST_CAPTURE": os.fspath(capture),
            "CODEX_LAUNCHER_TEST_ROLLOVER": rollover,
        }
    )
    if order_capture is not None:
        env["CODEX_LAUNCHER_TEST_ORDER"] = os.fspath(order_capture)
    if provide_canonical_root:
        env["CODEX_CANONICAL_REPO_ROOT"] = os.fspath(primary)
    if ambient_profile is not None:
        profile_id, transport = ambient_profile
        env["LEARN_UKRAINIAN_REQUESTED_PROFILE_ID"] = profile_id
        env["LEARN_UKRAINIAN_TRANSPORT"] = transport

    before = _run(["git", "worktree", "list", "--porcelain"], primary)
    result = _run(
        [os.fspath(linked / ("start-codex-driver.sh" if driver else "start-codex.sh")), *arguments],
        linked,
        env=env,
    )
    after = _run(["git", "worktree", "list", "--porcelain"], primary)
    if expect_success:
        assert result.returncode == 0, result.stderr
    assert before.stdout == after.stdout
    argv_log = primary / "python-argv.raw"
    raw = argv_log.read_bytes().decode().split("\0") if argv_log.exists() else []
    roots = [raw[index + 3:index + 5] for index, arg in enumerate(raw) if arg == "-I" and raw[index + 1] == "-c" and "module bootstrap:" in raw[index + 2]]
    if expect_success:
        assert roots and all(pair == [str(linked), "lu_machinery"] for pair in roots), roots
    assert not (primary / ".worktrees" / "codex-interactive").exists()

    if not expect_success:
        return {}, [], result, primary, linked

    metadata, arguments = capture.read_bytes().decode("utf-8").split("\0", 1)
    values = dict(line.split("=", 1) for line in metadata.splitlines())
    forwarded = arguments.split("\0")[:-1]
    return values, forwarded, result, primary, linked


def test_launcher_targets_canonical_main_without_creating_worktree(tmp_path: Path) -> None:
    values, forwarded, result, primary, linked = _launch(
        tmp_path,
        ["--model", CURRENT_SOL, "resume", "thread-id"],
    )

    assert linked != primary
    # Mutation guard: removing native preflight's canonical/profile exports
    # leaves the SessionStart denominator unset in this provider invocation.
    assert values == {
        "canonical": os.fspath(primary),
        "session": "1",
        "profile": "native_codex",
        "requested_profile": "native_codex",
        "transport": "native_codex",
        "main_model": CURRENT_SOL,
        "main_window": "272000",
        "reason": "explicit-profile",
        "trusted": "1",
        "epic": "",
        "handoff_agent": "",
        "rollover_agent": "",
        "lineage": "",
        "rollover": "",
    }
    assert forwarded == [
        "--dangerously-bypass-approvals-and-sandbox",
        "--search",
        "-c",
        'tui.status_line=["model-with-reasoning","status","context-used","context-window-size","five-hour-limit","weekly-limit","git-branch","task-progress"]',
        "-C",
        os.fspath(linked),
        "--model",
        CURRENT_SOL,
        "-c",
        "model_reasoning_effort=high",
        "resume",
        "thread-id",
    ]
    # Mutation guard: dropping the adapter status-line config makes this exact
    # argv assertion fail before an opaque Codex TUI session can hide it.
    assert "Context profile:" not in result.stdout


@pytest.mark.parametrize("capacity", ["450000", "", "449999"])
def test_native_cto_exec_pins_usable_window_and_refuses_profile_drift(tmp_path: Path, capacity: str) -> None:
    """A nominal model window or a different compaction limit must never reach native CTO exec."""
    script = r'''
set -eu
source "$1"
source "$2"
LC_CTO_ACCOUNT=sub
LC_CODEX_CTO=1
LC_HARNESS=codex
LC_SESSION_ROOT=$PWD
LC_CODEX_DEVELOPER_INSTRUCTIONS_READY=1
LC_DRY_RUN=0
LC_FORWARD_ARGS=()
launcher_error() { echo "$1" >&2; }
launcher_exec_command() { printf '%s\0' "$@"; }
launcher_codex_cto_route
LEARN_UKRAINIAN_TRUSTED=1
LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS=$3
launcher_codex_cto_config
launcher_adapter_exec
'''
    result = _run(
        ["bash", "-c", script, "cto-test", str(machinery_path("lib/project_interpreter.sh")),
         str(machinery_path("launchers/codex.sh")), capacity],
        tmp_path, env=launcher_environment(tmp_path=tmp_path, LU_PYTHON=sys.executable),
    )
    if capacity != "450000":
        assert result.returncode == 3 and "CTO_CODEX_PROFILE_UNTRUSTED" in result.stderr
        assert not result.stdout
        return
    assert result.returncode == 0, result.stderr
    argv = result.stdout.split("\0")[:-1]
    assert argv[:3] == ["codex", "--strict-config", "--no-daemon"]
    assert argv[argv.index("--model") + 1] == "gpt-6.3-astra"
    assert [arg for arg in argv if arg.startswith(("model_context_window=", "model_auto_compact_"))] == [
        "model_context_window=526316", "model_auto_compact_token_limit=450000",
        'model_auto_compact_token_limit_scope="total"',
    ]


def test_launcher_binds_epic_and_strips_private_flag(tmp_path: Path) -> None:
    values, forwarded, _, _, _ = _launch(
        tmp_path,
        ["--epic", "hramatka", "--model", CURRENT_SOL, "orchestrate this epic"],
        driver=True,
    )

    assert values["epic"] == "hramatka"
    assert values["handoff_agent"] == "codex-hramatka"
    assert forwarded[-1].startswith("First run lu-driver-state render --lane hramatka")
    assert forwarded[-1].endswith("\n\nCaller instructions:\norchestrate this epic")
    assert sum("orchestrate this epic" in arg for arg in forwarded) == 1
    assert "--epic" not in forwarded
    assert any("already claimed the hramatka lease" in arg for arg in forwarded)


def test_launcher_scans_local_rollover_before_lease_claim(tmp_path: Path) -> None:
    order_capture = tmp_path / "launcher-order.txt"
    _launch(
        tmp_path,
        ["--epic", "hramatka", "--model", CURRENT_SOL],
        driver=True,
        order_capture=order_capture,
    )
    assert order_capture.read_text(encoding="utf-8").splitlines() == [
        "prelease-scan",
        "lease-claim",
    ]


def test_launcher_normalizes_equals_form_epic_suffix(tmp_path: Path) -> None:
    values, forwarded, _, _, _ = _launch(
        tmp_path,
        ["--epic=atlas", "--model", CURRENT_SOL],
        driver=True,
    )

    assert values["epic"] == "atlas"
    assert values["handoff_agent"] == "codex-atlas"
    assert "--epic=atlas" not in forwarded


@pytest.mark.parametrize("epic_args", [["--epic"], ["--epic="], ["--epic", "Atlas"]])
def test_launcher_rejects_missing_or_invalid_epic_before_codex_starts(
    tmp_path: Path,
    epic_args: list[str],
) -> None:
    primary, linked = _prepare_repo(tmp_path)
    home_bin = tmp_path / "home" / ".local" / "bin"
    started = tmp_path / "codex-started"
    _write_executable(
        home_bin / "codex",
        f"#!/usr/bin/env bash\ntouch {os.fspath(started)!r}\n",
    )
    env = launcher_environment()
    env.update({"HOME": os.fspath(tmp_path / "home")})
    for name in (
        "CODEX_CANONICAL_REPO_ROOT",
        "SESSION_EPIC",
        "SESSION_HANDOFF_AGENT",
    ):
        env.pop(name, None)

    result = _run([os.fspath(linked / "start-codex-driver.sh"), *epic_args], linked, env=env)

    assert result.returncode != 0
    assert not started.exists()
    assert os.fspath(primary) not in result.stdout
    if epic_args == ["--epic", "Atlas"]:
        assert "unknown lane selector 'Atlas'" in result.stderr
    else:
        assert "--epic" in result.stderr


@pytest.mark.parametrize("driver", [False, True])
@pytest.mark.parametrize("model", ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-6-sol", "gpt-6-astra"])
def test_launcher_rejects_old_native_model_before_provider_or_lease(tmp_path: Path, model: str, driver: bool) -> None:
    order = tmp_path / "launcher-order.txt"
    _, _, result, _, linked = _launch(
        tmp_path,
        (["--epic", "devops"] if driver else []) + ["--model", model],
        driver=driver,
        order_capture=order,
        expect_success=False,
    )
    assert result.returncode == 2
    assert "is retired in the model catalog" in result.stderr
    assert model in result.stderr
    assert not (tmp_path / "capture.txt").exists()
    assert not order.exists()
    assert not (linked / ".claude" / "devops-epic" / "session-lease.env").exists()


def test_untrusted_codex_driver_skips_lease_and_canary(tmp_path: Path) -> None:
    values, _, result, _, linked = _launch(
        tmp_path,
        ["--epic", "devops", "--model", CURRENT_SOL],
        driver=True,
        stale_native_profile=True,
    )

    assert values["trusted"] == "0"
    # Mutation guard: bypassing the trusted-route gate writes this receipt and
    # starts a lease-backed driver with a fabricated context denominator.
    assert not (linked / ".claude" / "devops-epic" / "session-lease.env").exists()
    assert "Skipping stream lease and provider canary (untrusted codex route)." in result.stderr


def test_launcher_does_not_inherit_foreign_route_profile(tmp_path: Path) -> None:
    values, _, _, _, _ = _launch(
        tmp_path,
        ["--model", CURRENT_SOL],
        ambient_profile=("sol_lead", "claudex"),
    )

    assert values["profile"] == "native_codex"
    assert values["requested_profile"] == "native_codex"
    assert values["transport"] == "native_codex"
    assert values["trusted"] == "1"


def test_launcher_accepts_validated_main_checkout_with_separate_git_dir(
    tmp_path: Path,
) -> None:
    values, forwarded, _, primary, _ = _launch(
        tmp_path,
        [f"--model={CURRENT_SOL}"],
        separate_git_dir=True,
        provide_canonical_root=True,
    )

    assert values["canonical"] == os.fspath(primary)
    cd_index = forwarded.index("-C")
    assert forwarded[cd_index + 1] != os.fspath(primary)
    assert values["profile"] == "native_codex"


def test_launcher_rejects_canonical_root_from_another_repository(
    tmp_path: Path,
) -> None:
    primary, linked = _prepare_repo(tmp_path)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    assert _run(["git", "init", "-b", "main"], unrelated).returncode == 0

    env = launcher_environment()
    env["CODEX_CANONICAL_REPO_ROOT"] = os.fspath(unrelated)
    result = _run([os.fspath(linked / "start-codex.sh")], linked, env=env)

    assert result.returncode != 0
    assert "is not a checkout of this Git common directory" in result.stderr
    assert os.fspath(primary) not in result.stdout


def test_launcher_refuses_a_resolved_primary_that_is_not_on_main(tmp_path: Path) -> None:
    primary, linked = _prepare_repo(tmp_path)
    assert _run(["git", "checkout", "-qb", "wrong-primary"], primary).returncode == 0
    started = tmp_path / "codex-started"
    _write_executable(
        tmp_path / "home" / ".local" / "bin" / "codex",
        f"#!/usr/bin/env bash\ntouch {os.fspath(started)!r}\n",
    )
    env = launcher_environment()
    env.update(
        {
            "HOME": os.fspath(tmp_path / "home"),
            "CODEX_CANONICAL_REPO_ROOT": os.fspath(primary),
        }
    )

    result = _run([os.fspath(linked / "start-codex.sh")], linked, env=env)

    assert result.returncode == 1
    assert "canonical checkout must be on main" in result.stderr
    assert not started.exists()


def test_fresh_exact_rollover_is_exported_to_new_codex_task(tmp_path: Path) -> None:
    values, _, result, _, linked = _launch(
        tmp_path,
        ["--epic", "devops", "--model", CURRENT_SOL],
        driver=True,
        rollover="pending",
    )

    assert result.returncode == 0, result.stderr
    assert values["rollover_agent"] == "codex-devops"
    assert values["lineage"] == "lineage-launcher-fresh"
    assert values["rollover"] == "rollover-launcher-fresh"
    assert (linked / ".claude" / "devops-epic" / "session-lease.env").is_file()


@pytest.mark.parametrize("rollover", ["ambiguous", "resumed"])
def test_ambiguous_or_resumed_rollover_fails_before_lease_and_codex(tmp_path: Path, rollover: str) -> None:
    _, _, result, _, linked = _launch(
        tmp_path,
        ["--epic", "devops", "--model", CURRENT_SOL],
        driver=True,
        rollover=rollover,
        expect_success=False,
    )

    assert result.returncode == 1
    # Mutation guard: moving resolution below launcher_claim_driver_lease
    # creates this receipt before the rejection and fails the assertion.
    assert not (linked / ".claude" / "devops-epic" / "session-lease.env").exists()
    assert not (tmp_path / "capture.txt").exists()
    if rollover == "ambiguous":
        assert "MULTIPLE_LIVE_PENDING_ROLLOVERS" in result.stderr
    else:
        assert "already resumed; refusing to reuse it" in result.stderr


@pytest.mark.parametrize(
    ("checkout_kind", "configured"),
    [(kind, configured) for kind in ("primary", "forged", "linked") for configured in ("", "./relative-python", "absolute")],
)
def test_documented_wrapper_refuses_worktree_or_relative_interpreter(tmp_path: Path, checkout_kind: str, configured: str, host_layout) -> None:
    """Defect class: the installed-release lookup executing a checkout-local interpreter (#100).

    No local check tells a real primary from a checkout whose Git metadata was rewritten
    into a primary-shaped ``.git`` directory (``forged``), so every checkout kind needs the
    configured absolute interpreter, and that interpreter wins over the checkout's own
    planted ``.venv`` even in a real primary.
    """
    root = tmp_path / "checkout"
    root.mkdir()
    if checkout_kind == "primary":
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True,
                       env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    elif checkout_kind == "forged":
        for name in ("objects", "refs"):
            (root / ".git" / name).mkdir(parents=True)
        (root / ".git/HEAD").write_text("ref: refs/heads/main\n")
    else:
        (root / ".git").write_text("gitdir: unused\n")
    marker = tmp_path / "untrusted-executed"
    planted = f'#!/bin/sh\ntouch "{marker}"\nprintf "%s\\n" "{tmp_path / 'planted-package'}"\n'
    _write_executable(root / ".venv/bin/python", planted)
    _write_executable(root / "relative-python", planted)
    _write_executable(tmp_path / "planted-package/lib/launcher_core.sh", 'printf "planted-release-loaded\\n"\n')
    library = machinery_path("lib/project_interpreter.sh")
    wrapper = root / "start-codex.sh"
    _write_executable(
        wrapper,
        f"#!/bin/bash\nset -e\nsource {shlex.quote(str(library))}\nproject_host_context\nprintf 'trusted-release-loaded\\n'\n",
    )
    env = {**host_layout.env, "PATH": os.defpath}
    if configured:
        env["LU_PYTHON"] = str(host_layout.python) if configured == "absolute" else configured
    result = _run([str(wrapper), "--help"], root, env=env)
    assert not marker.exists()
    if configured == "absolute" and checkout_kind != "linked":
        assert result.returncode == 0, result.stderr
        assert result.stdout == "trusted-release-loaded\n"
    else:
        assert result.returncode == 2
        reason = "invalid_invocation_git" if configured == "absolute" else "missing_interpreter_binding"
        assert f"[{reason}]" in result.stderr
        assert result.stdout == ""
