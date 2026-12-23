"""Give a new high advisory on a watched main branch one issue and one fix task (#3321).

Each tick reads the lock files on main through GitHub and matches them against OSV with ``advisory_match``.
Package names, versions and advisory IDs go only to claude-cto (Fleet Comms) and into the brief of the fix task.
The public issue and the status on waiting pull requests name only the issue and the pull request to wait for
(#1428: public pages carry no security detail). The state file is the record of what already has a task.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from lu_machinery import state_paths
from lu_machinery.ci.audit_dependencies import load_pip_audit_ignores
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher.store import TERMINAL
from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_active_fleet_repo
from lu_machinery.orchestration.task_record_store import read_task_record
from lu_machinery.security import advisory_match, alerts


def settings() -> Mapping[str, Any]:
    """The packaged ``advisory_watch.yaml`` with this host's override."""
    data: Mapping[str, Any] = load_config_data("advisory_watch.yaml")
    return data


OWNER: str = settings()["owner"]
STATUS_CONTEXT = "security-fix"
ISSUE_TITLE = "Security fix for main: wait for its pull request"
WAIT_LINE = "Wait for: the pull request of the fix task. It is not open yet; this line will name it."

_PARSERS: dict[str, Callable[..., list[advisory_match.PackageRecord]]] = {
    "uv.lock": advisory_match.parse_uv_lock,
    "requirements.lock": advisory_match.parse_requirements_lock,
    "package-lock.json": advisory_match.parse_package_lock,
}
_MANIFESTS = {"uv.lock": "pyproject.toml", "package-lock.json": "package.json"}
# Only the files the repositories' own checks read. A file of the same name elsewhere accepts nothing.
_IGNORE_PATHS = (".trivyignore", *(
    f"{prefix}{tool}-audit-ignore.yaml" for prefix in (".", "scripts/config/", "lu_machinery/config/") for tool in ("pip", "npm")
))

Runner = Callable[[Sequence[str], str | None], tuple[int, str]]


class WatchError(RuntimeError):
    """One repository could not be read or written. It is reported and never read as clean."""


def _run(argv: Sequence[str], stdin: str | None) -> tuple[int, str]:
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            list(argv), input=stdin, capture_output=True, text=True, timeout=settings()["command_timeout_s"], check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, type(exc).__name__
    return proc.returncode, (proc.stdout if proc.returncode == 0 else proc.stderr or proc.stdout).strip()


def _module(name: str, *args: str) -> list[str]:
    return [sys.executable, "-I", "-m", f"lu_machinery.{name}", *args]


def _pages(client: Any, endpoint: str) -> list[dict[str, Any]]:
    try:
        pages = github_client._pages(client, endpoint, timeout=settings()["github_timeout_s"], fresh=True, paginate=True)
    except github_client.GitHubRateLimited:
        raise WatchError("github_rate_limited") from None
    if isinstance(pages, github_client.Result):
        raise WatchError(str(pages.error))
    rows: list[dict[str, Any]] = []
    for page in pages:
        if page.stale or not isinstance(page.value, list) or not all(isinstance(row, dict) for row in page.value):
            raise WatchError("github_invalid_payload")
        rows += page.value
    return rows


def _get(client: Any, endpoint: str) -> dict[str, Any]:
    try:
        result = client.request("GET", endpoint, timeout=settings()["github_timeout_s"], fresh=True)
    except github_client.GitHubRateLimited:
        raise WatchError("github_rate_limited") from None
    if result.error or result.stale or not isinstance(result.value, dict):
        raise WatchError(str(result.error or "github_invalid_payload"))
    return result.value


def _trivy_ignores(text: str) -> set[str]:
    """IDs a .trivyignore accepts. As in Trivy, an entry with a past ``exp:`` date accepts nothing."""
    today = datetime.now(UTC).date().isoformat()
    accepted: set[str] = set()
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words and all(word.removeprefix("exp:") >= today for word in words[1:] if word.startswith("exp:")):
            accepted.add(words[0].upper())
    return accepted


