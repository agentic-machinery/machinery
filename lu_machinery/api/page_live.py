"""Saved live activity and open page histories (#2805).

Browser polls read the last successful observation. One background pass reads the task and verdict index for the
list and all recently viewed pages. GitHub has its own background reader. A failed pass leaves the data and its age.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from lu_machinery.api import page_history, page_life
from lu_machinery.api.monitor_context import MonitorContext
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.fleet_comms.paths import default_plane_root
from lu_machinery.orchestration.fleet_repos import load_fleet_repos

SCHEMA = "page-life-live.v1"
GITHUB_EVERY_S = 30.0  # not-a-parameter: with the view's 5 s and the read itself a change shows within 60 s
STALE_AFTER_S = 60.0  # not-a-parameter: an answer that nobody renewed for this long is old
GITHUB_LATE_S = 120.0  # not-a-parameter: four missed reads
_COLLECT_EVERY_S = 10.0  # not-a-parameter: one scan serves all concurrent five-second browser polls
_RECENT = timedelta(days=2)  # not-a-parameter: older events are in the page's permanent record
_MAX_CHANGES = 200  # not-a-parameter: the newest changes; the records keep all
_MAX_LOOKS = 16  # not-a-parameter: pages kept in memory
_READERS = 4  # not-a-parameter: a few reads at a time spare GitHub
_GITHUB_TIMEOUT_S = 20.0  # not-a-parameter: bound of one GitHub read
_MEDIA = (".avif", ".gif", ".jpeg", ".jpg", ".mp3", ".mp4", ".ogg", ".pdf", ".png", ".wav", ".webm", ".webp")
_SHARED = (
    "plans/workflow/", "plans/a1-course/lessons.tsv", "plans/prompt-language.tsv",
    "site/src/data/language-checks/accepted.json",
)
_CALLS_PER_HOUR = 1000  # not-a-parameter: looks may not take the calls that landing and the collector need
_BUDGET = github_client.CallerBudget(
    max_core_calls=_CALLS_PER_HOUR, core_headroom_floor=github_client.DEFAULT_BACKGROUND_CORE_FLOOR, name="page_live")
_log = logging.getLogger(__name__)


class PageNotFound(Exception):
    """No plan and no file names this page, or no step file covers its kind."""


class PageWarming(OSError):
    """No background observation of a requested page has finished yet."""


@dataclass(frozen=True)
class Pull:
    number: int
    title: str
    url: str
    head: str
    draft: bool
    files: Mapping[str, str]  # path: status; a renamed file stands here twice, its old path as "removed"
    merged_at: str | None = None
    merge_sha: str | None = None


@dataclass(frozen=True)
class Deployment:
    """One publication of the whole site. ``at`` is when it succeeded, None when it ended without that."""

    number: int
    sha: str
    at: str | None


@dataclass
class _GitHub:
    pulls: tuple[Pull, ...] = ()
    deployments: tuple[Deployment, ...] = ()  # the newest first
    contents: Mapping[tuple[str, str], tuple[bytes | None, dict[str, Any]]] = field(default_factory=dict)
    gates: Mapping[int, dict[str, Any]] = field(default_factory=dict)  # what each looked version waits for on GitHub
    # What happened to each looked version, also after it left the list of open pull requests.
    events: Mapping[int, tuple[Pull, dict[tuple[Any, ...], dict[str, Any]]]] = field(default_factory=dict)
    main: str | None = None
    main_at: str | None = None
    read_at: float | None = None
    tried_at: float | None = None
    reason: str | None = None
    running: bool = False


@dataclass
class _Page:
    asked_at: float
    saved: _PageReading | None = None
    fault: str | None = None


@dataclass(frozen=True)
class _PageReading:
    answer: dict[str, Any]
    marks: tuple[Any, ...] | None
    checked_at: float
    sources: tuple[dict[str, Any], ...]
    changed_at: str | None
    history_unreadable: bool


# A backing store can refuse a read or return a record of an unexpected shape.
_READ_FAULTS = (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError)
Get = Callable[[str], Any]
Queue = Callable[[list[int]], dict[int, dict[str, Any]]]


class Live:
    """The looks of one Monitor process. ``get`` reads one GitHub REST endpoint of the content repository, ``queue``
    what its merge queue did with pull requests, which REST does not show."""

    def __init__(self, ctx: MonitorContext, get: Get | None = None, queue: Queue | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._ctx = ctx
        self._get = get or _github_get
        self._queue = queue or _github_queue
        self._clock = clock
        self._lock = threading.Lock()
        self._github = _GitHub()
        self._pages: dict[str, _Page] = {}
        self._overview: dict[str, Any] | None = None
        self._overview_fault: str | None = None
        self._local_running = False
        self._local_tried_at: float | None = None
        self._task_index: page_life.TaskIndex | None = None
        self._task_revision = 0
        self._history: tuple[str, tuple[Path, Any]] | None = None
        self._content_head = ""
        self._own: dict[tuple[str, str], tuple[set[str], set[str]]] = {}

    # ---- GitHub, in the background ----

    def _wake(self) -> None:
        with self._lock:
            state = self._github
            if state.running or (state.tried_at is not None and self._clock() - state.tried_at < GITHUB_EVERY_S):
                return
            state.running, state.tried_at = True, self._clock()
        threading.Thread(target=self._refresh, name="page-live-github", daemon=True).start()

    def _refresh(self) -> None:
        reason: str | None = "github_unavailable"
        with self._lock:
            before = (
                self._github.pulls, self._github.deployments, self._github.gates,
                self._github.events, self._github.contents, self._github.main,
            )
        try:
            self.read_github()
            reason = None
        except github_client.GitHubRateLimited:
            reason = "github_rate_limited"
        except _READ_FAULTS:
            _log.info("page live: GitHub not read", exc_info=True)
        finally:
            now = self._clock()
            with self._lock:
                self._github.running, self._github.reason = False, reason
                overview, index = self._overview, self._task_index
                github_snap = replace(self._github)
                overview_changed = (
                    github_snap.pulls != before[0] or github_snap.deployments != before[1]
                )
                detail_changed = overview_changed or (
                    github_snap.gates != before[2]
                    or github_snap.events != before[3]
                    or github_snap.contents != before[4]
                    or github_snap.main != before[5]
                )
                if detail_changed and any(now - entry.asked_at < STALE_AFTER_S for entry in self._pages.values()):
                    self._local_tried_at = None
            if overview_changed and overview is not None and overview.get("head") and index is not None:
                self._sync_overview_github(str(overview["head"]), index, github_snap)

    def _sync_overview_github(self, head: str, index: page_life.TaskIndex, github: _GitHub) -> None:
        """Apply completed GitHub pull/deployment updates to the cached overview without rescanning tasks."""
        try:
            data = self._collect_overview(head, index, github)
        except _READ_FAULTS:
            return
        now = self._clock()
        with self._lock:
            if self._overview is not None and self._overview.get("head") == head:
                self._overview = {
                    **self._overview,
                    "running": data["running"],
                    "pulls": data["pulls"],
                    "deployed": data["deployed"],
                    "github": _github_source(github, now),
                }

    def read_github(self) -> None:
        """Read the open pull requests and, for a page that somebody looks at, the files of its new version."""
        now = self._clock()
        with self._lock:
            watched = tuple(page for page, entry in self._pages.items() if now - entry.asked_at < STALE_AFTER_S)
        known = {(pull.number, pull.head): pull for pull in self._github.pulls}
        main = self._get("commits/main")

        def read(row: dict[str, Any]) -> Pull:
            key = (row["number"], row["head"]["sha"])
            files = dict(known[key].files) if key in known else None
            if files is None and all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (main["sha"], key[1])):
                # The content checkout already has most PRs. Compare the immutable head to its merge base.
                diff = self._git("diff", "--no-renames", "--name-status", "-z", f"{main['sha']}...{key[1]}", "--")
                if diff.returncode == 0:
                    fields = iter(diff.stdout.rstrip("\0").split("\0") if diff.stdout else ())
                    files = {path: "removed" if mode == "D" else "modified" for mode, path in zip(fields, fields, strict=True)}
            remote = files is None
            files = files or {}
            for item in () if not remote else self._pages_of(f"pulls/{key[0]}/files"):
                files[item["filename"]] = item["status"]
                if item["status"] == "renamed":
                    files.setdefault(item["previous_filename"], "removed")  # two files can change places
            return Pull(number=key[0], title=str(row["title"]), url=str(row["html_url"]), head=key[1],
                        draft=row.get("draft") is True, files=files)

        with ThreadPoolExecutor(max_workers=_READERS) as pool:
            # Anybody can propose from a copy of a public repository. Only our own branches are versions in work.
            found = list(pool.map(read, (
                row for row in self._pages_of("pulls?state=open&sort=updated&direction=desc")
                if (row["head"].get("repo") or {}).get("id") == row["base"]["repo"]["id"])))
        # A merged version stays in view until its files are here. Until then neither row would show it.
        still_open = {pull.number for pull in found}
        recent = _utc(self._clock() - _RECENT.total_seconds())
        events = {number: (pull, dict(rows)) for number, (pull, rows) in self._github.events.items()
                  if any(self._touches(pull, page) for page in watched)
                  and (number in still_open or any(row["at"] > recent for row in rows.values()))}
        for gone in self._github.pulls:
            if gone.number in still_open:
                continue
            pull = gone
            if gone.merged_at is None:
                row = self._get(f"pulls/{gone.number}")
                if any(self._touches(gone, page) for page in watched):
                    what = "merged" if row.get("merged_at") else "closed"
                    events.setdefault(gone.number, (gone, {}))[1][what,] = {"what": what, "at": row.get("merged_at") or row["closed_at"]}
                if not row.get("merged_at"):
                    continue
                pull = replace(gone, merged_at=str(row["merged_at"]), merge_sha=str(row["merge_commit_sha"]))
            if any(self._touches(pull, page) for page in watched) and not self._is_here(str(pull.merge_sha)):
                found.append(pull)
        found.sort(key=lambda pull: pull.number)  # a comment on one pull request does not move the rows of the page
        heads = {pull.head for pull in found}
        contents = {key: value for key, value in self._github.contents.items() if key[0] in heads}
        looked: dict[int, Pull] = {}
        for page in watched:
            for pull in found:
                if self._touches(pull, page):
                    self._load(pull, page, contents)
                    if pull.merged_at is None:
                        looked[pull.number] = pull
        queue: dict[int, dict[str, Any]] = {}
        silent_queue: Exception | None = None
        try:
            queue = self._queue(sorted(looked)) if looked else {}
        except _READ_FAULTS as fault:  # its own limit at GitHub: the versions and checks are good without it
            silent_queue = fault
        gates = {}
        for number, pull in looked.items():
            checks, tries = self._checks(pull.head)
            place = self._github.gates.get(number, {}).get("place") if silent_queue else queue.get(number, {}).get("place")
            gates[number] = {"checks": checks, "place": place}
            rows = {**(events[number][1] if number in events else {}), **tries}
            rows.update({(event["what"], event["at"], event["state"]): event for event in queue.get(number, {}).get("events") or ()})
            events[number] = (pull, rows)
        # The last question: when it uses up the limit, the versions and their checks are already read.
        deployments, silent_site = self._github.deployments, None
        try:
            deployments = self._deployments()
        except _READ_FAULTS as fault:
            silent_site = fault
        with self._lock:
            state = self._github
            state.contents, state.gates, state.events, state.pulls = contents, gates, events, tuple(found)
            state.deployments = deployments
            if silent_queue is silent_site is None or state.read_at is None:  # else the kept place is as old as the last whole reading
                state.read_at = self._clock()
            state.main, state.main_at = str(main["sha"]), str(main["commit"]["committer"]["date"])
        unread = silent_queue or silent_site
        if unread:  # the page names GitHub as not fully read
            raise unread

    def _deployments(self) -> tuple[Deployment, ...]:
        """The last publications of the site that ended. One that ended is not asked about again."""
        known = {row.number: row for row in self._github.deployments}
        found = []
        for row in self._get("deployments?environment=github-pages&per_page=10"):
            if row["id"] not in known:
                states = {status["state"]: status["created_at"] for status in self._get(f"deployments/{row['id']}/statuses?per_page=100")}
                if not states.keys() & {"success", "failure", "error", "inactive"}:
                    continue  # it still runs
                at = states.get("success")
                if not re.fullmatch("[0-9a-f]{40}", row["sha"]) or (at is not None and not page_life._parse_utc_ts(at)):
                    raise ValueError("deployment")
                known[row["id"]] = Deployment(row["id"], row["sha"], at)
            found.append(known[row["id"]])
        return tuple(found)

    def _public_since(self, commit: str, github: _GitHub) -> tuple[bool, str | None] | None:
        """Whether the public site has this commit, and since when if that is known. None: nobody can say."""
        done = [row for row in github.deployments if row.at]
        if not done or not self._is_here(done[0].sha):
            return None
        having = list(itertools.takewhile(lambda row: self._has(row.sha, commit), done))
        return bool(having), having[-1].at if having and len(having) < len(done) else None

    def _checks(self, head: str) -> tuple[list[dict[str, Any]], dict[tuple[Any, ...], dict[str, Any]]]:
        """The checks that still run or did not pass, by the newest run of each name, and every try of one that failed."""
        runs = sorted((run for run in self._pages_of(f"commits/{head}/check-runs?filter=all", "check_runs")
                       if run["conclusion"] != "skipped"), key=lambda run: run["id"])
        newest = {run["name"]: run for run in runs}
        waits = [{"name": page_life._safe_text(name), "state": run["conclusion"] or "running",
                  "since": run["completed_at"] or run["started_at"]}
                 for name, run in sorted(newest.items()) if run["conclusion"] not in ("success", "neutral")]
        failed = {run["name"] for run in runs if run["conclusion"] not in (None, "success", "neutral")}
        return waits, {("check", run["id"]): {"what": "check", "at": run["completed_at"], "state": run["conclusion"],
                                              "name": page_life._safe_text(run["name"])}
                       for run in runs if run["conclusion"] and run["name"] in failed}

    def _pages_of(self, endpoint: str, name: str | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        mark = "&" if "?" in endpoint else "?"
        for number in range(1, 31):  # GitHub lists at most 3000 files of a pull request
            part = self._get(f"{endpoint}{mark}per_page=100&page={number}")
            part = part if name is None else part[name]
            rows += part
            if len(part) < 100:
                break
        return rows

    def _page_paths(self, page: str) -> tuple[set[str], set[str]]:
        own, key = self._own, (self._content_head, page)
        if key not in own:  # The list of a page's files changes only with our own files.
            kind, _, slug = page.partition("/")
            paths = page_life.page_paths(self._root(), kind, slug) or (set(), set())
            # Two threads ask, so the held list is replaced and never changed in place.
            self._own = own = {**{name: value for name, value in own.items() if name[0] == key[0]}, key: paths}
        return own[key]

    def _paths(self, pull: Pull, page: str) -> list[str]:
        exact, folders = self._page_paths(page)
        own_folders = (*folders, f"site/page-versions/{page}/")
        return [path for path in pull.files if path in exact or path.startswith(own_folders)]

    def _touches(self, pull: Pull, page: str) -> bool:
        return bool(self._paths(pull, page))

    def _needed(self, pull: Pull, page: str) -> list[str]:
        """The edition digest includes the page's own pictures and audio, even without a separate media step."""
        from lu_machinery.ops import page_proof  # noqa: PLC0415  # lazy-ok: only previews need the public repo

        exact, _ = self._page_paths(page)
        return sorted(path for path in {*self._paths(pull, page), *(p for p in pull.files if p.startswith(_SHARED))}
                      if path in exact or page_proof.edition_path(path) or not path.lower().endswith(_MEDIA))

    def _load(self, pull: Pull, page: str, contents: dict[tuple[str, str], tuple[bytes | None, dict[str, Any]]]) -> None:
        """Add the files of one head with the commit that last changed each. A head never changes."""
        from lu_machinery.ops import page_proof  # noqa: PLC0415  # lazy-ok: analytics workers have no public repository

        paths = [path for path in self._needed(pull, page) if (pull.head, path) not in contents]

        local: dict[str, dict[str, Any]] = {}
        if paths and re.fullmatch("[0-9a-f]{40}", pull.head):
            _, local, _ = page_life.collect_git_file_index(self._root(), paths, proposed_head=pull.head)

        def read(path: str) -> tuple[bytes | None, dict[str, Any]]:
            if path in local and page_life._safe_rel_path(path):
                # Raw Git blobs preserve audio, pictures and trailing newlines in the edition digest.
                commit = {**local[path], "subject": pull.title, "pr_number": None}
                if pull.files[path] == "removed":
                    return b"", commit
                blob = subprocess.run(["git", "cat-file", "blob", f"{pull.head}:{path}"], cwd=self._root(),
                                      env=sanitized_git_env(), timeout=page_life._GIT_TIMEOUT_S, capture_output=True, check=False)
                if blob.returncode or (len(blob.stdout) > 1_000_000 and not page_proof.edition_path(path)):
                    return None, commit
                return blob.stdout, commit
            name = quote(path)
            last = self._get(f"commits?path={name}&sha={pull.head}&per_page=1")
            if not last:
                return None, {}
            commit = {
                "sha": last[0]["sha"], "short_sha": last[0]["sha"][:12], "date": last[0]["commit"]["committer"]["date"],
                "subject": pull.title, "pr_number": None,
            }
            if pull.files[path] == "removed":
                return b"", commit
            try:
                # The publisher also reads the blob when the contents response omits large inputs.
                return page_proof.contents(self._get, pull.head).raw(name), commit
            except (ValueError, KeyError, TypeError):
                return None, commit

        with ThreadPoolExecutor(max_workers=_READERS) as pool:
            for path, value in zip(paths, pool.map(read, paths), strict=True):
                contents[pull.head, path] = value

    # ---- Our own files ----

    def _root(self) -> Path:
        return page_life._resolve_content_root(self._ctx)

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "--no-optional-locks", *args], cwd=self._root(), env=sanitized_git_env(),
                              timeout=page_life._GIT_TIMEOUT_S, capture_output=True, text=True, check=False)

    def _head(self) -> str:
        result = self._git("rev-parse", "HEAD")
        if result.returncode:
            raise OSError("no content head")
        return result.stdout.strip()

    def _is_here(self, sha: str) -> bool:
        return self._has("HEAD", sha)

    def _has(self, head: str, sha: str) -> bool:
        return self._git("merge-base", "--is-ancestor", sha, head).returncode == 0

    def _marks(self, page: str, head: str, clean_head: str | None, github: _GitHub) -> tuple[Any, ...]:
        """Inputs outside the shared task scan that can change the answer for this page."""
        # A read can create the log of the message store, empty, and moves its index file. Neither is a change.
        roots = self._ctx.roots
        try:
            messages = [p for p in sorted(default_plane_root(repo_root=roots.state_root).glob("*.sqlite3*"))
                        if not p.name.endswith("-shm") and p.stat().st_size]
        except (OSError, RuntimeError, ValueError):  # no message store; the answer says so
            messages = []
        kind, _, slug = page.partition("/")
        files = [roots.batch_state_dir / page_history.DIR_NAME / kind / f"{slug}.json", *messages]
        if kind in ("life", "history"):
            public = "bio" if kind == "life" else "hist"
            files.append(roots.batch_state_dir / page_history.DIR_NAME / public / f"{slug}.json")
        marks = []
        for path in files:
            try:
                info = path.stat()
                marks.append((path.name, info.st_mtime_ns, info.st_size))
            except OSError:
                marks.append((path.name, 0, 0))
        pulls = tuple((pull.number, pull.head, pull.title, pull.draft, pull.merged_at,
                       all((pull.head, path) in github.contents for path in self._needed(pull, page)),
                       repr(github.gates.get(pull.number)))
                      for pull in github.pulls if self._touches(pull, page))
        return head, clean_head, self._task_revision, tuple(marks), pulls, repr(self._events(page, github)), github.deployments

    def _events(self, page: str, github: _GitHub) -> list[dict[str, Any]]:
        """What GitHub said about each version of the page since the Monitor looks at it."""
        return [{"pr": number, **row} for number, (pull, rows) in sorted(github.events.items()) if self._touches(pull, page)
                for row in rows.values()]

    def _collect(self, page: str, head: str, clean_head: str | None, github: _GitHub, now: datetime,
                 task_index: page_life.TaskIndex, previous: _PageReading | None) -> dict[str, Any]:
        kind, _, slug = page.partition("/")
        if self._history is None or self._history[0] != head:
            found = page_life.file_history(self._ctx)
            if not found[1][0]:
                raise OSError("no file history")  # not kept: the next look reads it again
            self._history = (head, found)
        root, history = self._history[1]
        history_records: dict[str, dict[str, Any]] = dict(previous.answer["history_records"]) if previous else {}

        @cache
        def read_history(key: str) -> tuple[dict[str, Any], str | None]:
            # Use one observation for the public page and proposals. Archived proofs are inputs to their steps.
            record, fault = page_life._load_history(self._ctx.roots.batch_state_dir, key)
            if fault is None:
                history_records[key] = record
            return history_records.get(key, record), fault

        look = page_life.Look(kind=kind, slug=slug, head=clean_head, history=history, since=now - _RECENT,
                              deployed=next((d.sha for d in github.deployments if d.at), None), task_index=task_index,
                              read_history=read_history)
        snapshot = page_life.collect_page_life_snapshot(self._ctx, repo_root=root, now=now, look=look)
        if snapshot.get("availability") != "ok":
            raise ValueError("records_unavailable")
        detail = page_life.project_detail_response(snapshot, kind=kind, slug=slug, age_s=0.0)
        if detail is None:
            raise PageNotFound(page)
        versions = [self._version(pull, page, root, look, github, now) for pull in github.pulls if self._touches(pull, page)]
        history = detail["page"].get("history") or {}
        if previous and history.get("messages_reason"):
            held = previous.answer["detail"]["page"].get("history") or {}
            history.update({name: held[name] for name in ("messages", "messages_total") if name in held})
        whole = look.head is not None and not history.get("messages_reason") and history.get("state") != "fault"
        runs = history_records.get(page, {}).get("runner") or []
        # Who reviews or repairs a pull request belongs to the version, not to the public page. Both are named.
        pages = [detail["page"], *(found for _, found in versions if found)]
        work = [row for row, _ in versions]
        running, changes = _running(pages, work, runs), _changes(pages, work, runs, self._events(page, github))
        places = detail["page"].get("places") or {}
        repository, site = places.get("repository") or {}, places.get("public_site") or {}
        if repository.get("state") == "merged_published" and repository.get("commit") and (
                public := self._public_since(str(repository["commit"]), github)):
            # The publication is no look at the page: the step for that look keeps its own proof.
            if public[0] and not (site.get("source") == "deployment" and places.get("merged_not_public")):
                site["since"] = public[1]
                if site.get("state") != "public":  # else somebody looked at this version there, which says more
                    site.update(state="deployed", public=True)
                places["merged_not_public"] = False
                changes += [{"what": "published", "at": public[1], "pr": None}] if public[1] else []
                changes.sort(key=lambda row: page_life._parse_utc_ts(row["at"]) or now, reverse=True)
            elif (not public[0] or places.get("merged_not_public")) and site.get("state") != "public":
                running.append({"what": "publication", "state": "deploy", "since": repository["commit_date"], "pr": repository["pr_number"]})
        said = {key: value for key, value in detail.items() if key not in ("collected_at", "age_s")}
        body = [said, work, running, changes]
        return {"detail": detail, "work": work, "running": running, "changes": changes, "whole": whole,
                "history_records": history_records,
                "revision": hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]}

    def _version(self, pull: Pull, page: str, root: Path, look: page_life.Look, github: _GitHub,
                 now: datetime) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """The row of one pull request, and the page as its files make it, when they are here."""
        row: dict[str, Any] = {
            "number": pull.number, "title": page_life._safe_text(pull.title), "url": pull.url, "head": pull.head,
            "draft": pull.draft, "merged_at": pull.merged_at, "changed_at": None,
            "gate": github.gates.get(pull.number), "versions": None, "editions": None, "prompt_language": None,
            "steps": None, "done_count": None, "total_steps": None, "reason": None,
        }
        needed = self._needed(pull, page)
        files = {path: github.contents[pull.head, path] for path in needed if (pull.head, path) in github.contents}
        # A count from half of the files would be wrong, so there is none until all are here.
        if len(files) < len(needed):
            return {**row, "reason": "version_not_read_yet"}, None
        if any(body is None for body, _ in files.values()):
            return {**row, "reason": "version_unreadable"}, None
        row["changed_at"] = max((commit["date"] for _, commit in files.values()), default=None)
        removed = frozenset(path for path, status in pull.files.items() if status == "removed")
        with tempfile.TemporaryDirectory(prefix="page-live-") as folder:
            for path, (body, _) in files.items():
                target = Path(folder, path)
                if body is None or path in removed or page_life._safe_rel_path(path) is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
            proposal = page_life.Proposal(
                number=pull.number, root=Path(folder),
                removed=removed,
                commits={path: commit for path, (_, commit) in files.items()},
            )
            token = page_life._PROPOSAL.set(proposal)
            try:
                # The version can bring its own list of steps, and that list can name files that were not read.
                exact, _ = page_life.page_paths(root, look.kind, look.slug) or (set(), set())
                if any(path in pull.files and path not in files for path in exact):
                    return {**row, "reason": "version_unreadable"}, None
                snapshot = page_life.collect_page_life_snapshot(
                    self._ctx, repo_root=root, now=now, look=replace(look, proposal=proposal))
            finally:
                page_life._PROPOSAL.reset(token)
        found = snapshot["pages"].get(page)
        if found is None:
            return {**row, "reason": "page_not_found"}, None
        names = ("id", "title", "status", "reason", "explanation", "who", "when", "required_for_publish")
        return {**row, "steps": [{name: step[name] for name in names} for step in found["steps"]],
                "done_count": found["done_count"], "total_steps": found["total_steps"], "versions": found["versions"],
                "editions": found["editions"], "prompt_language": found["prompt_language"]}, found

    # ---- One local collection for the list and the pages in view ----

    def _wake_local(self) -> None:
        now = self._clock()
        with self._lock:
            if self._local_running or (self._local_tried_at is not None and now - self._local_tried_at < _COLLECT_EVERY_S):
                return
            self._local_running, self._local_tried_at = True, now
        threading.Thread(target=self._refresh_local, name="page-live-local", daemon=True).start()

    def _refresh_local(self) -> None:
        now = self._clock()
        clock = datetime.fromtimestamp(now, UTC)
        with self._lock:
            pages = [(page, entry) for page, entry in self._pages.items() if now - entry.asked_at < STALE_AFTER_S]
        fault = "files_unreadable"
        try:
            root = self._root()
            head = self._content_head = self._head()
            fault = "tasks_unreadable"
            prior_active = self._task_index.active_task_ids if self._task_index else frozenset()
            index = page_life.collect_task_index(self._ctx, root, clock, clock - _RECENT, previously_active=prior_active)
            if index != self._task_index:
                self._task_index = index
                self._task_revision += 1
            with self._lock:
                github = replace(self._github)
            data = self._collect_overview(head, index, github)
            with self._lock:
                self._overview = {**data, "activity": _source("tasks", now), "github": _github_source(github, now)}
                self._overview_fault = None
            fault = "files_unreadable"
            clean_head = page_life._clean_head(root) if pages else None
            for page, entry in pages:
                self._refresh_page(page, entry, head, clean_head, github, clock, index)
        except _READ_FAULTS:
            _log.warning("page live: local collection failed", exc_info=True)
            with self._lock:
                self._overview_fault = fault
                for _, entry in pages:
                    entry.fault = fault
        finally:
            with self._lock:
                self._local_running = False

    def _collect_overview(self, head: str, index: page_life.TaskIndex, github: _GitHub) -> dict[str, Any]:
        from lu_machinery.ops import page_proof  # noqa: PLC0415  # lazy-ok: the publisher imports the API

        def pages(paths: Iterable[str]) -> set[str]:
            found: set[str] = set()
            for path in paths:
                try:
                    found.update(page_proof.pr_paths([{"filename": path, "status": "modified"}], include_notes=True))
                except ValueError:
                    continue  # A glob or unrelated document cannot name a page.
            return found

        pulls: dict[str, list[int]] = {}
        for pull in github.pulls:
            if not pull.merged_at:
                for key in pages(pull.files):
                    pulls.setdefault(key, []).append(pull.number)
        running = set()
        for task in index.tasks:
            status = task.get("status")
            repo = task.get("repo")
            if (not isinstance(status, str) or status not in page_life._ACTIVE_TASK_STATUSES
                    or not isinstance(repo, str) or repo not in index.content_repos):
                continue
            if label := task.get("page"):
                running.add(label)
            running.update(pages(task.get("owned_paths") or ()))
            running.update(key for key, numbers in pulls.items() if set(numbers).intersection(task.get("prs") or ()))
        return {"schema_version": SCHEMA, "head": head, "running": sorted(running), "pulls": pulls,
                "deployed": next((d.sha for d in github.deployments if d.at), None)}

    def _refresh_page(self, page: str, entry: _Page, head: str, clean_head: str | None, github: _GitHub,
                      clock: datetime, index: page_life.TaskIndex) -> None:
        now, previous = clock.timestamp(), entry.saved
        try:
            marks = self._marks(page, head, clean_head, github)
            answer = (previous.answer if previous and marks == previous.marks
                      else self._collect(page, head, clean_head, github, clock, index, previous))
            files = self._files_source(now, head, github)
            history = answer["detail"]["page"].get("history") or {}
            record_fault = history.get("reason") if history.get("state") == "fault" else None
            message_fault = history.get("messages_reason")
            sources = (files, _source("tasks", now), _history_source("messages", now, message_fault, previous),
                       _history_source("history", now, record_fault, previous), _github_source(github, now))
            saved = _PageReading(answer, marks if answer["whole"] else None, now, sources, _last_change(answer, now),
                                 bool(record_fault or message_fault))
        except PageNotFound:
            with self._lock:
                entry.saved, entry.fault = None, "page_not_found"
        except _READ_FAULTS:
            _log.warning("page live: %s not collected", page, exc_info=True)
            with self._lock:
                entry.fault = "files_unreadable"
        else:
            with self._lock:
                entry.saved, entry.fault = saved, None

    # ---- Reads ----

    def overview(self) -> dict[str, Any]:
        """Read the saved activity without joining the refresh, including on an empty cache."""
        self._wake()
        self._wake_local()
        now = self._clock()
        with self._lock:
            saved, fault = self._overview, self._overview_fault
            github = replace(self._github)
        if saved is None:
            saved = {"schema_version": SCHEMA, "head": None, "running": [], "pulls": {}, "deployed": None,
                     "activity": _source("tasks", None), "github": _source("github", None)}
        activity = _unreachable(saved["activity"], fault) if fault else _aged(saved["activity"], now, STALE_AFTER_S)
        return {**saved, "activity": activity, "github": _github_source(github, now)}

    def held(self, page: str) -> dict[str, Any] | None:
        """The page as somebody sees it at this moment, for a request made from that view. Collects nothing."""
        with self._lock:
            entry = self._pages.get(page)
            saved = entry.saved if entry and not entry.fault else None
            if saved is None or saved.history_unreadable or self._clock() - saved.checked_at > STALE_AFTER_S:
                return None
            found: dict[str, Any] = saved.answer["detail"]["page"]
            return found

    def look(self, page: str, known: str | None = None) -> dict[str, Any]:
        """Read the last observation, or just its times and sources for a caller with the same revision."""
        now = self._clock()
        with self._lock:
            if page not in self._pages:  # Its versions in work are read at once, not at the next turn.
                self._pages[page] = _Page(asked_at=now)
                self._github.tried_at = None
            entry = self._pages[page]
            entry.asked_at = now
            for old in sorted(self._pages, key=lambda name: self._pages[name].asked_at)[:-_MAX_LOOKS]:
                del self._pages[old]
        self._wake()
        self._wake_local()
        with self._lock:
            saved, fault = entry.saved, entry.fault
            github = replace(self._github)
        if saved is None:
            if fault == "page_not_found":
                raise PageNotFound(page)
            if fault:
                raise OSError(fault)
            raise PageWarming(page)
        answer = saved.answer
        sources = [_github_source(github, now) if source["id"] == "github" else
                   _unreachable(source, fault) if fault == f"{source['id']}_unreadable" else
                   _aged(source, now, STALE_AFTER_S)
                   for source in saved.sources]
        live = {
            "revision": answer["revision"], "looked_at": _utc(saved.checked_at), "changed_at": saved.changed_at,
            "sources": sources,
        }
        age = max(0.0, now - saved.checked_at)
        freshness = {"age_s": age, "stale_after_s": STALE_AFTER_S,
                     "stale": fault is not None or saved.history_unreadable or age > STALE_AFTER_S}
        if known == answer["revision"]:
            return {"schema_version": SCHEMA, "unchanged": True, "live": live, **freshness}
        return {**answer["detail"], "schema_version": SCHEMA, "live": live, **freshness,
                **{name: answer[name] for name in ("work", "running", "changes")}}

    def _files_source(self, checked_at: float, head: str, github: _GitHub) -> dict[str, Any]:
        source = _source("files", checked_at)
        if github.main and github.main != head and not self._is_here(github.main):
            return {**source, "state": "late", "reason": "files_behind_github", "since": github.main_at}
        return source


