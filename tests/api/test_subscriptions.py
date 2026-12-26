"""The Grok bot account: shown on both pages and reported when it ends early, but never a place for work (#2886)."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import (
    account_logins,
    ai_accounts,
    runtime_router,
    snapshot_store,
    state_router,
    subscriptions,
)
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.fleet import account_watch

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
    assert states["grok"]["unspent_headroom"]["status"] in {"red", "amber"} and states["grok"]["route"] is None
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
    """Defect class: owner-computer tokens attach to the wrong account or feed measured quota cells."""
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), html = fs.readFileSync(process.argv[2], "utf8");
const inline = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const renderOwnComputerUsage = new Function("Machinery",
  inline.split("\nlet ownReports;")[0] + "\nreturn renderOwnComputerUsage;")(Machinery);
const now = Date.now();
Date.now = () => now;
const account = (pool, name) => ({pool, account: name, used_pct: 25, reading: {status: "fresh", age_s: 0}});
const pace = {state: "fresh", age_s: 0, bound_s: 900,
  accounts: [account("claude:a", "Claude a"), account("codex:a", "Codex a"), account("codex:b", "Codex b")]};
const reading = {receivedAt: now, ageHeader: "0"};
const reports = {
  accounts: {"claude:a": {input: 11, output: 44, cache_read: 33, cache_write: 22},
    "codex:a": {input: 77, output: 0, cache_read: 1, cache_write: 0}},
  computers: [{computer: "own-mac", availability: "available"}, {computer: "own-windows", availability: "missing"}],
};
const page = Machinery.renderPaceTable(pace, reading, now, null, null, model => renderOwnComputerUsage(model, reports));
const baseline = Machinery.renderPaceTable(pace, reading, now);
const row = (page, pool) => page.match(new RegExp(`<tr[^>]*data-pool="${pool}"[^>]*>[\\s\\S]*?</tr>`))[0];
assert.match(row(page, "claude:a"), /11 input · 44 output · 33 cache read · 22 cache write/);
assert.match(row(page, "codex:a"), /77 input · 0 output · 1 cache read · 0 cache write/);
assert.match(row(page, "codex:b"), /No tokens reported for this account/);
assert.match(page, /Windows · no report file yet/);
for (const pool of ["claude:a", "codex:a", "codex:b"]) {
  const measured = page => row(page, pool).split("</td>").slice(1).join("</td>");
  assert.equal(measured(page), measured(baseline));
  assert.match(measured(page), /75%/);
}
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/subscriptions.html"))],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_slow_computer_reports_enrich_the_already_rendered_account_table() -> None:
    """Defect class: the optional-source deadline discards a healthy report or a slow report delays quota rendering."""
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]), html = fs.readFileSync(process.argv[2], "utf8");
const inline = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1];
const content = {innerHTML: ""};
globalThis.document = {getElementById: id => id === "brief-pace-content" ? content : null};
const reply = data => ({ok: true, text: async () => JSON.stringify(data),
  headers: {get: name => name === "X-Snapshot-Age-S" ? "0" : null}});
const report = Promise.withResolvers();
const account = {pool: "claude:a", account: "Claude a", used_pct: 25, reading: {status: "fresh", age_s: 0}};
globalThis.fetch = async url => {
  if (url === "/api/fleet/seats?view=own-computers") return report.promise;
  if (url === "/api/state/pace/v1") return reply({state: "fresh", age_s: 0, bound_s: 900, accounts: [account]});
  if (url.startsWith("/api/state/routing-budget")) return reply({subscriptions: {providers: []}});
  return reply({state: "ok"});
};
const runner = new Function("Machinery", inline.split("runner.start();")[0] + "return runner;")(Machinery);
(async () => {
  await runner.refreshAll();
  assert.match(content.innerHTML, /75% left/);
  assert.doesNotMatch(content.innerHTML, /181 input/);
  report.resolve(reply({own_computers: {
    accounts: {"claude:a": {input: 181, output: 22, cache_read: 33, cache_write: 44}},
    computers: [{computer: "own-mac", availability: "available"}],
  }}));
  await new Promise(resolve => setImmediate(resolve));
  assert.match(content.innerHTML, /181 input · 22 output · 33 cache read · 44 cache write/);
  assert.match(content.innerHTML, /75% left/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        ["node", "-e", script, str(machinery_path("api/dashboards/machinery.js")),
         str(machinery_path("api/dashboards/subscriptions.html"))],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
