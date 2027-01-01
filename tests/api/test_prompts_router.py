"""The owner's page of the regular prompts: the answer of its route and the page as one file (#3729)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery import regular_prompts as rp
from lu_machinery.api import page_history, prompts_router
from lu_machinery.api.monitor_context import get_ctx
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration.fleet_repos import FleetRepo

NOW = datetime(2026, 12, 27, 8, tzinfo=UTC)
LINK = "https://example.org/artifact/abc"
TEMPLATE = machinery_path("api/dashboards/prompts.html")


def _allowance(start: float | None, finish: float | None) -> dict[str, Any]:
    return {"pool": "claude:b", **{side: {"remaining_pct": left, "at": f"2026-12-26T0{hour}:00:00Z"}
                                   for hour, side, left in ((1, "start", start), (2, "finish", finish)) if left is not None}}


def _ran(task: str, model: str = "gpt-6.3-astra", **fields: Any) -> dict[str, Any]:
    return {"task_id": task, "run_nonce": "a" * 32, "status": "done", "model": model, "started_at": "2026-12-26T01:00:00Z",
            "finished_at": "2026-12-26T02:00:00Z", **fields}


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LU_QUOTA_HISTORY_FILE", str(tmp_path / "meter.jsonl"))
    monkeypatch.setattr(prompts_router, "_ONE_WEEK", {})
    monkeypatch.setattr(prompts_router.subscriptions, "read_drain_plans", dict)
    monkeypatch.setattr(prompts_router, "load_fleet_repos", lambda: {
        "quiet": FleetRepo("quiet-house", "unit/quiet-house", "quiet-house", "product", visibility="private")})
    monkeypatch.setattr(prompts_router.placement.PlacementConfiguration, "load",
                        lambda: SimpleNamespace(servers={"worker-7": SimpleNamespace(host_key_alias="w7")}))
    for name in ("tasks", rp.DIR_NAME):
        (tmp_path / name).mkdir()
    day = {"run": "2026-12-26", "day": "2026-12-26"}
    _save(tmp_path, {"schema_version": rp.SCHEMA_VERSION, "models": {"gpt": "gpt-6.3-astra", "claude": "claude-opus-5-6"},
        "model_names": {"gpt-6.3-astra": "GPT-6.3 Astra"}, "prompts": [
            {"id": "walk", "name": "Walk", "what": "Walks.", "rhythm": "every week", "when": "date", "next": "2027-01-02", "issue": 11,
             "every": {"days": 7}, "families": ["gpt", "claude"], "order": "o.md", "start": ["--repo", "machinery"],
             "runs": [{**day, "tasks": ["cto-walk1", "first-walk"], "worth": "high", "short": "11 <b>gaps</b> in cto-walk1, one in Hush-Hush",
                       "text": f"From first-walk, cto-help2-b and child-{'ab' * 8} on W7, Worker-7 and host-peer with claude:b, Codex a, "
                               f"AGY b Gemini, agy_claude:b, account b, Claude kk, agy_b, codex:api, b-api, openai-a for Quiet House: {LINK}",
                       "written_at": "2026-12-26T03:00:00Z"}]},
            {"id": "diet", "name": "Diet", "rhythm": "first run", "when": "hand", "what": ""},
            {"id": "surprise-me", "name": "Surprise me", "rhythm": "by hand", "when": "hand", "no_pull_request": True, "runs": [
                {"run": "a1", "day": "2026-12-26", "tasks": ["cto-s1"], "title": "A map", "project": "atlas", "link": LINK,
                 "written_at": "2026-12-26T03:00:00Z", "verdict": "Good <i>work</i>"},
                {"run": "a2", "day": "2026-12-26", "tasks": ["cto-s2"], "title": "Secret title", "project": "hush-hush",
                 "written_at": "2026-12-26T03:00:00Z", "private": True, "link": LINK + "2"}]}],
        "list": [{"task": "cto-diet1", "prompt": "diet", "run": "2026-12-27", "not_before": "2026-12-27T00:00:00Z",
                  "args": ["--task", "cto-diet1", "--model", "claude-opus-5-6"]}]})
    _keep(tmp_path, "walk", _ran("cto-walk1", allowance=_allowance(60.0, 56.5)))
    _keep(tmp_path, "surprise-me", _ran("cto-s1", status="no_deliverable"), _ran("cto-s2", status="no_deliverable"))
    return tmp_path


def _save(root: Path, document: dict[str, Any]) -> None:
    (root / rp.DIR_NAME / "calendar.json").write_text(json.dumps(document), encoding="utf-8")


def _keep(root: Path, prompt: str, *rows: dict[str, Any]) -> None:
    page_history.add(root, f"prompt/{prompt}", {"tasks": list(rows)})


def _view(root: Path, **options: Any) -> dict[str, Any]:
    reading = {"availability": "available", "items": [
        {"what": f"Decide {number}", "since": "2026-12-26", "blocks": {"public": [{"repo": "machinery", "number": number}]}}
        for number in (11, 12)]}
    return prompts_router.view(root, options.pop("now", NOW), **{"waits": lambda: reading, **options})


def test_no_name_that_the_owner_should_not_see_leaves_the_server(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a task, server, account, private project or private address reaches the owner's page, also from a sentence
    that was written by hand."""
    answer = _view(root)
    text = json.dumps(answer)
    assert not [name for name in ("cto-", "hush", "Secret title", "example.org") if name.lower() in text.lower()]
    assert answer["prompts"][0]["runs"][0]["short"] == "11 <b>gaps</b> in a run, one in a private project"
    assert answer["prompts"][0]["runs"][0]["text"] == (
        f"From a run, a run and a run on a server, a server and a server with {', '.join(['an account'] * 10)} for a private project: a link")
    assert [(one["title"], one["private"]) for one in answer["surprises"]["shown"]] in (
        [("A map", False), (None, True)], [(None, True), ("A map", False)])
    linked = json.dumps(_view(root, links=True))  # only the file for the owner's private page has the address
    assert linked.count(LINK) == 1 and LINK + "2" not in linked and "hush" not in linked
    for owner, name, error in ((prompts_router.placement.PlacementConfiguration, "load", prompts_router.placement.PlacementError("x", "test")),
                               (prompts_router, "load_fleet_repos", prompts_router.FleetRepoError("test")),
                               (prompts_router, "load_agent_defaults", prompts_router.ConfigLayerError("x", "test"))):
        with monkeypatch.context() as broken:
            broken.setattr(owner, name, Mock(side_effect=error))
            with pytest.raises(rp.CalendarError, match="names_unreadable"):
                _view(root)


