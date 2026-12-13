"""Codex canary control-flow tests."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import pytest

from lu_machinery.session_canary import codex_lane, diary
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.fixture(autouse=True)
def _no_host_driver_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the Codex canary off a host's driver-state database (#12567)."""
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", "")


@pytest.mark.parametrize("epic", ["../../tmp/evil", "/absolute/evil", "bad_name", "-infra", "infra-"])
def test_bootstrap_rejects_unsafe_epic_before_writing(tmp_path, epic):
    if epic == "/absolute/evil":
        epic = str(tmp_path / "absolute" / "evil")
    assert codex_lane.main(["--repo", str(tmp_path), "bootstrap", f"--epic={epic}", "--stream", "epic:7919"]) != 0
    assert not (tmp_path / ".claude").exists()


def _allowed_capsule() -> dict[str, object]:
    return {"execution_allowed": True}


def test_score_pass_hydrates_then_continues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(codex_lane._gl, "cmd_score", lambda args: 0)
    monkeypatch.setattr(
        codex_lane.shared_hydration, "build_hydration_capsule", lambda stream, lane, **_: _allowed_capsule()
    )

    assert codex_lane.main(["score", "--epic", "harness", "--answers", "answers.json"]) == 0
    assert "hydration ready — continue" in capsys.readouterr().out