def scan_main(client: Any, slug: str, key: str, fetcher: advisory_match.HttpFetcher | None = None) -> dict[str, dict[str, Any]]:
    """High and critical findings in the lock files on main, without the ones the repository accepts."""
    tree = _get(client, f"repos/{slug}/git/trees/main?recursive=1")
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise WatchError("tree_incomplete")
    packages: list[advisory_match.PackageRecord] = []
    ignored: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="advisory-watch-") as tmp:
        for entry in tree["tree"]:
            path = str(entry.get("path"))
            name = path.rsplit("/", 1)[-1]
            is_lock = name in _PARSERS and path.count("/") <= 1  # the depth advisory_match reads in a checkout
            if entry.get("type") != "blob" or not (is_lock or path in _IGNORE_PATHS):
                continue
            blob = _get(client, f"repos/{slug}/git/blobs/{entry['sha']}")
            local = Path(tmp) / name
            try:
                local.write_bytes(base64.b64decode(str(blob["content"])))
                if is_lock:
                    packages += _PARSERS[name](local, key, source_file=path)
                elif name == ".trivyignore":
                    ignored |= _trivy_ignores(local.read_text(encoding="utf-8"))
                else:
                    ignored |= {item.upper() for item in load_pip_audit_ignores(local)}
            except (KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
                raise WatchError(f"unreadable {path} ({type(exc).__name__})") from None
    if not packages:
        raise WatchError("no_locked_packages")
    # Known exploitation does not change what this watch does, so the KEV feed is not loaded.
    report = advisory_match.run_match(packages=packages, fetcher=fetcher, kev_fetcher=lambda *_: b'{"vulnerabilities": []}')
    if report["feeds"]["osv"]["status"] != "ok":
        raise WatchError(f"osv_{report['feeds']['osv']['error']}")
    findings: dict[str, dict[str, Any]] = {}
    for match in report["matches"]:
        ids = sorted({match["event_key"], *match["advisory_ids"], *match["cves"]})
        if match["severity"] not in {"high", "critical"} or ignored & {item.upper() for item in ids}:
            continue
        for hit in match["packages"]:
            row = findings.setdefault(f"{match['event_key']}|{hit['ecosystem']}|{hit['name']}", {
                "package": hit["name"], "versions": {},  # installed version: fixed version; npm often locks several
                "advisory": ", ".join(ids), "severity": match["severity"], "files": [],
            })
            row["versions"][hit["version"]] = hit["fixed_version"]
            if hit["source_file"] not in row["files"]:
                row["files"].append(hit["source_file"])
    return findings


def _keep_names(old: Mapping[str, Mapping[str, Any]], new: Mapping[str, dict[str, Any]], assigned: Sequence[str]) -> dict[str, dict[str, Any]]:
    """``new`` under the names its findings already have: an ID that OSV adds later must not make a finding new."""
    def same(name: str, before: str) -> bool:
        ids = (set(row["advisory"].split(", ")) for row in (new[name], old[before]))
        return name.split("|", 1)[1] == before.split("|", 1)[1] and not set.isdisjoint(*ids)

    known = sorted(old, key=lambda before: before not in assigned)
    kept: dict[str, dict[str, Any]] = {}
    for name in sorted(new, key=lambda name: name not in old):
        kept[name if name in old else next((b for b in known if b not in kept and same(name, b)), name)] = new[name]
    return kept


def _table(findings: Mapping[str, Mapping[str, Any]]) -> str:
    lines = []
    for row in findings.values():
        versions = ", ".join(f"{old} (fixed in {new or 'no release yet'})" for old, new in row["versions"].items())
        files = ", ".join(row["files"])
        lines.append(f"- {row['package']} {versions}; {row['advisory']} ({row['severity']}); {files}")
    return "\n".join(lines)


def _notify(run: Runner, recipient: str, body: str, topic: str) -> None:
    """Send one private message. The same text on the same topic is delivered once, however often a tick repeats it."""
    key = f"{topic}-{hashlib.sha256(f'{recipient} {body}'.encode()).hexdigest()[:16]}"
    code, detail = run(_module(
        "fleet_comms", "channel", "publish", "cto", "-", "--sender", "advisory-watch", "--source", "advisory-watch",
        "--recipient", recipient, "--idempotency-key", key,
    ), body + "\n")
    if code:
        raise WatchError(f"message to {recipient} failed: {detail[-200:]}")


def _open_issue(client: Any, run: Runner, slug: str, target: Mapping[str, Any]) -> int:
    """The repository's one open watch issue: adopt it when a previous tick was stopped after creating it."""
    for row in _pages(client, f"repos/{slug}/issues?state=open&per_page=100"):
        if (row.get("title") == ISSUE_TITLE and "pull_request" not in row
                and row.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")):
            return int(row["number"])
    body = (
        "## Outcome\n"
        "The required security check passes on `main` again.\n\n"
        f"{WAIT_LINE}\n\n"
        "One fix task is working on this. If the check is red on your pull request, do not analyse it again.\n\n"
        "## Acceptance criteria\n"
        "- [ ] AC-01 The security check passes on `main`.\n\n"
        f"Opened by the advisory watch. Owner: {OWNER}.\n"
    )
    argv = _module("publish", "issue-create", "--repo", slug, "--title", ISSUE_TITLE, "--milestone", target["milestone"],
                   "--body-file", "-")
    if target.get("parent"):
        argv += ["--parent", str(target["parent"])]
    code, output = run(argv, body)
    number = output.rstrip("/").rsplit("/", 1)[-1]
    if code or not number.isdigit():
        raise WatchError(f"issue-create failed: {output[-200:]}")
    return int(number)


def _name_pull(client: Any, run: Runner, slug: str, issue: int, pull: int | None) -> None:
    """Make the issue name the pull request to wait for, or say that none is open."""
    body = str(_get(client, f"repos/{slug}/issues/{issue}").get("body") or "")
    named = re.sub(r"(?m)^Wait for: .*$", f"Wait for: #{pull}" if pull else WAIT_LINE, body)
    if named != body:
        code, output = run(_module("publish", "issue-edit", "--repo", slug, "--number", str(issue), "--body-file", "-"), named)
        if code:
            raise WatchError(f"issue-edit failed: {output[-200:]}")


def _brief(slug: str, issue: int, findings: Mapping[str, Mapping[str, Any]]) -> str:
    return f"""# Clear the high security findings on main

Card: {slug}#{issue}

## Outcome and acceptance criteria
- AC-01 None of these findings is on main, and the required security check passes there:

{_table(findings)}

## Dependencies
None.

## Rules
- Make the smallest version change that clears every finding, in one pull request. Change only manifests and lock files.
- Build and test what uses the package, and say in the pull request what you ran.
- This list is private. Do not copy advisory IDs or this list into a commit, pull request, issue or comment.
- Do not suppress a finding. If no fixed release exists or the upgrade breaks something, ask {OWNER} by message.
- The pull request says `Closes #{issue}`.

## Delivery
Full-send.
"""


def _task_ended(task: Mapping[str, Any], now: datetime) -> bool:
    try:
        record = read_task_record(tasks_dir() / f"{task['id']}.json")
    except (OSError, ValueError):
        record = None
    if isinstance(record, dict):  # it can wait in the dispatch queue and then run for longer than the limit below
        return record.get("status") in tuple(TERMINAL)
    return now - datetime.fromisoformat(task["started_at"]) > timedelta(hours=settings()["task_ended_after_hours"])


def _start_task(run: Runner, key: str, slug: str, repo: dict[str, Any], state_dir: Path, now: datetime) -> None:
    """Start the task recorded in ``repo``. Its ID is fixed first, so a repeated start is refused, not doubled."""
    task = repo["task"]
    findings = {name: repo["findings"][name] for name in task["findings"] if name in repo["findings"]}
    if not findings:  # fixed before the task could start
        repo["task"] = None
        return
    locks = {Path(name) for row in findings.values() for name in row["files"]}
    owned = sorted({str(path) for lock in locks for path in (lock, lock.with_name(_MANIFESTS.get(lock.name, lock.name)))})
    brief = state_dir / f"{task['id']}.md"
    brief.write_text(_brief(slug, repo["issue"], findings), encoding="utf-8")
    argv = alerts._build_dispatch_argv(
        alerts.select_security_worker(), repo_key=key, task_id=task["id"], prompt_file=str(brief), owned_paths=owned,
    )
    code, output = run([*argv, "--initiator", OWNER, "--hard-timeout", str(settings()["task_hard_timeout_s"])], None)
    if code and "task id already" not in output:
        if "refusal" not in task:  # the reason can quote the brief, so it goes to the owner and not into the journal
            _notify(run, OWNER, f"{slug}: the security fix task {task['id']} could not start. Every tick retries it. "
                    f"Reason: {output[-300:]}", f"{task['id']}-start")
        task["refusal"] = output[-300:]
        raise WatchError("fix task not started; the reason is in the state file")
    task["started_at"] = now.isoformat()


def _assign(client: Any, run: Runner, key: str, slug: str, target: Mapping[str, Any], repo: dict[str, Any],
            save: Callable[[], None], state_dir: Path, now: datetime) -> None:
    """Give findings without a task one issue and one task. While a task runs, tell it instead of starting another."""
    task = repo.get("task")
    if task and not task.get("started_at"):
        _start_task(run, key, slug, repo, state_dir, now)
        save()
        return
    # A finding that ever got a task never gets a second one while it stays on main.
    assigned = {name: row for name, row in repo["findings"].items() if name in repo.get("assigned", ())}
    uncovered = {name: row for name, row in repo["findings"].items() if name not in assigned}
    ended = task.get("ended", False) if task else True
    if task and ended and assigned:
        _notify(run, OWNER, f"{slug}: the security fix task {task['id']} ended, but main still has:\n{_table(assigned)}",
                f"{task['id']}-ended")
    if not uncovered:
        return
    if task and not ended:
        if _task_ended(task, now):  # it ended during this tick; the next one reads main again
            return
        _notify(run, OWNER, f"{slug}: new high findings on main:\n{_table(uncovered)}\n"
                f"The check of the running task {task['id']} needs these fixed too. It will ask you for them.", f"{task['id']}-more")
        _notify(run, task["id"], f"{len(uncovered)} more high findings are on main of {slug}. Your check needs them fixed too. "
                f"Ask {OWNER} for the details.", f"{task['id']}-more")
        return
    number = repo.get("tasks_started", 0) + 1
    _notify(run, OWNER, f"{slug}: new high findings on main:\n{_table(uncovered)}\nAn issue and the fix task advisory-fix-{key}-<issue>-{number} "
            "follow. If they do not, the journal of the reconcile service says why.", f"advisory-fix-{key}-{number}-new")
    repo["issue"] = repo["pull"] = None  # a refused issue must not leave an earlier one named
    issue = _open_issue(client, run, slug, target)
    _name_pull(client, run, slug, issue, None)  # an adopted issue can name the pull request of an earlier task
    repo["issue"] = issue
    repo["tasks_started"] = number
    repo["task"] = {"id": f"advisory-fix-{key}-{issue}-{number}", "findings": sorted(uncovered)}
    repo["assigned"] = sorted({*assigned, *uncovered})
    save()
    _start_task(run, key, slug, repo, state_dir, now)
    save()


def _mark_pulls(client: Any, run: Runner, slug: str, repo: dict[str, Any], save: Callable[[], None], now: datetime) -> None:
    """Name the issue and the fix pull request on every open pull request, and say when the fix is on main."""
    marked: dict[str, list[str]] = repo.setdefault("marked", {})
    if not repo.get("issue") or not (repo["findings"] or marked):
        return
    pulls = _pages(client, f"repos/{slug}/pulls?state=open&base=main&per_page=100")
    task_id = (repo.get("task") or {}).get("id")
    fix = next((row["number"] for row in pulls if task_id and str(row["head"]["ref"]).endswith(f"/{task_id}")
                and (row["head"].get("repo") or {}).get("full_name") == row["base"]["repo"]["full_name"]), None)
    if repo["findings"] and fix != repo.get("pull"):
        if not fix:  # merged or closed: read main at once, and name it until a scan shows that the finding is still there
            repo["due_at"] = now.isoformat()
        if fix or repo["scanned_at"] == now.isoformat():
            _name_pull(client, run, slug, repo["issue"], fix)
            repo["pull"] = fix
        save()
    if repo["findings"]:
        wait = f", wait for PR #{repo['pull']}" if repo.get("pull") else ""
        text = f"Security fix for main: issue #{repo['issue']}{wait}. Do not analyse it here."
    else:
        text = f"Security fix is on main (issue #{repo['issue']}). Update this branch if its check is red."
    failed = ""
    for row in pulls:
        number, sha = str(row["number"]), str(row["head"]["sha"])
        if row["number"] == repo.get("pull") or marked.get(number) == [sha, text] or not (repo["findings"] or number in marked):
            continue
        code, output = run(_module("publish", "commit-status", "--repo", slug, "--sha", sha, "--state", "success",
                                   "--context", STATUS_CONTEXT, "--description", text), None)
        if code:  # the other pull requests still get theirs; the next tick tries this one again
            failed = f"commit-status failed on #{number}: {output[-200:]}"
            continue
        marked[number] = [sha, text]
        save()
    if failed:
        raise WatchError(failed)
    if not repo["findings"]:
        repo["marked"] = {}
        save()


def tick(
    *, repos: Mapping[str, Mapping[str, Any]], state_dir: Path, client: Any, run: Runner = _run,
    fetcher: advisory_match.HttpFetcher | None = None, now: datetime | None = None,
) -> dict[str, str]:
    """Run one pass over the watched repositories. Returns one status word or error per repository."""
    now = now or datetime.now(UTC)
    path = state_dir / "state.json"
    state: dict[str, Any] = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=advisory_match._JSON_MAX_DEPTH) if path.exists() else {}

    def save() -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)

    results: dict[str, str] = {}
    for key, target in repos.items():
        repo = state.setdefault(key, {"findings": {}, "scanned_at": now.isoformat(), "due_at": now.isoformat()})
        try:
            slug = resolve_active_fleet_repo(key).active_github
            task = repo.get("task") or {}
            just_ended = bool(task.get("started_at") and not task.get("ended") and _task_ended(task, now))
            # Only a tick that has just read main starts a task or tells anyone. A tick that fails or stops before that
            # is done leaves due_at in the past, so the next one reads main again.
            scan = just_ended or datetime.fromisoformat(repo["due_at"]) <= now
            if scan:
                repo["findings"] = _keep_names(repo["findings"], scan_main(client, slug, key, fetcher), repo.get("assigned", ()))
                repo["scanned_at"] = repo["due_at"] = now.isoformat()
                if just_ended:
                    task["ended"] = True
                if not repo["findings"]:
                    repo["task"] = None
                # A finding that left main and comes back is new again.
                repo["assigned"] = [name for name in repo.get("assigned", ()) if name in repo["findings"]]
                save()
            refused = ""
            try:
                if scan:
                    if repo["findings"]:
                        _assign(client, run, key, slug, target, repo, save, state_dir, now)
                    repo["due_at"] = (now + timedelta(minutes=settings()["scan_every_minutes"])).isoformat()
                    save()
            except (WatchError, alerts.SecurityAlertsError) as exc:
                refused = str(exc)  # a task that waits for capacity must not leave the pull requests without their owner
            try:
                _mark_pulls(client, run, slug, repo, save, now)
            except WatchError as exc:
                refused = "; ".join(filter(None, (refused, str(exc))))
            if refused:
                raise WatchError(refused)
            results[key] = f"findings={len(repo['findings'])}"
        except (WatchError, FleetRepoError, alerts.SecurityAlertsError) as exc:
            results[key] = f"error: {exc}"
            save()
            if now - datetime.fromisoformat(repo["scanned_at"]) > timedelta(minutes=settings()["stale_after_minutes"]):
                try:
                    _notify(run, OWNER, f"The advisory watch has not read main of {key} since {repo['scanned_at']}.",
                            f"advisory-watch-stale-{key}")
                except WatchError as failed:
                    results[key] += f"; {failed}"
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.security.advisory_watch",
        description="Scan every watched main branch and give a new high advisory one issue and one fix task.",
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.security.advisory_watch --dry-run\n"
            "  .venv/bin/python -I -m lu_machinery.security.advisory_watch\n"
            "Outputs: one line per repository with counts only. --dry-run also prints packages and advisories; keep that private.\n"
            "Exit codes: 0 every repository was read; 1 at least one was not; 2 refused inside a dispatched worker.\n"
            "Related: docs/runbooks/security-alerts.md; issue #3321."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False,
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and print the findings; write nothing (default: off)")
    parser.add_argument("--state-dir", type=Path, default=None, help="State directory (default: batch_state/advisory-watch)")
    args = parser.parse_args(argv)
    client = github_client.GitHubClient()
    if args.dry_run:
        failed = False
        for key in settings()["repos"]:
            try:
                findings = scan_main(client, resolve_active_fleet_repo(key).active_github, key)
                print(f"{key}: findings={len(findings)}" + (f"\n{_table(findings)}" if findings else ""))
            except (WatchError, FleetRepoError) as exc:
                failed = True
                print(f"{key}: error: {exc}")
        return int(failed)
    if os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID"):
        print("advisory-watch: refused inside a dispatched worker; use --dry-run", file=sys.stderr)
        return 2
    state_dir = args.state_dir or state_paths.batch_state_path("advisory-watch")
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state_dir / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("advisory-watch: another tick is running")
            return 0
        results = tick(repos=settings()["repos"], state_dir=state_dir, client=client)
    for key, result in results.items():
        print(f"advisory-watch: {key} {result}")
    return int(any(result.startswith("error") for result in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