def _utc(moment: float) -> str:
    return page_life._isoformat_z(datetime.fromtimestamp(moment, UTC))


def _source(name: str, read_at: float | None) -> dict[str, Any]:
    return {"id": name, "state": "reading" if read_at is None else "ok",
            "read_at": None if read_at is None else _utc(read_at), "reason": None, "since": None}


def _unreachable(source: dict[str, Any], reason: str) -> dict[str, Any]:
    return {**source, "state": "unreachable", "reason": reason}


def _history_source(name: str, now: float, fault: str | None, previous: _PageReading | None) -> dict[str, Any]:
    if not fault:
        return _source(name, now)
    held = next((source for source in previous.sources if source["id"] == name), None) if previous else None
    return _unreachable(held or _source(name, None), fault)


def _aged(source: dict[str, Any], now: float, limit: float) -> dict[str, Any]:
    read_at = page_life._parse_utc_ts(source["read_at"])
    if source["state"] == "ok" and read_at and now - read_at.timestamp() > limit:
        return {**source, "state": "late"}
    return source


def _github_source(github: _GitHub, now: float) -> dict[str, Any]:
    source = _source("github", github.read_at)
    return _unreachable(source, github.reason) if github.reason else _aged(source, now, GITHUB_LATE_S)


def _tasks(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each run once, from the public page and from its versions."""
    return list({(task["task_id"], task.get("run_nonce")): task for page in reversed(pages) for task in page["tasks"]}.values())


def _running(pages: list[dict[str, Any]], work: list[dict[str, Any]], runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What goes on now, and what each version waits for. An empty list says that nothing runs."""
    step_of = {task["task_id"]: step["id"] for page in pages for step in reversed(page["steps"])
               for task in step.get("tasks") or ()}
    # The runner knows the step of its task before a proof can name it.
    step_of.update({attempt["task_id"]: attempt["step"] for run in runs for attempt in run.get("attempts") or ()})
    open_prs = {row["number"] for row in work}
    rows = [{"what": "task", "step": step_of.get(task["task_id"]), "who": task.get("model"), "mode": task.get("mode"),
             "since": task.get("started_at"), "pr": next((pr for pr in task.get("prs") or () if pr in open_prs), None),
             "task_id": task["task_id"], "state": task["status"]}
            for task in _tasks(pages) if task["status"] in page_life._ACTIVE_TASK_STATUSES]
    named = [row["task_id"] for row in rows]
    for run in runs:
        tries, steps, pull = run.get("attempts") or [], run.get("steps") or [], run.get("pr")
        reason, last = _plain(run.get("reason"), tries), tries[-1] if tries else {}
        # Its task is private or has ended, and the runner still waits for the proof, the merge or the settlement.
        rows += [{"what": "runner", "state": "running", "step": a.get("step"), "part": a.get("part"), "try": a.get("try"),
                  "since": a.get("started_at") or a.get("handed_at"), "reason": reason, "pr": pull}
                 for a in tries if run.get("state") == a.get("state") == "running" and a.get("task_id") not in named]
        # A run for a pull request keeps its last state after the pull request was closed.
        decision = run.get("decision") is True
        if (run.get("state") == "waiting" or decision) and (pull is None or pull in open_prs):
            step = steps[0] if steps and (pull is None or len(steps) == 1) else None  # for a pull request they go together
            rows.append({"what": "runner", "state": "decision" if decision else "waiting", "step": step, "part": None, "try": None,
                         "since": last.get("finished_at") or last.get("handed_at"), "reason": reason, "pr": pull})
    if not rows and any((page.get("next_action") or {}).get("in_progress") for page in pages):
        rows.append({"what": "private_task", "since": None})
    for row in work:
        gate = row["gate"] or {}
        if row["merged_at"]:
            rows.append({"what": "publication", "since": row["merged_at"], "pr": row["number"]})
        elif place := gate.get("place"):
            rows.append({"what": "queue", "pr": row["number"], **place})
        rows += [{"what": "check", "pr": row["number"], **check} for check in gate.get("checks") or ()]
    return rows


def _plain(reason: object, tries: list[dict[str, Any]]) -> str | None:
    """A sentence of the page runner without secrets, server details and the names of its tasks, which can be private."""
    if not isinstance(reason, str):
        return None
    for name in sorted((str(a["task_id"]) for a in tries if a.get("task_id")), key=len, reverse=True):
        reason = reason.replace(name, "a reading")
    return page_history.clean_text(reason)[0]


def _changes(pages: list[dict[str, Any]], work: list[dict[str, Any]], runs: list[dict[str, Any]],
             events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every recorded change of state, the newest first. A failed or repeated try keeps its row and its cause."""
    page = pages[0]
    verdicts = {(row.get("task_id"), row.get("review_round"), row.get("reviewed_sha")): row
                for found in pages for row in (found.get("history") or {}).get("verdicts") or ()}.values()
    reviewed = {row.get("task_id") for row in verdicts}
    rows = [{"what": "review", "at": row.get("recorded_at"), "who": row.get("reviewer_model"), "state": row.get("verdict"),
             "pr": row.get("pr"), "task_id": row.get("task_id")} for row in verdicts]
    rows += [{"what": "task", "at": task.get("finished_at") or task.get("started_at"), "who": task.get("model"),
              "mode": task.get("mode"), "state": task.get("status"), "reason": task.get("cause"), "task_id": task["task_id"]}
             for task in _tasks(pages) if task["task_id"] not in reviewed or task.get("status") != "done"]
    # No task id: the task of a try can be private. A run that stopped has its last word in its own reason.
    rows += [{"what": "attempt", "at": last.get("finished_at") or last.get("started_at") or last.get("handed_at"),
              "step": last.get("step"), "part": last.get("part"), "try": last.get("try"), "state": last.get("state"), "pr": run.get("pr"),
              "reason": None if last.get("state") == "done" else _plain(
                  last.get("reason") or last.get("why") or (
                      run.get("reason") if last is tries[-1] and run.get("state") == "stopped" else None), tries)}
             for run in runs for tries in [run.get("attempts") or []] for last in tries]
    public = {(step["id"], step["when"]) for step in page["steps"]}
    for number, steps in ((None, page["steps"]), *((row["number"], row["steps"] or ()) for row in work)):
        rows += [{"what": "step", "at": step["when"], "who": ", ".join(step["who"] or ()) or None, "step": step["id"],
                  "state": step["status"], "reason": step["reason"], "pr": number}
                 for step in steps if step["when"] and (number is None or (step["id"], step["when"]) not in public)]
    rows += [{"what": "files", "at": row["changed_at"], "pr": row["number"]} for row in work if row["changed_at"]]
    rows += events
    timed = [(moment, row) for row in rows if (moment := page_life._parse_utc_ts(row["at"]))]
    return [row for _, row in sorted(timed, key=lambda item: item[0], reverse=True)][:_MAX_CHANGES]


def _last_change(answer: Mapping[str, Any], now: float) -> str | None:
    """The newest recorded event of the page. A time in the future is no event."""
    messages = (answer["detail"]["page"].get("history") or {}).get("messages") or ()
    times = [row["at"] for row in answer["changes"]] + [row["since"] for row in answer["running"]]
    known = [moment for value in (*times, *(message.get("created_at") for message in messages))
             if (moment := page_life._parse_utc_ts(value)) and moment.timestamp() <= now]
    return page_life._isoformat_z(max(known)) if known else None


def _github_get(endpoint: str) -> Any:
    site = load_fleet_repos()["public"].github
    client = github_client.GitHubClient(caller_budget=_BUDGET)
    result = client.request("GET", f"repos/{site}/{endpoint}", timeout=_GITHUB_TIMEOUT_S, fresh=True)
    return result.require_fresh()


def _github_queue(numbers: list[int]) -> dict[int, dict[str, Any]]:
    owner, _, name = load_fleet_repos()["public"].github.partition("/")
    events = ("timelineItems(last: 50, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) { nodes {"
              " ... on AddedToMergeQueueEvent { createdAt } ... on RemovedFromMergeQueueEvent { createdAt reason } } }")
    asked = " ".join(f"p{n}: pullRequest(number: {n}) {{ mergeQueueEntry {{ position enqueuedAt }} {events} }}" for n in numbers)
    query = f'query {{ repository(owner: "{owner}", name: "{name}") {{ {asked} }} }}'
    answer = github_client.run(["gh", "api", "graphql", "-f", f"query={query}"], capture_output=True, text=True,
                               timeout=_GITHUB_TIMEOUT_S, check=True)
    rows = json_depth.loads(answer.stdout, max_depth=16)["data"]["repository"]  # not-a-parameter: bound of one answer
    return {n: _queue_of(row) for n in numbers if (row := rows[f"p{n}"])}


def _queue_of(row: dict[str, Any]) -> dict[str, Any]:
    """The place now, and each time the pull request went in or out. Only the way out has a ``reason``."""
    entry = row["mergeQueueEntry"]
    events = [{"what": "queue", "at": event["createdAt"], "state": "removed" if "reason" in event else "queued",
               "reason": page_life._safe_text(str(event.get("reason") or "")) or None}
              for event in row["timelineItems"]["nodes"]]
    return {"place": {"position": entry["position"], "since": entry["enqueuedAt"]} if entry else None, "events": events}


def live(ctx: MonitorContext) -> Live:
    found: Live = ctx.runtime.get_or_create_derived("page-live", lambda: Live(ctx))
    return found