def test_score_fail_handoff_closes_exact_lease_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(codex_lane._gl, "cmd_score", lambda args: 2)
    monkeypatch.setattr(codex_lane, "_close_exact_lease", lambda repo, epic: True)

    assert codex_lane.main(["score", "--epic", "harness", "--answers", "answers.json"]) == 2
    assert "FAIL-HANDOFF — exact lease closed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("wrong-note-id", "CTO_CANARY_CRITICAL_ID_MISMATCH"),
        ("low-recall", "CTO_CANARY_RECALL_FAILED"),
        ("tracker", "CTO_CANARY_TRACKER_UNVERIFIED"),
        ("hydration", "CTO_CANARY_HYDRATION_BLOCKED"),
        ("", ""),
    ],
)
def test_cto_canary_uses_db_lane_and_stops_without_closing_lease(
    tmp_path, monkeypatch, capsys, failure, reason,
):
    """Empty lifecycle streams starve CTO recall, or fuzzy scores hide identity and lease failures."""
    selector = codex_lane.handoff_select
    predecessor = "claude" if failure in ("tracker", "low-recall") else "codex"
    destination = "codex" if predecessor == "claude" else "claude"
    actions = "1. Reconcile C-301.\n2. Read C-302.\n3. Settle C-303."
    statement = (
        f"{actions}\nHandoff token: keeper-test-only\nPredecessor thread: synthetic-thread\n"
        f"Stream generation: 7\nDestination provider: {destination}\n"
        "Mode: CTO only, two workers at a time.\n"
        "## Active working set\n"
        "- Project#42 awaits review on the refreshed head.\n"
        "- The export worker has an armed wait.\n"
        "## Constraints\n"
        "- No release until the integration check passes.\n"
        "Parked: none\n"
    )
    pinned = failure == "wrong-note-id"
    note = {
        "id": "C-300", "created_utc": "2026-12-12T10:00:00Z", "owner": f"{predecessor}-cto",
        "lane": "cto", "kind": "handoff_note", "status": "open", "statement": actions if pinned else statement,
        "done_when": "Successor verifies the active work and resumes.",
    }
    calls = []

    def driver_state(cli, *args):
        calls.append(args)
        if args == ("list", "--lane", "cto", "--kind", "handoff_note", "--json"):
            return [dict(note, statement="List preview only.")]
        if args == ("show", "--", "C-300"):
            return note
        assert args == ("check", "--lane", "cto", "--json")
        return [{"flag": "STALE"}] if failure == "tracker" else []

    monkeypatch.setattr(selector, "launcher_stream_id", lambda epic: "epic:10453" if epic == "epics" else "")
    monkeypatch.setattr(selector, "load_stream_entries", lambda stream, **_: [] if not pinned else [
        {"type": "binding_order", "body": f"Binding order number {index}"} for index in range(1, 5)
    ] + [{"type": "negative_constraint", "body": "Respect the operator scope."}])
    monkeypatch.setenv(selector.DRIVER_STATE_CLI_ENV, sys.executable)
    monkeypatch.setattr(selector, "_read_driver_state", driver_state)
    monkeypatch.setattr(
        codex_lane.shared_hydration, "build_hydration_capsule_with_retry",
        lambda stream, lane: ({"execution_allowed": failure != "hydration"}, 1),
    )
    monkeypatch.setattr(diary, "try_stream_state_note", lambda *a, **kw: pytest.fail("CTO stream write"))
    monkeypatch.setattr(codex_lane, "_close_exact_lease", lambda *_: pytest.fail("the canary closed a CTO lease"))
    monkeypatch.delenv("SESSION_STREAM_ID", raising=False)
    monkeypatch.setenv("SESSION_STREAM_AGENT", "codex")
    directory = tmp_path / "canary"
    common = ["--epic", "epics", "--lane", "cto", "--out-dir", str(directory)]
    base = ["--repo", str(tmp_path)]
    assert codex_lane.main([*base, "mint", *common]) == 0
    assert [call[0] for call in calls] == ["list", "show"]
    assert codex_lane.main([*base, "questions", *common]) == 0
    assert json.loads((directory / "questions.json").read_text())["handoff-note-id"]
    facts = json.loads((directory / "facts.json").read_text())
    answers = {fact["id"]: fact["a"] for fact in facts}
    meta = json.loads((directory / "mint_meta.json").read_text())
    assert meta["handoff_sha256"] == hashlib.sha256(note["statement"].encode()).hexdigest()
    assert len(answers) == len(set(answers.values())) == 10
    if not pinned:
        assert {
            "CTO only, two workers at a time.", "Project#42 awaits review on the refreshed head.",
            "The export worker has an armed wait.", "No release until the integration check passes.",
        } <= set(answers.values())
    if failure == "wrong-note-id":
        answers["handoff-note-id"] = "C-301"
    elif failure == "low-recall":
        for key in ("workset-2", "constraint-1", "constraint-2"):
            answers[key] = "wrong"
    elif not failure:
        answers.pop("constraint-1")
        answers.pop("constraint-2")
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(answers))
    result = codex_lane.main([*base, "score", *common, "--answers", str(path), "--model", "gpt-6.3-astra"])
    output = capsys.readouterr().out
    assert sum(call[0] == "show" for call in calls) == (1 if failure == "low-recall" else 2)
    assert sum(call[0] == "check" for call in calls) == int(failure in ("", "tracker", "hydration"))
    verdict = json.loads((directory / "last_verdict.json").read_text())
    if failure:
        assert result == 2 and f"FAIL-HANDOFF ({reason})" in output
        assert verdict["verdict"] == "FAIL-HANDOFF"
        assert "continue the current driver" not in output
    else:
        assert result == 0 and "SCORE 8/10" in output and "continue the current driver" in output
        assert verdict["verdict"] == "PASS"


def test_hydrate_refuses_to_continue_when_capsule_is_blocked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        codex_lane.shared_hydration,
        "build_hydration_capsule",
        lambda stream, lane, **_: {"execution_allowed": False},
    )

    assert codex_lane.main(["hydrate", "--epic", "harness"]) == 2
    assert "hydration blocked" in capsys.readouterr().err


def test_score_closes_lease_when_post_pass_hydration_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[tuple[object, str]] = []
    monkeypatch.setattr(codex_lane._gl, "cmd_score", lambda args: 0)
    monkeypatch.setattr(codex_lane, "cmd_hydrate", lambda args: 2)
    monkeypatch.setattr(codex_lane, "_close_exact_lease", lambda repo, epic: closed.append((repo, epic)) or True)

    assert codex_lane.main(["score", "--epic", "harness", "--answers", "answers.json"]) == 2
    assert closed and closed[0][1] == "harness"


