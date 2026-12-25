"""The start record of a cloud agent: what it refuses, and what the Monitor reads back."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.ci import cloud_agents
from lu_machinery.orchestration.fleet_repos import load_fleet_repos

PUBLIC = next(key for key, repo in load_fleet_repos().items() if repo.authorized_visibility == "public")
HIDDEN = next(key for key, repo in load_fleet_repos().items() if repo.authorized_visibility != "public")
START = {"--repository": PUBLIC, "--branch": "claude/cloud-queue", "--title": "Repair the queue", "--session": "session_01AbC",
         "--model": "claude-opus-5-6", "--account": "a", "--task-id": "cloud-queue"}


@pytest.fixture(autouse=True)
def _scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))


def _start(**changes: str) -> int:
    options = {**START, **{f"--{name.replace('_', '-')}": value for name, value in changes.items()}}
    return cloud_agents.main(["start", *(part for option in options.items() for part in option)])


def test_a_started_cloud_agent_is_read_back_until_a_day_after_its_time_limit() -> None:
    """Defect class: the page loses a cloud agent that still works, or names one for ever; a damaged record hides the others."""
    assert _start() == 0
    now = datetime.now(UTC)
    records, unreadable = cloud_agents.recorded(now)
    assert unreadable == 0 and [records[0][name] for name in ("task_id", "title", "model", "account", "repository", "branch")] == [
        "cloud-queue", "Repair the queue", "claude-opus-5-6", "a", PUBLIC, "claude/cloud-queue"]
    assert records[0]["until"] - records[0]["started_at"] == timedelta(hours=6)
    assert len(cloud_agents.recorded(now + timedelta(hours=29))[0]) == 1
    assert cloud_agents.recorded(now + timedelta(hours=31)) == ([], 0)

    folder = next(Path(cloud_agents.resolve_scratch_root()).glob("cloud-agents"))
    good = json.loads((folder / "cloud-queue.json").read_text(encoding="utf-8"))
    for number, wrong in enumerate(("{", "[]", json.dumps({**good, "title": ["not", "text"]}), json.dumps({**good, "until": "later"}))):
        (folder / f"damaged-{number}.json").write_text(wrong, encoding="utf-8")
    records, unreadable = cloud_agents.recorded(now)
    assert ([record["task_id"] for record in records], unreadable) == (["cloud-queue"], 4)


@pytest.mark.parametrize("change", [
    {"repository": HIDDEN}, {"repository": "no-such-repository"}, {"branch": "main"}, {"title": " "}, {"title": "two\nlines"},
    {"session": "https://example.org"}, {"model": "opus"}, {"task_id": "../queue"}, {"account": "someone@example.org"},
    {"hours": "0"}, {"hours": "nan"}, {"hours": "inf"},
])
def test_a_start_that_the_page_could_not_show_truthfully_is_refused(change: dict[str, str]) -> None:
    """Defect class: work of a private repository, or a value that no reader accepts, gets a record."""
    assert _start(**change) == 2
    assert cloud_agents.recorded(datetime.now(UTC)) == ([], 0)


def test_a_start_that_could_not_be_written_leaves_nothing_and_can_be_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a full disk leaves half a record, which counts as damaged and refuses the second try."""
    def full(*_args: object, **_kwargs: object) -> str:
        return "\udcff"  # not writable as UTF-8, so the write itself fails

    with monkeypatch.context() as broken:
        broken.setattr(cloud_agents.json, "dumps", full)
        assert _start() == 2
    assert cloud_agents.recorded(datetime.now(UTC)) == ([], 0)
    assert _start(branch="claude/kd-4906-33") == 0
    assert [record["branch"] for record in cloud_agents.recorded(datetime.now(UTC))[0]] == ["claude/kd-4906-33"]


def test_a_second_start_with_the_same_name_does_not_replace_the_first() -> None:
    """Defect class: another agent with a used task name takes over the record, and with it the author of the first one's commits."""
    assert _start() == 0
    assert _start(title="Other work", branch="claude/cloud-other") == 2
    assert [record["title"] for record in cloud_agents.recorded(datetime.now(UTC))[0]] == ["Repair the queue"]
