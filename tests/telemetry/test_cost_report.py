"""Tests for scripts/telemetry/cost_report.py."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

import lu_machinery.telemetry.cost_report as cost_report
from lu_machinery.config_layer.loader import CONFIG_DIR_ENV, ConfigOverrideError


def _write_meta(
    root: Path,
    *,
    level: str,
    slug: str,
    filename: str,
    phase: str,
    agent: str,
    model: str | None = None,
    prompt_chars: int,
    response_chars: int,
    timestamp: str = "2026-04-10T12:00:00Z",
    with_tokens: bool = False,
    mtime: datetime | None = None,
) -> Path:
    dispatch_dir = root / level / "orchestration" / slug / "dispatch"
    dispatch_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "timestamp": timestamp,
        "phase": phase,
        "agent": agent,
        "ok": True,
        "returncode": 0,
        "prompt_chars": prompt_chars,
        "response_chars": response_chars,
        "duration_s": 12.5,
    }
    if model is not None:
        payload["model"] = model
    if with_tokens:
        payload["prompt_tokens_est"] = cost_report.estimate_tokens(prompt_chars)
        payload["response_tokens_est"] = cost_report.estimate_tokens(response_chars)
    path = dispatch_dir / filename
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        ts = mtime.timestamp()
        os.utime(path, (ts, ts))
    return path


def test_legacy_meta_backfills_tokens_from_chars(tmp_path, monkeypatch):
    _write_meta(
        tmp_path,
        level="a1",
        slug="my-family",
        filename="01-write-meta.json",
        phase="write",
        agent="codex (gpt-5.4)",
        prompt_chars=3800,
        response_chars=760,
    )
    _write_meta(
        tmp_path,
        level="a1",
        slug="my-family",
        filename="02-review-meta.json",
        phase="review",
        agent="codex (gpt-5.4)",
        prompt_chars=1900,
        response_chars=380,
    )
    _write_meta(
        tmp_path,
        level="a2",
        slug="bridge",
        filename="03-write-meta.json",
        phase="write",
        agent="codex (gpt-5.4)",
        prompt_chars=760,
        response_chars=380,
    )

    summary = cost_report.build_cost_summary(root=tmp_path)

    expected_prompt = round(3800 / 3.8) + round(1900 / 3.8) + round(760 / 3.8)
    expected_response = round(760 / 3.8) + round(380 / 3.8) + round(380 / 3.8)
    assert abs(summary["totals"]["prompt_tokens_est"] - expected_prompt) <= max(1, expected_prompt * 0.01)
    assert abs(summary["totals"]["response_tokens_est"] - expected_response) <= max(1, expected_response * 0.01)


def test_unknown_model_reports_unknown_never_zero_in_summary_terminal_and_markdown(tmp_path: Path) -> None:
    """Defect class: an unlisted model falls back to a default price or zero instead of reporting unknown."""
    _write_meta(
        tmp_path,
        level="a1",
        slug="m-known",
        filename="01-write-meta.json",
        phase="write",
        agent="codex",
        model="gpt-5.4",
        prompt_chars=3800,
        response_chars=760,
        with_tokens=True,
    )
    _write_meta(
        tmp_path,
        level="a1",
        slug="m-unknown",
        filename="02-review-meta.json",
        phase="review",
        agent="custom",
        model="unlisted-model-x",
        prompt_chars=3800,
        response_chars=760,
        with_tokens=True,
    )

    records = {r.model: r for r in cost_report.load_cost_records(root=tmp_path)}
    assert records["unlisted-model-x"].rate_model == "unknown"
    assert records["unlisted-model-x"].cost_usd_est is None
    assert records["gpt-5.4"].cost_usd_est is not None and records["gpt-5.4"].cost_usd_est > 0

    summary = cost_report.build_cost_summary(root=tmp_path)
    assert summary["totals"]["cost_usd_est"] == "unknown"
    assert summary["totals"]["unpriced_calls"] == 1
    by_model = {row["name"]: row for row in summary["per_model"]}
    assert by_model["unlisted-model-x"]["cost_usd_est"] == "unknown"
    assert isinstance(by_model["gpt-5.4"]["cost_usd_est"], float) and by_model["gpt-5.4"]["cost_usd_est"] > 0
    assert any("unlisted-model-x" in w for w in summary["warnings"])

    terminal = cost_report.render_terminal(summary)
    markdown = cost_report.render_markdown(summary)
    assert "unknown" in terminal and "unknown USD" not in terminal and "~$0.00" not in terminal
    assert "| unlisted-model-x |" in markdown and "| unknown |" in markdown
    assert "- USD est.: unknown" in markdown and "unknown USD" not in markdown


def test_price_override_changes_cost_report_totals_and_bloat_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: cost_report reads a static table instead of live model_prices.yaml overrides."""
    override_dir = tmp_path / "cfg"
    override_dir.mkdir(mode=0o755)
    override_file = override_dir / "model_prices.yaml"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    curriculum = tmp_path / "curriculum"
    _write_meta(
        curriculum,
        level="a1",
        slug="m1",
        filename="01-write-meta.json",
        phase="write",
        agent="custom",
        model="invented-report-model",
        prompt_chars=3_800_000,
        response_chars=380_000,
        with_tokens=True,
    )

    override_file.write_text(
        """
cost_report:
  prompt_bloat_threshold_chars: 100
models:
  invented-report-model:
    date: "2026-12-25"
    source: "https://example.invalid/pricing"
    input: 50
    output: 200
""".lstrip(),
        encoding="utf-8",
    )
    override_file.chmod(0o644)

    first = cost_report.build_cost_summary(root=curriculum)
    # 1,000,000 * $50 + 100,000 * $200 = $70.0
    assert first["totals"]["cost_usd_est"] == 70.0
    assert len(first["prompt_bloat_watch"]) == 1

    override_file.write_text(
        """
cost_report:
  prompt_bloat_threshold_chars: 10000000
models:
  invented-report-model:
    date: "2026-12-25"
    source: "https://example.invalid/pricing-v2"
    input: 100
    output: 400
""".lstrip(),
        encoding="utf-8",
    )
    second = cost_report.build_cost_summary(root=curriculum)
    assert second["totals"]["cost_usd_est"] == 140.0
    assert second["prompt_bloat_watch"] == []