def test_lease_environment_parser_reuses_gemini_reader(tmp_path: Path) -> None:
    env_path = tmp_path / "session-lease.env"
    env_path.write_text(
        "export SESSION_STREAM_PROCESS_ID=\"1234\"\nexport SESSION_STREAM_GENERATION='2'\nunrelated=value\n",
        encoding="utf-8",
    )

    assert codex_lane._read_lease_environment(env_path) == {
        "SESSION_STREAM_PROCESS_ID": "1234",
        "SESSION_STREAM_GENERATION": "2",
    }


def test_bootstrap_uses_normalized_epic_for_default_stream_id(tmp_path: Path) -> None:
    assert codex_lane.main(["--repo", str(tmp_path), "bootstrap", "--epic", " HARNESS "]) == 0

    board = (tmp_path / ".claude" / "harness-epic" / "CODEX-COLD-START.md").read_text(encoding="utf-8")
    from lu_machinery.session_streams.inventory import stream_anchor_id

    infra_stream = stream_anchor_id("infra-harness", Path(__file__).resolve().parents[2])
    assert f"**Stream:** `{infra_stream}`" in board
    assert "none selected; start fresh and do not resume historical packets" in board
    assert "never invoke `codex resume`, `codex fork`" in board
    assert "launcher already minted the canary" in board
    assert "no Monitor-equivalent background capability" in board
    assert "never on compact count" in board


def test_bootstrap_uses_dedicated_devops_stream(tmp_path: Path) -> None:
    assert codex_lane.main(["--repo", str(tmp_path), "bootstrap", "--epic", "devops"]) == 0

    board = (tmp_path / ".claude" / "devops-epic" / "CODEX-COLD-START.md").read_text(encoding="utf-8")
    assert "**Stream:** `epic:5703`" in board  # allow-hardcoded-epic: devops stream canary pin


def test_devops_alias_resolves_to_dedicated_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SESSION_STREAM_ID", raising=False)
    for selector in ("devops", "infra.devops"):
        assert (
            codex_lane._stream_id(argparse.Namespace(epic=selector, stream=None)) == "epic:5703"
        )  # allow-hardcoded-epic: devops launcher stream fixture


def test_bootstrap_records_exact_rollover_without_rendering_lease_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SESSION_STREAM_LEASE_ID", "lease-must-not-render")
    monkeypatch.setenv("CODEX_LAUNCHER_ROLLOVER_AGENT", "codex-infra")
    monkeypatch.setenv("CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID", "lineage-launcher-fresh")
    monkeypatch.setenv("CODEX_LAUNCHER_ROLLOVER_ID", "rollover-launcher-fresh")

    assert codex_lane.main(["--repo", str(tmp_path), "bootstrap", "--epic", "infra"]) == 0

    board = (tmp_path / ".claude" / "infra-epic" / "CODEX-COLD-START.md").read_text(encoding="utf-8")
    assert "lineage-launcher-fresh" in board
    assert "rollover-launcher-fresh" in board
    assert "SessionStart must bind this task" in board
    assert "lease-must-not-render" not in board
    assert "credentials not rendered" in board


def test_bootstrap_rejects_partial_rollover_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID", "lineage-partial")
    monkeypatch.delenv("CODEX_LAUNCHER_ROLLOVER_AGENT", raising=False)
    monkeypatch.delenv("CODEX_LAUNCHER_ROLLOVER_ID", raising=False)

    assert codex_lane.main(["--repo", str(tmp_path), "bootstrap", "--epic", "infra"]) == 2
    assert not (tmp_path / ".claude" / "infra-epic" / "CODEX-COLD-START.md").exists()


