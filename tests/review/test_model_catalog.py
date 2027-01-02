"""Frozen routing evidence with scoped, hash-pinned approved overlays."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict, is_dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from lu_machinery.review.model_catalog import (
    ModelCatalogError,
    _require_routable_model,
    effort_refusal,
    load_model_catalog,
    require_execution_model,
)
from tests.helpers import current_opus, machinery_package
from tests.helpers.product_tree import configured_roots  # noqa: F401

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/routing_baseline"
BASELINE = json.loads(gzip.decompress((FIXTURE / "baseline.json.gz").read_bytes()))
INPUTS = json.loads((FIXTURE / "inputs.json").read_bytes())
FIXED_NOW = datetime(2026, 10, 6, 12, tzinfo=UTC)

CURRENT_OPUS = current_opus()


def plain(value):
    """Convert resolver values into stable JSON values without running a launcher."""
    if is_dataclass(value):
        return plain(asdict(value))
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(plain(item) for item in value)
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def encode(value):
    return (json.dumps(plain(value), ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


@pytest.mark.usefixtures("grok_review_on")
def test_critical_resolver_admits_grok_when_other_seats_excluded(tmp_path, monkeypatch):
    """A critical security review must have a seat despite author and subject exclusions."""
    from lu_machinery.review import closeout_cli, reviewer_resolver
    from tests.agent_runtime.test_authoring_review_feasibility import OPUS, REPOSITORY, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    repo.commit(OPUS, path="agents_extensions/codex/hooks.json", text="{}\n")
    repo.commit("agy/gemini-4-neon-high", path="docs/feature.md")
    state = ["--state-file", str(tmp_path / "review.json")]
    snapshot = tmp_path / "routing.json"
    snapshot.write_text('{"grok": "healthy"}', encoding="utf-8")
    monkeypatch.setattr(reviewer_resolver, "read_recent_review_counts", lambda: {})

    assert closeout_cli.main([
        *state, "target", "--mode", "branch", "--branch", "feature", "--base", "origin/main",
        "--repo-root", str(repo.root),
    ]) == 0
    status = closeout_cli.main([
        *state, "resolve-reviewer", "--author-model", CURRENT_OPUS, "--repository", REPOSITORY,
        "--task-root", str(tmp_path / "tasks"), "--review-profile", "infra", "--risk", "critical",
        "--routing-snapshot-file", str(snapshot),
    ])

    resolution = json.loads((tmp_path / "review.json").read_text())["resolved_reviewer"]
    assert status == 0, resolution
    assert resolution["branch_facts"]["existing_families"] == ["anthropic", "google"]
    assert resolution["branch_facts"]["subject_seats"] == ["codex"]
    assert resolution["resolved_risk"] == "critical"
    assert all(row["concrete_model"] != "gpt-6.3-astra" for row in resolution["trace"])
    seat = resolution["selected"]
    assert (seat["name"], seat["family"], seat["transport"]) == ("grok-4.7-native", "xai", "native_grok")
    assert seat["invocation"].endswith("--agent grok --model grok-4.7 --effort high")


@pytest.mark.parametrize("profile", ["code", "infra"])
@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
@pytest.mark.usefixtures("neon_code_review_on")
def test_browser_requirement_routes_around_a_browserless_review_boundary(profile, risk):
    """Defect class: a UI review is sent to AGY or gets an untyped refusal."""
    from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES, ResolverInputs, resolve_reviewer
    from tests.claude_route_accounts import HOST_ACCOUNT
    from tests.helpers import current_sol

    neon = REVIEW_CANDIDATES["gemini-4-neon-high"]
    inputs = ResolverInputs(
        author_model=current_sol(), review_profile=profile, risk=risk,
        structural=True, claude_account=HOST_ACCOUNT,
    )
    ordinary = resolve_reviewer(inputs, ((neon,),))
    assert ordinary.selected is not None and ordinary.selected.name == neon.name

    browser = replace(inputs, required_capabilities=frozenset({"browser"}))
    selected = resolve_reviewer(browser)
    assert selected.selected is not None
    assert "browser" in REVIEW_CANDIDATES[selected.selected.name].capabilities
    neon_result = next(candidate for candidate in selected.trace if candidate.name == neon.name)
    assert (neon_result.status, neon_result.reason) == ("excluded", "missing required capabilities: ['browser']")

    refused = resolve_reviewer(browser, ((neon,),))
    assert refused.selected is None
    assert refused.reason_code == "REVIEW_BROWSER_UNAVAILABLE"
    assert "required browser capability" in refused.fail_closed_reason


def observed(call):
    """Record a pure catalog/resolver call and its output streams."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            result = {"exit_status": 0, "value": plain(call())}
        except (Exception, SystemExit) as exc:
            result = {
                "exit_status": exc.code if isinstance(exc, SystemExit) else 1,
                "exception": type(exc).__name__,
                "error": str(exc),
            }
    return {**result, "stdout": stdout.getvalue(), "stderr": stderr.getvalue()}


CAPACITY_FIXTURE = Path(__file__).parent / "fixtures"


