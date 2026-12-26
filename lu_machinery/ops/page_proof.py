"""Prove the readings behind one publication from page history, dispatcher files and GitHub."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from lu_machinery.api import page_history, page_life
from lu_machinery.api.page_life import _sha256_bytes as digest
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import product_root
from lu_machinery.orchestration import integration_sweep
from lu_machinery.orchestration import task_record_store as store
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from lu_machinery.review import closeout_cli
from lu_machinery.review.model_catalog import canonical_model_id
from lu_machinery.review.second_seat import concrete_family
from lu_machinery.state_paths import batch_state_dir
from lu_machinery.telemetry import emit

SITE = load_fleet_repos()["public"].github
UNKNOWN = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, LookupError, TypeError, AttributeError)
RECORD = "plans/teacher-reads/{kind}/{slug}.json"
# Lives and lessons with a "published" switch. The lesson site builds nothing from one that says false.
SWITCH = {"bio": "site/src/data/bio/entries/{}/entry.json", "hist": "site/src/data/history/lessons/{}/lesson.json"}
HIDDEN = "hidden, not checked"
TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
SHA = re.compile(r"[a-f0-9]{40}")


@dataclass
class Step:
    page: str
    step: str
    code: int
    reason: str
    run: dict[str, Any] | None = None

    def __str__(self):
        if self.step == HIDDEN:
            return f"{self.page}  {HIDDEN}"
        return f"{self.page}  {self.step}  {('proved', 'missing', 'unknown')[self.code]}  {self.reason}"


def mentions(text, token):
    return re.search(rf"(?<![\w/-]){re.escape(token)}(?![\w/-])", text) is not None


class Runs:
    """History supplies candidates, never a verdict. Read only the matching run's prompt and final answer."""

    def __init__(self, state, page):
        self.root = state / "tasks"
        self.page, self.history = page, page_history.read(state, page)
        self.used = set()
        self.names = {self.root: os.listdir(self.root)}
        archive = self.root / store.ARCHIVE_DIR_NAME
        with suppress(FileNotFoundError):
            self.names[archive] = os.listdir(archive)

    @cached_property
    def results(self):
        sizes = {}
        for root, names in self.names.items():
            for file in names:
                if file.endswith(".result"):
                    path = root / file
                    sizes.setdefault(path.lstat().st_size, []).append(path)
        return sizes

    def candidates(self, name, answer):
        # A supplied name is binding, even if a different task has an identical answer.
        if name is not None:
            if isinstance(name, str) and TASK.fullmatch(name) and ".." not in name:
                yield store.task_record_path(self.root, name)
                for root, names in self.names.items():
                    for file in store.candidate_task_record_names(name, names):
                        yield root / file
            return
        hashes = {digest(answer), digest(answer + b"\n")}
        for row in self.history["tasks"]:
            if row.get("result_sha256") in hashes and row.get("task_id"):
                yield from self.candidates(row["task_id"], answer)
        # Older unlabelled readings predate the page index. Filter by byte count before hashing.
        for size in (len(answer), len(answer) + 1):
            for path in self.results.get(size, []):
                if digest(store.read_regular_bytes(path)) in hashes:
                    yield path.with_suffix(".json")

    def find(self, step, name, *, model=None, fp=None, answer=None, nonce=None, at=None, sound=None):
        reason = "no matching run"
        for path in self.candidates(name, answer):
            try:
                run = store.read_task_record(path)
            except FileNotFoundError:
                continue
            if not run or (name is not None and run.get("task_id") != name):
                continue
            key = run["task_id"], run.get("run_nonce")
            if (key in self.used and not sound) or not key[1] or (nonce and nonce != key[1]):
                continue
            start = page_life._parse_utc_ts(run.get("running_at") or run.get("started_at"))
            end = page_life._parse_utc_ts(run.get("finished_at"))
            if run.get("status") != "done" or not start or not end or start > end:
                reason = "run did not finish successfully"
                continue
            if run.get("page") not in (None, self.page) or run.get("repo") != "public":
                reason = "different page or repository"
                continue
            actual = run.get("resolved_model") or run.get("model")
            if not canonical_model_id(actual) or (model is not None and canonical_model_id(actual) != canonical_model_id(model)):
                reason = "model differs"
                continue
            if at and not start.replace(microsecond=0) <= at <= end:
                reason = "outside run time"
                continue
            if fp is not None:
                prompt = store.read_regular_bytes(self.root / path.with_suffix(".prompt").name)
                if digest(prompt) != run.get("prompt_sha256") or not mentions(prompt.decode(), fp):
                    reason = "page fingerprint absent from input"
                    continue
            result = store.read_regular_bytes(path.with_suffix(".result"))
            if digest(result) != run.get("result_sha256"):
                reason = "result hash differs"
                continue
            if sound and f"Sound run: {nonce} {sound}" not in result.decode().splitlines():
                reason = "run did not confirm these measurements"
                continue
            if answer is not None and result not in (answer, answer + b"\n"):
                reason = "answer differs"
                continue
            self.used.add(key)
            return Step(self.page, step, 0, key[0] if emit.record_visibility(run) == emit.PUBLIC else "private run", run)
        return Step(self.page, step, 1, reason)


