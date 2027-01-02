"""The Grok bot account: shown on both pages and reported when it ends early, but never a place for work (#2886)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import (
    account_logins,
    ai_accounts,
    model_stats_rows,
    runtime_router,
    snapshot_collector,
    snapshot_store,
    state_router,
    subscriptions,
)
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
from lu_machinery.dispatcher.providers import grok
from lu_machinery.fleet import account_watch
from lu_machinery.orchestration import task_record_store

_NOW = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
_RESET = _NOW + timedelta(hours=84)  # half of the week is over
Seed = Callable[..., None]


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, even_use: type) -> Seed:
    """Four healthy accounts beside a Grok reading of the given age, or none."""
    cache = tmp_path / "codexbar.json"
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache))
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(tmp_path / "absent.json"))
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: False)
    monkeypatch.setattr(account_logins, "_snapshot", None)

    def window(used: float) -> dict[str, Any]:
        return {"usedPercent": used, "resetsAt": _iso(_RESET), "windowMinutes": 10080}

    def write(grok_age_min: float | None, used: float = 70.0) -> None:
        fresh = _iso(_NOW - timedelta(minutes=1))
        claude = {"freshness": "fresh", "fetched_at": fresh, "windows": {
            "weekly": {"used_pct": 49.0, "resets_at": _iso(_RESET), "window_minutes": 10080}}}
        monkeypatch.setattr(subscriptions, "_monitor_reading", lambda key: claude if key.startswith("claude") else None)
        pools: dict[str, Any] = {name: {"read_at": fresh, "usage": {"usage": {"secondary": window(49.0)}}}
                                 for name in ("Codex a", "Codex b")}
        pools["AGY"] = {"read_at": fresh, "usage": {"usage": {"extraRateWindows": [
            {"title": f"{group} weekly", "window": window(49.0)} for group in ("Gemini", "Claude/GPT")]}}}
        if grok_age_min is not None:
            pools["Grok+Cursor"] = {"read_at": _iso(_NOW - timedelta(minutes=grok_age_min)),
                                    "usage": {"usage": {"primary": window(used), "loginMethod": "SuperGrok"}}}
        cache.write_text(json.dumps({"written_at": fresh, "pools": pools}), encoding="utf-8")

    return write


def _public() -> dict[str, dict[str, Any]]:
    payload = runtime_router._public_subscriptions(subscriptions.subscriptions_snapshot(now=_NOW))
    return {row["account"]: row for provider in payload["providers"] for row in provider["accounts"]}


def test_the_grok_bot_has_one_row_with_its_pace_on_both_pages(seed: Seed) -> None:
    """Defect class: the account that the owner uses is hidden, or runs under the name of another product."""
    seed(1)
    rows = [row for row in state_router.build_pace_snapshot(now=_NOW)["accounts"] if row["pool"] == "grok"]
    assert [row["account"] for row in rows] == ["Grok bot"]
    pace, page = rows[0], _public()["Grok bot"]
    assert (pace["used_pct"], pace["target_used_pct"], pace["resets_at"]) == (70.0, 50.0, _iso(_RESET))
    assert pace["status"] == "runs_dry" and "2 days too early" in pace["forecast"]
    assert (page["weekly"]["used_pct"], page["weekly"]["resets_at"], page["watch_only"]) == (70.0, _iso(_RESET), True)
    assert page["unspent_headroom"]["text"] == pace["forecast"]  # one forecast, not one for each page


@pytest.mark.parametrize("age_min", [None, 25.0])
def test_an_unreadable_grok_bot_leaves_the_sections_whole(
    seed: Seed, monkeypatch: pytest.MonkeyPatch, age_min: float | None,
) -> None:
    """Defect class: a missing or old reading of an account without work makes the readings of all others partial."""
    seed(age_min)
    pace = state_router.build_pace_snapshot(now=_NOW)
    row = next(row for row in pace["accounts"] if row["account"] == "Grok bot")
    assert (row["status"], row["used_pct"], row["forecast"].startswith("no forecast")) == ("unknown", None, True)
    assert (pace["state"], pace["reason"], pace["age_s"]) == ("fresh", None, 60.0)

    snapshot = subscriptions.subscriptions_snapshot(now=_NOW)
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda: snapshot)
    assert runtime_router.runtime_subscriptions().headers["X-Snapshot-State"] == "fresh"
    # The same gap in an account that work runs on still shows.
    snapshot["providers"][1]["accounts"][0]["reading"] = {"status": "unknown", "read_at": None, "age_s": None}
    assert runtime_router.runtime_subscriptions().headers["X-Snapshot-State"] == "stale"


@pytest.mark.parametrize(("account", "state"), [("Grok bot", "fresh"), ("Codex a", "stale")])
def test_a_stored_answer_judges_only_accounts_that_work_runs_on(tmp_path: Path, account: str, state: str) -> None:
    """Defect class: the web process, which serves the stored copy, calls it stale for the watched account."""
    accounts = [{"account": "Claude a", "watch_only": False, "reading": {"status": "fresh"}},
                {"account": account, "watch_only": subscriptions.is_watch_only(account), "reading": {"status": "unknown"}}]
    body = json.dumps({"subscriptions": {"providers": [{"provider": "any", "accounts": accounts}]}}).encode()
    ctx = fixture_context(tmp_path)
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    writer.write_snapshot(key="routing-budget:dispatch:subs", status_code=200, content_type="application/json",
                          body=body, collected_at=time.time(), stale_after_s=900.0)
    writer.close()
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/runtime/subscriptions").headers["X-Snapshot-State"] == state


def test_no_list_that_work_is_chosen_from_names_the_grok_bot(seed: Seed) -> None:
    """Defect class: showing the account also offers its unused share to the fleet as room for work."""
    seed(1, used=5.0)  # most of its week would be left over
    snapshot, config = subscriptions.subscriptions_snapshot(now=_NOW), subscriptions.read_pace_config()
    states = subscriptions.pool_statuses(snapshot, config=config, now=_NOW, readings=subscriptions.READINGS)
    assert states["grok"]["unspent_headroom"]["status"] in {"red", "amber"}
    limits = ai_accounts.build_limits(
        account_rows={row["account"]: row for provider in snapshot["providers"] for row in provider["accounts"]},
        active_pools=subscriptions.shown_pool_ids(), pool_states=states, credit_rows=[], credit_statuses={},
        credit_models={}, thresholds=config["unspent_headroom"], now=_NOW)
    listed = {item["pool_id"] for name in ("runs_out", "unspent", "fine", "unknown") for item in limits[name]}
    assert listed == set(subscriptions.active_pool_ids().values()) - {"grok"}
    assert "grok" not in account_watch.POOL_ACCOUNT_FLAGS


def _watch(tmp_path: Path, forecast: dict[str, Any], *, reset: datetime = _RESET, now: datetime = _NOW,
           **row: Any) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    pool = {"status": "cool", "stale": False, "used_pct": 40.0, "burn_pct_per_hour": 0.0, "in_flight": 0,
            "weekly_resets_at": _iso(reset), "target_at": _iso(reset), "unspent_headroom": forecast, **row}
    account_watch.tick(
        budget={"generated_at": _iso(now), "diagnostics": {"stale": False, "data_age_s": 1.0}, "pools": {"grok": pool}},
        config={"account_watch": {"enabled": True}}, history_path=tmp_path / "none.jsonl", state_dir=tmp_path / "state",
        now=now, dispatch_fn=lambda _cmd: pytest.fail("no work may start"),
        notify_fn=lambda recipient, body, _key: sent.append((recipient, body)) or True)
    return sent


def _ends_early(hours: float) -> dict[str, Any]:
    return subscriptions._headroom("runs_out", "runs_out_before_reset", 0, 84 * 3600.0, used_pct=40.0, burn_pct_per_hour=2.0,
                                   ends_with="reset", runs_out_at=_iso(_RESET - timedelta(hours=hours)), short_s=hours * 3600.0)


def test_the_cto_hears_once_in_a_week_that_the_grok_bot_ends_early(tmp_path: Path) -> None:
    """Defect class: the account is used up days before its reset and nobody is told, or the message comes every tick."""
    early = _ends_early(30)
    [(recipient, body)] = _watch(tmp_path, early)
    assert recipient == "claude-cto" and "Grok bot" in body and early["text"] in body and _iso(_RESET) in body
    assert _watch(tmp_path, early, now=_NOW + timedelta(minutes=10)) == []
    assert len(_watch(tmp_path, early, reset=_RESET + timedelta(days=7), now=_NOW + timedelta(days=4))) == 1
    used_up = subscriptions._headroom("runs_out", "weekly_used_up", 0, 50 * 3600.0, used_pct=100.0)
    assert len(_watch(tmp_path / "used-up", used_up, status="near_cap", used_pct=100.0)) == 1


@pytest.mark.parametrize(("forecast", "row"), [
    (_ends_early(23), {}),
    (subscriptions._headroom("unknown", "stale"), {"status": "unknown", "stale": True}),
    (subscriptions._headroom("red", "unspent_urgent", 60, 20 * 3600.0, used_pct=40.0, burn_pct_per_hour=0.0,
                             ends_with="reset"), {"weekly_resets_at": _iso(_NOW + timedelta(hours=20)),
                                                  "target_at": _iso(_NOW + timedelta(hours=20))}),
], ids=["less-than-a-day", "unreadable", "leaves-allowance"])
def test_the_watch_is_silent_about_the_grok_bot_otherwise(
    tmp_path: Path, forecast: dict[str, Any], row: dict[str, Any],
) -> None:
    """Defect class: the CTO is told to use up the owner's allowance, or that starts are paused on an account without any."""
    assert _watch(tmp_path, forecast, **row) == []