def approved_review_baseline(baseline):
    """Apply #10016 reviewer and #10083 advisor/launcher-help revisions.

    Launcher wording comes from the existing #10083 commit e1c5699496.
    Keep the historical capture, inputs and source census byte-pinned.
    """
    overlay = json.loads(gzip.decompress((CAPACITY_FIXTURE / "routing-10016.json.gz").read_bytes()))
    assert set(overlay) == {"reviewer"}
    advisor = json.loads((CAPACITY_FIXTURE / "claude-advisor-10083.json").read_bytes())
    adapters = deepcopy(baseline["adapters"])
    for index in advisor["adapter_rows"]:
        env = adapters[index]["value"]["env_overrides"]
        assert env == {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
        env.update(advisor["env_overrides"])
    launchers = deepcopy(baseline["launchers"])
    for index in advisor["launcher_rows"]:
        for replacement in advisor["launcher_help_replacements"]:
            before, after = replacement["before"], replacement["after"]
            assert launchers[index]["stdout"].count(before) == 1
            launchers[index]["stdout"] = launchers[index]["stdout"].replace(before, after)
    return {**baseline, **overlay, "adapters": adapters, "launchers": launchers}


REVIEW_CAPACITY_BASELINE = approved_review_baseline(BASELINE)
GEMINI_OVERLAY_PATH = CAPACITY_FIXTURE / "routing-10073.json.gz"
GEMINI_OVERLAY = json.loads(gzip.decompress(GEMINI_OVERLAY_PATH.read_bytes()))


def approved_cursor_trailer_baseline(baseline):
    """#10273 AC-04 changes only the two frozen Cursor refusal trailers."""
    launchers = deepcopy(baseline["launchers"])
    for index, seat in ((41, "interactive session"), (46, "driver")):
        old = f"not certified for the cursor {seat}; pin grok-4.7-high or composer-2.5.\n"
        new = old.removesuffix(".\n") + "; never Auto, Fast or a previous generation.\n"
        assert launchers[index]["stderr"].endswith(old)
        launchers[index]["stderr"] = launchers[index]["stderr"].removesuffix(old) + new
    return {**baseline, "launchers": launchers}


RESOURCE_OVERLAY_PATH = FIXTURE / "routing-10263.json.gz"
RESOURCE_OVERLAY = json.loads(gzip.decompress(RESOURCE_OVERLAY_PATH.read_bytes()))


def approved_launcher_canary_baseline(baseline):
    """Apply #10266's paragraph after surface overlays, preserving other help edits."""
    canary = json.loads((CAPACITY_FIXTURE / "launcher-canary-10266.json").read_bytes())
    launchers = deepcopy(baseline["launchers"])
    for index in canary["launcher_rows"]:
        for replacement in canary["launcher_help_replacements"]:
            before, after = replacement["before"], replacement["after"]
            assert launchers[index]["stdout"].count(before) == 1
            launchers[index]["stdout"] = launchers[index]["stdout"].replace(before, after)
    return {**baseline, "launchers": launchers}


def approved_claude_cap_baseline(baseline):
    """Apply #10355's Claude weekly-cap help lines (99% stop, Opus always blocked)."""
    cap = json.loads((CAPACITY_FIXTURE / "claude-cap-10355.json").read_bytes())
    launchers = deepcopy(baseline["launchers"])
    for replacement in cap["launcher_help_replacements"]:
        before, after = replacement["before"], replacement["after"]
        for index in replacement["rows"]:
            assert launchers[index]["stdout"].count(before) == 1
            launchers[index]["stdout"] = launchers[index]["stdout"].replace(before, after)
    return {**baseline, "launchers": launchers}


def approved_cto_wrappers_baseline(baseline):
    """Apply #10453's CTO-wrapper help lines on top of #10355's cap wording."""
    cto = json.loads((CAPACITY_FIXTURE / "cto-wrappers-10453.json").read_bytes())
    launchers = deepcopy(baseline["launchers"])
    for replacement in cto["launcher_help_replacements"]:
        before, after = replacement["before"], replacement["after"]
        for index in replacement["rows"]:
            assert launchers[index]["stdout"].count(before) == 1
            launchers[index]["stdout"] = launchers[index]["stdout"].replace(before, after)
    return {**baseline, "launchers": launchers}


SEATS_OVERLAY_PATH = CAPACITY_FIXTURE / "routing-10464.json.gz"
SEATS_OVERLAY = json.loads(gzip.decompress(SEATS_OVERLAY_PATH.read_bytes()))
GEMINI_INPUTS = {**INPUTS, **GEMINI_OVERLAY["inputs"]}


def dispatch_key(row):
    return json.dumps(row, sort_keys=True)


def approved_reviewer_seats_baseline(baseline):
    """Apply #10464 (D-129): no Claude model reviews through Cursor.

    The overlay replaces the catalog, role, routing-holder and reviewer surfaces.
    The dispatch matrix is built from budget substitution pins, so deleting the
    Cursor claude-opus-5-5 row only drops that pin's rows; kept rows stay as captured.
    """
    kept = {dispatch_key(row) for row in SEATS_OVERLAY["inputs"]["dispatch"]}
    dispatch = [
        receipt
        for row, receipt in zip(INPUTS["dispatch"], baseline["dispatch"], strict=True)
        if dispatch_key(row) in kept
    ]
    return {**baseline, **SEATS_OVERLAY["surfaces"], "dispatch": dispatch}


ARGON_OVERLAY_PATH = CAPACITY_FIXTURE / "routing-10568.json.gz"
ARGON_OVERLAY = json.loads(gzip.decompress(ARGON_OVERLAY_PATH.read_bytes()))


def approved_argon_trial_baseline(baseline, configuration):
    """Apply #10568's Argon catalog, approval and reviewer additions.

    Historical baseline bytes stay put. Pro, registry, launcher and adapter
    receipts retain their baseline values. Refusal help lists the added slugs.
    """
    updated = {**baseline, **ARGON_OVERLAY["surfaces"]}
    for surface, rows in ARGON_OVERLAY["row_patches"].items():
        copied = deepcopy(updated[surface])
        for index, row in rows.items():
            copied[int(index)] = row
        updated[surface] = copied
    adapters = deepcopy(updated["adapters"])
    for index, row in ARGON_OVERLAY["adapter_patches"][configuration].items():
        adapters[int(index)] = row
    updated["adapters"] = adapters
    return updated


def approved_claude_account_dispatch_baseline(baseline):
    """Apply #10619's account option and argparse usage reflow to refusals."""
    indent = " " * 28
    before = (
        f"{indent}[--mode {{read-only,workspace-write,danger}}] [--model MODEL] [--provider {{openrouter}}]\n"
        f"{indent}[--effort {{low,medium,high,xhigh,max}}] [--repo KEY] [--cwd CWD] [--worktree [WORKTREE]]\n"
        f"{indent}[--pr PR] [--pinned-head SHA] [--branch EXISTING] [--keep-worktree] [--finalize-open-pr]\n"
        f"{indent}[--require-review-verdict] [--review-profile {{code,infra,ukrainian}}]\n"
    )
    after = (
        f"{indent}[--mode {{read-only,workspace-write,danger}}] [--model MODEL] [--claude-account LABEL]\n"
        f"{indent}[--provider {{openrouter}}] [--effort {{low,medium,high,xhigh,max}}] [--repo KEY] [--cwd CWD]\n"
        f"{indent}[--worktree [WORKTREE]] [--pr PR] [--pinned-head SHA] [--branch EXISTING] [--keep-worktree]\n"
        f"{indent}[--finalize-open-pr] [--require-review-verdict] [--review-profile {{code,infra,ukrainian}}]\n"
    )
    dispatch = deepcopy(baseline["dispatch"])
    for row in dispatch:
        if row["stderr"].startswith("usage: delegate.py dispatch "):
            assert row["stderr"].count(before) == 1
            row["stderr"] = row["stderr"].replace(before, after)
    return {**baseline, "dispatch": dispatch}


def approved_hermes_effort_baseline(baseline):
    """Apply #10751's constant Hermes effort warning to the frozen adapter stderr.

    The warning no longer carries the requested effort value, so the captured
    text drops ``='high'``; every other adapter field and surface is unchanged.
    """
    fixture = json.loads((CAPACITY_FIXTURE / "hermes-effort-10751.json").read_bytes())
    adapters = deepcopy(baseline["adapters"])
    for replacement in fixture["adapter_stderr_replacements"]:
        before, after = replacement["before"], replacement["after"]
        for index in replacement["rows"]:
            assert adapters[index]["stderr"].count(before) == 1
            adapters[index]["stderr"] = adapters[index]["stderr"].replace(before, after)
    return {**baseline, "adapters": adapters}


# Claude worker adapter rows whose command carries the shared guard settings.
HOOK_FAILURE_ROWS = list(range(8, 24, 2))
# Guard -> (captured timeout, approved timeout, refuses the call on hook failure).
HOOK_FAILURE_POLICY = {
    "enforce-venv.sh": (3, 10, True),
    "heal-core-bare.py": (3, 10, False),
    "guard-branch-switch-in-main.py": (3, 10, True),
    "guard-admin-merge.py": (30, 30, True),
    "guard-pr-merge.py": (30, 30, True),
    "guard-secret-print.py": (5, 10, True),
    "guard-primary-checkout-write.py": (5, 10, True),
    "guard-public-github-text.py": (5, 10, True),
}


def settings_index(row):
    cmd = row["value"]["cmd"]
    assert cmd.count("--settings") == 1
    return cmd.index("--settings") + 1


def approved_hook_failure_baseline(baseline):
    """Apply #10848's fail-closed guard policy to the Claude worker settings.

    Only the ``--settings`` argument of the eight Claude worker adapter rows
    changes: each shared PreToolUse guard takes its approved timeout, and every
    refusing guard gains ``onFailure: block``. Other fields and surfaces stay.
    """
    adapters = deepcopy(baseline["adapters"])
    for index in HOOK_FAILURE_ROWS:
        cmd = adapters[index]["value"]["cmd"]
        position = settings_index(adapters[index])
        settings = json.loads(cmd[position])
        guards = [hook for group in settings["hooks"]["PreToolUse"] for hook in group["hooks"]]
        assert len(guards) == 9
        for hook in guards:
            before, after, blocks = HOOK_FAILURE_POLICY[Path(hook["command"]).name]
            assert hook["timeout"] == before and "onFailure" not in hook
            hook["timeout"] = after
            if blocks:
                hook["onFailure"] = "block"
        cmd[position] = json.dumps(settings, separators=(",", ":"))
    return {**baseline, "adapters": adapters}


# Apply literal paragraph edits last: a surface overlay such as #10291's Grok
# help revision must neither erase this wording nor have its other lines erased.
PRE_ARGON_HOST_BASELINE = approved_hook_failure_baseline(
    approved_hermes_effort_baseline(
        approved_claude_account_dispatch_baseline(
            approved_cto_wrappers_baseline(
                approved_claude_cap_baseline(
                    approved_cursor_trailer_baseline(
                        approved_launcher_canary_baseline(
                            approved_reviewer_seats_baseline(
                                {
                                    **REVIEW_CAPACITY_BASELINE,
                                    **GEMINI_OVERLAY["surfaces"],
                                    **RESOURCE_OVERLAY["surfaces"],
                                }
                            )
                        )
                    )
                )
            )
        )
    )
)
GROK_LANGUAGE_OVERLAY_PATH = CAPACITY_FIXTURE / "routing-10835.json"
GROK_LANGUAGE_OVERLAY = json.loads(GROK_LANGUAGE_OVERLAY_PATH.read_bytes())


def approved_grok_language_seat_baseline(baseline):
    """Apply #10835 (operator order 2026-10-16) last: two literal field edits.

    ``grok-4.7`` gains the ``ukrainian_review`` role and the fallback
    ``worker_resource_policy`` states the Sonnet worker default, the native Grok
    measurement rule and the Gemini 4 hold. Each edit checks its recorded
    ``before`` value, so a drifted baseline fails instead of being overwritten.
    """
    catalog = deepcopy(baseline["catalog"])
    for row in GROK_LANGUAGE_OVERLAY["catalog_model_fields"]:
        assert catalog["models"][row["model"]][row["field"]] == row["before"]
        catalog["models"][row["model"]][row["field"]] = row["after"]
    fallbacks = deepcopy(baseline["fallbacks"])
    for row in GROK_LANGUAGE_OVERLAY["fallbacks_fields"]:
        assert fallbacks[row["field"]] == row["before"]
        fallbacks[row["field"]] = row["after"]
    return {**baseline, "catalog": catalog, "fallbacks": fallbacks}


ARGON_HOST_BASELINE = approved_argon_trial_baseline(PRE_ARGON_HOST_BASELINE, "host-cli")
GROK_LANGUAGE_BASELINE = approved_grok_language_seat_baseline(ARGON_HOST_BASELINE)


def approved_driver_brief_baseline(baseline):
    """Apply only #10919's Haiku fields and Luna recon/classification roles."""
    path = CAPACITY_FIXTURE / "haiku-luna-brief-10919.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "39b9928c4ce9a261ee329e8f1cb87833a9f9243b9a84298eb2cafbdf056652eb"
    )
    changes = json.loads(path.read_bytes())
    catalog = deepcopy(baseline["catalog"])
    for row in changes["catalog_model_fields"]:
        assert (row["model"], row["field"]) in {
            ("claude-haiku-5-5", "roles"), ("claude-haiku-5-5", "weaknesses"),
            ("claude-haiku-5-5", "notes"), ("gpt-6-luna", "roles"),
        }
        assert catalog["models"][row["model"]][row["field"]] == row["before"]
        catalog["models"][row["model"]][row["field"]] = row["after"]
    dispatch = deepcopy(baseline["dispatch"])
    for row in changes["dispatch_refusals"]:
        target = dispatch[row["index"]]["value"]
        assert target["refusal"] == row["before"]
        assert row["after"] == row["before"].replace(
            "bounded_investigation; review_scheduler",
            "bounded_investigation, readonly_recon, mechanical_classification; review_scheduler",
        )
        target["refusal"] = row["after"]
    return {**baseline, "catalog": catalog, "dispatch": dispatch}