def readings(page, rec, runs, required):
    response = rec.get("response")
    if not response or digest(response.encode()) != rec.get("response_sha256"):
        yield Step(page, "teacher_read", 1, "answer hash differs")
        return
    lines = [line for line in response.split("\n") if line.strip()]
    answers = [json_depth.loads(line, max_depth=page_life._MAX_JSON_DEPTH) for line in lines]
    fp = rec["fingerprint"]
    before = rec.get("before_fingerprint", fp)
    if not canonical_model_id(rec.get("model")) or any(
        not re.fullmatch("[a-f0-9]{64}", rec.get(k, "")) or any(a.get(k) != rec[k] for a in answers)
        for k in ("plan_sha256", "tutor_sha256")
    ):
        yield Step(page, "teacher_read", 1, "model, plan or tutor differs")
        return
    if not answers or answers[0].get("fingerprint") != before or answers[-1].get("fingerprint") != fp:
        yield Step(page, "teacher_read", 1, "wrong page version")
        return
    names = rec.get("task", [None] * len(lines))
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or len(names) != len(lines) or ("task" in rec and not all(names)):
        yield Step(page, "teacher_read", 1, "expected one task per answer")
        return
    previous, proved, points = None, [], []
    for line, answer, name in zip(lines, answers, names, strict=True):
        version = answer["fingerprint"]
        step = "teacher_read" if not proved or version == before != fp else "teacher_reread"
        if not version:
            yield Step(page, step, 1, "missing fingerprint")
            return
        points.extend((version, point) for point in answer["must"])
        row = runs.find(step, name, model=rec["model"], fp=version, answer=line.encode())
        if row.run:
            ended = page_life._parse_utc_ts(row.run["finished_at"])
            if previous and version != previous[0] and ended <= previous[1]:
                row = Step(page, step, 1, "reading out of order")
            previous = version, ended
        proved.append(row)
        yield row
    if len(lines) < 2 and ("teacher_reread" in required or before != fp):
        yield Step(page, "teacher_reread", 1, "no second answer")
    settled = rec.get("must", [])
    if any(row.code for row in proved):
        yield Step(page, "teacher_repairs", 1, "unproved readings")
    elif len(points) != len(settled) or rec.get("must_count") != len(points) or any(
        item.get("status") not in ("repaired", "declined") or not item.get("proof", "").strip()
        or (item["status"] == "repaired" and version == fp)
        or any(point[k] != item[k] for k in ("place", "issue"))
        for (version, point), item in zip(points, settled, strict=True)
    ):
        yield Step(page, "teacher_repairs", 1, "unsettled findings")
    else:
        yield Step(page, "teacher_repairs", 0, f"{len(points)} settled, {proved[0].reason} to {proved[-1].reason}")


