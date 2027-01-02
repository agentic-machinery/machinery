from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.lib.context_profiles import (
    CONFIG_PATH,
    ContextProfileError,
    load_registry,
    resolve_coordinator_profile,
    resolve_profile,
)
from tests.agents_extensions.test_context_hook_state_writes import (
    hook_case as hook_case,
)
from tests.agents_extensions.test_context_hook_state_writes import (
    run_hook,
)
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots

CURRENT_SOL = current_sol()

pytestmark = pytest.mark.usefixtures("_configured_profile_product")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RESOLVER = machinery_path('lib/context_profiles.py')
SHELL_RESOLVER = machinery_path('lib/profile_resolver.sh')
EXPECTED_ENV0_KEYS = {
    "PROFILE_ID",
    "TRANSPORT",
    "MAIN_MODEL_ID",
    "MAIN_CONTEXT_WINDOW_TOKENS",
    "AUTO_COMPACT_CAPACITY_TOKENS",
    "COLD_START_PROFILE",
    "COLD_START_BUDGET_TOKENS",
    "ROLLOVER_WARNING_PERCENTAGES",
    "ROLLOVER_MODE",
    "REQUESTED_PROFILE_ID",
    "REQUESTED_MODEL_ID",
    "RESOLUTION_REASON",
    "TRUSTED",
    "MODEL_MISMATCH",
    "EXPECTED_PROFILE_ID",
    "EXPECTED_MAIN_MODEL_ID",
    "EXPECTED_MAIN_CONTEXT_WINDOW_TOKENS",
}


def _write_registry(tmp_path: Path, profiles: dict[str, dict[str, object]]) -> Path:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        yaml.safe_dump({"version": 1, "profiles": profiles}, sort_keys=False),
        encoding="utf-8",
    )
    return path


def test_native_claude_warns_before_native_compaction_and_protects_prepared_handoff() -> None:
    """Late warnings miss the native trigger. A prepared handoff still needs PreCompact protection."""
    profile = load_registry(CONFIG_PATH)["profiles"]["native_claude"]
    resolved = resolve_profile("native_claude", "claude-opus-5-5")

    assert profile["rollover_warning_percentages"] == [25.0, 30.0, 35.0]
    assert profile["rollover_mode"] == "operator_restart"
    window = profile["main_context_window_tokens"]
    assert [int(window * pct / 100) for pct in profile["rollover_warning_percentages"]] == [
        250_000,
        300_000,
        350_000,
    ]
    assert resolved["trusted"]
    assert resolved["rollover_mode"] == "operator_restart"


def test_only_native_claude_declares_a_rollover_mode() -> None:
    """Every other profile keeps the default continuation behaviour unchanged."""
    raw = load_registry(CONFIG_PATH)["profiles"]

    assert [key for key, profile in raw.items() if "rollover_mode" in profile] == ["native_claude"]
    assert resolve_profile("sol_lead", CURRENT_SOL)["rollover_mode"] == "continuation"
    assert resolve_profile("kimicc_k3", "kimi-k3[1m]")["rollover_mode"] == "continuation"
    assert resolve_profile()["rollover_mode"] == "continuation"
    # A model mismatch falls back, so it can never inherit operator_restart.
    assert resolve_profile("native_claude", CURRENT_SOL)["rollover_mode"] == "continuation"


def test_registry_rejects_unknown_rollover_mode(tmp_path: Path) -> None:
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles["native_claude"]["rollover_mode"] = "wait"
    path = _write_registry(tmp_path, profiles)

    with pytest.raises(ContextProfileError, match="rollover_mode must be one of"):
        load_registry(path)


@pytest.mark.parametrize("model", ["gpt-6-luna", CURRENT_SOL])
def test_native_codex_profile_accepts_gpt6_and_rejects_other_models(model: str) -> None:
    trusted = resolve_profile("native_codex", model)
    mismatch = resolve_profile("native_codex", "gpt-5.6-terra")

    assert trusted["profile_id"] == "native_codex"
    assert trusted["transport"] == "native_codex"
    assert trusted["trusted"]
    assert trusted["main_model_id"] == model
    assert trusted["expected_main_model_id"] == model
    expected_window = load_registry(CONFIG_PATH)["profiles"]["native_codex"]["main_context_window_tokens"]
    assert trusted["main_context_window_tokens"] == expected_window
    assert mismatch["profile_id"] == "fallback"
    assert mismatch["resolution_reason"] == "model-mismatch"
    assert mismatch["expected_profile_id"] == "native_codex"