def approved_budget_pin_baseline(baseline):
    """Apply #11110's exhausted, unmapped Claude pin refusals after the other overlays."""
    path = CAPACITY_FIXTURE / "budget-pin-11110.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "4b30a903b56b91349d05eeeb79cdb5a1c13b447e9bcc1aa80b546c54e777418e"
    )
    fixture = json.loads(path.read_bytes())
    dispatch = deepcopy(baseline["dispatch"])
    for replacement in fixture["dispatch_refusal_replacements"]:
        before, after = replacement["before"], replacement["after"]
        for index in replacement["rows"]:
            refusal = dispatch[index]["value"]["refusal"]
            assert refusal.count(before) == 1
            dispatch[index]["value"]["refusal"] = refusal.replace(before, after)
    return {**baseline, "dispatch": dispatch}


WORD_CARD_TOOL_PATH = CAPACITY_FIXTURE / "word-card-tool-11084.json"
# Codex and Codex Desktop read-only rows, which grant every read-only Sources tool.
WORD_CARD_TOOL_ROWS = [0, 4]


# The ULIF tools became read-only when they stopped fetching and caching
# (ULIF local-copy order, 2026-10-28, PR #11918).
ULIF_LOCAL_TOOLS = ("query_ulif", "query_ulif_antonyms", "query_ulif_phraseology", "query_ulif_synonyms")


def approved_sources_tool_baseline(baseline):
    """Apply approved #11084 word-card, #9628 cached Wikipedia and #11918 local ULIF grants.

    Historical captures stay byte-pinned. Only the two Codex reader rows gain
    the explicitly approved tools; every other field and surface stays.
    """
    assert hashlib.sha256(WORD_CARD_TOOL_PATH.read_bytes()).hexdigest() == (
        "d0a1a006af2440f0d823508c8d59228cd7fda6a0dc51eaa894fecf8a47598fb4"
    )
    adapters = deepcopy(baseline["adapters"])
    for replacement in json.loads(WORD_CARD_TOOL_PATH.read_bytes())["adapter_cmd_replacements"]:
        before, after = replacement["before"], replacement["after"]
        assert replacement["rows"] == WORD_CARD_TOOL_ROWS
        for index in replacement["rows"]:
            cmd = adapters[index]["value"]["cmd"]
            assert cmd.count(before) == 1
            cmd[cmd.index(before)] = after
    for index in WORD_CARD_TOOL_ROWS:
        cmd = adapters[index]["value"]["cmd"]
        enabled = next(i for i, value in enumerate(cmd) if value.startswith("mcp_servers.sources.enabled_tools="))
        approvals = next(i for i, value in enumerate(cmd) if value.startswith("mcp_servers.sources.tools="))
        names = json.loads(cmd[enabled].split("=", 1)[1])
        assert not {"query_wikipedia_cached", *ULIF_LOCAL_TOOLS} & set(names)
        assert cmd[approvals] == "mcp_servers.sources.tools={" + ",".join(f'{name}={{approval_mode="approve"}}' for name in names) + "}"
        names = sorted([*names, "query_wikipedia_cached", *ULIF_LOCAL_TOOLS])
        cmd[enabled] = "mcp_servers.sources.enabled_tools=" + json.dumps(names)
        cmd[approvals] = "mcp_servers.sources.tools={" + ",".join(f'{name}={{approval_mode="approve"}}' for name in names) + "}"
    return {**baseline, "adapters": adapters}


MUSE_SEAT_PATH = CAPACITY_FIXTURE / "muse-seat-11026.json"


def approved_muse_seat_baseline(baseline):
    """Apply #11026's Muse subject-seat name to frozen unknown-seat refusals."""
    raw = MUSE_SEAT_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == (
        "eec3a5ff2ff3c4799a6635567b0abb82a83f2dc999968c0a626b8e13e20e0b99"
    )
    reviewer = deepcopy(baseline["reviewer"])
    for replacement in json.loads(raw)["reviewer_fail_closed_reason_replacements"]:
        before, after = replacement["before"], replacement["after"]
        for index in replacement["rows"]:
            reason = reviewer[index]["value"]["fail_closed_reason"]
            assert reason.count(before) == 1
            reviewer[index]["value"]["fail_closed_reason"] = reason.replace(before, after)
    return {**baseline, "reviewer": reviewer}


AGY_MODE_PATH = CAPACITY_FIXTURE / "agy-mode-11152.json"
AGY_AUTHORING_ROWS = [108, 110]
AGY_REVIEW_ROWS = [109, 111]


def approved_agy_mode_baseline(baseline):
    """Apply #11152's auto mode and native MCP config metadata to AGY authoring."""
    assert hashlib.sha256(AGY_MODE_PATH.read_bytes()).hexdigest() == (
        "858a1ef91de7803d0996469ee437788e1ca624a2aa659268271a1304e0712c54"
    )
    fixture = json.loads(AGY_MODE_PATH.read_bytes())
    adapters = deepcopy(baseline["adapters"])
    for replacement in fixture["adapter_cmd_replacements"]:
        before, after = replacement["before"], replacement["after"]
        assert replacement["rows"] == AGY_AUTHORING_ROWS
        for index in replacement["rows"]:
            cmd = adapters[index]["value"]["cmd"]
            assert cmd.count(before) == 1
            assert "--mode" not in cmd
            position = cmd.index(before)
            cmd[position:position + 1] = after.split()
    for replacement in fixture["adapter_metadata_replacements"]:
        before, after = replacement["before"], replacement["after"]
        assert replacement["rows"] == AGY_AUTHORING_ROWS
        for index in replacement["rows"]:
            metadata = json.dumps(adapters[index]["value"]["metadata"])
            assert metadata.count(before) == 1
            adapters[index]["value"]["metadata"] = json.loads(metadata.replace(before, after))
    return {**baseline, "adapters": adapters}


DRIVER_BRIEF_BASELINE = approved_driver_brief_baseline(GROK_LANGUAGE_BASELINE)
RETIREMENT_11327_PATH = CAPACITY_FIXTURE / "routing-11327.json"
RETIREMENT_11327_DIGEST = "354f97d4d02d46a98b966e59aa64ff46f1ccc484ee44989ff9bf1d77aace9774"
PRE_RETIREMENT_INPUTS = {**GEMINI_INPUTS, **SEATS_OVERLAY["inputs"], **ARGON_OVERLAY["inputs"]}


def _drop_cooler_seat(refusal: str, seat: str) -> str:
    """Remove one exact cooler-list seat. Neighboring names such as grok-build stay."""
    marker = "Cooler seats from budget snapshot: "
    head, tail = refusal.split(marker, 1)
    seats, rest = tail.split(". Re-route", 1)
    items = [item.strip() for item in seats.split(",")]
    assert items.count(seat) == 1, seat
    items.remove(seat)
    return f"{head}{marker}{', '.join(items)}. Re-route{rest}"


def approved_retirement_11327_inputs(inputs):
    """Drop the parked Fable 5.1 default budget pin from the dispatch matrix."""
    return {
        **inputs,
        "dispatch": [row for row in inputs["dispatch"] if row["model"] != "claude-fable-5-1"],
    }


