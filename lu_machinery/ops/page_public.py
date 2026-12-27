"""Bring an approved page to the public, look at it there, give it its number, or bring its earlier edition back.

This continues the work of ``page_work`` after a pull request is merged. The list of the coordinator turns it on.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import islice, takewhile
from pathlib import Path
from typing import Any

from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import project_interpreter
from lu_machinery.ops import page_proof as proof
from lu_machinery.ops import page_runner as runner
from lu_machinery.ops import page_work as work
from lu_machinery.ops.page_work import BuildError, NeedsDecision, Row
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from lu_machinery.orchestration.process_identity import run_command

LIVE = "live_check"
WORKFLOW = "deploy-pages.yml"
INDEX = "site/page-versions/{}/index.json"
CHECKED = "plans/teacher-reads/live-checks/{}.json"
_EXCHANGED = ("plans/", "site/src/data/language-checks/", "site/src/data/source-checks/")
_WAITS = (0.0, 60.0, 240.0)  # not-a-parameter: a fault is one when it is still there after five minutes, an old copy is gone by then
TRIES = "publication.json"  # Beside the page records: every publication that this program began, for all pages.
_APPEARS = timedelta(minutes=10)  # not-a-parameter: GitHub lists a started run within seconds, after this time it needs a person
_CUT_OFF = 124  # not-a-parameter: what run_command returns when the time is up
_KEPT = 20  # not-a-parameter: so many tries and runs are looked at, only the newest ones ever count
_SOUNDS = re.compile(rb"<(audio|video)\b|(?<![\w.-])/audio/|github\.io/audio/")  # Our own ones. A link to a recording elsewhere is only a link.

# A worker's checkout has no interpreter of its own. This is how the site's CLAUDE.md names the one that has its packages.
_TOOL = '"$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python" -m scripts.review.'

# The words of the approved page and of the page online, and the fingerprint of the approved text, from the site's own reader.
_WORDS = """import json, sys
from pathlib import Path
from scripts.review import teacher_read as t
page, built, online = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
print(json.dumps([t.extract_page_content(page, dist=built).fingerprint,
                  *(t._render_readable_page_txt(t.built_html_path(page, d), page=page) for d in (built, online))]))"""

# What a reader's browser shows on a phone and on a computer.
_BROWSER = """import {createRequire} from 'node:module';
const {chromium} = createRequire(process.cwd() + '/')('playwright');
const browser = await chromium.launch({channel: 'chrome'}), found = [];
for (const width of [390, 1280]) {
  const page = await browser.newPage({viewport: {width, height: 844}});
  const say = (what) => found.push(`${width} px: ${what}`);
  page.on('pageerror', (e) => say(`script error ${String(e).slice(0, 140)}`));
  page.on('response', (r) => r.status() >= 400 && say(`${r.status()} ${r.url()}`));
  await page.goto(process.argv[1], {waitUntil: 'networkidle'});
  const pictures = await page.evaluate(async () => {
    const all = [...document.querySelectorAll('main img[src]')];
    for (const one of all) { one.loading = 'eager'; await one.decode().catch(() => {}); }
    return all.filter((one) => !one.naturalWidth).map((one) => one.currentSrc || one.src);
  });
  for (const src of pictures) say(`picture does not show ${src}`);
  const wide = await page.evaluate(() => document.documentElement.scrollWidth);
  if (wide > width) say(`the page is ${wide} px wide`);
  await page.close();
}
await browser.close();
console.log(JSON.stringify(found));"""


def _finish(out: Path, name: str, data: Row) -> None:
    made = work._fresh(out)
    made.mkdir()
    (made / name).write_text(json.dumps(data), encoding="utf-8")
    os.replace(made, out)


def _runs(get: Callable[[str], Any]) -> list[Row]:
    """The newest started publications. A push to main has runs too, but they publish no text."""
    rows: list[Row] = get(f"actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch=main&per_page={_KEPT}")["workflow_runs"]
    return rows


def _save_tries(folder: Path, tries: list[Row]) -> None:
    work.history.replace_file(folder, TRIES, json.dumps(tries[-_KEPT:]).encode())


def put_online(root: Path, cwd: Path, folder: Path, tries: list[Row]) -> None:
    """Start one publication of main through the project's publisher, which refuses it while any page on main lacks a step.

    The last of ``tries`` is this one. It was saved before, so a run that breaks off here is not forgotten.
    """
    try:
        # The publisher does not know the numbers. A draft of any page would go out with this one.
        git, main = sanitized_git_env(), tries[-1]["head"]
        work._run(["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", "refs/heads/main"], root, git)
        rows = work._run(["git", "ls-tree", "-r", "--name-only", main, "--", "site/page-versions"], root, git).splitlines()
        drafts = [path.split("/")[-2] for path in rows if path.endswith("/index.json") and str(
            work._json(work._run(["git", "show", f"{main}:{path}"], root, git))["selected"]["version"]).startswith("draft of ")]
        if drafts:
            raise BuildError(f"a new edition of {', '.join(drafts)} on main has no number yet", "")
        if not work.publishing(cwd):
            raise BuildError("publishing was turned off", "")
        done = run_command([str(project_interpreter()), "-I", "-m", "lu_machinery.publish", "workflow-run", "--repo", proof.SITE,
                            "--workflow", WORKFLOW, "--ref", "main"], cwd=cwd, timeout_s=work._BUILD_S)
        if done.returncode and done.returncode != _CUT_OFF:  # When it is cut off, nobody knows here whether the publication began.
            said = (done.stderr or done.stdout).strip()
            raise BuildError((said.splitlines() or ["the publisher gave no reason"])[-1][:200], said)
    except (BuildError, work.ListError) as exc:
        work.history.replace_file(folder, "publication-failure.log", getattr(exc, "said", "").encode())
        tries[-1].update(end="refused", why=str(exc))
        _save_tries(folder, tries)
        raise


def look(root: Path, page: str, commit: str, out: Path) -> None:
    """Compare the page online with the approved commit and open it at both widths. ``out`` holds the faults that stay."""
    url = f"https://{proof.SITE.split('/')[1]}/{page}/"
    with work.built(root, page, None, commit) as (tree, dist, env):
        online = tree.parent / "online"
        file = online / page / "index.html"
        file.parent.mkdir(parents=True)
        stay: list[str] | None = None
        fingerprint = None
        for number, pause in enumerate(_WAITS):
            time.sleep(pause)  # An old copy goes after a time, without a sign.  # nosemgrep: python.lang.best-practice.arbitrary-sleep
            fresh = f"{url}?look={commit[:12]}-{number}"  # Not the copy that a server between here and GitHub kept.
            status = work._run(["curl", "-sS", "--max-time", "30", "-w", "%{http_code}", "-o", file, fresh], tree, env).strip()
            if status == "200":
                if _SOUNDS.search(file.read_bytes()):
                    raise BuildError("the page has sounds, and this look cannot hear them yet", "")
                fingerprint, approved, shown = work._json(work._run([root / ".venv/bin/python", "-c", _WORDS, page, dist, online], tree, env))
                found = [] if shown == approved else ["the words are not those that were approved"]
                found += work._json(work._run(["node", "--input-type=module", "-e", _BROWSER, fresh], tree / "site", env))
                found = [fault.replace(fresh, url) for fault in found]
                if not found:
                    stay = []
                    break
            else:  # Any answer but 404 is an outage. Taking a good page back would not help.
                found = ["there is no page at its public address (404)"] if status == "404" else []
            stay = [fault for fault in found if stay is None or fault in stay]
        else:
            if not stay:
                raise BuildError(f"it showed no fault in every look of five minutes, and no look without one (last answer {status})", "")
    _finish(out, "live.json", {"url": url, "fingerprint": fingerprint, "faults": stay, "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})


def _task(page: str, entry: Row, task_id: str, title: str, body: str, paths: list[str]) -> str:
    site = load_fleet_repos()["machinery"].github
    return f"""Card: {site}#2805
