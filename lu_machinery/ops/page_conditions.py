"""Read-only lesson-site checks just before enqueue, including queue recovery."""

from __future__ import annotations

import json
import sys
from pathlib import Path, PurePosixPath

from lu_machinery.common import github_client, json_depth
from lu_machinery.common.repo_root import product_root, project_interpreter
from lu_machinery.guardrails.worktree_containment import resolve_main_root_without_git
from lu_machinery.ops import page_proof as proof


def _site_faults(teacher, pr, records):
    """Supply check-conditions with the reviewed blobs, never checkout files or code from the PR."""
    class HeadPath(PurePosixPath):
        def is_file(self):
            return self.as_posix() in records

        def read_text(self, encoding):
            return records[self.as_posix()]

    faults = teacher.check_open_conditions(pr_data=pr)
    faults.extend(teacher.check_linked_tickets(pr, root=HeadPath()))
    return faults


def teacher_conditions(pr, records):
    from lu_machinery.orchestration.merge_queue_keeper import READ_SECONDS

    # The site's environment provides teacher_read's HTML dependencies. Its fetch_ticket
    # reads all comment pages via gh. No PR code, files, or command arguments are installed.
    root = resolve_main_root_without_git(product_root())
    result = github_client.run(
        [str(project_interpreter(root, env={})), "-I", "-B", __file__],
        input=json.dumps([pr, records]), cwd=root, text=True, capture_output=True, timeout=READ_SECONDS, check=False,
    )
    if result.returncode:
        raise OSError
    faults = json_depth.loads(result.stdout, max_depth=proof.page_life._MAX_JSON_DEPTH)
    if not isinstance(faults, list) or not all(isinstance(item, str) and item for item in faults):
        raise ValueError
    return faults


def _connection(reader, cwd, env, number, head, key, fields):
    """Read every review or thread, rejecting partial data and page shifts."""
    owner, name = proof.SITE.split("/")
    query = (
        "query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){"
        "pullRequest(number:$number){headRefOid " + key + "(first:100,after:$cursor){totalCount "
        "pageInfo{hasNextPage endCursor} nodes{id " + fields + "}}}}}"
    )
    variables = dict(owner=owner, name=name, number=number, cursor=None)
    rows, seen = [], set()
    total = None
    while True:
        result = reader(
            ["gh", "api", "--method", "POST", "graphql", "--input", "-"],
            input=json.dumps(dict(query=query, variables=variables)), cwd=cwd, env=env,
            text=True, capture_output=True, timeout=proof.page_life._GIT_TIMEOUT_S, check=False,
        )
        if result.returncode:
            raise OSError
        pull = github_client.parse_graphql_envelope(result.stdout)["data"]["repository"]["pullRequest"]
        data = pull[key]
        if total is None:
            total = data["totalCount"]
        if (pull["headRefOid"] != head or type(total) is not int or data["totalCount"] != total
                or not isinstance(data["nodes"], list)):
            raise ValueError
        for row in data["nodes"]:
            if not isinstance(row["id"], str) or not row["id"] or row["id"] in seen:
                raise ValueError
            seen.add(row["id"])
            rows.append(row)
        info = data["pageInfo"]
        if info["hasNextPage"] is False:
            if len(rows) != total:
                raise ValueError
            return rows
        cursor = info["endCursor"]
        if (info["hasNextPage"] is not True or not isinstance(cursor, str) or not cursor
                or not data["nodes"] or len(rows) >= total):
            raise ValueError
        variables["cursor"] = cursor


def _conditions(reader, cwd, env, pr, pages, read, comments, files):
    number, head = pr["number"], pr["head"]["sha"]
    paths = sorted(path for group in pages.values() for path in group)
    reviews = _connection(reader, cwd, env, number, head, "reviews", "state author{login}")
    threads = _connection(reader, cwd, env, number, head, "reviewThreads", "isResolved path")
    if (not isinstance(pr["title"], str) or not isinstance(pr["body"], str | None)
            or type(pr["comments"]) is not int or pr["comments"] != len(comments)
            or len({c["id"] for c in comments}) != len(comments)
            or any(not isinstance(c["body"], str) for c in comments)
            or any(not r["state"] or not isinstance(r["state"], str) or not isinstance(r["author"]["login"], str)
                   for r in reviews)
            or any(type(t["isResolved"]) is not bool for t in threads)):
        raise ValueError
    data = dict(number=number, title=pr["title"], body=pr["body"] or "", headRefOid=head,
                comments=comments, reviews=reviews, reviewThreads=threads, files=[{"path": p} for p in paths])
    # An exact switch can remove the reading. Keep its path for ticket checks, but
    # never treat a missing response for a surviving record as a deletion.
    removed = {f["filename"] for f in files if f["status"] == "removed"}
    removed.update(f.get("previous_filename") for f in files if f["status"] == "renamed")
    records = {}
    for page, changed in pages.items():
        kind, slug = page.split("/")
        path = proof.RECORD.format(kind=kind, slug=slug)
        if path in changed:
            raw = read.raw(path)
            if raw is None and path in removed:
                continue
            records[path] = raw.decode()
    return teacher_conditions(data, records)


def check(number, head, evidence, reader, cwd, env):
    """A single head/count read beyond the normal review reads for an unrelated PR."""
    label = f"PR #{number}"
    step = "changed files"
    failures = []
    try:
        files, comments, login = evidence
        get = proof.github(reader, cwd, env)
        pr = get(f"pulls/{number}")
        if (pr["number"] != number or pr["head"]["sha"] != head or type(pr["changed_files"]) is not int
                or any(not isinstance(f["status"], str) or not f["status"] for f in files)
                or pr["changed_files"] != len(files) or len({f["filename"] for f in files}) != len(files)):
            raise ValueError
        pages = {page: paths for page, paths in proof.pr_paths(files, include_notes=True).items()
                 if page.split("/")[0] in proof.NEW_WORKFLOWS}
        if not pages:
            return None
        targets, metadata, retired = proof.pr_targets(files, get, head)
        for page in retired:
            pages.pop(page, None)
        label = ", ".join(sorted(pages))
        step = "page proof"
        read = proof.contents(get, head)
        for page in sorted(pages):
            if proof.hidden(page, read, strict=True):
                print(proof.Step(page, proof.HIDDEN, 0, ""), file=sys.stderr)
                del pages[page]
        for row in proof.target(get, head, sorted(pages.keys() & targets), (number, head),
                                metadata=metadata, read=read, review_data=(comments, login)):
            if row.code:
                repair = "restore access and retry" if row.code == 2 else "correct the record or repeat this step"
                failures.append(f"{' '.join(str(row).splitlines())} — {repair}")
        if pages:
            label = ", ".join(sorted(pages))
            step = "teacher conditions"
            for fault in _conditions(reader, cwd, env, pr, pages, read, comments, files):
                action = "unknown — restore access to" if "unreadable" in fault else "resolve"
                failures.append(f"{label}  {step}  {action} {' '.join(fault.split())}")
    except github_client.GitHubRateLimited:
        raise
    except proof.UNKNOWN:
        failures.append(f"{label}  {step}  unknown — refresh evidence for the reviewed head and retry")
    return "\n".join(failures) or None


if __name__ == "__main__":
    from lu_machinery.ops.product_entry import load_configured_module

    teacher = load_configured_module("scripts.review.teacher_read", product_root=Path.cwd())
    print(json.dumps(_site_faults(teacher, *json_depth.load(sys.stdin, max_depth=proof.page_life._MAX_JSON_DEPTH))))