def approved_retirement_11327_baseline(baseline, inputs):
    """Apply #11327 last: park Fable 5.1, retire Kimi, and share the Grok/Cursor meter.

    The historical fixture bytes stay. This edits the catalog fields those ids
    own, drops only their removed dispatch pin, collapses the shared cooler
    meter, and refuses the Kimi launcher default.
    """
    assert hashlib.sha256(RETIREMENT_11327_PATH.read_bytes()).hexdigest() == RETIREMENT_11327_DIGEST
    fixture = json.loads(RETIREMENT_11327_PATH.read_text(encoding="utf-8"))
    catalog = deepcopy(baseline["catalog"])
    assert "usage_pools" not in catalog
    catalog["usage_pools"] = fixture["usage_pools"]
    for row in fixture["model_fields"]:
        model = catalog["models"][row["model"]]
        if row["before_missing"]:
            assert row["field"] not in model
        else:
            assert model[row["field"]] == row["before"], (row["model"], row["field"])
        model[row["field"]] = row["after"]
    endpoint = catalog["review_scheduler"]["endpoints"]["kimicc"]
    assert endpoint["models"] == fixture["kimicc_models"]["before"]
    endpoint["models"] = fixture["kimicc_models"]["after"]
    assert catalog["policy"]["notes"] == fixture["policy_notes"]["before"]
    catalog["policy"]["notes"] = fixture["policy_notes"]["after"]
    lane = fixture["remove_budget_pin"]["lane"]
    pin = fixture["remove_budget_pin"]["model"]
    assert pin in catalog["budget_substitution_models"][lane]
    del catalog["budget_substitution_models"][lane][pin]

    approval = deepcopy(baseline["approval"])
    assert approval["contract"] == fixture["approval_contract"]["before"]
    approval["contract"] = fixture["approval_contract"]["after"]

    assert len(inputs["dispatch"]) == len(baseline["dispatch"])
    dispatch = []
    for row_in, row in zip(inputs["dispatch"], baseline["dispatch"], strict=True):
        if row_in["model"] == pin:
            continue
        updated = deepcopy(row)
        refusal = (updated.get("value") or {}).get("refusal")
        if isinstance(refusal, str) and "Cooler seats from budget snapshot:" in refusal:
            drop = "grok" if row_in["agent"] == "cursor" else "cursor"
            updated["value"]["refusal"] = _drop_cooler_seat(refusal, drop)
        dispatch.append(updated)

    launchers = deepcopy(baseline["launchers"])
    for index, recorded in fixture["launcher_rows"].items():
        assert launchers[int(index)] == recorded["old"]
        launchers[int(index)] = recorded["new"]
    return {
        **baseline,
        "catalog": catalog,
        "approval": approval,
        "dispatch": dispatch,
        "launchers": launchers,
    }


def approved_review_usage_11449_baseline(baseline, inputs):
    """Remove usage ordering and non-Claude cap exclusions from approved receipts."""
    reviewer = deepcopy(baseline["reviewer"])
    for case, receipt in zip(inputs["reviewer"], reviewer, strict=True):
        value = receipt.get("value")
        if not isinstance(value, dict) or "trace" not in value:
            continue
        for candidate in [value["selected"], *value["trace"]]:
            if candidate is not None and candidate["selection_score"] is not None:
                score = candidate["selection_score"]
                assert len(score) == 8
                # Keep workload, in-flight counts, failures and the stable tie.
                candidate["selection_score"] = score[2:4] + score[5:]
        for candidate in value["trace"]:
            if candidate["route"] == "claude" or candidate["reason"] != (
                "quota bucket is near cap — automatic assignments are prohibited"
            ):
                continue
            assert candidate["name"] == "openai_frontier"
            record = case["routing_snapshot"]["agents"]["codex"]
            assert record["status"] == "near_cap" and record["health"] == {"healthy": True}
            assert candidate["capacity"]["near_cap"] and candidate["capacity"]["hard_reason"] is None
            # Reuse the already-approved same-input receipt without usage data.
            reference_case = {key: item for key, item in case.items() if key != "routing_snapshot"}
            reference = baseline["reviewer"][inputs["reviewer"].index(reference_case)]["value"]
            admitted = reference["selected"]
            assert admitted["name"] == candidate["name"] and admitted["status"] == "selected"
            value["selected"] = next(row for row in value["trace"] if row["status"] == "selected")
            value["selected"]["status"] = "eligible"
            for field in ("status", "reason", "suitability_rank"):
                candidate[field] = admitted[field]
            score = admitted["selection_score"]
            assert len(score) == 8
            candidate["selection_score"] = score[2:4] + score[5:]
            candidate["health"] = "healthy"
            value["selected"] = deepcopy(candidate)
            value["substitution_note"] = reference["substitution_note"]
    return {**baseline, "reviewer": reviewer}


def approved_native_grok_help_baseline(baseline):
    """Apply #11451's three shared help lines; keep all other receipt fields."""
    before = "  --                         Pass all remaining arguments verbatim to the provider CLI.\n"
    after = (
        before
        + "                             Native Grok drivers take prompt words before this separator;\n"
        "                             after it, only supported session options are accepted.\n"
        "                             For option-looking text, use a prompt such as 'Task: --flag'.\n"
    )
    launchers = deepcopy(baseline["launchers"])
    help_rows = (4, 9, 14, 19, 24, 29, 34, 39, 44, 49, 54, 59, 64, 69)
    assert tuple(i for i, row in enumerate(INPUTS["launchers"]) if row["variant"] == "help") == help_rows
    for index in help_rows:
        assert launchers[index]["stdout"].count(before) == 1
        assert "Native Grok drivers take prompt words" not in launchers[index]["stdout"]
        launchers[index]["stdout"] = launchers[index]["stdout"].replace(before, after)
    return {**baseline, "launchers": launchers}


PRE_BUDGET_PIN_BASELINE = approved_muse_seat_baseline(
    approved_agy_mode_baseline(approved_sources_tool_baseline(DRIVER_BRIEF_BASELINE))
)
PRE_RETIREMENT_BASELINE = approved_budget_pin_baseline(PRE_BUDGET_PIN_BASELINE)
APPROVED_INPUTS = approved_retirement_11327_inputs(PRE_RETIREMENT_INPUTS)
PRE_REVIEW_USAGE_BASELINE = approved_native_grok_help_baseline(
    approved_retirement_11327_baseline(PRE_RETIREMENT_BASELINE, PRE_RETIREMENT_INPUTS)
)
APPROVED_BASELINE = approved_review_usage_11449_baseline(PRE_REVIEW_USAGE_BASELINE, APPROVED_INPUTS)


def test_review_usage_11449_overlay_changes_only_usage_exclusion_and_ordering():
    """Reject unrelated receipt drift, including operational or Claude-cap changes."""
    before = deepcopy(PRE_REVIEW_USAGE_BASELINE)
    original = deepcopy(before)
    after = approved_review_usage_11449_baseline(before, APPROVED_INPUTS)
    assert before == original
    assert after == APPROVED_BASELINE
    assert {k: v for k, v in after.items() if k != "reviewer"} == {
        k: v for k, v in before.items() if k != "reviewer"
    }
    changed = admitted = 0
    for case, old, new in zip(APPROVED_INPUTS["reviewer"], before["reviewer"], after["reviewer"], strict=True):
        if old == new:
            continue
        changed += 1
        assert old.keys() == new.keys() and old["exit_status"] == new["exit_status"]
        old, new = old["value"], new["value"]
        assert {k: v for k, v in old.items() if k not in {"selected", "trace", "substitution_note"}} == {
            k: v for k, v in new.items() if k not in {"selected", "trace", "substitution_note"}
        }
        newly_selected = False
        for prior, current in zip(old["trace"], new["trace"], strict=True):
            expected = deepcopy(prior)
            score = expected["selection_score"]
            if score is not None:
                expected["selection_score"] = score[2:4] + score[5:]
            if prior["status"] == "excluded" and current["status"] == "selected":
                admitted += 1
                newly_selected = True
                assert prior["name"] == "openai_frontier" and prior["route"] == "codex"
                assert prior["reason"] == "quota bucket is near cap — automatic assignments are prohibited"
                assert prior["capacity"]["near_cap"] and prior["capacity"]["hard_reason"] is None
                assert current["health"] == "healthy" and current["reason"] is None
                assert current["suitability_rank"] == {
                    "low": 1, "medium": 0, "high": 2 if case["review_profile"] == "infra" else 1, "critical": 0,
                }[new["resolved_risk"]]
                assert current["selection_score"] == [True, 0.0, [True, 0], [True, 0], "e0279cd4ab474a86717d52ddc8ea496d0fcf6eccab3d60917c1a68ba6db6cdeb"]
                for field in ("status", "reason", "health", "suitability_rank", "selection_score"):
                    expected[field] = current[field]
            elif prior["status"] == "selected" and current["status"] == "eligible":
                assert new["selected"]["name"] == "openai_frontier"
                expected["status"] = "eligible"
            assert current == expected
        assert new["selected"] == next((row for row in new["trace"] if row["status"] == "selected"), None)
        if newly_selected:
            assert new["substitution_note"] is None
        else:
            assert new["substitution_note"] == old["substitution_note"]
            expected = deepcopy(old["selected"])
            if expected is not None and expected["selection_score"] is not None:
                score = expected["selection_score"]
                expected["selection_score"] = score[2:4] + score[5:]
            assert new["selected"] == expected
    assert changed == 1152
    assert admitted == 24