Delivery: full-send
Task-ID: {task_id}
X-Agent: AGENT/{task_id}
Page: {page}

# {title}

{body}

If a command refuses, stop and give its words. Never write a record by hand. Leave the checks of the repository on.
Make one commit with only the files that the commands wrote and one pull request. It refers to the same tickets as pull request #{entry['pr']} (`Refs #…`). Bring it to main. Publish nothing: a program does that next.

Reply with the number of the pull request, one line.

Owned paths: {', '.join(paths)}. Follow-up cap: 0.
"""


def number_order(page: str, entry: Row, live: Row, row: Row, task_id: str) -> tuple[str, list[str]]:
    """The brief of the small task that records the look at the public page and gives the page its number."""
    commands = [f"{_TOOL}teacher_read record-live {page} " + shlex.join([
        "--url", live["url"], "--checked-at", live["at"], "--fingerprint", live["fingerprint"], "--checked-by", "page-work",
        "--note", "A program compared every word with the approved text and opened the page at 390 and 1280 pixels."])]
    if row["version"] == "0.9":
        commands.append(f"{_TOOL}page_versions --prepare {page} correction {shlex.quote(row['change'])}")
    commands += [f"{_TOOL}page_versions --base-ref origin/main", f"{_TOOL}teacher_read check --no-dist --base-ref origin/main"]
    paths = [CHECKED.format(page), f"site/page-versions/{page}/"]
    return _task(page, entry, task_id, f"Record that {page} is public and checked", f"""{page} is public since pull request #{entry['pr']}, and a program looked at it there. Run these commands from the root of your checkout, exactly as they stand, one after the other:

```sh
{chr(10).join(commands)}
```""", paths), paths


def back_order(page: str, entry: Row, faults: list[str], digest: str | None, proofs: list[str], task_id: str) -> tuple[str, list[str]]:
    """The brief of the small task that takes a faulty page away from the public."""
    how = (f"""Bring its last faultless edition back. Run from the root of your checkout, exactly as it stands:

```sh
{_TOOL}page_versions --switch {page} {digest}
```""" if digest else f"""It was not public before, so there is no earlier edition. Hide it again: set `published` to false in {proof.SWITCH[page.split('/')[0]].format(page.split('/')[1])}, and remove its index under site/page-versions, because only a public page has one. Change nothing else.""")
    paths = [work._TEXTS[page.split("/")[0]].format(page.split("/")[1]) + "/", f"site/page-versions/{page}/", "site/page-versions/blobs/", *proofs]
    return _task(page, entry, task_id, f"Take the faulty edition of {page} away from the public", f"""{page} is public since pull request #{entry['pr']}, and it shows these faults there:

{chr(10).join(f'- {fault}' for fault in faults)}

{how}

Then run:

```sh
{_TOOL}page_versions --base-ref origin/main
{_TOOL}teacher_read check --no-dist --base-ref origin/main
```

Name the faults in the pull request and in one comment on each of its tickets.""", paths), paths


class Publisher(work.Work):
    """The timer's program: everything before the merge from ``page_work``, and what follows after it."""

    def _publishing(self) -> bool:
        """Read each time, so a switch that is turned off holds at once."""
        return work.publishing(self.batch)

    def _next(self, page: str, item: Row, mine: list[Row], entry: Row, runs: list[Row], pool: ThreadPoolExecutor) -> str:
        """A text that is on its way to the public arrives there before work on a newer pull request begins."""
        for old in [run for run in runs if run is not entry and "ready" in run and run["state"] != "stopped"] if self._publishing() else ():
            try:
                work._show(old, self._after(page, item, old, runs, pool))
            except NeedsDecision as exc:
                old["decision"] = True
                self._ask(page, old, str(exc))
                work._show(old, str(exc))
            if "landed" in old and old["state"] in ("waiting", "running"):
                return "The text before this one is still on its way to the public"
        return super()._next(page, item, mine, entry, runs, pool)

    def _after(self, page: str, item: Row, entry: Row, runs: list[Row], pool: ThreadPoolExecutor) -> str:
        """From the merge to the checked public page. Every step looks first at what is already true."""
        if entry["state"] == "done" and (entry["reason"] == work.HIDDEN or entry["reason"].startswith(work.ONLINE)):
            return str(entry["reason"])
        name = runner._public(page)
        if "landed" not in entry:
            pull = self.get(f"pulls/{entry['pr']}")
            if not pull["merged"]:
                return super()._after(page, item, entry, runs, pool)
            if pull["head"]["sha"] != entry.get("ready"):
                raise NeedsDecision("The pull request was merged with another commit than the one that is proven")
            proofs = [file.parent for file in (self.folder / "packets").glob(f"*/proof-{entry['ready']}/proof.json")]
            if not proofs:
                raise NeedsDecision("The pull request was merged before the publication check saw it")
            entry["landed"], entry["public"] = pull["merge_commit_sha"], name in work._json((proofs[0] / "proof.json").read_bytes())["public"]
            if (since := proofs[0] / "proven").exists():
                entry["proven_at"] = since.read_text()
        if not entry["public"]:
            return work.HIDDEN
        if not self._publishing():
            return "It is on main. Publishing is turned off"
        row = self._edition(name, entry["landed"])
        if row["selected"]["version"].startswith("draft of "):
            raise NeedsDecision("A new edition after 1.0 needs its number before it is published, and this program cannot give it yet")
        # From this order on main is meant to change. Before it, another text or a hidden page must not pass for this one.
        ordered = any(a["step"] in (LIVE, work.BACK) for a in entry["attempts"])
        if waiting := self._online(page, entry["landed"], pool, same=not ordered):
            return waiting
        folder = self.folder / "packets" / page.replace("/", "-")
        ready = folder / f"live-{entry['landed']}"
        if not self._made(page, entry, runs, ready, lambda: pool.submit(look, self.root, name, entry["landed"], ready)):
            return "Looking at the public page" if page in self.builds else "Waiting for a page slot"
        live = work._json((ready / "live.json").read_bytes())
        ended = next((a for a in entry["attempts"] if a["step"] in (LIVE, work.BACK) and a["state"] == "done"), None)
        former = [r["sha256"] for r in row["kept"] if r["state"] == "former"]
        if ended is None:
            step = work.BACK if live["faults"] else LIVE
            need = {"step": step, "part": "back" if live["faults"] else "live", "family": "claude", "live": live, "edition": row["selected"],
                    "former": former[-1] if former else None, "proofs": self._proofs(name, entry["landed"]) if live["faults"] else []}
            needs = [] if any(a["state"] == "running" for a in entry["attempts"]) else [need]
            why = self._begin(page, item, {"number": entry["pr"], "head": entry["landed"]}, {}, entry, runs, needs)
            return {LIVE: "Its number is being recorded", work.BACK: "It shows a fault. The earlier edition is being brought back"}[step] if any(
                a["state"] == "running" for a in entry["attempts"]) else why
        if "recorded" not in entry:
            entry["recorded"] = self._recorded(name, live, row["selected"]["sha256"], former[-1] if former else None, self.get("commits/main")["sha"])
        if waiting := self._online(page, entry["recorded"], pool, same=True):
            return waiting
        if live["faults"]:
            raise NeedsDecision(f"It showed a fault online ({'; '.join(live['faults'])[:300]}). Its earlier state is public again")
        if (proven := entry.get("proven_at") or entry.get("ready_at")) is None:
            return f"{work.ONLINE}. When its last step was proven is not known"
        entry["public_after_s"] = int((datetime.fromisoformat(live["at"]) - datetime.fromisoformat(str(proven))).total_seconds())
        return f"{work.ONLINE}, {entry['public_after_s'] // 60} minutes after its last step was proven"

    def _ask(self, page: str, entry: Row, why: str, mine: Sequence[Row] = ()) -> None:
        """A publication holds every page of main, so its fault is one question, whichever page meets it first."""
        if why.startswith("The publication ") and any(
                run["reason"] == why and str(run.get("asked")).endswith(why)
                for other in work.listed(self.batch) if other != page for run in runner.page_runs(self.batch, other)):
            return
        super()._ask(page, entry, why, mine)

    def _edition(self, name: str, commit: str) -> Row:
        edition = proof.contents(self.get, commit)(INDEX.format(name))
        if not isinstance(edition, dict) or not isinstance(edition.get("selected"), dict):
            raise NeedsDecision("Main holds no record of its editions")
        return edition

    def _proofs(self, name: str, commit: str) -> list[str]:
        """The proof files of this page that the site exchanges together with its text."""
        kind, slug = name.split("/")
        steps = proof.contents(self.get, commit)(f"plans/workflow/{work._KINDS[kind]}.json")["steps"]
        named = [path for step in steps for path in (step["proof"].get("path"), *step["proof"].get("paths", [])) if path]
        return sorted({path.format(slug=slug) for path in named if "{slug}" in path and path.startswith(_EXCHANGED)})

    def _recorded(self, name: str, live: Row, looked: str, former: str | None, main: str) -> str:
        """The commit of main that holds what the small task had to bring there."""
        read = proof.contents(self.get, main)
        if live["faults"]:
            if former:
                back = self._edition(name, main)["selected"]["sha256"] == former
            else:
                back = proof.hidden(name, read, strict=True) and read(INDEX.format(name)) is None
            if not back:
                raise NeedsDecision(f"It shows a fault online ({'; '.join(live['faults'])[:300]}), and its earlier state is not on main")
            return main
        record = read(CHECKED.format(name))
        wanted = {"page": name, "url": live["url"], "fingerprint": live["fingerprint"], "checked_at": live["at"]}
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in wanted.items()):
            raise NeedsDecision("The record of the look at the public page is not on main as it was made")
        edition = self._edition(name, main)["selected"]
        if edition["sha256"] != looked or proof.hidden(name, read, strict=True):  # A number changes no word, so the edition stays the same.
            raise NeedsDecision("Main changed this page again after the look, so its number would belong to another text")
        if edition["version"] == "0.9":
            raise NeedsDecision("The page did not get its number")
        return main

    def _shown(self, name: str, commit: str) -> list[Any]:
        """What this commit says about the page: whether it is hidden, its edition and the record of the look."""
        read = proof.contents(self.get, commit)
        return [proof.hidden(name, read, strict=True), (read(INDEX.format(name)) or {}).get("selected"), read(CHECKED.format(name))]

    def _holds(self, commit: str, other: str) -> bool:
        return self.get(f"compare/{commit}...{other}?per_page=1")["status"] in ("ahead", "identical")

    def _tries(self, started: list[Row]) -> list[Row]:
        """Every publication that this program began, for all pages. The last one has no ``end`` while nobody knows what became of it."""
        try:
            tries: list[Row] = work._json(proof.store.read_regular_bytes(self.folder / TRIES))
        except FileNotFoundError:
            return []
        except ValueError:
            tries = []
        if not isinstance(tries, list) or not tries or not all(isinstance(row, dict) and {"head", "at", "before"} <= row.keys() for row in tries):
            raise NeedsDecision("The publication record is damaged, so nobody knows what was tried already")
        if "end" not in (last := tries[-1]):
            known = {row.get("run") for row in tries[:-1]}.union(last["before"])
            run = next((r for r in reversed(started) if r["id"] == last.get("run") or (
                "run" not in last and r["id"] not in known and self._holds(last["head"], r["head_sha"]))), None)
            if run is None and "run" in last:  # A list that is empty for a time says nothing about a run that was seen.
                run = self.get(f"actions/runs/{last['run']}")
            if run:
                last.update(run=run["id"], head=run["head_sha"], **({"end": run["conclusion"]} if run["status"] == "completed" else {}))
            else:
                last.pop("run", None)
            _save_tries(self.folder, tries)
        return tries

    def _online(self, page: str, commit: str, pool: ThreadPoolExecutor, *, same: bool) -> str | None:
        """Nothing when this commit is public. If not, one publication for all pages that are on main by then.

        A later commit holds this one too. With ``same`` it must still say the same about the page.
        """
        name = runner._public(page)
        if (done := self.ended.get(page)) and done[0].name == TRIES and (fault := done[1].exception()):
            del self.ended[page]
            self._fault(page, fault if isinstance(fault, Exception) else RuntimeError())
        starting = any(being.name == TRIES for being, _ in self.builds.values())  # Until it ends, its record belongs to that thread.
        started = _runs(self.get)  # Asked first: what these runs brought is in the answer about the deployment.
        tries = [] if starting else self._tries(started)
        if self._holds(commit, deployed := proof.deployment(self.get)):
            if same and deployed != commit and self._shown(name, deployed) != self._shown(name, commit):
                raise NeedsDecision("Main changed this page again before it was checked, and that is what the public has now")
            return None
        if starting:
            return "Starting the publication" if page in self.builds else "It goes out with the publication that is starting"
        last: Row = tries[-1] if tries else {"end": None}
        if any(run["status"] != "completed" for run in started) or ("end" not in last and "run" in last):
            return "A publication is running"  # It may hold this commit already.
        limit = max(runner.MAX_TRIES, self.allowed)
        if "end" not in last:
            if datetime.now(UTC) - datetime.fromisoformat(last["at"]) < _APPEARS:
                return "A publication was started, and GitHub does not show it yet"
            if limit <= runner.MAX_TRIES:
                raise NeedsDecision("The publication was started, but GitHub shows no run of it. May it start again?")
            last["end"] = "lost"  # The coordinator allowed one more.
        # Refused, failed or without effect, whoever started them: all that already held this commit count together, the newest first.
        own = takewhile(lambda row: self._holds(commit, row["head"]), reversed(tries))
        others = takewhile(lambda run: self._holds(commit, run["head_sha"]), [run for run in started if run["id"] not in {row.get("run") for row in tries}])
        ended = [*islice(own, limit), *({"end": run["conclusion"]} for run in islice(others, limit))]
        if len(ended) >= limit:
            raise NeedsDecision(f"{work._REFUSED['publication']} ({ended[0]['why']})" if ended[0]["end"] == "refused"
                                else f"The publication used up its tries without this page (last: {ended[0]['end']})")
        if page in self.builds or (page not in (busy := runner.working(self.batch) | self.builds.keys()) and len(busy) >= runner.MAX_PAGES):
            return "Waiting for a page slot"
        tries.append({"head": self.get("commits/main")["sha"], "at": datetime.now(UTC).isoformat(), "before": [run["id"] for run in started]})
        _save_tries(self.folder, tries)
        self.builds[page] = self.folder / TRIES, pool.submit(put_online, self.root, self.batch, self.folder, tries)
        return "Starting the publication"

    def _order(self, page: str, item: Row, pull: Row, packet: Row, need: Row, task_id: str) -> list[str]:
        if need["step"] not in (LIVE, work.BACK):
            return super()._order(page, item, pull, packet, need, task_id)
        name, entry = runner._public(page), {"pr": pull["number"]}
        text, paths = (number_order(name, entry, need["live"], need["edition"], task_id) if need["step"] == LIVE
                       else back_order(name, entry, need["live"]["faults"], need["former"], need["proofs"], task_id))
        args = [str(project_interpreter()), "-I", str(self.batch / "cto/start-task.py"), "--task", task_id, "--repo", "public",
                "--family", need["family"], "--effort", "medium", "--main-data"]  # The proof of the publication lies on this server only.
        for path in paths:
            args += ["--path", path]
        return self._brief(item, task_id, text, args, ["--page", name])