def review(page, step, rec, runs, get):
    link = rec.get("verdicts", {}).get(step, "")
    match = re.fullmatch(rf"https://github.com/{re.escape(SITE)}/(pull|issues)/(\d+)#(issuecomment-|discussion_r)(\d+)", link)
    if not match or list(rec["verdicts"].values()).count(link) != 1:
        return Step(page, step, 1, "distinct verdict link")
    kind = "issues" if match[3] == "issuecomment-" else "pulls"
    comment = get(f"{kind}/comments/{match[4]}")
    if not comment or comment.get("html_url") != link:
        return Step(page, step, 1, "GitHub comment")
    body = comment["body"].replace("\r\n", "\n")
    stamp = page_life._parse_utc_ts(comment["created_at"])
    fps = [rec["fingerprint"]]
    if step == "ukrainian_check" and rec.get("before_fingerprint"):
        fps.append(rec["before_fingerprint"])
    fp = next((f for f in fps if mentions(body, f)), None)
    if (not fp or not all(mentions(body, t) for t in (page, step))
            or not stamp or stamp != page_life._parse_utc_ts(rec.get("step_timestamps", {}).get(step))
            or re.findall(r"(?im)^VERDICT:[ \t]*(\S+)[ \t]*$", body) != ["APPROVED"]):
        return Step(page, step, 1, "verdict does not approve this version at this time")
    sound = rec.get("sound_check_run")
    if step == "final_read" and sound and f"Sound run: {sound['run_id']} {rec['sound_sha256']}" not in body.splitlines():
        return Step(page, step, 1, "sound run unconfirmed")
    reviewer = rec.get("reviewer")
    authors = re.findall(r"(?im)^Authored by:?[ \t]+(\S+)", body)
    if any(canonical_model_id(author) != canonical_model_id(reviewer) for author in authors):
        return Step(page, step, 1, "comment names a different reviewer")
    if not all(rec.get(k) for k in ("writer", "editor", "reviewer")) or concrete_family(reviewer, what="reviewer") in {
        concrete_family(rec[k], what=k) for k in ("writer", "editor")
    }:
        return Step(page, step, 1, "independent reviewer")
    row = runs.find(step, None, model=reviewer, fp=fp, answer=body.rstrip("\n").encode())
    if row.run and stamp < page_life._parse_utc_ts(row.run.get("running_at") or row.run["started_at"]).replace(microsecond=0):
        return Step(page, step, 1, "comment predates reviewer")
    return row