def test_the_pages_tell_the_reset_and_do_not_count_the_grok_bot_as_room() -> None:
    """Defect class: the row has no reset, an old reading keeps one, or its unused share calls for work."""
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), html = fs.readFileSync(process.argv[2], "utf8");
const after = html.slice(html.indexOf('<script src="/machinery.js"></script>'));
const inline = after.slice(after.indexOf("<script>") + 8);
const {renderBriefPace} = new Function("Machinery",
  inline.slice(0, inline.indexOf("\nconst FOLD_PANELS = {")) + "\nreturn {renderBriefPace};")(Machinery);
const now = Date.parse("2026-12-18T20:00:00Z");
const page = (status, resets_at) => renderBriefPace({state: "fresh", age_s: 60, bound_s: 900, accounts: [
  {account: "Grok bot", pool: "grok", status: "on_pace", used_pct: 40, target_used_pct: 50, resets_at,
   forecast: "used 40 %", reading: {status, age_s: 60}}]}, {receivedAt: now, ageHeader: "0"}, now);
assert.match(page("fresh", "2026-12-22T08:00:00Z"), /Grok bot<\/strong>[\s\S]*60% left[\s\S]*should be 50%[\s\S]*Tue 22 Dec, 08:00 UTC[\s\S]*in 3 d 12 h/);
assert.match(page("fresh", "2026-12-18T19:00:00Z"), /passed · awaiting reading/);
assert.doesNotMatch(page("stale", "2026-12-22T08:00:00Z"), /Tue 22 Dec|60% left/);
const count = (watch_only, status) => Machinery.summarizeSubscriptions(
  {providers: [{accounts: [{account: "Grok bot", watch_only, unspent_headroom: {status}}]}]}, null);
for (const [status, key] of [["red", "redCount"], ["amber", "amberCount"], ["unknown", "unknownCount"]]) {
  assert.equal(count(true, status)[key], 0);
  assert.equal(count(false, status)[key], 1);
}
assert.equal(count(true, "runs_out").runsOut, 1);
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/index.html"))], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr


def test_computer_tokens_appear_by_their_account_without_changing_quota() -> None:
    """Defect class: owner-computer tokens leak into quota readings, drop a computer, or open unrequested."""
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), html = fs.readFileSync(process.argv[2], "utf8");
const inline = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const {renderAccounts, renderOwnComputerUsage} = new Function("Machinery",
  inline.split("\nlet ownReports")[0] + "\nreturn {renderAccounts, renderOwnComputerUsage};")(Machinery);
const now = Date.now();
Date.now = () => now;
const account = (pool, name) => ({pool, account: name, used_pct: 25, verdict: "ok",
  resets_at: new Date(now + 86400000).toISOString(), reading: {status: "fresh", age_s: 0}});
const pace = {state: "fresh", age_s: 0, bound_s: 900,
  accounts: [account("claude:a", "Claude a"), account("codex:a", "Codex a"), account("codex:b", "Codex b")]};