def test_muse_seat_overlay_changes_only_unknown_seat_receipts():
    fixture = json.loads(MUSE_SEAT_PATH.read_bytes())
    assert set(fixture) == {"reviewer_fail_closed_reason_replacements"}
    replacements = fixture["reviewer_fail_closed_reason_replacements"]
    named = [index for row in replacements for index in row["rows"]]
    assert len(named) == len(set(named)) == 56
    before = approved_agy_mode_baseline(approved_sources_tool_baseline(DRIVER_BRIEF_BASELINE))
    original = deepcopy(before)
    after = approved_muse_seat_baseline(before)
    assert before == original
    assert after == PRE_BUDGET_PIN_BASELINE
    assert {k: v for k, v in after.items() if k != "reviewer"} == {
        k: v for k, v in before.items() if k != "reviewer"
    }
    changed = [
        index for index, (old, new) in enumerate(zip(before["reviewer"], after["reviewer"], strict=True))
        if old != new
    ]
    assert changed == sorted(named)
    unnamed = set(range(len(before["reviewer"]))) - set(named)
    assert unnamed
    for index in unnamed:
        assert after["reviewer"][index] == before["reviewer"][index]
    for replacement in replacements:
        old_reason, new_reason = replacement["before"], replacement["after"]
        assert old_reason.startswith("unknown subject seat ")
        assert old_reason.count("kimi, pool, qwen") == 1
        assert new_reason == old_reason.replace("kimi, pool, qwen", "kimi, muse, pool, qwen")
        for index in replacement["rows"]:
            expected = deepcopy(before["reviewer"][index])
            assert expected["value"]["fail_closed_reason"] == old_reason
            expected["value"]["fail_closed_reason"] = new_reason
            assert after["reviewer"][index] == expected
    with pytest.raises(AssertionError):
        approved_muse_seat_baseline(after)

    # Exercise the final shared boundary, not just the adapter's overrides.
    import os
    from unittest.mock import MagicMock

    from lu_machinery.agent_runtime import telemetry
    from lu_machinery.agent_runtime.adapters.base import InvocationPlan
    from lu_machinery.agent_runtime.env_sanitize import build_agent_env
    from lu_machinery.review.model_catalog import activity_role_refusal

    with (
        patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": "/nonexistent", "MUSE_OTHER": "drop"}, clear=True),
        patch("lu_machinery.agent_runtime.agent_github_identity.resolve_agent_github_identity", return_value=None),
    ):
        env = build_agent_env(provider="muse", overrides={"MUSE_NO_AUTO_UPDATE": "1"})
        assert env["MUSE_NO_AUTO_UPDATE"] == "1"
        assert "MUSE_OTHER" not in env
        assert "MUSE_NO_AUTO_UPDATE" not in build_agent_env(
            provider="codex", overrides={"MUSE_NO_AUTO_UPDATE": "1"}
        )
        assert "MUSE_NO_AUTO_UPDATE" not in build_agent_env(
            provider="muse", overrides={"MUSE_NO_AUTO_UPDATE": "sk-not-a-real-key"}
        )

    for model in ("muse-wonder-full-1.0", "muse-spark-1.3"):
        for activity in ("review", "consult"):
            assert activity_role_refusal(model, activity, load_model_catalog()) is not None
        plan = InvocationPlan(
            cmd=["/fixture/muse", "exec", "--model", model, "--reasoning-effort", "high"],
            cwd=Path("/fixture/workspace"),
            metadata={"cli_version": "Muse Code 1.4.11 (1.4.11-R6667.1)"},
        )
        with patch.object(telemetry, "_ORIGINAL_SUBPROCESS_POPEN") as spawn:
            resolved = telemetry.resolve_invocation_telemetry(
                agent_name="muse", plan=plan, requested_model="wrong-request", requested_effort="low"
            )
            assert (resolved.model, resolved.effort, resolved.cli_version) == (model, "high", "1.4.11")
            plan.metadata.clear()
            assert telemetry.resolve_invocation_telemetry(
                agent_name="muse", plan=plan, requested_model=model, requested_effort="high"
            ).cli_version == "unknown"
            spawn.assert_not_called()
    process = MagicMock()
    process.returncode = 0
    process.communicate.return_value = ("Muse Code 1.4.11 (1.4.11-R6667.1)", "")
    with (
        patch.dict(os.environ, {
            "MUSE_NO_AUTO_UPDATE": "0", "GH_TOKEN": "sentinel-parent",
            "OPENAI_API_KEY": "sentinel-parent", "SSH_AUTH_SOCK": "/fixture/socket",
            "LD_PRELOAD": "/fixture/inject.so", "LU_PROBE_TOKEN": "sentinel-parent",
        }, clear=True),
        patch("lu_machinery.agent_runtime.adapters.muse.require_muse_execution_model"),
        patch("lu_machinery.agent_runtime.agent_github_identity.resolve_agent_github_identity") as identity,
        patch.object(telemetry, "_ORIGINAL_SUBPROCESS_POPEN", return_value=process) as spawn,
    ):
        resolved = telemetry.resolve_dispatch_start_telemetry(
            agent_name="muse", requested_model=None, requested_effort=None
        )
        assert (resolved.model, resolved.effort, resolved.cli_version) == ("muse-wonder-full-1.0", "high", "1.4.11")
        assert spawn.call_args.args[0] == ["muse", "--version"]
        assert spawn.call_args.kwargs["env"] == {"MUSE_NO_AUTO_UPDATE": "1"}
        identity.assert_not_called()
        process.returncode = 1
        assert telemetry.resolve_dispatch_start_telemetry(
            agent_name="muse", requested_model=None, requested_effort=None
        ).cli_version == "unknown"
    with patch.object(telemetry, "_ORIGINAL_SUBPROCESS_POPEN", side_effect=OSError("unavailable")):
        assert telemetry.resolve_dispatch_start_telemetry(
            agent_name="muse", requested_model=None, requested_effort=None
        ).cli_version == "unknown"


@pytest.mark.parametrize("configuration", ("host-cli", "no-cli"))
def test_agy_mode_overlay_changes_only_authoring_mode_and_mcp_metadata(configuration):
    path = FIXTURE / ("baseline.json.gz" if configuration == "host-cli" else "no-cli/baseline.json.gz")
    before = json.loads(gzip.decompress(path.read_bytes()))
    original = deepcopy(before)
    after = approved_agy_mode_baseline(before)
    assert before == original
    assert {k: v for k, v in after.items() if k != "adapters"} == {k: v for k, v in before.items() if k != "adapters"}
    changed = [i for i, (old, new) in enumerate(zip(before["adapters"], after["adapters"], strict=True)) if old != new]
    assert changed == AGY_AUTHORING_ROWS
    assert [i for i, row in enumerate(INPUTS["adapters"]) if row["agent"] == "agy" and not row["isolation"]] == changed
    for index in changed:
        old, new = before["adapters"][index], after["adapters"][index]
        expected = deepcopy(old)
        expected["value"]["cmd"][1:1] = ["--mode", "auto"]
        expected["value"]["metadata"]["agy_mcp_config_path"] = "<CAPTURE_ROOT>/home/.gemini/config/mcp_config.json"
        assert new == expected
    assert [i for i, row in enumerate(INPUTS["adapters"]) if row["agent"] == "agy" and row["isolation"]] == AGY_REVIEW_ROWS
    for index in AGY_REVIEW_ROWS:
        assert after["adapters"][index] == before["adapters"][index]
        assert APPROVED_BASELINE["adapters"][index] == before["adapters"][index]
        assert "--mode" not in after["adapters"][index].get("value", {}).get("cmd", [])
    with pytest.raises(AssertionError):
        approved_agy_mode_baseline(after)


def test_retirement_11327_overlay_is_limited_to_fable_kimi_and_the_shared_meter():
    """#11327 parks Fable, retires five Kimi ids, and shares the Grok/Cursor meter."""
    before = deepcopy(PRE_RETIREMENT_BASELINE)
    after = approved_retirement_11327_baseline(deepcopy(before), PRE_RETIREMENT_INPUTS)
    untouched = set(before) - {"catalog", "approval", "dispatch", "launchers"}
    for surface in untouched:
        assert before[surface] == after[surface], surface
    old_models, new_models = before["catalog"]["models"], after["catalog"]["models"]
    assert {mid for mid in old_models if old_models[mid] != new_models[mid]} == {
        "claude-fable-5-1",
        "kimi-code/k3",
        "kimi-code/k3-256k",
        "kimi-code/kimi-for-coding",
        "kimi-code/kimi-for-coding-highspeed",
        "kimi-k3-max",
    }
    assert new_models["claude-fable-5"] == old_models["claude-fable-5"]
    assert new_models["claude-fable-5-1"] == {**old_models["claude-fable-5-1"], "transports": ["native_claude"]}
    assert new_models["claude-fable-5-1"]["lifecycle"] == "active"
    assert new_models["claude-fable-5-1"]["transports"] == ["native_claude"]
    assert all(new_models[mid]["lifecycle"] == "retired" and new_models[mid]["transports"] == [] for mid in (
        "kimi-code/k3",
        "kimi-code/k3-256k",
        "kimi-code/kimi-for-coding",
        "kimi-code/kimi-for-coding-highspeed",
        "kimi-k3-max",
    ))
    assert after["catalog"]["usage_pools"] == {"grok_cursor": {"seats": ["grok", "cursor"]}}
    assert "claude-fable-5-1" not in after["catalog"]["budget_substitution_models"]["cursor"]
    assert set(before["catalog"]["budget_substitution_models"]["cursor"]) - {"claude-fable-5-1"} == set(
        after["catalog"]["budget_substitution_models"]["cursor"]
    )
    launcher_changed = [
        index for index, (old, new) in enumerate(zip(before["launchers"], after["launchers"], strict=True)) if old != new
    ]
    assert launcher_changed == [50, 55]
    assert after["approval"]["rows"] == before["approval"]["rows"]
    assert after["approval"]["holders"] == before["approval"]["holders"]
    assert "Fable 5.1 is parked: not routed by default, explicit pin only;" in after["approval"]["contract"]
    with pytest.raises(AssertionError):
        approved_retirement_11327_baseline(after, PRE_RETIREMENT_INPUTS)


