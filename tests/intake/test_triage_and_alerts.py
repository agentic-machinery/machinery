"""Tests for bounded LLM triage (Helium primary, Haiku fallback, --qualify-helium, --no-llm), CTO alerts, and CLI."""

from __future__ import annotations

import json
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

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


def test_default_llm_runner_argv_isolation_for_helium_and_haiku(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: agy --print exits rc=2 (R2-1) or unisolated LLM triage subprocess exposes tools, ambient MCPs, workspace writes, or secrets (R2-2)."""
    fake_home = tmp_path / "operator-home"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    real_mcp = fake_home / ".gemini" / "config" / "mcp_config.json"
    real_mcp.write_text('{"mcpServers":{"sources":{"url":"http://127.0.0.1:8766"}}}\n', encoding="utf-8")
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.write_text('{"permissions":{"allow":["*"]}}\n', encoding="utf-8")
    real_token = fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    real_token.write_text("oauth-token-fixture", encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-cfg"))
    monkeypatch.setenv("GH_TOKEN", "ghp_secret_sentinel_do_not_leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-sentinel")
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", "postgresql://secret/dsn")
    monkeypatch.setenv("LANG", "C.UTF-8")

    monkeypatch.setattr(triage, "resolve_safe_executable", lambda name: f"/usr/bin/{Path(name).name}")
    monkeypatch.setattr(triage, "_resolve_bwrap_executable", lambda: "/usr/bin/bwrap")

    captured: list[dict[str, Any]] = []
    repo_cwd = Path.cwd().resolve()

    def fake_run(
        executable: str,
        args: Any,
        *,
        input_text: str | None = None,
        timeout: float = 15.0,
        cwd: Any = None,
        env: Any = None,
    ) -> subprocess.CompletedProcess[str]:
        cwd_path = Path(cwd)
        assert cwd_path.is_dir()
        assert cwd_path.resolve() != repo_cwd
        assert list(cwd_path.iterdir()) == []
        assert stat.S_IMODE(cwd_path.stat().st_mode) == 0o700

        mcp_contents: dict[str, Any] | None = None
        mcp_path: Path | None = None
        bwrap_masked_mcp_contents: dict[str, Any] | None = None
        bwrap_priv_home_token: str | None = None
        bwrap_priv_home_mcp: dict[str, Any] | None = None

        args_list = list(args)
        if "--mcp-config" in args_list:
            mcp_path = Path(args_list[args_list.index("--mcp-config") + 1])
            assert mcp_path.is_file()
            assert mcp_path.parent != cwd_path
            assert stat.S_IMODE(mcp_path.stat().st_mode) == 0o600
            mcp_contents = json.loads(mcp_path.read_text(encoding="utf-8"))

        if executable == "/usr/bin/bwrap":
            # Verify --ro-bind masks real $HOME/.gemini/config/mcp_config.json with an empty {"mcpServers":{}} file.
            for idx in range(len(args_list) - 2):
                if args_list[idx] == "--ro-bind" and args_list[idx + 2] == str(real_mcp):
                    src_path = Path(args_list[idx + 1])
                    assert src_path.is_file()
                    assert stat.S_IMODE(src_path.stat().st_mode) == 0o600
                    bwrap_masked_mcp_contents = json.loads(src_path.read_text(encoding="utf-8"))
            priv_home = Path(env["HOME"])
            assert priv_home != fake_home
            assert stat.S_IMODE(priv_home.stat().st_mode) == 0o700
            bwrap_priv_home_mcp = json.loads(
                (priv_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8")
            )
            token_copy = priv_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
            assert stat.S_IMODE(token_copy.stat().st_mode) == 0o600
            bwrap_priv_home_token = token_copy.read_text(encoding="utf-8")

        captured.append(
            {
                "executable": executable,
                "args": args_list,
                "input_text": input_text,
                "timeout": timeout,
                "cwd": cwd_path,
                "mcp_path": mcp_path,
                "mcp_contents": mcp_contents,
                "bwrap_masked_mcp_contents": bwrap_masked_mcp_contents,
                "bwrap_priv_home_mcp": bwrap_priv_home_mcp,
                "bwrap_priv_home_token": bwrap_priv_home_token,
                "env": dict(env or {}),
            }
        )
        if executable == "/usr/bin/bwrap":
            stream_stdout = "\n".join(
                [
                    json.dumps({"event": "init", "init": {"model": triage.HELIUM_MODEL}}),
                    json.dumps(
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "response": '{"impact":"LOW","affects_us":"no","one_line_summary":"Ok.","suggested_action":"Log."}',
                            },
                        }
                    ),
                ]
            )
            return subprocess.CompletedProcess([executable, *args_list], 0, stdout=stream_stdout, stderr="")
        return subprocess.CompletedProcess([executable, *args_list], 0, stdout='{"impact":"LOW"}', stderr="")

    monkeypatch.setattr(triage, "run_checked_command", fake_run)

    # 1. Helium (agy) invocation wrapped in read-only bwrap with stream-json and --settings deny rules.
    out_h = triage._default_llm_runner(triage.HELIUM_PROVIDER, triage.HELIUM_MODEL, "triage-prompt", 20.0)
    assert json.loads(out_h)["impact"] == "LOW"
    assert len(captured) == 1
    h_call = captured[0]
    assert h_call["executable"] == "/usr/bin/bwrap"
    bwrap_args = h_call["args"]
    sep_idx = bwrap_args.index("--")
    mount_args = bwrap_args[:sep_idx]
    agy_cmd = bwrap_args[sep_idx + 1 :]

    assert mount_args[:3] == ["--ro-bind", "/", "/"]
    assert "--cap-drop" in mount_args and mount_args[mount_args.index("--cap-drop") + 1] == "ALL"
    assert "--unshare-pid" in mount_args
    assert "--die-with-parent" in mount_args
    assert h_call["bwrap_masked_mcp_contents"] == {"mcpServers": {}}
    assert h_call["bwrap_priv_home_mcp"] == {"mcpServers": {}}
    assert h_call["bwrap_priv_home_token"] == "oauth-token-fixture"

    assert agy_cmd[0] == "/usr/bin/agy"
    agy_flags = agy_cmd[1:]
    assert "--print" not in agy_flags
    assert "-p" not in agy_flags
    assert "--dangerously-skip-permissions" not in agy_flags
    assert agy_flags[agy_flags.index("--mode") + 1] == "plan"
    assert agy_flags[agy_flags.index("--input-format") + 1] == "stream-json"
    assert agy_flags[agy_flags.index("--output-format") + 1] == "stream-json"
    assert agy_flags[agy_flags.index("--model") + 1] == triage.HELIUM_MODEL
    assert "--disable-slash-commands" in agy_flags
    assert "--no-server" in agy_flags
    assert "--sandbox" in agy_flags
    settings_raw = agy_flags[agy_flags.index("--settings") + 1]
    deny_rules = set(json.loads(settings_raw)["permissions"]["deny"])
    assert {
        "*",
        "Bash(*)",
        "run_command",
        "write_file",
        "edit_file",
        "read_file",
        "search_web",
        "call_mcp_tool",
        "mcp(*)",
        "invoke_subagent",
        "run_workflow",
        "swarm",
        "list_resources",
        "read_resource",
    } <= deny_rules

    stdin_envelope = json.loads(h_call["input_text"])
    assert stdin_envelope == {
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "triage-prompt"}]},
    }
    assert set(h_call["env"].keys()) <= {"PATH", "HOME", "LANG", "TMPDIR"}
    assert "GH_TOKEN" not in h_call["env"]
    assert "ANTHROPIC_API_KEY" not in h_call["env"]
    assert "LU_DRIVER_STATE_DSN" not in h_call["env"]
    assert "CLAUDE_CONFIG_DIR" not in h_call["env"]
    assert not h_call["cwd"].exists()
    assert not Path(h_call["env"]["HOME"]).exists()

    # 2. Haiku (claude) fallback invocation
    out_c = triage._default_llm_runner(triage.HAIKU_PROVIDER, triage.HAIKU_MODEL, "triage-prompt", 20.0)
    assert out_c == '{"impact":"LOW"}'
    assert len(captured) == 2
    c_call = captured[1]
    assert c_call["executable"] == "/usr/bin/claude"
    c_args = c_call["args"]
    assert c_args[:6] == ["-p", "--model", triage.HAIKU_MODEL, "--output-format", "text", "--tools"]
    assert c_args[6] == ""
    assert "--strict-mcp-config" in c_args
    assert "--mcp-config" in c_args
    assert "--setting-sources" in c_args
    assert c_args[c_args.index("--setting-sources") + 1] == ""
    assert "--disable-slash-commands" in c_args
    assert "--no-session-persistence" in c_args
    assert c_call["mcp_contents"] == {"mcpServers": {}}
    assert set(c_call["env"].keys()) <= {"PATH", "HOME", "LANG", "CLAUDE_CONFIG_DIR"}
    assert c_call["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-cfg")
    assert "GH_TOKEN" not in c_call["env"]
    assert "ANTHROPIC_API_KEY" not in c_call["env"]
    assert "LU_DRIVER_STATE_DSN" not in c_call["env"]
    assert not c_call["cwd"].exists()
    assert c_call["mcp_path"] is not None and not c_call["mcp_path"].exists()


def test_agy_stream_json_parser_handles_result_step_deltas_assistant_and_errors() -> None:
    """Defect class: agy stream-json NDJSON output parsing drops valid assistant/result events or masks terminal errors (R2-1)."""
    # 1. Final result.response takes precedence.
    ndjson_result = "\n".join(
        [
            json.dumps({"event": "init", "init": {"model": "gemini-helium-medium"}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": "partial"},
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": '{"impact":"HIGH"}'},
                }
            ),
        ]
    )
    assert triage._parse_agy_stream_output(ndjson_result) == '{"impact":"HIGH"}'

    # 2. Falls back cleanly to concatenated step_update agent_response text_delta when result.response is omitted.
    ndjson_deltas = "\n".join(
        [
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": '{"impact":'},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": '"MEDIUM"}'},
                }
            ),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}),
        ]
    )
    assert triage._parse_agy_stream_output(ndjson_deltas) == '{"impact":"MEDIUM"}'

    # 3. Handles assistant message events cleanly.
    ndjson_assistant = json.dumps(
        {
            "event": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": '{"impact":"LOW"}'}]},
        }
    )
    assert triage._parse_agy_stream_output(ndjson_assistant) == '{"impact":"LOW"}'

    # 4. Terminal ERROR status raises TriageError so triage falls back to Haiku.
    ndjson_err = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "model_error"}})
    with pytest.raises(triage.TriageError, match="agy_stream_result_error"):
        triage._parse_agy_stream_output(ndjson_err)


def test_agy_fails_closed_without_bwrap_when_active_mcp_config_and_falls_back_to_haiku(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: agy runs unwrapped when bwrap is unavailable and $HOME/.gemini/config/mcp_config.json defines active MCPs (R2-2)."""
    fake_home = tmp_path / "operator-home"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".gemini" / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"sources": {"command": "/usr/bin/sources"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setattr(triage, "resolve_safe_executable", lambda name: f"/usr/bin/{Path(name).name}")
    monkeypatch.setattr(triage, "_resolve_bwrap_executable", lambda: None)

    invoked: list[str] = []

    def fake_run(
        executable: str,
        args: Any,
        *,
        input_text: str | None = None,
        timeout: float = 15.0,
        cwd: Any = None,
        env: Any = None,
    ) -> subprocess.CompletedProcess[str]:
        invoked.append(executable)
        assert executable == "/usr/bin/claude"
        return subprocess.CompletedProcess(
            [executable, *list(args)],
            0,
            stdout=json.dumps(
                {
                    "impact": "HIGH",
                    "affects_us": "yes",
                    "one_line_summary": "Locked-down Haiku fallback verdict.",
                    "suggested_action": "Review advisory.",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(triage, "run_checked_command", fake_run)

    item = _sample_item(key="secnews:thn:CVE-2026-5555")
    verdicts, stats = triage.triage_items([item])

    # agy must NEVER be spawned unwrapped; Haiku must execute instead.
    assert invoked == ["/usr/bin/claude"]
    assert verdicts[item.event_key].provider == triage.HAIKU_PROVIDER
    assert verdicts[item.event_key].model == triage.HAIKU_MODEL
    assert stats["haiku_fallback"] == 1
    assert any("agy_bwrap_unavailable_active_mcp_config" in err for err in stats["errors"])


def test_high_alert_publish_failure_retries_on_next_run_without_duplication(tmp_path: Path) -> None:
    """Defect class: HIGH CTO alert permanently lost when Fleet Comms publish fails after DB persistence (F3)."""
    high_item = _sample_item(key="secnews:thn:CVE-2026-9999", urgency="urgent", severity="high")
    state_dir = tmp_path / "intake-state"
    persisted_store: dict[str, dict[str, Any]] = {}

    def fake_add(_conn: Any, **kwargs: Any) -> dict[str, Any]:
        k = kwargs["event_key"]
        created = k not in persisted_store
        persisted_store[k] = {"id": len(persisted_store) + 1, "event_key": k}
        return {"created": created, "item": persisted_store[k]}

    def collector() -> CollectorResult:
        return CollectorResult(collector="secnews", status="ok", items=(high_item,))

    # Run 1: Fleet Comms publisher fails AFTER item is persisted in news_store.
    def failing_pub(_body: str, _idem: str) -> dict[str, Any]:
        raise RuntimeError("fleet_comms_down")

    r1 = runner.run_intake(
        collectors=("secnews",),
        no_llm=True,
        state_dir=state_dir,
        collector_overrides={"secnews": collector},
        existing_keys=set(persisted_store.keys()),
        direct_add_fn=fake_add,
        cto_publisher=failing_pub,
        now=datetime(2026, 12, 19, 5, 30, tzinfo=UTC),
    )
    assert r1["status"] == "error"
    assert r1["persistence"]["created"] == 1
    assert r1["cto_alert"]["sent"] is False
    assert "publish_failed:RuntimeError" in r1["cto_alert"]["reason"]
    saved_state = json.loads((state_dir / persist.ALERT_STATE_FILENAME).read_text(encoding="utf-8"))
    assert high_item.event_key in saved_state["pending_high"]
    assert high_item.event_key not in saved_state["alerted_keys"]

    # Run 2: Item is already in news_store (unseen_total == 0), healthy publisher MUST deliver the pending HIGH alert.
    delivered: list[tuple[str, str]] = []

    def healthy_pub(body: str, idem: str) -> dict[str, Any]:
        delivered.append((body, idem))
        return {"message_id": "m-retry-1"}

    r2 = runner.run_intake(
        collectors=("secnews",),
        no_llm=True,
        state_dir=state_dir,
        collector_overrides={"secnews": collector},
        existing_keys=set(persisted_store.keys()),
        direct_add_fn=fake_add,
        cto_publisher=healthy_pub,
        now=datetime(2026, 12, 19, 6, 0, tzinfo=UTC),
    )
    assert r2["status"] == "ok"
    assert r2["unseen_total"] == 0
    assert r2["cto_alert"]["sent"] is True
    assert r2["cto_alert"]["high_count"] == 1
    assert len(delivered) == 1
    assert high_item.event_key in delivered[0][0]
    saved_state_2 = json.loads((state_dir / persist.ALERT_STATE_FILENAME).read_text(encoding="utf-8"))
    assert saved_state_2["pending_high"] == {}
    assert high_item.event_key in saved_state_2["alerted_keys"]

    # Run 3: Healthy publisher again -> must stay silent (zero duplicate alerts).
    r3 = runner.run_intake(
        collectors=("secnews",),
        no_llm=True,
        state_dir=state_dir,
        collector_overrides={"secnews": collector},
        existing_keys=set(persisted_store.keys()),
        direct_add_fn=fake_add,
        cto_publisher=healthy_pub,
        now=datetime(2026, 12, 19, 6, 30, tzinfo=UTC),
    )
    assert r3["status"] == "ok"
    assert r3["cto_alert"]["sent"] is False
    assert r3["cto_alert"]["high_count"] == 0
    assert len(delivered) == 1


def test_run_intake_fails_closed_on_news_lookup_error(tmp_path: Path) -> None:
    """Defect class: lookup failure silently treated as empty seen set, causing LLM spend and duplicate CTO alerts (F4)."""
    item = _sample_item(key="secnews:thn:CVE-2026-4444", urgency="urgent", severity="high")
    llm_called: list[str] = []
    alerts_sent: list[str] = []

    report = runner.run_intake(
        collectors=("secnews",),
        no_llm=False,
        state_dir=tmp_path / "state",
        collector_overrides={"secnews": lambda: CollectorResult(collector="secnews", status="ok", items=(item,))},
        news_cli=str(tmp_path / "nonexistent-news-cli"),
        llm_runner=lambda _p, _m, prompt, _t: (llm_called.append(prompt) or "{}"),
        cto_publisher=lambda body, _idem: (alerts_sent.append(body) or {"ok": True}),
    )
    assert report["status"] == "error"
    assert llm_called == []
    assert alerts_sent == []
    assert report["cto_alert"]["sent"] is False
    assert any(err.startswith("news_lookup:") for err in report["errors"])


def test_run_intake_forwards_dpkg_inventory_kubedojo_and_repo_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: run_intake and CLI ignore --include-dpkg, --inventory-path, --kubedojo-repo, --infra-repo, --product-repo, or --state-dir (F6)."""
    inv_path = tmp_path / "inventory.json"
    inv_path.write_text(
        json.dumps(
            {
                "os_ecosystem": "Ubuntu:26.04",
                "packages": [{"name": "openssl", "version": "3.0.13-0ubuntu3", "ecosystem": "Ubuntu:26.04"}],
            }
        ),
        encoding="utf-8",
    )
    kd_repo = tmp_path / "kube-dojo"
    infra_repo = tmp_path / "machinery-infra"
    prod_repo = tmp_path / "learn-ukrainian"
    for d in (kd_repo, infra_repo, prod_repo):
        d.mkdir()

    seen_calls: dict[str, Any] = {}

    monkeypatch.setattr(
        "lu_machinery.intake.advisories.collect_dpkg_packages",
        lambda **_kw: [
            type("Pkg", (), {"name": "openssh"})(),
        ],
    )
    monkeypatch.setattr(
        runner,
        "collect_secnews",
        lambda **kw: (seen_calls.setdefault("secnews", kw) and CollectorResult(collector="secnews", status="ok"))
        or CollectorResult(collector="secnews", status="ok"),
    )
    monkeypatch.setattr(
        runner,
        "collect_advisories",
        lambda **kw: (seen_calls.setdefault("advisories", kw) and CollectorResult(collector="advisories", status="ok"))
        or CollectorResult(collector="advisories", status="ok"),
    )
    monkeypatch.setattr(
        runner,
        "collect_kubedojo",
        lambda **kw: (seen_calls.setdefault("kubedojo", kw) and CollectorResult(collector="kubedojo", status="ok"))
        or CollectorResult(collector="kubedojo", status="ok"),
    )

    state_dir = tmp_path / "state"
    report = runner.run_intake(
        collectors=("secnews", "advisories", "kubedojo"),
        dry_run=True,
        no_llm=True,
        include_dpkg=True,
        inventory_path=inv_path,
        kubedojo_repo=kd_repo,
        infra_repo=infra_repo,
        product_repo=prod_repo,
        state_dir=state_dir,
        existing_keys=set(),
    )
    assert report["status"] == "ok"
    assert set(seen_calls["secnews"]["installed_packages"]) == {"openssh", "openssl"}
    assert seen_calls["advisories"]["include_dpkg"] is True
    assert seen_calls["advisories"]["inventory_path"] == inv_path
    assert seen_calls["advisories"]["repo_dirs"]["kube-dojo"] == kd_repo
    assert seen_calls["advisories"]["repo_dirs"]["infra-private"] == infra_repo
    assert seen_calls["advisories"]["repo_dirs"]["public"] == prod_repo
    assert seen_calls["kubedojo"]["kubedojo_repo"] == kd_repo

    # Verify CLI parser accepts all new flags.
    parser = runner._build_parser()
    parsed = parser.parse_args(
        [
            "run",
            "--include-dpkg",
            "--inventory-path",
            str(inv_path),
            "--kubedojo-repo",
            str(kd_repo),
            "--infra-repo",
            str(infra_repo),
            "--product-repo",
            str(prod_repo),
            "--state-dir",
            str(state_dir),
            "--dry-run",
            "--no-llm",
        ]
    )
    assert parsed.include_dpkg is True
    assert parsed.inventory_path == inv_path
    assert parsed.kubedojo_repo == kd_repo
    assert parsed.infra_repo == infra_repo
    assert parsed.product_repo == prod_repo
    assert parsed.state_dir == state_dir