const reading = {receivedAt: now, ageHeader: "0"};
const reports = {
  accounts: {"claude:a": {input: 11, output: 44, cache_read: 33, cache_write: 22},
    "codex:a": {input: 77, output: 0, cache_read: 1, cache_write: 0}},
  computers: [
    {computer: "own-mac", availability: "available"},
    {computer: "own-windows", availability: "missing"},
    {computer: "own-linux", availability: "partial"},
  ],
};
const accountsHtml = renderAccounts(pace, reading, now, null, null);
const computersHtml = renderOwnComputerUsage(reports);
assert.match(computersHtml, /^<details class="budget-fold"[^>]*>/);
assert.doesNotMatch(computersHtml, /<details[^>]* open\b/);
assert.match(computersHtml, /1\/3 reporting · 2 accounts/);
assert.match(computersHtml, /Claude a[\s\S]*11 input · 44 output · 33 cache read · 22 cache write/);
assert.match(computersHtml, /Codex a[\s\S]*77 input · 0 output · 1 cache read · 0 cache write/);
assert.match(computersHtml, /Windows · no report file yet/);
assert.match(computersHtml, /own-linux · partial reports/);
for (const pool of ["claude:a", "codex:a", "codex:b"]) {
  const card = accountsHtml.match(new RegExp(`<details[^>]*data-pool="${pool}"[^>]*>[\\s\\S]*?</details>`))[0];
  assert.match(card, /75 % left/);
  assert.doesNotMatch(card, /11 input|77 input/);
}
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/subscriptions.html"))],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scenario", ["aged-envelope", "gemini", "codex", "codex-without-credits"])
def test_budget_prepaid_figures_expire_on_the_first_tick_past_their_own_bound(scenario: str) -> None:
    """Defect class: double-counted cache age hides valid figures or a missed redraw leaves expired totals visible."""
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), html = fs.readFileSync(process.argv[2], "utf8");
const inline = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const scenario = process.argv[3], aged = scenario === "aged-envelope";
let now = Date.parse("2030-01-01T12:00:00Z"), calls = 0;
Date.now = () => now;
globalThis.performance = {now: () => now};
const prepaid = {innerHTML: ""}, accounts = {innerHTML: ""};
const boxes = {"prepaid-credits-content": prepaid, "brief-pace-content": accounts};
globalThis.document = {getElementById: id => boxes[id] || null, querySelectorAll: () => []};
const figure = (value, age_s) => ({value, age_s, source: "estimate"});
const pools = [
  {id: "claude:a:api_credit", account: "Claude a", unit: "USD", left: figure(42.5, aged ? 890 : 0)},
  {id: "gemini:a:api_credit", account: "Gemini", project_usage_24h: {
    requests: figure(713, aged ? 890 : 899), input_tokens: figure(827, 897)}},
];
const budget = {subscriptions: {providers: []}, diagnostics: {stale_threshold_s: 60},
  codex_api_credit: {source: "dispatch_token_estimate", freshness: "fresh", age_s: 59,
    usage_daily_usd: 2, usage_usd: 185, estimated_remaining_usd: 15, reference_budget_usd: 200,
    status: "near_cap", balance_probe_state: "error"}};