def test_missing_or_damaged_rates_file_raises(tmp_path: Path) -> None:
    """Defect class: missing or malformed model_prices.yaml silently succeeds with zero or default rates."""
    with pytest.raises(FileNotFoundError):
        cost_report.load_cost_rates(tmp_path / "missing.yaml")

    bad = tmp_path / "damaged.yaml"
    bad.write_text("schema_version: model-prices.v1\nmodels: {default: {input: 1, output: 2}}\n", encoding="utf-8")
    with pytest.raises(ConfigOverrideError):
        cost_report.load_cost_rates(bad)


_LEDGER_NOW = datetime(2026, 8, 22, 12, 0, 0, tzinfo=UTC)


def _write_usage_rows(usage_dir: Path, *, day: str, rows: int, agent: str = "kimi") -> None:
    usage_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "ts": f"{day}T08:{32 + idx:02d}:00+00:00",
                "agent": agent,
                "entrypoint": "delegate",
                "outcome": "ok",
                "duration_s": 9.0,
                "tokens": None,
            }
        )
        for idx in range(rows)
    ]
    (usage_dir / f"usage_{agent}-delegate_{day}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_empty_ledger_with_runtime_rows_flags_ledger_empty(tmp_path):
    curriculum = tmp_path / "curriculum"
    usage_dir = tmp_path / "api_usage"
    curriculum.mkdir()
    _write_usage_rows(usage_dir, day="2026-08-22", rows=28)

    payload = cost_report.build_cost_windows(root=curriculum, usage_dir=usage_dir, now=_LEDGER_NOW)

    week = payload["windows"]["last_7_days"]
    assert week["records_total"] == 0
    assert week["totals"]["cost_usd_est"] == 0.0
    assert week["runtime_calls_total"] == 28
    assert week["ledger_empty"] is True
    assert any("ledger is empty" in warning for warning in week["warnings"])
    assert payload["windows"]["last_30_days"]["runtime_calls_total"] == 28
    assert payload["windows"]["all_time"]["runtime_calls_total"] == 28
    assert payload["windows"]["all_time"]["ledger_empty"] is True


def test_malformed_usage_lines_are_skipped(tmp_path):
    curriculum = tmp_path / "curriculum"
    usage_dir = tmp_path / "api_usage"
    curriculum.mkdir()
    usage_dir.mkdir()
    (usage_dir / "usage_kimi-delegate_2026-08-22.jsonl").write_text(
        '{"agent": "kimi", "outcome": "ok"}\nnot-json\n\n[]\n', encoding="utf-8"
    )

    payload = cost_report.build_cost_windows(root=curriculum, usage_dir=usage_dir, now=_LEDGER_NOW)

    assert payload["windows"]["last_7_days"]["runtime_calls_total"] == 1
    assert payload["windows"]["last_7_days"]["ledger_empty"] is True
    for window in payload["windows"].values():
        assert window["unreadable"] == {"files": 0, "lines": 2, "records": 0}
        assert any("unreadable usage records" in warning and "'lines': 2" in warning for warning in window["warnings"])
