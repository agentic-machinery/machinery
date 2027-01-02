"""Tests for live config reload across caches and review config overrides (agentic-machinery/machinery#2358).

Each test names the defect class it catches (docs/best-practices/test-quality.md).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import model_stats_router, model_stats_rows, panel_values, runtime_router
from lu_machinery.api.main import app
from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError, load_config
from lu_machinery.orchestration import dispatch_admission, merge_queue_keeper
from lu_machinery.review import findings_db, record_cf_verdict, reviewer_resolver, second_seat, tiers


def _make_override_dir(tmp_path: Path, name: str = "overrides") -> Path:
    d = tmp_path / name
    d.mkdir(mode=0o700)
    return d


def _write_override(directory: Path, name: str, content: str, mode: int = 0o600) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def _write_recent_review_ledger(
    batch_state_dir: Path,
    *,
    task_id: str,
    model: str,
    published_at: datetime,
) -> None:
    stats_dir = batch_state_dir / "model-stats"
    stats_dir.mkdir(parents=True, exist_ok=True)
    head = "a" * 40
    (stats_dir / "publications.jsonl").write_text(
        json.dumps(
            {
                "schema": "review-publication.v1",
                "task_id": task_id,
                "repository": "agentic-machinery/machinery",
                "pr": 999,
                "head": head,
                "verdict": "APPROVED",
                "published_at": published_at.isoformat().replace("+00:00", "Z"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (stats_dir / "rows.jsonl").write_text(
        json.dumps(
            {
                "schema": "model-stats-row.v1",
                "task_id": task_id,
                "harness": "codex",
                "model": model,
                "effort": "high",
                "role": "review",
                "class": "infra/critical",
                "status": "done",
                "repo": "machinery",
                "repository": "agentic-machinery/machinery",
                "tokens": {"fresh_input": 100, "cached_input": 50, "output": 25},
                "pr": 999,
                "pinned_head": head,
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_panel_values_catalog_cache_reloads_on_override_edit_and_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: panel_values._catalog lru_cache serves stale model_catalog.yaml after edit or removal."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    assert panel_values.model("gpt-6.2-sol-live-alias") is None

    override = _write_override(
        override_dir,
        "model_catalog.yaml",
        "models:\n  gpt-6.2-sol:\n    aliases:\n      - gpt-6.2-sol-live-alias\n",
    )
    assert panel_values.model("gpt-6.2-sol-live-alias") == "gpt-6.2-sol"

    override.unlink()
    assert panel_values.model("gpt-6.2-sol-live-alias") is None


def test_runtime_router_agents_and_monitor_app_reload_agent_defaults_without_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: runtime_router _registry_models or _ADAPTER_ROSTER_CACHE serves stale default_model in Monitor."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    base_ctx = app.state.ctx
    ctx = base_ctx.with_roots(batch_state_dir=tmp_path / "batch_state")
    monkeypatch.setattr(app.state, "ctx", ctx)
    runtime_router._ADAPTER_ROSTER_CACHE.clear()

    client = TestClient(app, raise_server_exceptions=False)
    first = client.get("/api/runtime/agents")
    assert first.status_code == 200
    codex_before = next(a for a in first.json()["agents"] if a["name"] == "codex")
    packaged_default = codex_before["default_model"]
    assert packaged_default == "gpt-6.2-sol"

    override = _write_override(
        override_dir,
        "agent_defaults.yaml",
        "agents:\n  codex:\n    default_model: gpt-6-luna\n",
    )
    updated = client.get("/api/runtime/agents")
    assert updated.status_code == 200
    codex_updated = next(a for a in updated.json()["agents"] if a["name"] == "codex")
    assert codex_updated["default_model"] == "gpt-6-luna"

    override.unlink()
    restored = client.get("/api/runtime/agents")
    assert restored.status_code == 200
    codex_restored = next(a for a in restored.json()["agents"] if a["name"] == "codex")
    assert codex_restored["default_model"] == packaged_default


def test_model_stats_rows_caches_reload_without_refresh_readings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: model_stats_rows lru_cache wrappers serve stale catalog, retired aliases, or data classes."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    model_stats_rows.refresh_readings()

    # Prime every cache in model_stats_rows against packaged defaults.
    baseline_catalog = model_stats_rows.model_catalog_reading()
    assert baseline_catalog is not None
    assert "live-reload-sol-alias" not in (baseline_catalog["models"]["gpt-6.2-sol"].get("aliases") or [])
    assert model_stats_rows.model_id("live-reload-sol-alias") == "live-reload-sol-alias"
    assert model_stats_rows.retired_subscription_model("live-retired-alias") is False
    assert "public-docs" in model_stats_rows._public_data_classes()

    override = _write_override(
        override_dir,
        "model_catalog.yaml",
        (
            "models:\n"
            "  gpt-6.2-sol:\n"
            "    aliases:\n"
            "      - live-reload-sol-alias\n"
            "  subq-savant-1.4:\n"
            "    data_classes:\n"
            "      public-docs: false\n"
            "  kimi-code/k3:\n"
            "    aliases:\n"
            "      - live-retired-alias\n"
        ),
    )

    # Without calling refresh_readings(), every cached helper must observe the new override.
    assert model_stats_rows.model_id("live-reload-sol-alias") == "gpt-6.2-sol"
    assert model_stats_rows.retired_subscription_model("live-retired-alias") is True
    assert "public-docs" not in model_stats_rows._public_data_classes()

    override.unlink()
    assert model_stats_rows.model_id("live-reload-sol-alias") == "live-reload-sol-alias"
    assert model_stats_rows.retired_subscription_model("live-retired-alias") is False
    assert "public-docs" in model_stats_rows._public_data_classes()


def test_model_stats_router_caches_reload_without_collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: model_stats_router _catalog_models/_known_models/_model_runtime_levels serve stale catalog."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    model_stats_rows.refresh_readings()

    # Prime router caches on packaged defaults.
    assert model_stats_router.identity("gpt-6.2-sol-canary") == "not_in_catalog"
    assert model_stats_router.metric_model("gpt-6.2-sol-canary") == model_stats_router.OTHER
    assert "medium" not in model_stats_router._model_runtime_levels("gpt-6.2-sol")

    override = _write_override(
        override_dir,
        "model_catalog.yaml",
        (
            "models:\n"
            "  gpt-6.2-sol:\n"
            "    runtime_model_ids:\n"
            "      - gpt-6.2-sol-medium\n"
            "  gpt-6.2-sol-canary:\n"
            "    family: openai\n"
            "    tier: frontier_practical\n"
            "    lifecycle: active\n"
            "    roles: [implementation]\n"
            "    transports: [native_codex]\n"
            "    strengths: [canary]\n"
            "    weaknesses: [canary]\n"
            "    notes: live reload test model\n"
            "    sources: ['https://example.com/canary']\n"
        ),
    )

    assert model_stats_router.identity("gpt-6.2-sol-canary") == "catalog"
    assert model_stats_router.metric_model("gpt-6.2-sol-canary") == "gpt-6.2-sol-canary"
    assert "medium" in model_stats_router._model_runtime_levels("gpt-6.2-sol")

    override.unlink()
    assert model_stats_router.identity("gpt-6.2-sol-canary") == "not_in_catalog"
    assert model_stats_router.metric_model("gpt-6.2-sol-canary") == model_stats_router.OTHER
    assert "medium" not in model_stats_router._model_runtime_levels("gpt-6.2-sol")


def test_reviewer_resolver_derived_cache_reloads_when_codex_default_account_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: reviewer_resolver._current_derived_views serves stale quota_bucket after agent_defaults edit."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    # Packaged default codex account is 'sub' -> quota_bucket 'codex:a'.
    assert reviewer_resolver.REVIEW_CANDIDATES["openai_astra_reviewer"].quota_bucket == "codex:a"

    # Change ONLY agent_defaults.yaml (leaving model_catalog.yaml untouched).
    override = _write_override(
        override_dir,
        "agent_defaults.yaml",
        "accounts:\n  codex:\n    default: b-sub\n",
    )
    assert reviewer_resolver.REVIEW_CANDIDATES["openai_astra_reviewer"].quota_bucket == "codex:b"
    assert reviewer_resolver.REVIEW_CANDIDATES["openai_astra_reviewer"].credential_bucket == "codex:b"

    override.unlink()
    assert reviewer_resolver.REVIEW_CANDIDATES["openai_astra_reviewer"].quota_bucket == "codex:a"
    assert reviewer_resolver.REVIEW_CANDIDATES["openai_astra_reviewer"].credential_bucket == "codex:a"


def test_review_tiers_override_live_reload_removal_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: review_tiers.yaml ignores runtime overrides, caches stale tiers, or fails open on bad YAML."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    tiers.clear_table_cache()

    ordinary_row = [{"filename": "custom_area/module.py", "status": "modified"}]
    assert tiers.classify_pr_files(ordinary_row) == "medium"

    # Override: promote custom_area/** to high via tiers.high override, and test default tier override.
    override = _write_override(
        override_dir,
        "review_tiers.yaml",
        "default: high\n",
    )
    assert tiers.classify_pr_files(ordinary_row) == "high"
    # Removing an ordinary file must NOT downgrade to low when default is raised to high.
    assert tiers.classify_pr_files([{"filename": "custom_area/old.py", "status": "removed"}]) == "high"

    # Update override in place: restore default medium, explicitly add custom_area/** to high.
    packaged_high = load_config("review_tiers.yaml", env={}).data["tiers"]["high"]
    override.write_text(
        json.dumps({"default": "medium", "tiers": {"high": [*packaged_high, "custom_area/**"]}}),
        encoding="utf-8",
    )
    assert tiers.classify_pr_files(ordinary_row) == "high"
    assert tiers.classify_pr_files([{"filename": "other_area/module.py", "status": "modified"}]) == "medium"

    # Invalid override raises ConfigOverrideError loudly via load_config and fails closed to 'high' in classifier.
    override.write_text("default: trivial\n", encoding="utf-8")
    with pytest.raises(ConfigOverrideError) as exc_info:
        load_config("review_tiers.yaml", override_dir=override_dir)
    assert exc_info.value.key_path == "default"
    assert tiers.classify_pr_files(ordinary_row) == "high"

    # Removal restores packaged defaults live.
    override.unlink()
    assert tiers.classify_pr_files(ordinary_row) == "medium"


def test_review_tiers_override_cannot_widen_merge_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: runtime review_tiers.yaml override lowers ordinary code to low/trivial or drops high patterns."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    tiers.clear_table_cache()

    script_row = [{"filename": "scripts/foo.py", "status": "modified"}]
    readme_row = [{"filename": "README.md", "status": "modified"}]
    assert tiers.classify_pr_files(script_row, repository="agentic-machinery/machinery") == "medium"
    assert tiers.classify_pr_files(readme_row, repository="agentic-machinery/machinery") == "trivial"

    # Narrowing trivial (removing README.md while keeping another packaged trivial entry) is allowed.
    override = _write_override(
        override_dir,
        "review_tiers.yaml",
        "tiers:\n  trivial:\n    - LICENSE\n",
    )
    assert tiers.classify_pr_files(readme_row, repository="agentic-machinery/machinery") == "low"

    # Every widening attempt must be refused by load_config and fail closed to 'high' in classify_pr_files.
    widening_cases = (
        ("default: low\n", "default"),
        ("default: low\ntiers:\n  trivial:\n    - scripts/**\n", "default"),
        ("tiers:\n  trivial:\n    - README.md\n    - scripts/**\n", "tiers.trivial"),
        ("tiers:\n  low:\n    - docs/**\n    - scripts/**\n", "tiers.low"),
        ("tiers:\n  high:\n    - .github/**\n", "tiers.high"),
        ("tiers:\n  ukrainian-content:\n    - curriculum/**\n", "tiers.ukrainian-content"),
        ("release_version_files:\n  scripts/foo.py: machinery-lock\n", "release_version_files"),
    )
    for body, expected_key in widening_cases:
        override.write_text(body, encoding="utf-8")
        with pytest.raises(ConfigOverrideError) as exc_info:
            load_config("review_tiers.yaml", override_dir=override_dir)
        assert exc_info.value.key_path == expected_key
        assert tiers.classify_pr_files(script_row, repository="agentic-machinery/machinery") == "high"

    override.unlink()
    assert tiers.classify_pr_files(script_row, repository="agentic-machinery/machinery") == "medium"
    assert tiers.classify_pr_files(readme_row, repository="agentic-machinery/machinery") == "trivial"


def test_review_budget_policy_overrides_rounds_and_recent_window_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: record_cf_verdict or reviewer_resolver hardcodes round cap or rotation window instead of config_layer."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    record_cf_verdict.clear_review_budget_policy_cache()
    reviewer_resolver.clear_recent_review_window_cache()

    # Packaged defaults: 3 rounds for unlisted repo, 5 for kube-dojo, 7-day rotation window.
    assert record_cf_verdict.repository_review_rounds("agentic-machinery/machinery") == 3
    assert record_cf_verdict.repository_review_rounds("kube-dojo/kube-dojo.github.io") == 5
    assert reviewer_resolver.default_recent_review_window_days() == 7

    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    batch_state_dir = tmp_path / "batch_state"
    _write_recent_review_ledger(
        batch_state_dir,
        task_id="rev-3d-ago",
        model="gpt-6.2-sol",
        published_at=now - timedelta(days=3),
    )
    assert reviewer_resolver.read_recent_review_counts(batch_state_dir, now=now) == {"gpt-6.2-sol": 1}

    override = _write_override(
        override_dir,
        "review_budget_policy.yaml",
        (
            "default_review_rounds: 4\n"
            "recent_review_window_days: 1\n"
            "repositories:\n"
            "  agentic-machinery/machinery:\n"
            "    review_rounds: 5\n"
            "    basis: 'runtime override test'\n"
        ),
    )
    assert record_cf_verdict.repository_review_rounds("agentic-machinery/machinery") == 5
    assert record_cf_verdict.repository_review_rounds("example/other-repo") == 4
    assert reviewer_resolver.default_recent_review_window_days() == 1
    assert reviewer_resolver.read_recent_review_counts(batch_state_dir, now=now) == {}

    # Malformed override fails loudly in both config_layer and recorder.
    override.write_text("default_review_rounds: 9\n", encoding="utf-8")
    with pytest.raises(ConfigOverrideError) as exc_info:
        load_config("review_budget_policy.yaml", override_dir=override_dir)
    assert exc_info.value.key_path == "default_review_rounds"
    with pytest.raises(record_cf_verdict.RecordError, match="review budget unavailable"):
        record_cf_verdict.repository_review_rounds("agentic-machinery/machinery")

    # Removal restores packaged defaults live.
    override.unlink()
    assert record_cf_verdict.repository_review_rounds("agentic-machinery/machinery") == 3
    assert reviewer_resolver.default_recent_review_window_days() == 7
    assert reviewer_resolver.read_recent_review_counts(batch_state_dir, now=now) == {"gpt-6.2-sol": 1}


def test_review_parameters_override_live_reload_removal_and_schema_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: findings_db.load_parameters ignores runtime overrides, serves stale cache, or accepts invalid schema."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    findings_db.clear_parameters_cache()

    baseline = findings_db.load_parameters()
    assert baseline["second_seat_divisor"] == 10
    assert baseline["max_revise_rounds"] == 2
    assert baseline["admission_threshold"] is None

    override = _write_override(
        override_dir,
        "review_parameters.yaml",
        (
            "second_seat_divisor:\n"
            "  value: 5\n"
            "max_revise_rounds:\n"
            "  value: 4\n"
            "admission_threshold:\n"
            "  value: 0.85\n"
        ),
    )
    updated = findings_db.load_parameters()
    assert updated["second_seat_divisor"] == 5
    assert updated["max_revise_rounds"] == 4
    assert updated["admission_threshold"] == pytest.approx(0.85)
    # Downstream CLI reader (second_seat) picks up the override live too.
    assert second_seat.main(["select", "a1", "demo", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["divisor"] == 5

    # Schema violations name the exact file and dotted key path and fail loudly in findings_db.
    for body, expected_key in (
        ("second_seat_divisor:\n  value: 0\n", "second_seat_divisor.value"),
        ("second_seat_divisor:\n  decided: 'not-a-date'\n", "second_seat_divisor.decided"),
        ("interval_confidence_percent:\n  value: 100\n", "interval_confidence_percent.value"),
        ("interval_method_proportion:\n  value: 'bogus'\n", "interval_method_proportion.value"),
        ("gate_candidate_pattern:\n  value: '(unclosed'\n", "gate_candidate_pattern.value"),
        ("admission_threshold:\n  value: 1.5\n", "admission_threshold.value"),
        ("unknown_param:\n  value: 1\n  decided: '2026-12-10'\n  basis: 'bad'\n", "unknown_param"),
    ):
        override.write_text(body, encoding="utf-8")
        with pytest.raises(ConfigOverrideError) as exc_info:
            load_config("review_parameters.yaml", override_dir=override_dir)
        assert exc_info.value.key_path == expected_key
        with pytest.raises(findings_db.FindingsDbError):
            findings_db.load_parameters()

    override.unlink()
    restored = findings_db.load_parameters()
    assert restored["second_seat_divisor"] == 10
    assert restored["max_revise_rounds"] == 2
    assert restored["admission_threshold"] is None


def test_end_to_end_live_reload_review_tier_admission_limit_and_monitor_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: long-running Monitor app, merge-queue keeper, or admission reader fails to reload on edit/removal."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    monkeypatch.setenv("DISPATCH_ADMISSION_ENV_FILE", "")
    monkeypatch.delenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", raising=False)

    base_ctx = app.state.ctx
    monkeypatch.setattr(app.state, "ctx", base_ctx.with_roots(batch_state_dir=tmp_path / "batch_state"))
    runtime_router._ADAPTER_ROSTER_CACHE.clear()
    tiers.clear_table_cache()

    client = TestClient(app, raise_server_exceptions=False)
    sample_files = [{"filename": "lu_machinery/common/example.py", "status": "modified"}]

    # 1. Packaged baseline across Monitor app, merge-queue keeper's classifier, and dispatch admission.
    assert merge_queue_keeper.classify_pr_files(sample_files) == "medium"
    assert dispatch_admission.load_thresholds().max_live_write_workers == 2
    resp_before = client.get("/api/runtime/agents")
    assert resp_before.status_code == 200
    assert next(a for a in resp_before.json()["agents"] if a["name"] == "codex")["default_model"] == "gpt-6.2-sol"

    # 2. Apply runtime overrides into scratch LU_CONFIG_DIR without restarting any reader.
    tier_ov = _write_override(override_dir, "review_tiers.yaml", "default: high\n")
    adm_ov = _write_override(
        override_dir,
        "admission_limits.json",
        json.dumps({"admission": {"max_live_write_workers": 5}}),
    )
    agent_ov = _write_override(
        override_dir,
        "agent_defaults.yaml",
        "agents:\n  codex:\n    default_model: gpt-6-luna\n",
    )

    assert merge_queue_keeper.classify_pr_files(sample_files) == "high"
    assert dispatch_admission.load_thresholds().max_live_write_workers == 5
    resp_override = client.get("/api/runtime/agents")
    assert resp_override.status_code == 200
    assert next(a for a in resp_override.json()["agents"] if a["name"] == "codex")["default_model"] == "gpt-6-luna"

    # 3. Remove overrides without restart -> every reader returns the packaged defaults.
    tier_ov.unlink()
    adm_ov.unlink()
    agent_ov.unlink()

    assert merge_queue_keeper.classify_pr_files(sample_files) == "medium"
    assert dispatch_admission.load_thresholds().max_live_write_workers == 2
    resp_after = client.get("/api/runtime/agents")
    assert resp_after.status_code == 200
    assert next(a for a in resp_after.json()["agents"] if a["name"] == "codex")["default_model"] == "gpt-6.2-sol"