def sound_check(page, rec, runs, receipt):
    meta = (receipt or {}).get("sound_check_run", {})
    run = rec.get("sound_check_run", {})
    section = (receipt or {}).get("sound")
    raw = json.dumps(section, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    at = page_life._parse_utc_ts(meta.get("recorded_at"))
    if (not section or not at or not run.get("run_id") or not run.get("runner")
            or any(meta.get(k) != run[k] for k in ("run_id", "runner"))
            or meta.get("sound_sha256") != rec.get("sound_sha256")
            or page_life._normalize_digest(rec.get("sound_sha256")) != digest(raw)):
        return Step(page, "sound", 1, "sound receipt does not match")
    return runs.find("sound", run["runner"], nonce=run["run_id"], at=at, sound=rec["sound_sha256"])


def head_review(page, runs, get, path, pr, target_sha):
    step = "ukrainian_review"
    if pr is None:
        ok, commits, _ = page_life.collect_git_file_index(product_root(), [path])
        if not ok:
            raise OSError
        sha = commits[path]["sha"]
        pull = next((p for p in get(f"commits/{sha}/pulls") if p["merge_commit_sha"] == sha), None)
        if not pull:
            return [Step(page, step, 1, "no matching publication PR")]
        paths = local_changes(sha, target_sha)
        if path in paths or page in changed_paths(paths):
            return [Step(page, step, 1, "changed since review")]
        pr = pull["number"], pull["head"]["sha"]
    number, head = pr
    comments, login = closeout_cli.load_pull_request_comments(Path.cwd(), SITE, number)
    approval = integration_sweep.contributing_ukrainian_chunks(comments, head, login)
    if reason := approval["refused"]:
        return [Step(page, step, 2 if reason in integration_sweep.UNKNOWN_REASONS else 1, "no final approval")]
    rows = []
    for seat in approval["seats"]:
        for chunk in seat["chunks"]:
            row = runs.find(step, chunk["task"], model=chunk["model"])
            if row.run and (row.run.get("worktree_base_sha") != head or
                            page_life._parse_utc_ts(row.run["started_at"]) != page_life._parse_utc_ts(chunk["started"])):
                row = Step(page, step, 1, "wrong reviewed head")
            rows.append(row)
    return rows or [Step(page, step, 1, "no review run")]


def prove(page, read, get, pr=None, target_sha=None):
    step = "teacher_read"
    try:
        kind, slug = page.split("/")
        alias = {"bio": "life", "hist": "history"}.get(kind, kind)
        workflow = read(f"{page_life.WORKFLOW_DIR_REL}/{alias}.json")
        if not workflow and kind not in {"bio", "hist", "a2"}:
            yield Step(page, "workflow", 1, "no plan")
            return
        required = {s["id"]: s["proof"] for s in (workflow or {}).get("steps", []) if s["required_for_publish"]}
        if kind in {"bio", "hist"}:
            required.setdefault("final_read", {})
        if kind == "a1" and slug == "index":
            required = {}
        elif kind == "a1" and {"teacher_read", "teacher_repairs", "teacher_reread", "sound",
                               "ukrainian_check", "final_read"} - required.keys():
            yield Step(page, "workflow", 1, "incomplete plan")
            return

        def path(sid, default):
            return page_life._expand_template(required.get(sid, {}).get("path", default), kind=kind, slug=slug)

        rec = read(path(step, RECORD))
        if not rec or rec.get("page") != page or not re.fullmatch(
            r"sha256-(?:v2-)?b64:[\w-]{43}|[a-f0-9]{64}", rec.get("fingerprint", ""), re.ASCII
        ):
            yield Step(page, step, 1, "page record or fingerprint")
            return
        runs = Runs(batch_state_dir(), page)
        yield from readings(page, rec, runs, required)
        for step in ("ukrainian_check", "final_read"):
            if step in required or step in rec.get("verdicts", {}):
                yield review(page, step, rec, runs, get)
        if "sound" in required or "sound_check_run" in rec:
            step = "sound"
            yield sound_check(page, rec, runs, read(path(step, "plans/a1-course/lessons/{slug}/receipt.json")))
        step = "ukrainian_review"
        yield from head_review(page, runs, get, path("teacher_read", RECORD), pr, target_sha)
    except UNKNOWN:
        yield Step(page, step, 2, "cannot read evidence")


def changed(files):
    return changed_paths(f["filename"] for f in files if f["status"] != "removed")


def changed_paths(paths):
    pages = set()
    for path in paths:
        for pattern, replacement in (
            (r"site/src/data/a1/lessons/([^/]+)/.+", r"a1/\1"),
            (r"site/src/pages/a1/index\.astro", "a1/index"),
            (r"site/public/audio/a1/(lesson-\d+)/.+", r"a1/\1"),
            (r"site/src/data/bio/entries/([^/]+)/.+", r"bio/\1"),
            (r"site/src/data/history/lessons/([^/]+)/.+", r"hist/\1"),
            (r"site/src/content/docs/([^/]+/[^/]+)\.mdx?", r"\1"),
        ):
            if match := re.fullmatch(pattern, path):
                page = match.expand(replacement)
                if not page_life.parse_page_ref(page):
                    raise ValueError
                pages.add(page)
    return sorted(pages)


def github(reader, cwd, env):
    from lu_machinery.publish.github import is_not_found_result

    def get(endpoint):
        result = reader(["gh", "api", "--method", "GET", f"repos/{SITE}/{endpoint}"],
                        cwd=cwd, env=env, text=True, capture_output=True, check=False, timeout=page_life._GIT_TIMEOUT_S)
        if result.returncode:
            if is_not_found_result(result):
                return None
            raise OSError
        return json_depth.loads(result.stdout, max_depth=page_life._MAX_JSON_DEPTH)

    return get


def hidden(page, read):
    """Only a readable false hides a page. Anything else counts as public."""
    kind, slug = page.split("/")
    try:
        # A course page at the same address stays readable, whatever the switch says.
        return kind in SWITCH and read(SWITCH[kind].format(slug))["published"] is False and all(
            read(f"site/src/content/docs/{page}{suffix}") is None for suffix in (".md", ".mdx"))
    except UNKNOWN:
        return False


def target(get, head, pages, pr=None):
    if not SHA.fullmatch(head):
        raise ValueError

    def read(path):
        data = get(f"contents/{path}?ref={head}")
        if data is None:
            return None
        return json_depth.loads(base64.b64decode(data["content"]), max_depth=page_life._MAX_JSON_DEPTH)

    for page in pages:
        if hidden(page, read):
            yield Step(page, HIDDEN, 0, "")
        else:
            yield from prove(page, read, get, pr, head)


def comparison(get, base, head):
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError
    diff = get(f"compare/{base}...{head}?per_page=1")
    if diff["status"] not in ("ahead", "identical") or not isinstance(diff["files"], list):
        raise ValueError
    # GitHub truncates the file list at 300.
    return changed_paths(local_changes(base, head)) if len(diff["files"]) >= 300 else changed(diff["files"])


def local_changes(base, head):
    return subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-only", "--diff-filter=d", "-z", base, *([head] if head else []), "--"],
        cwd=product_root(), timeout=page_life._GIT_TIMEOUT_S, stderr=subprocess.DEVNULL,
    ).decode().split("\0")


