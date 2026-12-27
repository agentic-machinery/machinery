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
from datetime import UTC, datetime
from functools import partial
from itertools import takewhile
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
_APPEARS = 12  # not-a-parameter: GitHub lists a started run within seconds
_ASK_S = 5.0  # not-a-parameter: the time between two of these questions
_SOUNDS = re.compile(rb"<(audio|video)\b|(?<![\w.-])/audio/|github\.io/audio/")  # Our own ones. A link to a recording elsewhere is only a link.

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
    rows: list[Row] = get(f"actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch=main&per_page={runner.MAX_TRIES}")["workflow_runs"]
    return rows


def put_online(get: Callable[[str], Any], root: Path, cwd: Path, out: Path) -> None:
    """Start one publication of main through the project's publisher, which refuses it while any page on main lacks a step."""
    before = [run["id"] for run in _runs(get)]
    # The publisher does not know the numbers. A draft of any page would go out with this one.
    git = sanitized_git_env()
    work._run(["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", "refs/heads/main"], root, git)
    main = get("commits/main")["sha"]
    rows = work._run(["git", "ls-tree", "-r", "--name-only", main, "--", "site/page-versions"], root, git).splitlines()
    drafts = [path.split("/")[-2] for path in rows if path.endswith("/index.json") and str(
        work._json(work._run(["git", "show", f"{main}:{path}"], root, git))["selected"]["version"]).startswith("draft of ")]
    if drafts:
        raise BuildError(f"a new edition of {', '.join(drafts)} on main has no number yet", "")
    if not work.publishing(cwd):
        raise BuildError("publishing was turned off", "")
    done = run_command([str(project_interpreter()), "-I", "-m", "lu_machinery.publish", "workflow-run", "--repo", proof.SITE,
                        "--workflow", WORKFLOW, "--ref", "main"], cwd=cwd, timeout_s=work._BUILD_S)
    if done.returncode:
        said = (done.stderr or done.stdout).strip()
        raise BuildError((said.splitlines() or ["the publisher gave no reason"])[-1][:200], said)
    for _ in range(_APPEARS):
        if (now := _runs(get)) and now[0]["id"] not in before:
            return _finish(out, "run.json", {"id": now[0]["id"]})
        time.sleep(_ASK_S)  # GitHub sends no event to wait for.  # nosemgrep: python.lang.best-practice.arbitrary-sleep
    raise BuildError("the started publication does not appear on GitHub", "")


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
    tool = ".venv/bin/python -m scripts.review."
    commands = [f"{tool}teacher_read record-live {page} " + shlex.join([
        "--url", live["url"], "--checked-at", live["at"], "--fingerprint", live["fingerprint"], "--checked-by", "page-work",
        "--note", "A program compared every word with the approved text and opened the page at 390 and 1280 pixels."])]
    if row["version"] == "0.9":
        commands.append(f"{tool}page_versions --prepare {page} correction {shlex.quote(row['change'])}")
    commands += [f"{tool}page_versions --base-ref origin/main", f"{tool}teacher_read check --no-dist --base-ref origin/main"]
    paths = [CHECKED.format(page), f"site/page-versions/{page}/"]
    return _task(page, entry, task_id, f"Record that {page} is public and checked", f"""{page} is public since pull request #{entry['pr']}, and a program looked at it there. Run these commands from the root of your checkout, exactly as they stand, one after the other:

```sh
{chr(10).join(commands)}
```""", paths), paths