@pytest.mark.parametrize("configuration", ("host-cli", "no-cli"))
@pytest.mark.usefixtures("configured_roots")
def test_sources_tool_overlay_adds_only_approved_read_only_grants(configuration):
    """Only the approved word-card and cached Wikipedia grants alter the captured argv."""
    from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets

    path = FIXTURE / ("baseline.json.gz" if configuration == "host-cli" else "no-cli/baseline.json.gz")
    before = json.loads(gzip.decompress(path.read_bytes()))
    original = deepcopy(before)
    after = approved_sources_tool_baseline(before)
    assert before == original
    assert {k: v for k, v in after.items() if k != "adapters"} == {k: v for k, v in before.items() if k != "adapters"}
    changed = [i for i, (old, new) in enumerate(zip(before["adapters"], after["adapters"], strict=True)) if old != new]
    assert changed == WORD_CARD_TOOL_ROWS
    read_only = list(sources_tool_sets()[0])
    assert "word_card" in read_only
    for index in changed:
        assert INPUTS["adapters"][index] == {
            "agent": ("codex", "codex-desktop")[changed.index(index)],
            "isolation": False,
            "mode": "read-only",
        }
        old, new = before["adapters"][index], after["adapters"][index]
        assert {k: v for k, v in old.items() if k != "value"} == {k: v for k, v in new.items() if k != "value"}
        assert {k: v for k, v in old["value"].items() if k != "cmd"} == {
            k: v for k, v in new["value"].items() if k != "cmd"
        }
        old_cmd, new_cmd = old["value"]["cmd"], new["value"]["cmd"]
        tokens = [k for k, (a, b) in enumerate(zip(old_cmd, new_cmd, strict=True)) if a != b]
        assert [old_cmd[k].split("=", 1)[0] for k in tokens] == [
            "mcp_servers.sources.enabled_tools",
            "mcp_servers.sources.tools",
        ]
        enabled, approvals = (new_cmd[k].split("=", 1)[1] for k in tokens)
        assert json.loads(enabled) == read_only
        assert json.loads(enabled) == sorted(
            [*json.loads(old_cmd[tokens[0]].split("=", 1)[1]), "word_card", "query_wikipedia_cached", *ULIF_LOCAL_TOOLS]
        )
        assert approvals == "{" + ",".join(f'{name}={{approval_mode="approve"}}' for name in read_only) + "}"


def test_grok_ukrainian_role_confers_no_ukrainian_review_route():
    """Code and infra reviewer roles confer no Ukrainian review route."""
    source = Path(__file__).resolve().parents[2]
    catalog = yaml.safe_load((source / machinery_package() / "config/model_catalog.yaml").read_text(encoding="utf-8"))
    assert "ukrainian_review" not in catalog["models"]["grok-4.7"]["roles"]
    assert catalog["models"]["grok-4.7"]["lifecycle"] == "active"
    assert catalog["models"]["grok-4.7"]["roles"] == ["coding", "standard_review", "critical_review"]
    assert catalog["models"]["grok-4.7"]["transports"] == ["native_grok", "cursor"]
    assert catalog["seats"]["xai_reviewer"]["routes"]["native"]["review_profiles"] == ["code", "infra"]


def guard_policy(settings):
    return [
        (group["matcher"], Path(hook["command"]).name, hook["timeout"], hook.get("onFailure"))
        for group in settings["hooks"]["PreToolUse"]
        for hook in group["hooks"]
    ]


@pytest.mark.parametrize("configuration", ("host-cli", "no-cli"))
def test_hook_failure_overlay_changes_only_worker_guard_settings(configuration):
    path = FIXTURE / ("baseline.json.gz" if configuration == "host-cli" else "no-cli/baseline.json.gz")
    before = json.loads(gzip.decompress(path.read_bytes()))
    original = deepcopy(before)
    after = approved_hook_failure_baseline(before)
    assert before == original
    assert {k: v for k, v in after.items() if k != "adapters"} == {k: v for k, v in before.items() if k != "adapters"}
    changed = [i for i, (old, new) in enumerate(zip(before["adapters"], after["adapters"], strict=True)) if old != new]
    assert changed == HOOK_FAILURE_ROWS
    assert [i for i, row in enumerate(before["adapters"]) if "--settings" in row.get("value", {}).get("cmd", [])] == (
        HOOK_FAILURE_ROWS
    )
    source = json.loads((Path(__file__).resolve().parents[1] / "fixtures/product_tree/agents_extensions/shared/settings.json").read_bytes())
    tracked = {name: (timeout, on_failure) for _, name, timeout, on_failure in guard_policy(source)}
    for index in changed:
        old, new = before["adapters"][index], after["adapters"][index]
        assert INPUTS["adapters"][index]["agent"] in {"claude", "claude-desktop", "claude-infra", "claude-monitor"}
        position = settings_index(old)
        old_cmd, new_cmd = old["value"]["cmd"], new["value"]["cmd"]
        assert old_cmd[:position] + old_cmd[position + 1 :] == new_cmd[:position] + new_cmd[position + 1 :]
        assert {k: v for k, v in old["value"].items() if k != "cmd"} == {
            k: v for k, v in new["value"].items() if k != "cmd"
        }
        assert {k: v for k, v in old.items() if k != "value"} == {k: v for k, v in new.items() if k != "value"}
        old_settings, new_settings = json.loads(old_cmd[position]), json.loads(new_cmd[position])
        assert {k: v for k, v in old_settings.items() if k != "hooks"} == {
            k: v for k, v in new_settings.items() if k != "hooks"
        }
        old_policy, new_policy = guard_policy(old_settings), guard_policy(new_settings)
        assert [row[:2] for row in old_policy] == [row[:2] for row in new_policy]
        assert {row[3] for row in old_policy} == {None}
        for matcher, name, timeout, on_failure in new_policy:
            assert (timeout, on_failure) == tracked[name], (matcher, name)
        assert [row[1] for row in new_policy if row[3] is None] == ["heal-core-bare.py"]


@pytest.mark.usefixtures("configured_roots")
def test_catalog_authorizes_no_claude_review_through_cursor(monkeypatch, tmp_path):
    """#10464 AC-01/AC-02: no Claude review seat on Cursor; #2643: retired Sonnet on no ladder or transport."""
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))  # the packaged catalog, without a host's override
    catalog = load_model_catalog()
    candidates = catalog["review_candidates"]
    family = {name: catalog["models"][row["model_id"]]["family"] for name, row in candidates.items()}
    assert not [
        name for name, row in candidates.items() if family[name] == "anthropic" and row["transport"] == "cursor"
    ]
    ladders = catalog["review_ladders"]
    for risk in ("critical", "high", "medium", "low"):
        for rung in ladders[risk]:
            for name in rung:
                assert not (family[name] == "anthropic" and candidates[name]["transport"] == "cursor"), (risk, name)
        on_ladder = {name for rung in ladders[risk] for name in rung}
        assert not [name for name in on_ladder if "sonnet" in name], risk
        assert CURRENT_OPUS in on_ladder, risk
        # #2133: the xAI seat reviews through its native CLI; no reviewer runs through Cursor.
        assert not [name for name in on_ladder if candidates[name]["transport"] == "cursor"], risk
        assert "grok-4.7-native" not in on_ladder, risk  # Grok is closed for the fleet.
    for risk in ("low", "medium", "high", "critical"):
        routes = catalog["roles"][f"code_review_{risk}"]["routes"]
        assert not [route for route in routes if route.endswith("/cursor_fallback")]
        assert "xai_reviewer/native" not in routes
    assert list(catalog["seats"]["anthropic_authority"]["routes"]) == ["native"]
    assert catalog["seats"]["xai_reviewer"]["model_id"] == "grok-4.7"
    opus = catalog["models"][CURRENT_OPUS]
    assert (opus["routing_wire_ids"], opus["transports"]) == (
        {"native_claude": CURRENT_OPUS},
        ["native_claude"],
    )
    # No Cursor substitution row exists, so no Claude model substitutes onto Cursor (GROK-CANCEL-1110).
    assert "cursor" not in catalog["budget_substitution_models"]
    assert catalog["models"]["claude-fable-5-1"]["lifecycle"] == "active"
    assert catalog["models"]["claude-fable-5-1"]["transports"] == ["native_claude"]
    assert catalog["models"]["claude-sonnet-5-5"]["transports"] == []