def test_kimicc_k3_256k_profile_is_distinct_from_the_1m_k3_profile() -> None:
    """k3-256k must never silently borrow the 1M kimicc_k3 window."""
    trusted = resolve_profile("kimicc_k3_256k", "kimi-k3-256k")
    alias = resolve_profile("kimicc_k3_256k", "k3-256k")
    mismatch = resolve_profile("kimicc_k3_256k", "kimi-k3[1m]")

    # PR #141 retires Kimi profiles. None of these spellings may claim a trusted window.
    for resolved in (trusted, alias, mismatch):
        assert resolved["profile_id"] == "fallback"
        assert not resolved["trusted"]
        assert resolved["main_context_window_tokens"] == 0
        assert resolved["resolution_reason"] == "unknown-profile"
        assert resolved["expected_profile_id"] is None


def test_resolution_fails_closed_without_trusted_route_metadata() -> None:
    missing = resolve_profile()
    unknown = resolve_profile("not-a-route", "claude-opus-4-8")
    mismatch = resolve_profile("native_claude", "gpt-5.6-sol")

    assert (missing["profile_id"], missing["resolution_reason"]) == (
        "fallback",
        "missing-profile",
    )
    assert (unknown["profile_id"], unknown["resolution_reason"]) == (
        "fallback",
        "unknown-profile",
    )
    assert (mismatch["profile_id"], mismatch["resolution_reason"]) == (
        "fallback",
        "model-mismatch",
    )
    assert missing["main_context_window_tokens"] == 0
    assert missing["auto_compact_capacity_tokens"] is None
    assert not missing["trusted"]
    assert mismatch["model_mismatch"]
    assert mismatch["expected_main_context_window_tokens"] == 1_000_000

    # An Astra profile can only bind an explicitly scoped CTO session.
    astra = "gpt-6.3-astra"
    for profile, model, seat, reason in (
        ("native_codex", astra, None, "model-mismatch"),
        ("native_codex", astra, "cto", "seat-mismatch"),
        ("native_codex_cto", astra, None, "seat-mismatch"),
        ("native_codex_cto", astra, "driver", "seat-mismatch"),
        ("native_codex_cto", None, "cto", "missing-model"),
        ("native_codex_cto", CURRENT_SOL, "cto", "model-mismatch"),
    ):
        refused = resolve_profile(profile, model, seat=seat)
        assert (refused["profile_id"], refused["resolution_reason"], refused["trusted"]) == (
            "fallback", reason, False,
        )


@pytest.mark.parametrize(
    ("model_id", "expected_profile"),
    [
        ("claude-opus-4-8", "native_claude"),
        ("claude-sonnet-5", "native_claude"),
        ("opus", "native_claude"),
    ],
)
def test_native_profile_matches_model_family(
    model_id: str, expected_profile: str
) -> None:
    resolved = resolve_profile("native_claude", model_id)

    assert resolved["profile_id"] == expected_profile
    assert resolved["trusted"]
    assert resolved["main_context_window_tokens"] == 1_000_000
    assert resolved["auto_compact_capacity_tokens"] is None


def test_registry_rejects_compact_budget_over_ten_percent(tmp_path: Path) -> None:
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles["sol_lead"]["cold_start_budget_tokens"] = 27_201
    path = _write_registry(tmp_path, profiles)

    with pytest.raises(ContextProfileError, match="cannot exceed 10%"):
        load_registry(path)


def test_registry_rejects_emergency_warning_after_auto_compaction(
    tmp_path: Path,
) -> None:
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles["sol_lead"]["rollover_warning_percentages"] = [75.0, 85.0, 95.0]
    path = _write_registry(tmp_path, profiles)

    with pytest.raises(ContextProfileError, match="must fire before"):
        load_registry(path)