globalThis.fetch = async url => {
  calls++;
  const reply = (data, age = 0) => ({ok: true, text: async () => JSON.stringify(data),
    headers: {get: name => ({"X-Snapshot-Age-S": String(age), "X-Snapshot-Stale-After-S": "900"})[name]}});
  if (url === "/api/state/pace/v1") return reply({state: "fresh", age_s: 0, bound_s: 900,
    accounts: [{pool: "claude:a", account: "Claude a", reading: {status: "fresh", age_s: 0}}]});
  if (url === "/api/ai-accounts/v1") return scenario === "codex-without-credits" ? {ok: false, status: 503}
    : reply({pool_configuration_readable: true, credit_pools: pools}, aged ? 20 : 0);
  if (url.startsWith("/api/state/routing-budget")) return reply(budget, 20);
  return reply({state: "ok"});
};
const runner = new Function("Machinery", inline.split("runner.start();")[0] + "return runner;")(Machinery);
(async () => {
  await runner.loadPanel(runner.panels[0]);
  if (scenario.startsWith("codex")) {
    now += 5000;  // Routing Budget arrives independently of AI Accounts.
    await runner.loadPanel(runner.panels[1]);
  }
  const initialCalls = calls;
  for (let second = 0; second <= (aged ? 11 : 4); second++, now += 1000) {
    if (second) runner.tickPanels(now);
    assert.equal(calls, initialCalls);
    const shown = prepaid.innerHTML.replace(/<[^>]*>/g, " ");
    const visible = (value, expected) => assert.equal(shown.includes(value), expected, value + " at +" + second);
    if (scenario.startsWith("codex")) {
      for (const value of ["$2 USD", "$185 USD", "$15 USD", "credit warning"]) visible(value, second <= 1);
      visible("$200 USD grant", true);
      visible("check failed", true);
      if (scenario === "codex-without-credits") visible("could not be read", true);
    } else {
      visible("713", second <= (aged ? 10 : 1));
      visible("827", second <= 3);
      if (aged) {
        visible("42.5 USD", second <= 10);
        assert.equal(accounts.innerHTML.includes("42.5 USD"), second <= 10);
      }
    }
    if (second === (aged ? 11 : 2)) assert.match(shown, /too old to show/);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/subscriptions.html")), scenario],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_slow_computer_reports_enrich_the_already_rendered_account_table() -> None:
    """Defect class: a slow computer report delays quota rendering or fails to fill the closed Computers list."""
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), html = fs.readFileSync(process.argv[2], "utf8");
const inline = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const elements = {
  "brief-pace-content": {innerHTML: ""},
  "prepaid-credits-content": {innerHTML: ""},
  "computers-content": {innerHTML: ""},
};
globalThis.document = {getElementById: id => elements[id] || null, querySelectorAll: () => []};
const reply = data => ({ok: true, text: async () => JSON.stringify(data),
  headers: {get: name => name === "X-Snapshot-Age-S" ? "0" : null}});
const report = Promise.withResolvers();
const account = {pool: "claude:a", account: "Claude a", used_pct: 25, verdict: "ok",
  resets_at: new Date(Date.now() + 86400000).toISOString(), reading: {status: "fresh", age_s: 0}};
globalThis.fetch = async url => {
  if (url === "/api/fleet/seats?view=own-computers") return report.promise;
  if (url === "/api/state/pace/v1") return reply({state: "fresh", age_s: 0, bound_s: 900, accounts: [account]});
  if (url.startsWith("/api/state/routing-budget")) return reply({subscriptions: {providers: []}});
  return reply({state: "ok", credit_pools: []});
};
const runner = new Function("Machinery", inline.split("runner.start();")[0] + "return runner;")(Machinery);
(async () => {
  await runner.refreshAll();
  assert.match(elements["brief-pace-content"].innerHTML, /75 % left/);
  assert.match(elements["computers-content"].innerHTML, /loading/);
  assert.doesNotMatch(elements["computers-content"].innerHTML, /181 input/);
  report.resolve(reply({own_computers: {
    accounts: {"claude:a": {input: 181, output: 22, cache_read: 33, cache_write: 44}},
    computers: [{computer: "own-mac", availability: "available"}],
  }}));
  await new Promise(resolve => setImmediate(resolve));
  assert.match(elements["computers-content"].innerHTML, /181 input · 22 output · 33 cache read · 44 cache write/);
  assert.match(elements["brief-pace-content"].innerHTML, /75 % left/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/subscriptions.html"))],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


# --- the words of the account table (#2982), with the rows of 2026-12-26, 21:37 UTC -----------------------------------
_TONIGHT = datetime(2026, 12, 26, 21, 37, tzinfo=UTC)
_ANNOUNCED = datetime(2026, 12, 26, 22, 0, tzinfo=UTC)
_CODEX_WEEK_END = datetime(2027, 1, 2, 4, 0, tzinfo=UTC)


def _week(
    monkeypatch: pytest.MonkeyPatch, used: float, reset: datetime, burn: float, *, now: datetime = _TONIGHT,
    account: str = "Codex a", **facts: Any,
) -> dict[str, Any]:
    """The stored reading of one account that used ``burn`` points an hour in the last two hours."""
    monkeypatch.setattr(subscriptions, "closed_pools", frozenset)
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings(lambda _pool: [
        (used - 2 * burn, reset, now - timedelta(hours=2)), (used, reset, now)]))
    provider = account.split()[0].lower()
    row = subscriptions._monitor_account({"freshness": "fresh", "fetched_at": _iso(now), "windows": {
        "weekly": {"used_pct": used, "resets_at": _iso(reset), "window_minutes": 10080}}}, now, provider=provider)
    return {"generated_at": _iso(now), "stale_after_s": 900, "providers": [
        {"provider": provider, "label": provider, "accounts": [{"account": account, **row, **facts}]}]}


def _shown(snapshot: dict[str, Any], now: datetime = _TONIGHT, ctx: Any = None) -> dict[str, Any]:
    pace = state_router.build_pace_snapshot(
        now=now, ctx=ctx, snapshot=snapshot, logins={}, in_flight_by_pool={}, pool_burn={})
    return pace["accounts"][0]


def _announce(tmp_path: Path, text: str | None = None, end: datetime = _ANNOUNCED) -> Any:
    ctx = fixture_context(tmp_path)
    path = ctx.roots.batch_state_dir / "cto" / "codex-reset.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else json.dumps({
        "scheduled_for": end.isoformat(), "seen_at": (end - timedelta(hours=13, minutes=48)).isoformat(),
        "used_then": 66, "owner_set": True}), encoding="utf-8")
    return ctx


@pytest.mark.parametrize(("used", "reset", "burn", "kind", "word"), [
    # 0.4 % left, reset in 14 minutes. Routing calls it ok: it lasts to the reset.
    (99.6, _TONIGHT + timedelta(minutes=14), 0.6, "used_up", "used up, back at 21:51 UTC"),
    (100.0, _TONIGHT + timedelta(days=3), 0.6, "used_up", "used up, back at 29 Dec 21:37 UTC"),
    # 0.77 points an hour, needed 0.96.
    (59.7, _TONIGHT + timedelta(hours=42), 0.77, "too_slow", "about 8 % will be left"),
    (59.7, _TONIGHT + timedelta(hours=42), 0.95, "ok", "on plan"),
    (59.7, _TONIGHT + timedelta(hours=42), 1.12, "too_fast", "empty 6 hours too early"),
])
def test_the_word_of_an_account_follows_from_its_numbers(
    monkeypatch: pytest.MonkeyPatch, used: float, reset: datetime, burn: float, kind: str, word: str,
) -> None:
    """Defect class: an account that is empty, or that loses a part of its week, is shown as fine."""
    row = _shown(_week(monkeypatch, used, reset, burn, account="Claude a"))
    assert (row["word_kind"], row["word"]) == (kind, word)


def test_the_words_do_not_change_what_routing_reads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class: a word for the page, or an announced reset, moves the verdict that chooses accounts."""
    nearly_empty = _shown(_week(monkeypatch, 99.6, _TONIGHT + timedelta(minutes=14), 0.6, account="Claude a"))
    assert (nearly_empty["verdict"], nearly_empty["word_kind"]) == ("ok", "used_up")

    snapshot = _week(monkeypatch, 97.0, _CODEX_WEEK_END, 3.0)
    states = subscriptions.pool_statuses(
        snapshot, config=subscriptions.read_pace_config(), now=_TONIGHT, readings=subscriptions.READINGS)
    before = json.dumps(states, default=str)
    shown = subscriptions.with_announced_reset(
        states, snapshot, _ANNOUNCED, config=subscriptions.read_pace_config(), now=_TONIGHT)
    assert (states["codex:a"]["verdict"], shown["codex:a"]["verdict"]) == ("too_fast", "ok")
    assert json.dumps(states, default=str) == before


@pytest.mark.parametrize(("used", "burn", "word"), [
    (97.0, 3.0, "on plan"), (100.0, 3.0, "used up, back at 22:00 UTC"), (66.0, 3.0, "about 33 % will be left"),
])
def test_an_announced_reset_ends_the_week_of_a_codex_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, used: float, burn: float, word: str,
) -> None:
    """Defect class: an account that is used up on purpose before an announced reset reads "empty 6 days too early"."""
    row = _shown(_week(monkeypatch, used, _CODEX_WEEK_END, burn), ctx=_announce(tmp_path))
    assert row["word"] == word
    assert (row["announced_reset_at"], row["deadline_at"]) == (_iso(_ANNOUNCED), _iso(_ANNOUNCED))
    # The numbers beside the word count to the same end: 17 h 37 min of an 18-hour week are over.
    assert row["target_used_pct"] == 97.9
    assert row["required_burn_pp_per_h"] == pytest.approx((100.0 - used) * 60 / 23)


def test_an_announced_reset_counts_only_while_its_file_is_valid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: an old, damaged or already used announcement keeps ending the week, or a late reset is forgotten."""
    early = "empty 6 days too early"
    snapshot = _week(monkeypatch, 97.0, _CODEX_WEEK_END, 3.0)
    for text in ("{", "[]", "{}", json.dumps({"scheduled_for": _ANNOUNCED.isoformat()})):
        assert _shown(snapshot, ctx=_announce(tmp_path, text))["word"] == early
    ctx = _announce(tmp_path)
    claude = _week(monkeypatch, 97.0, _CODEX_WEEK_END, 3.0, account="Claude a")
    assert _shown(claude, ctx=ctx)["announced_reset_at"] is None

    late = _ANNOUNCED + timedelta(hours=4, minutes=59)
    row = _shown(_week(monkeypatch, 100.0, _CODEX_WEEK_END, 0.0, now=late), late, ctx)
    assert row["word"] == "used up, reset due since 22:00 UTC"
    row = _shown(_week(monkeypatch, 66.0, _CODEX_WEEK_END, 3.0, now=late), late, ctx)
    assert (row["word_kind"], row["word"]) == ("unknown", "reset due since 22:00 UTC")
    # No number of the row counts to the meter's later reset any more.
    assert {row[key] for key in ("target_used_pct", "required_burn_pp_per_h", "affordable_pp_per_h", "deadline_at",
                                 "runs_out_at", "projected_expire_pct")} == {None}
    over = _ANNOUNCED + timedelta(hours=5)
    row = _shown(_week(monkeypatch, 100.0, _CODEX_WEEK_END, 0.0, now=over), over, ctx)
    assert row["word"] == "used up, back at 2 Jan 04:00 UTC"
    # The reset has come: the meter counts a new week from 22:00.
    row = _shown(_week(monkeypatch, 4.0, _ANNOUNCED + timedelta(days=7), 1.0, now=late), late, ctx)
    assert (row["announced_reset_at"], row["word"]) == (None, "empty 3 days too early")


@pytest.mark.parametrize("age_min", [24, 40])
def test_a_stored_row_loses_its_words_with_its_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, age_min: int,
) -> None:
    """Defect class: the stored answer still says "on plan" after the week, or the reading, that it was said of is over."""
    now = datetime.now(UTC).replace(microsecond=0)
    built = now - timedelta(minutes=age_min)
    ctx = _announce(tmp_path, end=built + timedelta(minutes=23))
    monkeypatch.setattr(subscriptions, "STALE_AFTER_S", 1800)
    pace = state_router.build_pace_snapshot(
        now=built, ctx=ctx, snapshot=_week(monkeypatch, 97.0, now + timedelta(days=6), 3.0, now=built),
        logins={}, in_flight_by_pool={}, pool_burn={})
    assert pace["accounts"][0]["word"] == "on plan"
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    writer.write_snapshot(key="state:pace:v1", status_code=200, content_type="application/json",
                          body=json.dumps(pace).encode(), collected_at=built.timestamp(), stale_after_s=1800.0)
    writer.close()
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        row = client.get("/api/state/pace/v1").json()["accounts"][0]
    assert (row["verdict"], row["word"], row["word_kind"]) == ("unknown", "unknown", "unknown")