def back_order(page: str, entry: Row, faults: list[str], digest: str | None, proofs: list[str], task_id: str) -> tuple[str, list[str]]:
    """The brief of the small task that takes a faulty page away from the public."""
    tool = ".venv/bin/python -m scripts.review."
    how = (f"""Bring its last faultless edition back. Run from the root of your checkout, exactly as it stands:

```sh
{tool}page_versions --switch {page} {digest}
```""" if digest else f"""It was not public before, so there is no earlier edition. Hide it again: set `published` to false in {proof.SWITCH[page.split('/')[0]].format(page.split('/')[1])}, and remove its index under site/page-versions, because only a public page has one. Change nothing else.""")
    paths = [work._TEXTS[page.split("/")[0]].format(page.split("/")[1]) + "/", f"site/page-versions/{page}/", "site/page-versions/blobs/", *proofs]
    return _task(page, entry, task_id, f"Take the faulty edition of {page} away from the public", f"""{page} is public since pull request #{entry['pr']}, and it shows these faults there:

{chr(10).join(f'- {fault}' for fault in faults)}

{how}

Then run `{tool}page_versions --base-ref origin/main` and `{tool}teacher_read check --no-dist --base-ref origin/main`. Name the faults in the pull request and in one comment on each of its tickets.""", paths), paths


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
        if waiting := self._online(page, entry, entry["landed"], runs, pool):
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
            entry["recorded"] = self._recorded(name, live, former[-1] if former else None, self.get("commits/main")["sha"])
        if waiting := self._online(page, entry, entry["recorded"], runs, pool):
            return waiting
        if live["faults"]:
            raise NeedsDecision(f"It showed a fault online ({'; '.join(live['faults'])[:300]}). Its earlier state is public again")
        seconds = datetime.fromisoformat(live["at"]) - datetime.fromisoformat(str(entry.get("proven_at", entry["ready_at"])))
        entry["public_after_s"] = int(seconds.total_seconds())
        return f"{work.ONLINE}, {entry['public_after_s'] // 60} minutes after its last step was proven"

    def _ask(self, page: str, entry: Row, why: str, mine: Sequence[Row] = ()) -> None:
        """A publication holds every page of main, so its fault is one question, whichever page meets it first."""
        if why.startswith("The publication ") and any(
                run["reason"] == why and str(run.get("asked")).endswith(why)
                for other in work.listed(self.batch) if other != page for run in runner.page_runs(self.batch, other)):
            return
        super()._ask(page, entry, why, mine)

    def _refused(self, page: str) -> str | None:
        """The refusal that already used up the two tries, for another page that waits for the same publication."""
        return next((run["reason"] for other in work.listed(self.batch) if other != page for run in runner.page_runs(self.batch, other)
                     if run["state"] == "stopped" and run["reason"].startswith(work._REFUSED["publication"])), None)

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

    def _recorded(self, name: str, live: Row, former: str | None, main: str) -> str:
        """The commit of main that holds what the small task had to bring there."""
        read = proof.contents(self.get, main)
        if live["faults"]:
            back = self._edition(name, main)["selected"]["sha256"] == former if former else proof.hidden(name, read) and read(INDEX.format(name)) is None
            if not back:
                raise NeedsDecision(f"It shows a fault online ({'; '.join(live['faults'])[:300]}), and its earlier state is not on main")
            return main
        record = read(CHECKED.format(name))
        wanted = {"page": name, "url": live["url"], "fingerprint": live["fingerprint"], "checked_at": live["at"]}
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in wanted.items()):
            raise NeedsDecision("The record of the look at the public page is not on main as it was made")
        if self._edition(name, main)["selected"]["version"] == "0.9":
            raise NeedsDecision("The page did not get its number")
        return main

    def _online(self, page: str, entry: Row, commit: str, runs: list[Row], pool: ThreadPoolExecutor) -> str | None:
        """Nothing when this commit is public. If not, one publication for all pages that are on main by then."""
        def holds(other: str) -> bool:
            return self.get(f"compare/{commit}...{other}?per_page=1")["status"] in ("ahead", "identical")

        started = _runs(self.get)  # Asked first: what these runs brought is in the answer of the next line.
        if holds(proof.deployment(self.get)):
            return None
        if any(run["status"] != "completed" for run in started):
            return "A publication is running"  # It may hold this commit already.
        if any(ready.name.startswith("publication-") for other, (ready, _) in self.builds.items() if other != page):
            return "It goes out with the publication that is starting"
        ended = list(takewhile(lambda run: holds(run["head_sha"]), started))  # Without effect, whoever started them.
        if len(ended) >= runner.MAX_TRIES:
            raise NeedsDecision(f"The publication ended twice without this page ({ended[0]['conclusion']})")
        if why := self._refused(page):
            raise NeedsDecision(why)
        ready = self.folder / "packets" / page.replace("/", "-") / f"publication-{commit}-{ended[0]['id'] if ended else 'first'}"
        if not self._made(page, entry, runs, ready, partial(pool.submit, put_online, self.get, self.root, self.batch, ready)):
            return "Starting the publication" if page in self.builds else "Waiting for a page slot"
        return "The publication is running"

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