def test_env0_output_is_exact_allow_list() -> None:
    result = subprocess.run(
        [
            sys.executable,
            os.fspath(RESOLVER),
            "--profile",
            "sol_lead",
            "--model",
            CURRENT_SOL,
            "--format",
            "env0",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    fields = result.stdout.split(b"\0")
    assert fields[-1] == b""
    pairs = dict(zip(fields[0:-1:2], fields[1:-1:2], strict=True))

    assert {key.decode() for key in pairs} == EXPECTED_ENV0_KEYS
    assert pairs[b"PROFILE_ID"] == b"sol_lead"
    assert pairs[b"MAIN_CONTEXT_WINDOW_TOKENS"] == b"272000"
    assert pairs[b"AUTO_COMPACT_CAPACITY_TOKENS"] == b"258400"
    assert pairs[b"TRUSTED"] == b"1"
    assert pairs[b"ROLLOVER_MODE"] == b"continuation"
    assert b"export " not in result.stdout


def test_shell_resolver_exports_only_project_private_fields() -> None:
    command = f"""
        set -euo pipefail
        PROJECT_DIR={shlex.quote(os.fspath(PROJECT_ROOT))}
        LEARN_UKRAINIAN_PYTHON={shlex.quote(sys.executable)}
        env | LC_ALL=C sort
        printf '%s\n' '__AFTER_PROFILE_RESOLUTION__'
        source {shlex.quote(os.fspath(SHELL_RESOLVER))}
        if resolve_context_profile native_codex_cto gpt-6.3-astra driver; then exit 23; fi
        [[ ! -v LEARN_UKRAINIAN_PROFILE_ID ]]
        CLAUDE_PROFILE_RESOLVER_PY=/dev/null resolve_context_profile native_codex_cto gpt-6.3-astra cto
        env | LC_ALL=C sort
    """
    result = subprocess.run(
        ["bash", "-c", command],
        check=True,
        capture_output=True,
        text=True,
        env={
            "HOME": os.environ["HOME"],
            "PATH": os.environ["PATH"],
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        },
        timeout=30,
    )
    before_output, after_output = result.stdout.split(
        "__AFTER_PROFILE_RESOLUTION__\n", 1
    )
    before = dict(
        line.split("=", 1)
        for line in before_output.splitlines()
        if "=" in line
    )
    after = dict(
        line.split("=", 1)
        for line in after_output.splitlines()
        if "=" in line
    )
    exported = {
        key: value
        for key, value in after.items()
        if key.startswith("LEARN_UKRAINIAN_")
    }

    assert set(after) - set(before) == set(exported)
    assert set(exported) == {f"LEARN_UKRAINIAN_{key}" for key in EXPECTED_ENV0_KEYS}
    assert "context-profile refusal: seat-mismatch" in result.stderr
    assert exported["LEARN_UKRAINIAN_PROFILE_ID"] == "native_codex_cto"
    assert exported["LEARN_UKRAINIAN_MAIN_MODEL_ID"] == "gpt-6.3-astra"
    assert exported["LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS"] == "1050000"
    assert exported["LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS"] == "450000"
    assert exported["LEARN_UKRAINIAN_COLD_START_BUDGET_TOKENS"] == "100000"
    assert exported["LEARN_UKRAINIAN_TRUSTED"] == "1"
    assert "eval " not in SHELL_RESOLVER.read_text(encoding="utf-8")


def _run_with_old_resolver(
    tmp_path: Path,
    *,
    omitted: str,
    profile_id: str = "native_claude",
    model_id: str = "claude-opus-5-5",
    contract_missing: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Pair this parser with a resolver that predates a field, as a launcher
    pointing CLAUDE_PROFILE_RESOLVER_PY at another checkout can (#8511)."""
    project_dir = Path(os.environ["LU_PRODUCT_ROOT"])
    shell = SHELL_RESOLVER
    if contract_missing:
        # A release with its shell and interpreter library, but no profile contract.
        lib = tmp_path / "incomplete-release/lu_machinery/lib"
        lib.mkdir(parents=True)
        shell = lib / "profile_resolver.sh"
        shutil.copy2(SHELL_RESOLVER, shell)
        shutil.copy2(machinery_path("lib/project_interpreter.sh"), lib / "project_interpreter.sh")
    old_resolver = tmp_path / "old_context_profiles.py"
    fields = {key: "x" for key in EXPECTED_ENV0_KEYS if key != omitted}
    fields["PROFILE_ID"] = profile_id
    old_resolver.write_text(
        "import sys\n"
        f"for key, value in {sorted(fields.items())!r}:\n"
        "    sys.stdout.write(key + '\\0' + value + '\\0')\n",
        encoding="utf-8",
    )
    command = f"""
        set -uo pipefail
        PROJECT_DIR={shlex.quote(os.fspath(project_dir))}
        LEARN_UKRAINIAN_PYTHON={shlex.quote(sys.executable)}
        CLAUDE_PROFILE_RESOLVER_PY={shlex.quote(os.fspath(old_resolver))}
        source {shlex.quote(os.fspath(shell))}
        resolve_context_profile native_claude {shlex.quote(model_id)} || exit 7
        printf '%s|%s\\n' "$LEARN_UKRAINIAN_PROFILE_ID" "$LEARN_UKRAINIAN_ROLLOVER_MODE"
    """
    return subprocess.run(
        ["bash", "-c", command],
        capture_output=True,
        text=True,
        env={"HOME": os.environ["HOME"], "PATH": os.environ["PATH"], "TMPDIR": os.fspath(tmp_path)},
        timeout=30,
        check=False,
    )


def test_old_resolver_without_rollover_mode_takes_it_from_the_current_contract(tmp_path: Path) -> None:
    """A resolver that predates ROLLOVER_MODE must not silently downgrade native
    Claude to continuation; the mode comes from this checkout's profile YAML."""
    result = _run_with_old_resolver(tmp_path, omitted="ROLLOVER_MODE")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "native_claude|operator_restart\n"


@pytest.mark.parametrize("case", ["profile_disagrees", "contract_missing"])
def test_old_resolver_without_rollover_mode_fails_loudly_when_contract_cannot_answer(
    tmp_path: Path, case: str
) -> None:
    if case == "profile_disagrees":
        result = _run_with_old_resolver(tmp_path, omitted="ROLLOVER_MODE", profile_id="sol_lead")
    else:
        result = _run_with_old_resolver(tmp_path, omitted="ROLLOVER_MODE", contract_missing=True)

    assert result.returncode == 7
    assert result.stdout == ""
    assert "omitted ROLLOVER_MODE and the current contract could not supply it" in result.stderr


def test_shell_resolver_rejects_any_other_missing_field(tmp_path: Path) -> None:
    result = _run_with_old_resolver(tmp_path, omitted="TRUSTED")

    assert result.returncode == 7
    assert "invalid field stream" in result.stderr


@pytest.fixture
def _configured_profile_product(configured_roots, monkeypatch):
    """Use the shared empty product tree, with the profile contract in the wheel."""
    monkeypatch.setattr(sys.modules[__name__], "PROJECT_ROOT", configured_roots.product)


@pytest.mark.parametrize("bad_limit", [-1, True, 2.5])
def test_invalid_compact_count_cannot_trigger_handover(tmp_path, bad_limit):
    profiles = load_registry(CONFIG_PATH)["profiles"]
    assert profiles["native_claude"]["compact_count_backstop"] == 0
    profiles["native_claude"]["compact_count_backstop"] = bad_limit
    with pytest.raises(ContextProfileError, match="compact_count_backstop"):
        load_registry(_write_registry(tmp_path, profiles))


def test_native_warning_captures_decisions_without_triggering_restart(hook_case):
    """The final warning must not revive mandatory handoff or Claude recall minting."""
    _, env, payload = hook_case
    env.update(SESSION_EPIC="devops", SESSION_STREAM_HARNESS="claude-code")
    event = json.loads(payload)
    record = Path(env["LU_STATE_ROOT"]) / ".agent/sessions" / f"{event['session_id']}.json"
    profile = load_registry(CONFIG_PATH)["profiles"]["native_claude"]
    record.write_text(json.dumps({**json.loads(record.read_text()), "effective_profile_id": "native_claude",
                                  "rollover_warning_percentages": profile["rollover_warning_percentages"]}))
    Path(event["transcript_path"]).write_text(json.dumps(
        {"type": "assistant", "message": {"usage": {"input_tokens": 350000}}}
    ) + "\n")
    message = json.loads(run_hook(hook_case))["hookSpecificOutput"]["additionalContext"]
    assert "Save current decisions" in message and "Keep working in small steps." in message
    assert "mint" not in message.lower() and "recall" not in message.lower()
    assert "HANDOFF-DONE" not in message and "restart" not in message
    assert run_hook(hook_case, "context-rollover-guard.sh") == ""


@pytest.mark.parametrize(("agent", "model", "profile_id", "expected_boundary", "expected_hard", "expected_compactions"), [
    ("codex", CURRENT_SOL, "native_codex", 460_000, 470_000, 4),
    ("claude", "claude-opus-5-5", "native_claude", 380_000, 390_000, 4),
    ("agy", "gemini-4-neon-high", "native_agy", 400_000, 460_000, None),
])
def test_each_coordinator_harness_binds_its_configured_handoff_boundary(
    agent, model, profile_id, expected_boundary, expected_hard, expected_compactions
) -> None:
    """Defect class: a coordinator harness runs without its agreed per-profile boundary, or with another one (#2952, #3977, #4272)."""
    profile = resolve_coordinator_profile(agent, model)
    assert profile is not None
    assert (
        profile["profile_id"],
        profile["coordinator_handoff_tokens"],
        profile["coordinator_handoff_hard_tokens"],
        profile.get("coordinator_handoff_compactions"),
    ) == (profile_id, expected_boundary, expected_hard, expected_compactions)


def test_coordinator_boundary_leaves_cto_and_worker_profiles_alone() -> None:
    """Defect class: the CTO seat, another route or a crossed agent and model inherits the coordinator boundary."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    bound = {key for key, profile in profiles.items() if "coordinator_handoff_tokens" in profile}
    assert bound == {"native_codex", "native_claude", "native_agy"}
    for agent, model in (("codex", "gpt-6.3-astra"), ("codex", "claude-opus-5-5"), ("agy", "claude-opus-5-5"),
                         ("cursor", CURRENT_SOL), ("codex", None), (None, CURRENT_SOL)):
        assert resolve_coordinator_profile(agent, model) is None
    # The policies every other consumer of these two profiles reads are unchanged.
    assert profiles["native_codex"]["rollover_warning_percentages"] == [75.0, 85.0, 92.0]
    assert profiles["native_claude"]["rollover_warning_percentages"] == [25.0, 30.0, 35.0]
    assert profiles["native_codex_cto"]["auto_compact_capacity_tokens"] == 450_000


@pytest.mark.parametrize(("profile_id", "value"), [
    ("native_codex", 0), ("native_codex", True), ("native_codex", 500_000), ("native_codex", "460000"),
    ("native_codex_cto", 200_000), ("sol_lead", 200_000), ("fallback", 200_000),
])
def test_registry_rejects_an_unusable_coordinator_boundary(tmp_path: Path, profile_id, value) -> None:
    """Defect class: a boundary that can never or always fire, or one on a seat with its own policy, loads."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles[profile_id]["coordinator_handoff_tokens"] = value
    with pytest.raises(ContextProfileError, match="coordinator_handoff_tokens"):
        load_registry(_write_registry(tmp_path, profiles))


@pytest.mark.parametrize(("profile_id", "field", "value"), [
    ("native_codex", "coordinator_handoff_grace_seconds", 0),
    ("native_codex", "coordinator_handoff_grace_seconds", -10),
    ("native_codex", "coordinator_handoff_grace_seconds", True),
    ("native_codex", "coordinator_handoff_grace_seconds", "600"),
    ("native_codex_cto", "coordinator_handoff_grace_seconds", 600),
    ("fallback", "coordinator_handoff_grace_seconds", 600),
    ("native_codex", "coordinator_handoff_hard_tokens", 460_000),
    ("native_codex", "coordinator_handoff_hard_tokens", 459_999),
    ("native_codex", "coordinator_handoff_hard_tokens", 500_000),
    ("native_codex", "coordinator_handoff_hard_tokens", True),
    ("native_codex", "coordinator_handoff_hard_tokens", "470000"),
    ("native_claude", "coordinator_handoff_hard_tokens", 260_000),
    ("native_claude", "coordinator_handoff_hard_tokens", 380_000),
    ("native_claude", "coordinator_handoff_hard_tokens", 1_000_000),
    ("native_agy", "coordinator_handoff_hard_tokens", 260_000),
    ("native_agy", "coordinator_handoff_hard_tokens", 400_000),
    ("native_agy", "coordinator_handoff_hard_tokens", 1_000_000),
    ("native_codex_cto", "coordinator_handoff_hard_tokens", 260_000),
    ("fallback", "coordinator_handoff_hard_tokens", 260_000),
])
def test_registry_rejects_invalid_coordinator_grace_or_hard_ceiling(
    tmp_path: Path, profile_id: str, field: str, value: object
) -> None:
    """Defect class: malformed or out-of-bounds coordinator grace or hard ceiling loads silently (#2952)."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles[profile_id][field] = value
    with pytest.raises(ContextProfileError, match=field):
        load_registry(_write_registry(tmp_path, profiles))


@pytest.mark.parametrize("profile_id", ["native_codex", "native_claude", "native_agy"])
def test_registry_requires_hard_ceiling_for_every_coordinator_profile(
    tmp_path: Path, profile_id: str
) -> None:
    """Defect class: a coordinator profile omits coordinator_handoff_hard_tokens and falls back to a hard-coded ceiling (#2952)."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    del profiles[profile_id]["coordinator_handoff_hard_tokens"]
    with pytest.raises(ContextProfileError, match="coordinator_handoff_hard_tokens"):
        load_registry(_write_registry(tmp_path, profiles))


@pytest.mark.parametrize(("profile_id", "value"), [
    ("native_claude", 0),
    ("native_claude", -1),
    ("native_claude", True),
    ("native_claude", "4"),
    ("native_codex", 0),
    ("native_codex_cto", 4),
])
def test_registry_rejects_invalid_coordinator_handoff_compactions(
    tmp_path: Path, profile_id: str, value: object
) -> None:
    """Defect class: malformed, non-positive, or non-coordinator coordinator_handoff_compactions loads silently (#3977)."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles[profile_id]["coordinator_handoff_compactions"] = value
    with pytest.raises(ContextProfileError, match="coordinator_handoff_compactions"):
        load_registry(_write_registry(tmp_path, profiles))


@pytest.mark.parametrize(("profile_id", "value"), [
    ("native_codex", 0),
    ("native_codex", -1),
    ("native_codex", True),
    ("native_codex", "450000"),
    ("native_codex", 500_000),
    ("native_claude", 0),
    ("native_claude", 1_000_000),
    ("native_codex_cto", 450_000),
    ("sol_lead", 250_000),
])
def test_registry_rejects_invalid_coordinator_auto_compact_tokens(
    tmp_path: Path, profile_id: str, value: object
) -> None:
    """Defect class: malformed, out-of-bounds, or non-coordinator coordinator_auto_compact_tokens loads silently (#4272)."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles[profile_id]["coordinator_auto_compact_tokens"] = value
    with pytest.raises(ContextProfileError, match="coordinator_auto_compact_tokens"):
        load_registry(_write_registry(tmp_path, profiles))


@pytest.mark.parametrize(("profile_id", "field", "value"), [
    ("native_codex", "coordinator_post_compact_handoff_tokens", 0),
    ("native_codex", "coordinator_post_compact_handoff_tokens", True),
    ("native_codex", "coordinator_post_compact_handoff_tokens", 450_000),
    ("native_codex", "coordinator_post_compact_handoff_tokens", 460_000),
    ("native_codex", "coordinator_post_compact_hard_tokens", 425_000),
    ("native_codex", "coordinator_post_compact_hard_tokens", 450_000),
    ("native_codex", "coordinator_post_compact_hard_tokens", True),
    ("native_claude", "coordinator_post_compact_handoff_tokens", 0),
    ("native_claude", "coordinator_post_compact_handoff_tokens", 380_000),
    ("native_claude", "coordinator_post_compact_hard_tokens", 330_000),
    ("native_claude", "coordinator_post_compact_hard_tokens", 380_000),
    ("native_agy", "coordinator_post_compact_handoff_tokens", 300_000),
    ("native_agy", "coordinator_post_compact_hard_tokens", 320_000),
])
def test_registry_rejects_invalid_coordinator_post_compact_limits(
    tmp_path: Path, profile_id: str, field: str, value: object
) -> None:
    """Defect class: malformed, out-of-order, or non-compacting post-compaction handoff limits load silently (#4272)."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles[profile_id][field] = value
    with pytest.raises(ContextProfileError, match=field):
        load_registry(_write_registry(tmp_path, profiles))


def test_registry_accepts_optional_null_or_positive_post_compact_thresholds(
    tmp_path: Path,
) -> None:
    """Defect class: profile validator rejects optional null or tuned positive post-compact thresholds."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles["native_claude"]["post_compact_base_warning_tokens"] = 180_000
    profiles["native_claude"]["compact_count_backstop"] = None
    loaded = load_registry(_write_registry(tmp_path, profiles))["profiles"]["native_claude"]
    assert loaded["post_compact_base_warning_tokens"] == 180_000
    assert loaded["compact_count_backstop"] is None

    profiles["native_claude"]["post_compact_base_warning_tokens"] = None
    profiles["native_claude"]["compact_count_backstop"] = 3
    loaded_alt = load_registry(_write_registry(tmp_path, profiles))["profiles"]["native_claude"]
    assert loaded_alt["post_compact_base_warning_tokens"] is None
    assert loaded_alt["compact_count_backstop"] == 3


@pytest.mark.parametrize(
    ("profile_id", "value"),
    [
        ("native_claude", 0),
        ("native_claude", -1),
        ("native_claude", True),
        ("native_claude", "150000"),
        ("native_claude", 1_000_000),
        ("fallback", 150_000),
    ],
)
def test_registry_rejects_invalid_post_compact_base_warning_tokens(
    tmp_path: Path, profile_id: str, value: object
) -> None:
    """Defect class: an invalid or out-of-window post_compact_base_warning_tokens silently loads into the registry."""
    profiles = load_registry(CONFIG_PATH)["profiles"]
    profiles[profile_id]["post_compact_base_warning_tokens"] = value
    with pytest.raises(ContextProfileError, match="post_compact_base_warning_tokens"):
        load_registry(_write_registry(tmp_path, profiles))


def test_native_grok_cto_profile_requires_cto_seat_and_rejects_fast_variants() -> None:
    """Defect class: native_grok_cto admits a non-CTO seat or a fast Grok variant (AC-01, AC-03)."""
    canonical = resolve_profile("native_grok_cto", "xai-grok5", seat="cto")
    assert canonical["trusted"] is True
    assert canonical["profile_id"] == "native_grok_cto"
    assert canonical["transport"] == "native_grok"
    assert canonical["main_model_id"] == "xai-grok5"
    assert canonical["main_context_window_tokens"] == 1_000_000

    observed = resolve_profile("native_grok_cto", "grok-5-build", seat="cto")
    assert observed["trusted"] is True
    assert observed["main_model_id"] == "grok-5-build"
    assert observed["expected_main_model_id"] == "grok-5-build"

    for model, seat, reason in (
        ("grok-5-fast", "cto", "model-mismatch"),
        ("grok-5[fast=true]", "cto", "model-mismatch"),
        ("grok-4.7", "cto", "model-mismatch"),
        ("xai-grok5", None, "seat-mismatch"),
        ("xai-grok5", "driver", "seat-mismatch"),
        (None, "cto", "missing-model"),
    ):
        refused = resolve_profile("native_grok_cto", model, seat=seat)
        assert (refused["profile_id"], refused["resolution_reason"], refused["trusted"]) == (
            "fallback", reason, False,
        )
    assert resolve_coordinator_profile("grok", "xai-grok5") is None