@pytest.mark.usefixtures("configured_roots")
def test_packaged_opus_5_6_admits_working_roles_and_native_efforts(monkeypatch, tmp_path):
    """Defect class: the wheel lacks native Opus 5.6 worker capabilities supplied by a local override."""
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    catalog = load_model_catalog()
    model = "claude-opus-5-6"
    opus = catalog["models"][model]
    assert {"implementation", "bounded_implementation", "english_prose", "routine_mechanical",
            "mechanical_classification", "readonly_recon"} <= set(opus["roles"])
    assert opus["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert require_execution_model(model, transport="native_claude", catalog=catalog) == model
    assert all(effort_refusal(model, effort, catalog) is None for effort in opus["efforts"])
    assert effort_refusal(model, "minimal", catalog) is not None


# Literal digests bind the #10205 Cursor wire pin and allowlist revision and
# the #10262 explicit AGY review-risk refusals in both configurations, and the #10630
# capture-driver account; see SPEC.md.
PINNED_DIGESTS = {
    "v2-baseline.json.gz": "a5896adf4248b202b303e16b797f038a6094c97bd2be166b177d6c8929ea8b43",
    "routing-10263.json.gz": "3385853a0070ab9a2f77e1fb40d9178ce195e44e7fd6b8c8245702ec529b7d16",
    "SHA256SUMS": "4cba22dff8338f75c8ae96b35119c3da2bea3b3d7d6418c49e466ddc0ddf73a8",
    "SPEC.md": "ed7438340b60df7dcf51271dac1b03952fe96617edd249f14aaed1ecb33a0ede",
    "baseline.json.gz": "2cf8945084c13d7ce0b55e98a91522e897baee5ba53648f21ec7ae7b66cdaa5d",
    "inputs.json": "4f9d9dd89acff3872a9e627a9627516c65b7e410da28464a4dda9105c0ec34b0",
    "no-cli/SHA256SUMS": "7e5b78a91bd237a012805983da7d40f854c9802eae969d0f5e4fabcc0d2afea8",
    "no-cli/baseline.json.gz": "d3b4e4776f701d3f1304a48de75c0e9bb1d488a1837000bb9113957eace9896d",
    "no-cli/inputs.json": "4f9d9dd89acff3872a9e627a9627516c65b7e410da28464a4dda9105c0ec34b0",
    "no-cli/occurrences.json.gz": "8ca9e434a36e330dab713ddcc8c2c368c18e31666ee18bef2de2505b15aa12c7",
    "occurrences.json.gz": "8ca9e434a36e330dab713ddcc8c2c368c18e31666ee18bef2de2505b15aa12c7",
}


def _is_direct_fixture_bytecode(root: Path, path: Path) -> bool:
    """True only for a regular ``__pycache__/*.pyc`` file directly under ``root``.

    Generated test bytecode is not fixture content (#10615). A symlink, a
    non-``.pyc`` name, and any nested cache stay visible to the pin.
    """
    relative = path.relative_to(root)
    if len(relative.parts) != 2:
        return False
    cache_name, name = relative.parts
    if cache_name != "__pycache__" or not name.endswith(".pyc"):
        return False
    return not path.is_symlink() and path.is_file()


def routing_fixture_pin_members(root: Path) -> set[str]:
    """Relative files the pin binds. Generated bytecode caches are omitted."""
    return {
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() and not _is_direct_fixture_bytecode(root, path)
    }


def assert_frozen_routing_fixture_pinned(root: Path) -> None:
    """Require every literal digest, and no other fixture content, under ``root``."""
    assert PINNED_DIGESTS
    members = routing_fixture_pin_members(root)
    missing = sorted(set(PINNED_DIGESTS) - members)
    extra = sorted(members - set(PINNED_DIGESTS))
    assert not missing and not extra, f"pin membership missing={missing} extra={extra}"
    for name, expected in PINNED_DIGESTS.items():
        actual = hashlib.sha256((root / name).read_bytes()).hexdigest()
        assert actual == expected, f"{name} pinned digest mismatch"


# The current fixture contains only the expanded catalog and the existing 1432
# reviewer cases. It was computed with pure resolver calls, without launching workers.
_V2_BASELINE_PATH = FIXTURE / "v2-baseline.json.gz"
assert hashlib.sha256(_V2_BASELINE_PATH.read_bytes()).hexdigest() == PINNED_DIGESTS[_V2_BASELINE_PATH.name]
_V2_BASELINE = json.loads(gzip.decompress(_V2_BASELINE_PATH.read_bytes()))
# ``refresh_current_baseline`` recaptures it; the pinned digest below then needs the printed value.
CURRENT_BASELINE = _V2_BASELINE["baseline"]
CURRENT_INPUTS = _V2_BASELINE["inputs"]
CURRENT_CATALOG_REVIEW_DATE = "2026-12-24"

MUSE_REVIEW_CANDIDATE = {
    "model_id": "muse-wonder-full-1.0", "route": "muse", "transport": "native_muse",
    "invocation": ".venv/bin/python scripts/dispatch.py dispatch --agent muse --model muse-wonder-full-1.0 --effort high --contributor-mode off",
    "review_profiles": ["code", "infra"], "capabilities": ["code_review"], "suitability_roles": ["routine_review"],
}
def _pop_advisory_roles(catalog):
    """Remove the ``advisory_roles`` section, which the frozen catalogs predate."""
    # The envelope role is the one advisory_roles entry, of the bounded route; it is checked against the
    # route's advisor, not frozen here. The removed budget elevation role left no other entry.
    envelope = catalog["advisory_roles"].pop("bounded_advisory_envelope")
    advisor = catalog["execution_routing"]["sol_advised_bounded"]["advisor"]
    assert (envelope["effort"], envelope["output_fields"]) == (advisor["effort"], advisor["output_fields"])
    assert catalog.pop("advisory_roles") == {}


def with_advisory_roles(frozen):
    """A frozen pre-advisory catalog plus the live ``advisory_roles`` section, its holders and consult roles.

    Validation requires the section (bounded admission reads the envelope role from it), so the
    historical pins are checked as the pin plus this overlay, and ``without_advisory_roles`` returns the pin.
    """
    live = load_model_catalog()
    catalog = deepcopy(frozen)
    catalog["advisory_roles"] = deepcopy(live["advisory_roles"])
    consult = catalog["review_scheduler"]["activity_roles"]["consult"]
    for role in catalog["advisory_roles"]:
        for model_id, model in live["models"].items():
            if role in model["roles"] and role not in catalog["models"][model_id]["roles"]:
                catalog["models"][model_id]["roles"].append(role)
        if role in live["review_scheduler"]["activity_roles"]["consult"] and role not in consult:
            consult.append(role)
    return catalog


def without_advisory_roles(catalog):
    """``with_advisory_roles`` undone: the frozen catalog the overlay was built from."""
    catalog = deepcopy(catalog)
    _pop_advisory_roles(catalog)
    return catalog


def approved_dispatcher_spelling(value):
    """``value`` with the dispatcher spelled as the frozen fixtures and approvals spell it.

    They name ``scripts/dispatch.py``. The machinery-move path and the installed
    ``python -m <package>.dispatch`` invocation both rewrite that spelling. Only those
    exact forms, alone or after the project interpreter, are mapped, so every other
    byte still has to match.
    """
    package = machinery_package()
    if isinstance(value, dict):
        return {key: approved_dispatcher_spelling(item) for key, item in value.items()}
    if isinstance(value, list):
        return [approved_dispatcher_spelling(item) for item in value]
    if isinstance(value, str):
        if value == f"{package}/dispatch.py":
            return "scripts/dispatch.py"
        for moved in (
            f".venv/bin/python {package}/dispatch.py ",
            f".venv/bin/python -m {package}.dispatch ",
        ):
            if value.startswith(moved):
                return ".venv/bin/python scripts/dispatch.py " + value[len(moved):]
    return value


def assert_frozen_surfaces(actual, *, surfaces):
    """Compare surviving catalog/resolver results with the literal current fixture."""
    assert set(actual) == set(surfaces)
    for surface in surfaces:
        value = approved_dispatcher_spelling(deepcopy(actual[surface]))
        expected = deepcopy(CURRENT_BASELINE[surface])
        if surface == "catalog":
            _pop_advisory_roles(value)
            # The pinned fixture predates these dispatcher additions.
            # Overlay just those fields and never replace a frozen value.
            live = load_model_catalog()
            for lane in ("agy_turn", "claude_advised", "lexical_review"):
                assert lane not in expected["execution_routing"]
                expected["execution_routing"][lane] = live["execution_routing"][lane]
            # Compare the new execution defaults against the pre-S04 behavior.
            additions = {
                "intake_triage": {"model_id": live["seats"]["mechanical_worker"]["model_id"]},
                "codex_transport_health": {"model_id": live["seats"]["openai_frontier"]["model_id"], "effort": "medium"},
                "release_takeover": {"effort": "high"},
                "planted_defects": {"effort": "high"},
            }
            assert additions.keys().isdisjoint(expected["execution_routing"])
            expected["execution_routing"].update(additions)
            # #3980 adds one model and changes no other entry.
            assert "xai-grok5" not in expected["models"]
            expected["models"]["xai-grok5"] = {
                key: field for key, field in live["models"]["xai-grok5"].items()
                if key not in {"observed_name", "routing_wire_ids"}}
            for seat in ("google_api_credit", "openai_frontier"):
                model = live["seats"][seat]["model_id"]
                assert "opencode_api" not in expected["models"][model]
                expected["models"][model]["opencode_api"] = live["models"][model]["opencode_api"]
            # #4300 widens KubeDojo's lesson_content_paths with lesson records and lab proofs.
            assert expected["review_scheduler"]["lesson_content_paths"] == {
                "kube-dojo/kube-dojo.github.io": ["src/content/docs/**", "src/data/daily/**"],
            }
            expected["review_scheduler"]["lesson_content_paths"] = live["review_scheduler"]["lesson_content_paths"]
            # #4308 changes only Sol's API role note in this frozen model entry.
            sol = expected["models"]["gpt-6.2-sol"]
            sol["notes"] = sol["notes"].replace(
                "refuses; not eligible for review of record, advice or driving until a measured canary.",
                "refuses. On those endpoints Sol can review and advise in read-only mode only and cannot drive (#4308).",
            )
            # #4323 adds the Grok Build 2.x third-party credit-grant lock under policy.
            assert "grok_app_third_party_grant" not in expected["policy"]
            expected["policy"]["grok_app_third_party_grant"] = live["policy"]["grok_app_third_party_grant"]
        assert value == expected, f"current surface differs: {surface}"


def refresh_current_baseline():
    """Recapture the existing cases with frozen time, no live usage, and no dispatches."""
    from functools import partial

    from lu_machinery.fleet import credit_lane
    from lu_machinery.review.reviewer_resolver import ResolverInputs, resolve_reviewer
    from lu_machinery.review.role_resolution import expanded_legacy_view
    from tests.claude_route_accounts import HOST_ACCOUNT
    from tests.review.conftest import grok_review_on, neon_code_review_on

    capture = deepcopy(_V2_BASELINE)
    capture["baseline"]["catalog"] = approved_dispatcher_spelling(without_advisory_roles(plain(expanded_legacy_view())))
    usage_dir = _V2_BASELINE_PATH.parent / ".recapture-no-live-usage"
    assert not usage_dir.exists()
    receipts = []
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        patch("lu_machinery.agent_runtime.model_pause.load_policy", return_value={}),
        # Match conftest's hermetic AGY Claude window instead of reading the host.
        patch("lu_machinery.agent_runtime.model_pause.routing_budget_used_pct", return_value=0.0),
        patch.object(credit_lane, "routing_facts", partial(credit_lane.routing_facts, now=FIXED_NOW, usage_dir=usage_dir)),
        patch.object(credit_lane, "published_credit_relief", partial(credit_lane.published_credit_relief, now=FIXED_NOW)),
    ):
        # The rotation that test_frozen_complete_reviewer_receipts fixes.
        grok_review_on.__wrapped__(monkeypatch)
        neon_code_review_on.__wrapped__(monkeypatch)
        for raw_case in capture["inputs"]["reviewer"]:
            case = deepcopy(raw_case)
            for key in ("required_capabilities", "subject_seats", "subject_families", "author_families"):
                if key in case:
                    case[key] = frozenset(case[key])
            if "owned_paths" in case:
                case["owned_paths"] = tuple(case["owned_paths"])
            receipts.append(approved_dispatcher_spelling(observed(
                lambda case=case: resolve_reviewer(
                    ResolverInputs(**case, claude_account=HOST_ACCOUNT), recent_review_counts={}
                ))))
    capture["baseline"]["reviewer"] = receipts
    assert capture["inputs"] == _V2_BASELINE["inputs"]
    raw = gzip.compress(encode(capture), mtime=0)
    _V2_BASELINE_PATH.write_bytes(raw)
    print(json.dumps({"cases": len(receipts), "inputs_sha256": hashlib.sha256(encode(capture["inputs"])).hexdigest(),
                      "baseline_sha256": hashlib.sha256(raw).hexdigest()}))