@pytest.mark.parametrize(("used", "minutes", "group", "word"), [
    (97.0, 23, "fine", "on plan"), (100.0, 23, "runs_out", "used up, back at "), (97.0, -15, "unknown", "reset due since "),
])
def test_the_lists_beside_the_table_know_the_announced_reset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, used: float, minutes: int, group: str, word: str,
) -> None:
    """Defect class: the list of limits running out warns of an account, or names a reset, against the table beside it."""
    now = datetime.now(UTC).replace(microsecond=0)
    end = now + timedelta(minutes=minutes)
    snapshot = _week(monkeypatch, used, now + timedelta(days=6), 3.0, now=now)
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda **_kwargs: snapshot)
    ctx = _announce(tmp_path, end=end)
    with TestClient(create_app(ctx, disable_background_loops=True), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        limits = client.get("/api/ai-accounts/v1").json()["limits"]
        brief = client.get("/api/monitor/brief/v1").json()
    item = next(item for item in limits[group] if item["id"] == "codex:a:weekly")
    assert item["comes_back_at"] == _iso(end)
    listed = [item["comes_back_at"] for item in brief["running_out"]["items"] if item["id"] == "codex:a:weekly"]
    assert listed == ([_iso(end)] if group == "runs_out" else [])
    assert next(row for row in brief["pace"]["accounts"] if row["pool"] == "codex:a")["word"].startswith(word)


def test_a_free_reset_disappears_when_its_date_has_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: "+3 free resets (ends 2026-12-25)" is still offered on 26 December."""
    def resets(*items: tuple[int, str | None]) -> dict[str, Any] | None:
        entries = account_logins._banked([{"count": count, "expires_on": day} for count, day in items], _TONIGHT.date())
        banked = subscriptions._banked_from_facts({"pools": {"Codex a": {"banked_resets": entries}}}, "Codex a")
        return _shown(_week(monkeypatch, 50.0, _CODEX_WEEK_END, 1.0, banked_resets=banked))["reset_credits"]

    assert resets((3, "2026-12-25")) is None
    # The last day itself still counts, and so does a reset without a date. Every dated reset has its own entry.
    assert resets((3, "2026-12-25"), (2, "2026-12-26"), (1, None)) == {
        "status": "ok", "available_count": 3, "expires_at": ["2026-12-26"] * 2}
    # The provider lists each reset with its time, and its count can include one that has passed since the reading.
    listed = {"status": "ok", "source": "provider", "count": 2, "items": [
        {"kind": "weekly", "count": 1, "expires_on": day} for day in ("2026-12-26T21:36:00Z", "2027-01-09T08:00:00Z")]}
    row = _shown(_week(monkeypatch, 50.0, _CODEX_WEEK_END, 1.0, banked_resets=listed))
    assert row["reset_credits"] == {"status": "ok", "available_count": 1, "expires_at": ["2027-01-09T08:00:00Z"]}


def test_the_page_shows_the_words_of_the_server_and_no_foreign_end_date(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class: the page words a row itself, keeps a passed free reset, or gives our own date as Google's."""
    row = _shown(_week(monkeypatch, 100.0, _CODEX_WEEK_END, 3.0), ctx=_announce(tmp_path))
    row["reset_credits"] = {"status": "ok", "available_count": 4, "expires_at": ["2026-12-25"] * 3 + ["2026-12-26T21:50:00Z"]}
    late = _shown(_week(monkeypatch, 66.0, _CODEX_WEEK_END, 3.0, now=_ANNOUNCED + timedelta(minutes=15)),
                  _ANNOUNCED + timedelta(minutes=15), _announce(tmp_path))
    pace = {"schema_version": "state-pace.v1", "state": "fresh", "age_s": 0, "bound_s": 900, "accounts": [row]}
    credits = {"credit_pools": [{"id": "gemini:a:api_credit", "account": "Google AI plan a", "unit": "USD",
                                 "left": {"value": 63.72, "age_s": 30}, "expires_at": {"value": "2027-01-05T00:00:00Z"}}]}
    script = r"""
const assert = require("node:assert/strict"), Machinery = require(process.argv[1]);
const {pace, credits, now, late} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const show = (at, account = {}) => {
  const reading = {receivedAt: at, ageHeader: "0"};
  const html = Machinery.renderPaceTable({...pace, accounts: [{...pace.accounts[0], ...account}]}, reading, at, credits, reading);
  const cells = name => html.match(new RegExp(`<tr[^>]*data-pool="${name}"[\\s\\S]*?</tr>`))[0]
    .split("</td>").map(cell => cell.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim());
  return {codex: cells("codex:a"), google: cells("gemini:a:api_credit")};
};
const at = Date.parse(now), tonight = show(at);
assert.equal(tonight.codex[1], "✖ Used up, back at 22:00 UTC");
assert.equal(tonight.codex[3], "Sat 26 Dec, 22:00 UTC announced by the provider in 23 m +1 free reset (ends 2026-12-26)");
assert.doesNotMatch(show(at + 14 * 60000).codex[3], /free reset/);
// The page stayed open past the announced reset: its words no longer hold.
assert.match(show(at + 24 * 60000).codex[1], /^\? Unknown reset passed/);
// The announced reset is late: the words of the server stand, and no number counts to the meter's reset.
const overdue = show(at + 38 * 60000, late).codex;
assert.match(overdue[1], /^\? Reset due since 22:00 UTC/);
assert.match(overdue[2], /34% left target unknown/);
// 0.4 % is not a whole percent.
assert.match(show(at, {used_pct: 99.6}).codex[2], /^under 1% left/);
assert.match(tonight.google[7], /our own end date: 2027-01-05/);
assert.doesNotMatch([...tonight.google.slice(0, 7), ...tonight.google.slice(8)].join(" "), /2027/);
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js"))],
        input=json.dumps({"pace": pace, "credits": credits, "now": _iso(_TONIGHT), "late": late}),
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_open_grok_names_both_users_shows_shares_and_counts_sign_out(
    seed: Seed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (#3980): open Grok hides shared ownership, turns unknown share into zero, or ignores sign-out."""
    seed(1, used=45.0)
    monkeypatch.setattr(subscriptions, "grok_is_open", lambda: True)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    t0, t1, t2 = _NOW - timedelta(hours=3), _NOW - timedelta(hours=2), _NOW - timedelta(hours=1)
    # 0% -> 15% (bot only), 15% -> 35% (agent run), 35% -> 45% (bot only): agents=20%, bot & others=~25%.
    history = [(0.0, _RESET, t0), (15.0, _RESET, t1), (35.0, _RESET, t2), (45.0, _RESET, _NOW - timedelta(minutes=1))]
    monkeypatch.setattr(subscriptions, "_quota_history", lambda pool: history if pool == "grok" else [])
    (tasks_dir / "grok-run-1.json").write_text(json.dumps({
        "task_id": "grok-run-1", "run_nonce": "n1", "agent": "grok", "model": "xai-grok5", "effort": "medium",
        "status": "done", "started_at": _iso(t1 + timedelta(minutes=5)), "finished_at": _iso(t2 - timedelta(minutes=5)),
        "usage": {"input_tokens": 20000, "cached_input_tokens": 5000, "output_tokens": 5000},
    }), encoding="utf-8")
    # Archived records older than the weekly window are skipped by mtime without decoding.
    old_arch = tasks_dir / "archive" / "ancient.json"
    old_arch.parent.mkdir()
    old_arch.write_text("{old-unopened", encoding="utf-8")
    old_ts = (_NOW - timedelta(days=30)).timestamp()
    os.utime(old_arch, (old_ts, old_ts))
    pace = state_router.build_pace_snapshot(now=_NOW, tasks_dir=tasks_dir)
    grok = next(row for row in pace["accounts"] if row["pool"] == "grok")
    assert grok["watch_only"] is False and grok["owner_reserve_pct"] == 15.0
    assert grok["shared_use"] == {
        "status": "ok", "account_label": "Grok bot & agents", "total_used_pct": 45.0, "owner_reserve_pct": 15.0,
        "agents_used_pct": 20.0, "bot_and_others_used_pct": 25.0,
        "estimated": True, "source": "pool_burn_attribution", "reason": None,
    }
    # An unmeasured/live run or an unreadable task record (ordinary or batch scan) makes shares unknown, never zero.
    (tasks_dir / "grok-run-2.json").write_text(json.dumps({
        "task_id": "grok-run-2", "run_nonce": "n2", "agent": "grok", "model": "xai-grok5",
        "status": "running", "started_at": _iso(_NOW - timedelta(minutes=10)),
    }), encoding="utf-8")
    unk = next(r for r in state_router.build_pace_snapshot(now=_NOW, tasks_dir=tasks_dir)["accounts"] if r["pool"] == "grok")
    assert (unk["shared_use"]["status"], unk["shared_use"]["agents_used_pct"], unk["shared_use"]["bot_and_others_used_pct"]) == (
        "unknown", None, None)
    bad_dir = tmp_path / "bad_tasks"
    bad_dir.mkdir()
    (bad_dir / "corrupt.json").write_text("{not json", encoding="utf-8")
    for ctx_mgr in (nullcontext(), CollectorTaskBatch(CollectorTaskIndex(bad_dir, lambda r: r)).use()):
        with ctx_mgr:
            bad = next(r for r in state_router.build_pace_snapshot(now=_NOW, tasks_dir=bad_dir)["accounts"] if r["pool"] == "grok")
            assert (bad["shared_use"]["status"], bad["shared_use"]["agents_used_pct"], bad["shared_use"]["bot_and_others_used_pct"]) == ("unknown", None, None)
    # Ordinary (non-batch) scan while archiver stages the only Grok task also reports unknown, never 0%.
    staged_dir = tmp_path / "staged_tasks"
    (staged_dir / "archive").mkdir(parents=True)
    (staged_dir / "archive" / f".grok-run-1.json.1.{'a' * 32}.moving").write_text("{}", encoding="utf-8")
    staged = next(r for r in state_router.build_pace_snapshot(now=_NOW, tasks_dir=staged_dir)["accounts"] if r["pool"] == "grok")
    assert (staged["shared_use"]["status"], staged["shared_use"]["agents_used_pct"], staged["shared_use"]["bot_and_others_used_pct"]) == ("unknown", None, None)
    signed_out = {"state": "ok", "accounts": [{"account": "Grok", "logged_in": False, "reason_code": "grok_not_logged_in"}], "servers": []}
    assert next(r for r in state_router.build_pace_snapshot(now=_NOW, logins=signed_out, tasks_dir=tasks_dir)["accounts"] if r["pool"] == "grok")["sign_in"]["problem"] is True
    monkeypatch.setattr(subscriptions, "grok_is_open", lambda: False)
    assert next(r for r in state_router.build_pace_snapshot(now=_NOW, logins=signed_out, tasks_dir=tasks_dir)["accounts"] if r["pool"] == "grok")["sign_in"]["problem"] is False
    # Render both Home (machinery.js) and Subscriptions (subscriptions.html) for shares, stale rows, reserve=0 & sign-ins.
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), subsHtml = fs.readFileSync(process.argv[2], "utf8");
const {pace, unkPace, now} = JSON.parse(fs.readFileSync(0, "utf8"));
const inline = subsHtml.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const {renderAccounts} = new Function("Machinery", inline.split("\nlet ownReports")[0] + "\nreturn {renderAccounts};")(Machinery);
const at = Date.parse(now), rd = {receivedAt: at, ageHeader: "0"};
for (const html of [Machinery.renderPaceTable(pace, rd, at), renderAccounts(pace, rd, at)]) {
  assert.match(html, /Grok bot &amp; agents/);
  assert.match(html, /15\s*%.*Grok bot|Reserve for Grok bot: 15 %/);
  assert.match(html, /Our agents: 20\s*%/);
  assert.match(html, /Grok bot and others.*25\s*%/);
  assert.match(html, /estimate/i);
}
for (const html of [Machinery.renderPaceTable(unkPace, rd, at), renderAccounts(unkPace, rd, at)]) {
  assert.match(html, /Our agents: unknown/);
  assert.match(html, /Grok bot and others.*unknown/);
  assert.doesNotMatch(html, /Our agents: 0\s*%|Grok bot and others.*~0\s*%/);
}
const staleRow = {...pace.accounts[0], reading: {status: "stale", read_at: now, age_s: 3600}};
const staleHome = Machinery.renderPaceTable({...pace, accounts: [staleRow]}, rd, at);
assert.match(staleHome, /Our agents: unknown/);
assert.match(staleHome, /Grok bot and others: unknown \(estimate\)/);
assert.match(staleHome, /15% reserved for Grok bot/);
const zeroRes = {...pace.accounts[0], owner_reserve_pct: 0, shared_use: {...pace.accounts[0].shared_use, owner_reserve_pct: 0}};
for (const html of [Machinery.renderPaceTable({...pace, accounts: [zeroRes]}, rd, at), renderAccounts({...pace, accounts: [zeroRes]}, rd, at)]) {
  assert.doesNotMatch(html, /reserve|·\s*</i);
}
// Live sign-out rendering: problem only when watch_only is explicitly false (not true or absent), and not_checked is muted.
const outSi = {status: "signed_out", logged_in: false, reason: "grok_not_logged_in", problem: true};
const openOut = {...pace.accounts[0], watch_only: false, sign_in: outSi};
const closedOut = {...pace.accounts[0], watch_only: true, shared_use: null, sign_in: {...outSi, problem: false}};
const {watch_only: _drop, ...absentOut} = closedOut;
assert.match(Machinery.renderPaceTable({...pace, accounts: [openOut]}, rd, at), /⚠ SIGNED OUT/);
assert.match(renderAccounts({...pace, accounts: [openOut]}, rd, at), /is-signed-out/);
for (const nonOpen of [closedOut, absentOut]) {
  assert.doesNotMatch(Machinery.renderPaceTable({...pace, accounts: [nonOpen]}, rd, at), /⚠|class="acct-signin-line bad"/);
  assert.doesNotMatch(renderAccounts({...pace, accounts: [nonOpen]}, rd, at), /is-signed-out/);
}
const ncRow = {...pace.accounts[0], sign_in: {status: "not_checked", logged_in: null, reason: "not_checked"}};
assert.match(Machinery.renderPaceTable({...pace, accounts: [ncRow]}, rd, at), /not checked/);
assert.match(renderAccounts({...pace, accounts: [ncRow]}, rd, at), /not checked/);
"""
    unk_pace = {**pace, "accounts": [unk]}
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/subscriptions.html"))],
        input=json.dumps({"pace": {**pace, "accounts": [grok]}, "unkPace": unk_pace, "now": _iso(_NOW)}),
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


_GROK_START, _GROK_END = _NOW - timedelta(minutes=115), _NOW - timedelta(minutes=65)


@pytest.fixture
def grok_row(seed: Seed, monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], dict[str, Any]]:
    """The Grok row of the pace answer while Grok is open; its meter rose by 20 points during ``_grok_run``."""
    seed(1, used=45.0)
    monkeypatch.setattr(subscriptions, "grok_is_open", lambda: True)
    history = [(used, _RESET, _NOW - timedelta(hours=ago)) for used, ago in ((0.0, 3), (15.0, 2), (35.0, 1))]
    monkeypatch.setattr(subscriptions, "_quota_history", lambda pool: history if pool == "grok" else [])
    return lambda tasks: next(row for row in state_router.build_pace_snapshot(now=_NOW, tasks_dir=tasks)["accounts"]
                              if row["pool"] == "grok")


def _grok_run(tasks: Path, name: str = "grok-run", **changed: Any) -> Path:
    path = tasks / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "task_id": name, "run_nonce": name, "agent": "grok", "model": "xai-grok5", "status": "done",
        "started_at": _iso(_GROK_START), "finished_at": _iso(_GROK_END),
        "usage": {"input_tokens": 20000, "cached_input_tokens": 5000, "output_tokens": 5000}, **changed}), encoding="utf-8")
    return path


def _task_reading(tasks: Path, batch: bool) -> Any:
    """One reading of the Monitor: in the collector through its task list, elsewhere straight from the files."""
    return CollectorTaskBatch(CollectorTaskIndex(tasks, snapshot_collector._project_task)).use() if batch else nullcontext()


def _shares(row: dict[str, Any]) -> tuple[Any, ...]:
    shared = row["shared_use"]
    return shared["status"], shared["agents_used_pct"], shared["bot_and_others_used_pct"], shared["reason"]


@pytest.mark.parametrize("batch", [True, False])
def test_a_real_grok_run_is_counted(grok_row: Any, tmp_path: Path, batch: bool) -> None:
    """Defect class (#4297): the usage that the Grok CLI reports is not understood, so its first run hides the shares."""
    stream = Path(__file__).parents[1] / "fixtures/grok/streaming-messages-multi.jsonl"
    usage = grok.parse(stream.read_text(encoding="utf-8"), "", 0, None).usage
    assert usage is not None
    _grok_run(tmp_path / "tasks", usage=usage)
    with _task_reading(tmp_path / "tasks", batch):
        assert _shares(grok_row(tmp_path / "tasks")) == ("ok", 20.0, 25.0, None)
    # Fresh input, cache reads and output of every model add up; a model without its counts leaves the run unmeasured.
    [counts] = usage.values()
    assert model_stats_rows.tokens(usage) == ((17320, 17024, 216), True)
    assert model_stats_rows.tokens({"one": counts, "two": {**counts, "cacheCreationInputTokens": 5}}) == ((34645, 34048, 432), True)
    assert model_stats_rows.tokens({"one": counts, "two": {"modelCalls": 1}})[1] is False


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("name", ["ancient.json", f".ancient.json.1.{'a' * 32}.moving"])
def test_only_a_damaged_file_of_this_week_hides_the_shares(grok_row: Any, tmp_path: Path, batch: bool, name: str) -> None:
    """Defect class (#4297): one damaged or stranded file from before the week hides the shares for good."""
    tasks = tmp_path / "tasks"
    _grok_run(tasks)
    damaged = tasks / "archive" / name
    damaged.parent.mkdir()
    damaged.write_text("{damaged", encoding="utf-8")
    for age, expected in ((timedelta(days=30), ("ok", 20.0, 25.0, None)),
                          (timedelta(hours=1), ("unknown", None, None, "tasks_unreadable"))):
        os.utime(damaged, ((_NOW - age).timestamp(),) * 2)
        with _task_reading(tasks, batch):
            assert _shares(grok_row(tasks)) == expected


@pytest.mark.parametrize("batch", [True, False])
def test_a_run_that_died_past_its_deadline_hides_no_shares(grok_row: Any, tmp_path: Path, batch: bool) -> None:
    """Defect class: the collector's list forgets a run's own deadline, so a dead run counts as live for a whole day."""
    _grok_run(tmp_path / "tasks")
    _grok_run(tmp_path / "tasks", "dead-run", agent="grok-build", status="running", finished_at=None, usage=None,
              started_at=_iso(_NOW - timedelta(hours=3)), hard_timeout=3600.0)
    with _task_reading(tmp_path / "tasks", batch):
        assert _shares(grok_row(tmp_path / "tasks")) == ("ok", 20.0, 25.0, None)


def test_the_shares_read_no_listed_file_again(
    grok_row: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#4297): every minute each run of the week is read from the disk again, those of other agents too."""
    tasks = tmp_path / "tasks"
    _grok_run(tasks)
    _grok_run(tasks, "refused-run", never_started_reason="refused", usage=None)
    _grok_run(tasks, "claude-run", agent="claude")
    parsed: list[str] = []
    parse = task_record_store.parse_task_record
    monkeypatch.setattr(task_record_store, "parse_task_record",
                        lambda path, *args, **kwargs: parsed.append(path.stem) or parse(path, *args, **kwargs))
    index = CollectorTaskIndex(tasks, snapshot_collector._project_task)
    index.refresh()
    parsed.clear()
    with CollectorTaskBatch(index).use():
        assert _shares(grok_row(tasks)) == ("ok", 20.0, 25.0, None)
    assert parsed == []  # the collector's list already holds them
    with _task_reading(tasks, False):
        assert _shares(grok_row(tasks)) == ("ok", 20.0, 25.0, None)
    assert len(parsed) == len(set(parsed))


@pytest.mark.parametrize("age_s", [60.0, subscriptions.STALE_AFTER_S, 10 * subscriptions.STALE_AFTER_S])
def test_an_aged_pace_copy_withdraws_the_shares(grok_row: Any, tmp_path: Path, age_s: float) -> None:
    """Defect class (#4297): a stored answer still gives the shares as current after the reading behind them is too old."""
    (tmp_path / "tasks").mkdir()
    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY["state:pace:v1"]
    row, built = grok_row(tmp_path / "tasks"), _NOW.timestamp()
    record = SimpleNamespace(body=json.dumps({"accounts": [row]}).encode(), etag="x", collected_at=built,
                             stale_after_s=spec.stale_after_s, unavailable=False)
    body, _, _ = snapshot_store._apply_dynamic_aging(spec, record, age_s, {}, built + age_s)
    [served] = json.loads(body)["accounts"]
    if age_s == 60.0:
        assert served["shared_use"] == row["shared_use"] and row["shared_use"]["status"] == "ok"
    else:
        assert _shares(served) == ("unknown", None, None, "stale_reading") and served["shared_use"]["total_used_pct"] is None
