"""Offline model-boundary checks for the native Codex diagnostic probe."""
import subprocess
from unittest.mock import patch

import pytest

from lu_machinery.agent_runtime import codex_hook_probe as probe
from lu_machinery.review import model_catalog


@pytest.fixture(params=["test-probe-sol", "test-probe-next"])
def probe_catalog(request, monkeypatch):
    model = request.param
    catalog = {
        "seats": {"openai_frontier": {"model_id": model}},
        "models": {model: {"lifecycle": "active", "transports": ["native_codex"]}},
    }
    monkeypatch.setattr(model_catalog, "load_model_catalog", lambda: catalog)
    return catalog


@pytest.mark.parametrize("explicit", [False, True])
def test_probe_pins_sol_low(tmp_path, explicit, probe_catalog, monkeypatch):
    expected = probe_catalog["seats"]["openai_frontier"]["model_id"]
    monkeypatch.delenv("CODEX_HOOK_PROBE_MODEL", raising=False)
    monkeypatch.setattr("sys.argv", ["probe"])
    assert probe.parse_args().model == expected
    model = expected if explicit else None
    with patch.object(probe, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
        probe._run_case(tmp_path, probe.PROBE_CASES[0], model, 1)
    command = run.call_args.args[0]
    assert command[command.index("--model") + 1] == expected
    assert 'model_reasoning_effort="low"' in command


@pytest.mark.parametrize("model", ["test-retired", "test-unknown", ""])
def test_probe_rejects_explicit_old_pin_before_process(tmp_path, model, probe_catalog):
    with (
        patch.object(probe, "_run") as run,
        pytest.raises(model_catalog.ModelCatalogError, match="codex_model_not_approved"),
    ):
        probe._run_case(tmp_path, probe.PROBE_CASES[0], model, 1)
    run.assert_not_called()


@pytest.mark.parametrize("source", ["environment", "argument", "catalog"])
def test_probe_rejects_environment_old_pin(monkeypatch, probe_catalog, source):
    monkeypatch.delenv("CODEX_HOOK_PROBE_MODEL", raising=False)
    if source == "environment":
        monkeypatch.setenv("CODEX_HOOK_PROBE_MODEL", "test-retired")
    elif source == "catalog":
        model = probe_catalog["seats"]["openai_frontier"]["model_id"]
        probe_catalog["models"][model]["lifecycle"] = "retired"
    monkeypatch.setattr("sys.argv", ["probe", "--model", "test-retired"] if source == "argument" else ["probe"])
    with pytest.raises(SystemExit) as exc:
        probe.parse_args()
    assert exc.value.code == 2


@pytest.mark.parametrize("assignment", [
    None, "model_context_window=1050000",
    "model_auto_compact_token_limit=450001", 'model_auto_compact_token_limit_scope="body_after_prefix"',
    'model="test-probe-sol"', 'model_reasoning_effort="medium"',
])
def test_cto_rejects_missing_or_substituted_launch_policy_before_inventory(tmp_path, assignment):
    args = probe.cto_codex_args()
    key = assignment.split("=", 1)[0] if assignment else "model_context_window"
    index = next(i for i, arg in enumerate(args) if arg.startswith(key + "="))
    if assignment is None:
        del args[index - 1:index + 1]
    else:
        args[index] = assignment
    with (
        patch.object(probe, "_app_server_inventory") as inventory,
        pytest.raises(probe.CtoCodexRefused, match="cto-codex-config-conflict"),
    ):
        probe.verify_cto_codex("codex", tmp_path, args)
    inventory.assert_not_called()


@pytest.mark.parametrize(("key", "value"), [
    ("model_context_window", None), ("model_context_window", 500000), ("model_context_window", 526316.0),
    ("model_auto_compact_token_limit", None), ("model_auto_compact_token_limit", 449999),
    ("model_auto_compact_token_limit_scope", None), ("model_auto_compact_token_limit_scope", "body_after_prefix"),
    ("model", "test-probe-sol"), ("model_catalog_json", "other.json"),
    ("model_post_turn_compact_threshold_percent", 50),
])
def test_cto_rejects_ignored_or_changed_effective_settings(tmp_path, monkeypatch, key, value):
    home = str(tmp_path / "home")
    monkeypatch.setenv("CODEX_HOME", home)
    config = {
        **probe.CTO_CODEX_SETTINGS,
        "projects": {str(tmp_path): {"trust_level": "trusted"}},
        "features": {"hooks": True, "code_mode": True},
        "chatgpt_base_url": "https://chatgpt.com/backend-api/",
    }
    if value is None:
        del config[key]
    else:
        config[key] = value
    inventory = {
        0: {"codexHome": home},
        2: {"config": config},
        3: {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True},
    }
    refusal = "conflict" if key in {"model_catalog_json", "model_post_turn_compact_threshold_percent"} else "mismatch"
    with (
        patch.object(probe, "_app_server_inventory", return_value=inventory),
        pytest.raises(probe.CtoCodexRefused, match=f"cto-codex-config-{refusal}"),
    ):
        probe.verify_cto_codex("codex", tmp_path, probe.cto_codex_args())


def test_probe_effort_override_reaches_codex_argv(tmp_path, monkeypatch, probe_catalog):
    """The diagnostic command must not silently send a fixed effort after a settings change."""
    overrides = tmp_path / "overrides"
    overrides.mkdir()
    (overrides / "agent_defaults.yaml").write_text("agents: {codex: {probe_effort: medium}}\n")
    monkeypatch.setenv("LU_CONFIG_DIR", str(overrides))
    with patch.object(probe, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
        probe._run_case(tmp_path, probe.PROBE_CASES[0], None, 1)
    assert 'model_reasoning_effort="medium"' in run.call_args.args[0]
