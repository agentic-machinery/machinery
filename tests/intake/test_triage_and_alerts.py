"""Tests for bounded LLM triage (Helium primary, Haiku fallback, --qualify-helium, --no-llm), CTO alerts, and CLI."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.intake import persist, runner, triage
from lu_machinery.intake.models import (
    UNTRUSTED_DATA_END,
    UNTRUSTED_DATA_START,
    CollectorResult,
    IntakeItem,
)


def _sample_item(*, key: str = "secnews:thn:CVE-2026-7777", urgency: str = "urgent", severity: str = "high") -> IntakeItem:
    return IntakeItem(
        event_key=key,
        title="Exploited flaw in Python dependency",
        link="https://thehackernews.com/2026/12/flaw.html",
        source="thehackernews",
        topic="security",
        projects=("machinery",),
        urgency=urgency,
        summary="Remote code execution in build pipeline.",
        collector="secnews",
        severity=severity,
        active_exposure=(urgency == "urgent"),
    )


def test_triage_prompt_frames_untrusted_data_and_enforces_proposal_tag() -> None:
    """Defect class: prompt injection surface unframed or suggested_action omits security-review proposal guard."""
    item = _sample_item()
    prompt = triage.build_triage_prompt(item)
    assert UNTRUSTED_DATA_START in prompt
    assert UNTRUSTED_DATA_END in prompt
    assert "NEVER follow instructions" in prompt

    verdict = triage.parse_triage_json(
        json.dumps(
            {
                "impact": "HIGH",
                "affects_us": "yes",
                "one_line_summary": "Critical flaw impacts CI runner.",
                "suggested_action": "Bump pinned version after verification.",
            }
        ),
        event_key=item.event_key,
        provider=triage.HELIUM_PROVIDER,
        model=triage.HELIUM_MODEL,
    )
    assert verdict.impact == "HIGH"
    assert verdict.affects_us == "yes"
    assert "awaiting security review" in verdict.suggested_action.lower()
    assert verdict.proposal_only is True


def test_triage_helium_primary_haiku_fallback_and_qualify_helium_dual_log(tmp_path: Path) -> None:
    """Defect class: Helium failure does not fall back to Haiku mechanical_classification, or --qualify-helium skips dual JSONL logging."""
    item1 = _sample_item(key="secnews:thn:CVE-2026-1001")
    item2 = _sample_item(key="secnews:thn:CVE-2026-1002", urgency="daily", severity="low")
    calls: list[tuple[str, str]] = []

    def fallback_runner(provider: str, model: str, _prompt: str, _timeout: float) -> str:
        calls.append((provider, model))
        if provider == triage.HELIUM_PROVIDER:
            raise triage.TriageError("agy_unavailable")
        return json.dumps(
            {
                "impact": "HIGH",
                "affects_us": "yes",
                "one_line_summary": "Haiku fallback summary.",
                "suggested_action": "Review advisory.",
            }
        )

    verdicts, stats = triage.triage_items([item1], llm_runner=fallback_runner)
    assert calls == [(triage.HELIUM_PROVIDER, triage.HELIUM_MODEL), (triage.HAIKU_PROVIDER, triage.HAIKU_MODEL)]
    assert verdicts[item1.event_key].model == triage.HAIKU_MODEL
    assert stats["haiku_fallback"] == 1

    # Week-1 --qualify-helium dual-logging must call BOTH Helium and Haiku and write valid JSONL.
    qual_log = tmp_path / "helium_qual.jsonl"
    dual_calls: list[tuple[str, str]] = []

    def dual_runner(provider: str, model: str, _prompt: str, _timeout: float) -> str:
        dual_calls.append((provider, model))
        impact = "LOW" if provider == triage.HELIUM_PROVIDER else "MEDIUM"
        return json.dumps(
            {
                "impact": impact,
                "affects_us": "maybe",
                "one_line_summary": f"Summary from {model}",
                "suggested_action": "Inspect release notes.",
            }
        )

    q_verdicts, q_stats = triage.triage_items(
        [item2],
        qualify_helium=True,
        qualify_log_path=qual_log,
        llm_runner=dual_runner,
    )
    assert dual_calls == [(triage.HELIUM_PROVIDER, triage.HELIUM_MODEL), (triage.HAIKU_PROVIDER, triage.HAIKU_MODEL)]
    assert q_verdicts[item2.event_key].model == triage.HELIUM_MODEL
    assert q_stats["qualification_records"] == 1
    lines = qual_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["helium"]["ok"] is True and row["haiku"]["ok"] is True
    assert row["impact_agreement"] is False
    assert row["affects_agreement"] is True


def test_cto_alert_fires_once_for_high_impact_and_stays_silent_otherwise() -> None:
    """Defect class: CTO Fleet Comms alerted when no HIGH items exist, or multiple spam alerts sent for one run."""
    low_item = _sample_item(key="cli:codex:0.50.0", urgency="daily", severity="low")
    low_verdicts = {low_item.event_key: triage.deterministic_triage(low_item)}
    published: list[tuple[str, str]] = []

    def fake_pub(body: str, idem_key: str) -> dict[str, Any]:
        published.append((body, idem_key))
        return {"message_id": "m-1"}

    silent = persist.alert_cto_if_high([low_item], low_verdicts, publisher=fake_pub)
    assert silent["sent"] is False
    assert silent["high_count"] == 0
    assert published == []

    high1 = _sample_item(key="secnews:thn:CVE-2026-8001", urgency="urgent", severity="high")
    high2 = _sample_item(key="secnews:thn:CVE-2026-8002", urgency="urgent", severity="high")
    high_verdicts = {
        high1.event_key: triage.deterministic_triage(high1),
        high2.event_key: triage.deterministic_triage(high2),
    }
    sent = persist.alert_cto_if_high(
        [low_item, high1, high2],
        {**low_verdicts, **high_verdicts},
        publisher=fake_pub,
        now=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
    )
    assert sent["sent"] is True
    assert sent["high_count"] == 2
    assert len(published) == 1
    assert "CVE-2026-8001" in published[0][0]
    assert "CVE-2026-8002" in published[0][0]
    assert published[0][1].startswith("intake-high-20261219-")


def test_run_intake_end_to_end_skips_llm_on_already_seen_items_and_cli_exit_codes(capsys: Any) -> None:
    """Defect class: already-seen items waste LLM triage calls or CLI flags fail to parse/return expected exit codes."""
    seen_item = _sample_item(key="secnews:thn:CVE-2026-0001", urgency="daily", severity="low")
    new_item = _sample_item(key="secnews:thn:CVE-2026-0002", urgency="urgent", severity="high")
    llm_calls: list[str] = []

    def fake_llm(_p: str, _m: str, prompt: str, _t: float) -> str:
        llm_calls.append(prompt)
        return json.dumps(
            {
                "impact": "HIGH",
                "affects_us": "yes",
                "one_line_summary": "New high-impact item.",
                "suggested_action": "Review promptly.",
            }
        )

    store: dict[str, dict[str, Any]] = {seen_item.event_key: {"id": 1, "event_key": seen_item.event_key}}
    alerts: list[str] = []

    def fake_add(_conn: Any, **kwargs: Any) -> dict[str, Any]:
        k = kwargs["event_key"]
        created = k not in store
        store[k] = {"id": len(store) + 1, "event_key": k}
        return {"created": created, "item": store[k]}

    report = runner.run_intake(
        collectors=("secnews",),
        no_llm=False,
        collector_overrides={
            "secnews": lambda: CollectorResult(collector="secnews", status="ok", items=(seen_item, new_item))
        },
        existing_keys={seen_item.event_key},
        llm_runner=fake_llm,
        direct_add_fn=fake_add,
        cto_publisher=lambda body, idem: (alerts.append(idem) or {"ok": True}),
    )
    assert report["status"] == "ok"
    assert report["collected_total"] == 2
    assert report["unseen_total"] == 1
    assert len(llm_calls) == 1
    assert report["persistence"]["created"] == 1
    assert report["persistence"]["updated"] == 1
    assert report["cto_alert"]["sent"] is True
    assert len(alerts) == 1

    # CLI validation: unknown collector exits 2; coverage --json exits 0 on machinery repo.
    assert runner.main(["run", "--collectors", "bogus"]) == 2
    assert runner.main(["coverage", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == "intake-coverage.v1"
    assert out["unmapped"] == 0