def test_every_name_the_monitor_gives_an_account_or_a_server_is_hidden(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a list of names on another page of the Monitor grows, and a sentence with a new name is shown as it is."""
    monkeypatch.setenv("MONITOR_OCCUPANCY_HOST_IDS", "fixture-c=peer-blue")
    accounts = {*(name for pool in prompts_router.routing_pools() for name in pool), "Grok+Cursor", "kk", "szb", "b-api"}
    hidden = prompts_router._names_to_hide(rp.read(root), {})
    assert {name: prompts_router._clean(f"It ran on {name}.", hidden) for name in accounts} == dict.fromkeys(accounts, "It ran on an account.")
    assert prompts_router._clean("From fixture-c to peer-blue.", hidden) == "From a server to a server."
    words = "Claude and Codex asked the API for a sub-task; Grok and Cursor did not."
    assert prompts_router._clean(words, hidden) == words


def test_the_headline_and_the_decisions_are_those_of_the_prompts(root: Path) -> None:
    """Defect class: the first sentence counts surprises as prompts, or shows a decision of another lane."""
    answer = _view(root)
    assert answer["headline"] == {"day": "2026-12-26", "started": 1, "of": 2, "high_worth": 1}
    assert [item["what"] for item in answer["waits"]] == ["Decide 11"]
    unread = _view(root, waits=lambda: {"availability": "unavailable"})
    assert unread["waits"] is None and unread["sources"]["waits"] == "unreadable"


def _meter(root: Path, *samples: tuple[int, float, str]) -> None:
    (root / "meter.jsonl").write_text("".join(json.dumps({
        "observed_at": f"2026-12-26T{hour:02}:30:00Z", "source_observed_at": f"2026-12-26T{hour:02}:30:00Z", "provider": "claude",
        "slot": "claude:b", "window": "weekly", "status": "known", "reason": None, "used_percent": used,
        "resets_at": f"{day}T00:00:00Z"}) + "\n" for hour, used, day in samples), encoding="utf-8")


SAME = ((0, 40.0, "2026-12-30"), (2, 43.5, "2026-12-30"))


@pytest.mark.parametrize(("allowance", "samples", "points"), [
    (_allowance(60.0, 56.5), SAME, 3.6), (_allowance(60.0, 60.0), SAME, 1.0), (_allowance(60.0, 57.0), SAME, 4.0), (_allowance(60.0, None), SAME, None),
    (_allowance(None, None), SAME, None), (_allowance(50.01, 50.02), SAME, None), (_allowance(60.0, 56.5), (), None), (_allowance(60.0, 56.5), SAME[::-1], 3.6),
    (_allowance(60.0, 56.5), ((0, 40.0, "2026-12-26"), (2, 43.5, "2027-01-02")), None),
    (_allowance(60.0, 56.5), ((0, 40.0, "2026-12-30"), (2, 43.5, "2026-12-30"), (1, 39.8, "2026-12-30")), None)])  # written out of order
def test_a_cost_that_was_not_measured_is_not_known(
    root: Path, monkeypatch: pytest.MonkeyPatch, allowance: dict[str, Any], samples: tuple[tuple[int, float, str], ...], points: float | None,
) -> None:
    """Defect class: a missing reading or an allowance renewed in between is shown as a cost, or an upper limit is too low."""
    _meter(root, *samples)
    _keep(root, "diet", _ran("cto-diet1", "claude-opus-5-6", allowance=allowance))
    assert _view(root)["prompts"][1]["runs"][0]["cost"] == [{"models": ["claude-opus-5-6"], "at_most_points": points}]
    for plan in ({"reset_at": "2026-12-26T01:30:00Z"}, None):  # a renewal the operator wrote down, and an entry nobody can read
        monkeypatch.setattr(prompts_router.subscriptions, "read_drain_plans", lambda plan=plan: {"claude:b": plan})
        assert _view(root)["prompts"][1]["runs"][0]["cost"][0]["at_most_points"] is None


def test_the_state_of_a_prompt_follows_its_newest_run(root: Path) -> None:
    """Defect class: an old note hides a later try, a late run looks fine, or "could not be read" looks like "never"."""
    assert _view(root)["prompts"][0]["state"] == "ok"
    assert _view(root)["prompts"][1]["state"] == "waiting"
    assert _view(root, now=NOW + timedelta(days=4))["prompts"][1]["state"] == "late"
    _keep(root, "walk", _ran("prompt-walk-20261226", status="timeout", started_at="2026-12-26T04:00:00Z", finished_at="2026-12-26T05:00:00Z"))
    late_try = _view(root)["prompts"][0]
    run = late_try["runs"][0]
    assert (late_try["state"], run["written"], run["short"], run["worth"], len(run["cost"])) == ("did_not_finish", False, None, None, 2)
    # A run of the next day has ended, while a third try of the first one still goes.
    later = {"started_at": "2026-12-27T02:00:00Z", "finished_at": "2026-12-27T03:00:00Z"}
    _keep(root, "walk", _ran("prompt-walk-20261227", **later))
    assert [one["run"] for one in _view(root)["prompts"][0]["runs"]] == ["2026-12-27", "2026-12-26"]
    (root / "tasks" / "prompt-walk-20261226-s3.json").write_text(json.dumps(
        {**_ran("prompt-walk-20261226-s3", status="running", started_at="2026-12-27T01:00:00Z"), "finished_at": None}), encoding="utf-8")
    assert _view(root)["prompts"][0]["state"] == "running"
    assert _view(root)["headline"] == {"day": "2026-12-27", "started": 1, "of": 2, "high_worth": 0}  # the day it really started
    _keep(root, "surprise-me", _ran("cto-s1b", started_at="2026-12-26T04:00:00Z", finished_at="2026-12-26T05:00:00Z"))
    document = rp.read(root)
    document["prompts"][2]["runs"][0]["tasks"].append("cto-s1b")
    _save(root, document)  # what was written about the first try says nothing about the second
    again = next(one for one in _view(root)["surprises"]["shown"] if not one["private"])
    assert (again["reported"], again["title"], again["verdict"]) == (False, None, None)
    for path in (root / "page-history").rglob("*walk*"):
        path.write_text("{", encoding="utf-8")
    broken, template = _view(root), TEMPLATE.read_text(encoding="utf-8")
    assert broken["prompts"][1]["what"] == ""
    assert broken["prompts"][0]["state"] == "unreadable" and broken["sources"]["history"] == "partly"
    assert "At least 1 of your 2" in _shown(root, prompts_router.export_page(template, broken))  # one has a written result
    document["prompts"][0]["runs"] = []
    _save(root, document)
    unknown = _view(root)
    shown = _shown(root, prompts_router.export_page(template, unknown))
    assert unknown["headline"]["started"] is None and "have run is not known" in shown and "has run yet" not in shown


def test_the_route_says_why_there_is_no_answer_and_refuses_other_machines(root: Path) -> None:
    """Defect class: a missing calendar becomes an empty list, or the answer can be read from another machine."""
    app = FastAPI()
    app.include_router(prompts_router.router, prefix="/api/state")
    context = type("Context", (), {"roots": type("Roots", (), {"batch_state_dir": root, "resolved_project_root": str(root)})})
    app.dependency_overrides[get_ctx] = lambda: context
    near = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    (root / rp.DIR_NAME / "calendar.json").rename(root / "kept.json")
    missing = near.get("/api/state/prompts/v1")
    assert (missing.status_code, missing.json()["reason"], missing.headers["retry-after"]) == (503, "calendar_missing", "30")
    (root / "kept.json").rename(root / rp.DIR_NAME / "calendar.json")
    found = near.get("/api/state/prompts/v1")
    assert found.status_code == 200 and found.json()["schema_version"] == "regular-prompts.v1"
    far = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.7", 50000))
    assert far.get("/api/state/prompts/v1").status_code == 403


def _shown(tmp_path: Path, page: str) -> str:
    """What the one file draws by itself: its only script runs with nothing but a document."""
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    program = tmp_path / "page.cjs"
    # The whole clock, not only Date.now: the page leaves out the current year, which it asks new Date() for.
    prelude = ("const NOW = Date.parse('2026-12-28T00:00:00Z');\n"
               "globalThis.Date = class extends Date {constructor(...given) {super(...(given.length ? given : [NOW]));}\n"
               "  static now() {return NOW;}};\n"
               "const box = {}; const document = {getElementById: () => box};\n")
    program.write_text(prelude + script + "\nprocess.stdout.write(box.innerHTML);", encoding="utf-8")
    result = subprocess.run(["node", str(program)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_the_page_as_one_file_needs_nothing_else_and_says_how_old_it_is(root: Path, tmp_path: Path) -> None:
    """Defect class: the file on the phone needs the Monitor, runs text from the calendar as HTML, or hides its age."""
    page = prompts_router.export_page(TEMPLATE.read_text(encoding="utf-8"), _view(root, links=True))
    assert "machinery.js" not in page and "machinery.css" not in page and "topbar" not in page
    shown = _shown(tmp_path, page)
    assert "11 &#60;b&#62;gaps" in shown and "<b>gaps" not in shown and "Good &#60;i&#62;" in shown and "<i>" not in shown
    assert "27 December, 08:00 UTC" in shown and "What you see may have changed" in shown
    assert f'href="{LINK}"' in shown and "undefined" not in shown and "null" not in shown


def test_the_page_never_shows_an_unreadable_calendar_as_an_empty_one(root: Path, tmp_path: Path) -> None:
    """Defect class: an unreadable calendar and one without prompts look the same."""
    template = TEMPLATE.read_text(encoding="utf-8")
    assert "The list cannot be read right now" in _shown(tmp_path, prompts_router.export_page(template, None))
    _save(root, {**rp.read(root), "prompts": [], "list": []})
    empty = _shown(tmp_path, prompts_router.export_page(template, _view(root)))
    assert "The calendar holds no prompt yet" in empty and "cannot be read" not in empty