@pytest.mark.parametrize("lane_name", ["codex", "gemini"])
def test_hydrate_reports_retry_count_without_changing_capsule(monkeypatch, capsys, lane_name) -> None:
    import json

    from lu_machinery.session_canary import gemini_lane

    lane = {"codex": codex_lane, "gemini": gemini_lane}[lane_name]
    capsule = {"execution_allowed": True}
    calls = []

    def retry(stream, identity):
        calls.append((stream, identity))
        return capsule, 2

    monkeypatch.delenv("SESSION_STREAM_AGENT", raising=False)
    monkeypatch.setattr(lane.shared_hydration, "build_hydration_capsule_with_retry", retry)
    assert lane.main(["hydrate", "--epic", "harness", "--stream", "epic:123"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out.splitlines()[0]) == capsule
    assert output.err == "hydration_attempts: 2\n"
    assert calls == [("epic:123", lane._HOLDER_AGENT)]


@pytest.mark.parametrize("identity", ["codex", "codex-core", "codex-infra", "gemini"])
def test_hydrate_preserves_launcher_codex_identity(monkeypatch, capsys, identity) -> None:
    monkeypatch.setenv("SESSION_STREAM_AGENT", identity)
    observed = []

    def retry(stream, lane, **_):
        observed.append(lane)
        return {"execution_allowed": lane == identity}

    monkeypatch.setattr(codex_lane.shared_hydration, "build_hydration_capsule", retry)
    assert codex_lane.main(["hydrate", "--epic", "core", "--stream", "epic:123"]) == (2 if identity == "gemini" else 0)
    assert observed == ([] if identity == "gemini" else [identity])


@pytest.mark.parametrize("provider", ["codex", "gemini"])
@pytest.mark.parametrize("registration", ["registered", "removed", "prefix", "foreign", "empty"])
def test_hydrate_uses_exact_registered_provider_identity(monkeypatch, capsys, tmp_path, provider, registration) -> None:
    from lu_machinery.orchestration import handoff_slot_registry
    from lu_machinery.session_canary import gemini_lane

    lane = {"codex": codex_lane, "gemini": gemini_lane}[provider]
    # A local roster exercises provider slots without changing live eligibility.
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text(f"assignments:\n  core:\n    slots: [{provider}-core]\n", encoding="utf-8")
    monkeypatch.setattr(handoff_slot_registry.agent_identity, "ASSIGNMENTS_PATH", roster)
    identity = {
        "registered": f"{provider}-core",
        "removed": f"{provider}-infra",
        "prefix": f"{provider}-core-forged",
        "foreign": "claude-core",
        "empty": "",
    }[registration]
    monkeypatch.setenv("SESSION_STREAM_AGENT", identity)
    calls = []

    def hydrate(stream, checked_identity):
        calls.append((stream, checked_identity))
        return {"execution_allowed": True}, 1

    monkeypatch.setattr(lane.shared_hydration, "build_hydration_capsule_with_retry", hydrate)
    rc = lane.main(["hydrate", "--epic", "core", "--stream", "epic:123"])
    output = capsys.readouterr()
    if registration == "registered":
        assert rc == 0
        assert calls == [("epic:123", identity)]
    else:
        assert rc == 2
        assert calls == []
        assert output.out == ""
        assert output.err == "ACTION: hydration blocked — unregistered lane identity for this provider.\n"


@pytest.mark.parametrize("provider", ["codex", "gemini"])
def test_hydrate_refuses_slot_when_registry_unavailable(monkeypatch, capsys, tmp_path, provider) -> None:
    from lu_machinery.orchestration import handoff_slot_registry
    from lu_machinery.session_canary import gemini_lane

    lane = {"codex": codex_lane, "gemini": gemini_lane}[provider]
    monkeypatch.setattr(handoff_slot_registry.agent_identity, "ASSIGNMENTS_PATH", tmp_path / "missing.yaml")
    monkeypatch.setenv("SESSION_STREAM_AGENT", f"{provider}-core")
    monkeypatch.setattr(
        lane.shared_hydration,
        "build_hydration_capsule_with_retry",
        lambda *args: pytest.fail("unverified registration must not fetch or retry"),
    )
    assert lane.main(["hydrate", "--epic", "core", "--stream", "epic:123"]) == 2
    assert "unregistered lane identity" in capsys.readouterr().err