def test_deepseek_flash_execution_requires_opencode():
    catalog = load_model_catalog()
    assert require_execution_model("deepseek-v4.1-flash", transport="opencode", catalog=catalog) == "deepseek-v4.1-flash"
    with pytest.raises(ModelCatalogError, match="requires the opencode transport"):
        require_execution_model("deepseek-v4.1-flash", transport="native_codex", catalog=catalog)


@pytest.mark.parametrize("model_id", ["deepseek-v4-pro", "deepseek-v4-flash", "deepseek-other"])
def test_other_deepseek_execution_models_stay_refused(model_id):
    catalog = deepcopy(load_model_catalog())
    # Even an active new catalog entry cannot widen the operator's Flash-only order.
    if model_id == "deepseek-other":
        catalog["models"][model_id] = deepcopy(catalog["models"]["deepseek-v4.1-flash"])
    with pytest.raises(ModelCatalogError, match=r"retired|only deepseek-v4\.1-flash"):
        require_execution_model(model_id, transport="opencode", catalog=catalog)
    with pytest.raises(ModelCatalogError, match=r"retired|only deepseek-v4\.1-flash"):
        _require_routable_model(catalog["models"], model_id, "test execution reference")


def test_gemini_helium_trial_admission_and_routing_exclusion():
    """Defect class (C-12101): gemini-helium losing explicit AGY trial admission, leaking into
    automatic routing/substitutions, modifying Hydrogen/Neon defaults, or gaining review/consult/danger authority."""
    from lu_machinery.dispatcher import checks
    from lu_machinery.review.model_catalog import (
        CATALOG_PATH,
        CONSULT_ACTIVITY,
        REVIEW_ACTIVITY,
        activity_role_refusal,
    )

    selectors = (
        "gemini-helium-low",
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-helium-xhigh",
    )
    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    routing_raw = {key: value for key, value in raw.items() if key != "models"}
    assert "gemini-helium" not in json.dumps(routing_raw, default=str)

    catalog = load_model_catalog()
    routing_expanded = {key: value for key, value in catalog.items() if key != "models"}
    assert "gemini-helium" not in json.dumps(routing_expanded, default=str)

    fallbacks_path = CATALOG_PATH.with_name("agent_fallback_substitutions.yaml")
    assert "gemini-helium" not in fallbacks_path.read_text(encoding="utf-8")

    entry = catalog["models"]["gemini-helium"]
    assert entry["family"] == "google"
    assert entry["lifecycle"] == "active"
    assert entry["transports"] == ["agy"]
    assert entry["routing_wire_ids"] == {"agy": "gemini-helium-medium"}
    assert entry["runtime_model_ids"] == ["gemini-helium-low", "gemini-helium-high", "gemini-helium-xhigh"]
    assert entry["modes"] == ["read-only", "workspace-write"]
    assert entry["roles"] == ["implementation", "test"]
    assert "qualification_pending" in entry["weaknesses"]

    # Hydrogen and Neon stay active and hold their existing AGY driver/review defaults.
    assert catalog["models"]["gemini-4-hydrogen"]["lifecycle"] == "active"
    assert catalog["models"]["gemini-4-neon"]["lifecycle"] == "active"
    assert catalog["orchestrator_seats"]["agy"]["model_id"] == "gemini-4-hydrogen"
    assert catalog["seats"]["google_bounded"]["model_id"] == "gemini-4-neon"

    for selector in ("gemini-helium", *selectors):
        assert require_execution_model(selector, transport="agy", catalog=catalog) == "gemini-helium"
        for disallowed_transport in ("native_codex", "native_claude", "opencode"):
            with pytest.raises(ModelCatalogError, match=f"no admitted {disallowed_transport} transport"):
                require_execution_model(selector, transport=disallowed_transport, catalog=catalog)
        assert activity_role_refusal(selector, REVIEW_ACTIVITY, catalog) is not None
        assert activity_role_refusal(selector, CONSULT_ACTIVITY, catalog) is not None
        for mode in ("read-only", "workspace-write"):
            checks.check_model_admission("agy", selector, mode, {}, b"")
        with pytest.raises(ValueError, match="does not run in mode 'danger'"):
            checks.check_model_admission("agy", selector, "danger", {}, b"")
        for review_opts in (
            {"risk": "medium"},
            {"review_profile": "code"},
            {"branch": "feature"},
            {"language_lane": True},
        ):
            with pytest.raises(ValueError, match="holds no review"):
                checks.check_model_admission("agy", selector, "read-only", review_opts, b"")


def test_kubedojo_lesson_content_paths_lists_exact_exam_version_baseline():
    """Defect class (#4300 follow-up): review_scheduler.lesson_content_paths missing the exact
    scripts/quality/exam-version-literal-baseline.yaml entry for kube-dojo/kube-dojo.github.io,
    matching adjacent scripts/quality/ paths with a wildcard, or exposing it on another repository."""
    catalog = load_model_catalog()
    lesson_paths = catalog["review_scheduler"]["lesson_content_paths"]
    kd_globs = lesson_paths["kube-dojo/kube-dojo.github.io"]
    exact = "scripts/quality/exam-version-literal-baseline.yaml"
    assert exact in kd_globs
    assert [g for g in kd_globs if g.startswith("scripts/quality/")] == [exact]
    for repo, globs in lesson_paths.items():
        if repo.casefold() != "kube-dojo/kube-dojo.github.io":
            assert exact not in globs
            assert not any(g.startswith("scripts/quality/") for g in globs)