def deployment(get):
    for dep in get("deployments?environment=github-pages&per_page=100"):
        statuses = get(f"deployments/{int(dep['id'])}/statuses?per_page=100")
        if any(s["state"] == "success" for s in statuses):
            return dep["sha"]
    raise ValueError


def publication(reader, cwd, env):
    """Only the publisher records proved steps. No diagnostic command writes history."""
    get = github(reader, cwd, env)
    refusals = []
    try:
        head = get("commits/main")["sha"]
        for page in comparison(get, deployment(get), head):
            rows = list(target(get, head, [page]))
            if failed := next((row for row in rows if row.code), None):
                refusals.append(str(failed))
                continue
            if rows[0].step == HIDDEN:
                print(rows[0], file=sys.stderr)
                continue
            tasks = []
            for row in rows:
                if row.run:
                    task = page_history.task_row(row.run, match_kind="page_proof", private=row.reason == "private run")
                    task["publication_proof"] = {"step": row.step, "head": head}
                    tasks.append(task)
            page_history.add(batch_state_dir(), page, {"tasks": tasks})
        if head != get("commits/main")["sha"]:
            refusals.append("Page proof unknown because main moved")
    except UNKNOWN:
        refusals.append("Page proof unknown because the publication difference or history is unreadable")
    return "\n".join(refusals) or None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check page readings against finished runs and GitHub.\nUse before publication. This does not deploy.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -I -m lu_machinery.ops.page_proof --page a1/lesson-05
  .venv/bin/python -I -m lu_machinery.ops.page_proof --pr 14695
Outputs: step table only. No writes. --pr lists a life or history lesson with "published": false as
"hidden, not checked". --page always checks the record.
Exit codes: 0 proved or hidden, 1 missing, 2 unknown or invalid arguments.
Related: docs/runbooks/publish-lesson-site.md, #3701""")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--page", help="Page in the product checkout, e.g. a1/lesson-05")
    group.add_argument("--pr", type=int, help="Lesson site pull request number, e.g. 14695")
    args = parser.parse_args(argv)
    from lu_machinery.publish.github import merge_readiness_runner

    get = github(merge_readiness_runner(), Path.cwd(), os.environ.copy())
    try:
        if args.page is not None:
            if not page_life.parse_page_ref(args.page) or args.page != args.page.strip():
                parser.error("expected kind/slug")

            def read(path):
                try:
                    return json_depth.loads(store.read_regular_bytes(product_root() / path), max_depth=page_life._MAX_JSON_DEPTH)
                except FileNotFoundError:
                    return None

            rows = list(prove(args.page, read, get))
        else:
            pr = get(f"pulls/{args.pr}")
            head = pr["head"]["sha"]
            files = []
            for n in range(1, (pr["changed_files"] + 99) // 100 + 1):
                files.extend(get(f"pulls/{args.pr}/files?per_page=100&page={n}"))
            if len(files) != pr["changed_files"] or head != get(f"pulls/{args.pr}")["head"]["sha"]:
                raise ValueError
            rows = list(target(get, head, changed(files), (args.pr, head)))
        for row in rows:
            print(row)
        return max((row.code for row in rows), default=0)
    except UNKNOWN:
        print("Page proof unknown, cannot read the pull request or evidence")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
