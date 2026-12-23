"""Run machinery tests on Claude cloud machines and write the result to a file.

    python -m lu_machinery.ci.cloud_test_run --out result.json                  # full suite, eight sessions
    python -m lu_machinery.ci.cloud_test_run --out result.json tests/ci tests/review   # one session

It tests the pushed head of ``--branch`` (default: the current branch). Each session clones the
public repository from GitHub and runs ``cloud_tests.sh``. A finished session is used again by the
next run, so sessions do not pile up on claude.ai. Nothing on this machine is uploaded,
and a session gets no address or credential of ours. A repository that cannot be read without
credentials is refused. See docs/runbooks/cloud-test-runs.md.

Exit codes: 0 all passed, 1 a test failed, 2 refused or not started, 3 a session did not start or gave no result.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import pty
import re
import select
import shlex
import subprocess
import sys
import tempfile
import termios
import time
import zlib
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO
from uuid import uuid4

from lu_machinery.common import json_depth
from lu_machinery.common.scratch import ensure_scratch_root, resolve_scratch_root
from lu_machinery.dispatcher.providers.claude import managed_policy

MODEL = "haiku"  # the CLI's name for its smallest model, which only repeats one command
FULL_SUITE_SHARDS = 8  # each then takes about ten minutes, of which two are setup
# Without these the CLI sends a copy of the local repository, unpublished work included, when the Claude GitHub App
# cannot read it. The upload depends on feature flags; the second name is the one older CLI versions read.
NO_UPLOAD = {"CLAUDE_CODE_DISABLE_FEATURE_FLAGS": "1", "DISABLE_GROWTHBOOK": "1", "CCR_FORCE_BUNDLE": ""}
START_TIMEOUT_S = 90  # not-a-parameter: a session starts in about four seconds
READ_TIMEOUT_S = 120  # not-a-parameter: a log is read in about three seconds
POLL_S = 60  # not-a-parameter: small against a run of ten minutes
REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?\Z")
COMMAND_TIMEOUT_S = 60  # not-a-parameter: one Git command, or the CLI's exit
JSON_DEPTH = 100  # not-a-parameter: far above what the CLI and cloud_tests.sh write
SESSION_URL = "https://claude.ai/code/"  # not-a-parameter: printed for the reader
SESSION = re.compile(rb"claude\.ai/code/(session_\w+)\W")  # with the character after it: an ID can arrive in pieces
PART = r"tool_result: CLOUD-TESTS {} part (\d+)/(\d+) ([A-Za-z0-9+/=]+)"
RESULT_KEYS = {"commit", "shard", "shards", "paths", "exit", "counts", "test_seconds", "seconds"}  # what this tool reads
GONE = re.compile(r"Session not found|is archived")  # the CLI's documented errors; any other one proves nothing
SESSION_FOLDER = "cloud-test-sessions"  # below the scratch root
OUTCOMES = ("passed", "failed", "error", "skipped")  # a record may hold other words: they come from the tested branch
ENDED = re.compile(r"^\[[^\]]+\] result: ", re.MULTILINE)


class CloudRunError(RuntimeError):
    """The run was refused or could not start."""


def public_head(remote: str, branch: str) -> tuple[str, str]:
    """``(owner/name, commit)`` of the pushed branch, read with no credential at all.

    GitHub answers an anonymous read only for a public repository, so success is the proof.
    """
    match = REMOTE.fullmatch(remote)
    if not match:
        raise CloudRunError("origin is not a github.com repository")
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    with tempfile.TemporaryDirectory() as empty:  # outside the checkout, whose config may hold a credential
        done = subprocess.run(
            ["git", "ls-remote", f"https://github.com/{match[1]}.git", f"refs/heads/{branch}"],
            cwd=empty, env=env, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False,
        )
    if done.returncode:
        raise CloudRunError(f"{match[1]} cannot be read without credentials: only public repositories run in the cloud")
    # ls-remote also lists longer names that end the same way.
    commits = [commit for commit, name in map(str.split, done.stdout.splitlines()) if name == f"refs/heads/{branch}"]
    if not commits:
        raise CloudRunError(f"branch {branch} is not on GitHub: push it first (a push without a pull request starts no CI)")
    return match[1], commits[0]


def manifest_paths(paths: Sequence[str], *, root: Path) -> list[str]:
    """The chosen tests as names inside the repository: a session must never see a path of this machine."""
    names = [os.path.relpath(os.path.join(Path.cwd(), path), root) for path in paths]
    if not all(name == "tests" or name.startswith("tests/") for name in names):
        raise CloudRunError("name test files or folders below tests/ of this checkout")
    return names


def session_prompt(run_id: str, runner: str, commit: str, shard: int, shards: int, paths: Sequence[str]) -> str:
    # Beside the session's own checkout. The name is new in each run and appears only once the file is complete, so a
    # failed fetch leaves nothing to run, least of all the script of an earlier run.
    script = f"../cloud_tests-{run_id}.sh"
    run = shlex.join(["bash", script, run_id, commit, str(shard), str(shards), *paths])
    return (
        f"{run_id}: run a test suite with one shell command, repeated. Change no files, install nothing, push nothing and do not "
        "investigate failures.\n"
        f"1. Run: git fetch -q origin {runner} && git show {runner}:lu_machinery/ci/cloud_tests.sh > {script}.new "
        f"&& mv {script}.new {script}\n"
        f"2. Run in the foreground with a timeout of 600000 ms: {run}\n"
        "3. The command prints one line. If it says running, or part I/N with I smaller than N, run the command of step 2 "
        "again, unchanged. Stop when it prints part N/N. Reply only: done"
    )


def cli_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The CLI's environment. Naming the default login folder makes the CLI use a second settings file without the
    owner's recorded trust in the repository, so the variable is dropped when it names that folder."""
    env = dict(environ)
    named = env.get("CLAUDE_CONFIG_DIR")
    if named and Path(named).resolve() == (Path.home() / ".claude").resolve():
        del env["CLAUDE_CONFIG_DIR"]
    return env


def start_session(prompt: str, name: str, *, cwd: Path) -> str:
    """Start one cloud session and return its ID. ``claude --cloud`` works only on a terminal, so give it one.

    No user, project or local settings file is loaded: one could undo NO_UPLOAD, or choose a cloud environment that
    holds variables, secrets or routes of ours. Only managed settings would still apply, and ``main`` refuses to
    start where there are any."""
    controller, terminal = pty.openpty()
    termios.tcsetwinsize(terminal, (50, 200))
    process = subprocess.Popen(
        ["claude", "--cloud", prompt, "--model", MODEL, "--name", name,
         "--setting-sources", "", "--settings", json.dumps({"env": NO_UPLOAD})],
        cwd=cwd, env=cli_environment(os.environ) | NO_UPLOAD, stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True,
    )
    os.close(terminal)
    output, deadline = b"", time.monotonic() + START_TIMEOUT_S
    try:
        while time.monotonic() < deadline:
            if select.select([controller], [], [], 1)[0]:
                try:
                    chunk = os.read(controller, 65536)
                except OSError:  # the CLI exited and closed the terminal
                    chunk = b""
                output += chunk or b"\n"
                if match := SESSION.search(output):
                    process.wait(timeout=COMMAND_TIMEOUT_S)
                    return match[1].decode()
                if b"trust" in output.lower():
                    raise CloudRunError("the CLI asks whether to trust this repository; its owner must answer that once")
                if not chunk:
                    break
        raise CloudRunError("the CLI started no cloud session: check `claude auth status` and the Claude GitHub App")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=COMMAND_TIMEOUT_S)
        os.close(controller)


def continue_session(prompt: str, session: str) -> bool:
    """Send the prompt to a session of an earlier run; False when it is gone or archived. Raises without a clear answer."""
    done = subprocess.run(
        ["claude", "-p", "--cloud", session, "--output-format", "json"],
        input=prompt, env=cli_environment(os.environ) | NO_UPLOAD, capture_output=True, text=True, timeout=START_TIMEOUT_S, check=False,
    )
    if done.returncode == 0 and '"ok":true' in "".join(done.stdout.split()):
        return True
    if GONE.search(done.stdout + done.stderr):
        return False
    raise CloudRunError(f"no clear answer from session {session}, which is kept: start the run again")


def take_slots(repository: str, count: int) -> list[IO[str]]:
    """Lock ``count`` slots. A slot is a file that names one session of ours which finished its last run. Parallel
    runs take different slots, and another login has its own. The locks end with this process."""
    login = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").resolve()
    account = hashlib.sha256(os.fsencode(login)).hexdigest()[:16]
    folder = ensure_scratch_root() / SESSION_FOLDER / f"{repository.replace('/', '--')}--{account}"
    folder.mkdir(parents=True, exist_ok=True)
    slots: list[IO[str]] = []
    for number in itertools.count(1):
        if len(slots) == count:
            break
        slot = (folder / str(number)).open("a+", encoding="ascii")
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slot.close()
        else:
            slots.append(slot)
    return slots


def remember(slot: IO[str], session: str) -> None:
    slot.truncate(0)
    slot.write(session)
    slot.flush()


def replace_file(target: Path, text: str) -> None:
    new = target.with_suffix(".new")
    new.write_text(text, encoding="utf-8")
    new.replace(target)


def note(slot: IO[str], session: str, record: Mapping[str, object]) -> None:
    """Keep the session's newest run for the fleet page, in a file beside the slots. A failure here never stops a run.

    The file is named after the session, not the slot: a slot can get a new session while its old one still works."""
    try:
        replace_file(Path(slot.name).with_name(f"{session}.json"), json.dumps(record))
    except OSError as exc:
        with contextlib.suppress(OSError):  # the log can be on the same full disk
            print(f"the fleet page will not show this session ({type(exc).__name__})", file=sys.stderr)


def recorded_sessions(now: datetime) -> tuple[list[dict[str, object]], int]:
    """The newest run of each session started on this server, newest first, and how many records cannot be read.

    Finished means that the tests were seen to have stopped. A run without a result is running until its command
    would have read the logs for the last time; after that nobody knows. Raises OSError when a folder cannot be read."""
    rows: list[dict[str, object]] = []
    unreadable = 0
    try:
        folders = list((resolve_scratch_root() / SESSION_FOLDER).iterdir())
    except FileNotFoundError:
        return rows, unreadable
    for path in (path for folder in folders for path in folder.iterdir() if path.suffix == ".json"):
        try:
            record = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=JSON_DEPTH)
            started, until = (datetime.fromisoformat(record[key]).astimezone(UTC) for key in ("started_at", "read_until"))
            running = "result" not in record and now <= until
            counts = record.get("counts", {})
            rows.append({
                "repository": str(record["repository"]), "commit": str(record["commit"])[:9],
                "shard": int(record["shard"]), "shards": int(record["shards"]),
                "started_at": started.isoformat().replace("+00:00", "Z"),
                "state": "running" if running else "finished" if record.get("stopped") is True else "unknown",
                "result": None if running else str(record.get("result", "no result")),
                "counts": {outcome: int(counts[outcome]) for outcome in OUTCOMES if outcome in counts},
            })
        except FileNotFoundError:  # the scratch cleanup was faster
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            unreadable += 1
    return sorted(rows, key=lambda row: str(row["started_at"]), reverse=True), unreadable


def note_sending(slot: IO[str], session: str, record: Mapping[str, object]) -> Callable[[], None]:
    """Note a run whose message is about to go to a used session: from then on its earlier result says nothing. Returns
    the way back, for a session that is gone and so keeps that result."""
    target = Path(slot.name).with_name(f"{session}.json")
    try:
        earlier = target.read_text(encoding="utf-8")
    except (OSError, ValueError):
        earlier = None
    note(slot, session, record)

    def undo() -> None:
        with contextlib.suppress(OSError):
            if earlier is None:
                target.unlink()
            else:
                replace_file(target, earlier)
    return undo


def session_for(slot: IO[str], run_id: str, prompt: str, name: str, *, cwd: Path,
                record: Mapping[str, object]) -> str:
    """The slot's session, or a new one. The slot stays empty until the run has its result: a session that failed or
    may still be busy is never used again. While a message is on its way the slot also names its run, so that after an
    unclear answer the next run can look whether that message arrived."""
    slot.seek(0)
    session, _, unsure = slot.read().partition(" ")
    if unsure:
        log = read_logs([session]).get(session)
        if log is None or (unsure in log and not ENDED.search(log.rpartition(unsure)[2])):
            raise CloudRunError(f"session {session} may still work on an earlier request: start the run again later")
        if unsure in log and not collect([session], unsure, deadline=0, read=lambda _: {session: log}, quiet=True)[1]:
            session = ""
    if session:
        remember(slot, f"{session} {run_id}")
        undo = note_sending(slot, session, record)
        if not continue_session(prompt, session):
            undo()
            session = ""
    remember(slot, "")
    return session or start_session(prompt, name, cwd=cwd)


def read_logs(sessions: Sequence[str]) -> dict[str, str]:
    """The newest log page of each session. The CLI's RemoteTrigger tool holds the login; its raw results are used,
    not the model's words.

    A log holds output of the tested branch, so it must not steer a model with this login: one turn ends before the
    model could see it, and without an allow rule the CLI refuses every action of the tool that changes something."""
    prompt = (f"Call RemoteTrigger with action get_run_log once for each of these session_id values, all in one step: "
              f"{', '.join(sessions)}. Then reply: done")
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(
            ["claude", "-p", prompt, "--model", MODEL, "--tools", "RemoteTrigger", "--max-turns", "1",
             "--permission-mode", "dontAsk", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
             "--output-format", "stream-json", "--verbose"],
            cwd=empty, env=cli_environment(os.environ), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=READ_TIMEOUT_S, check=False,
        )
    logs = {}
    for line in done.stdout.splitlines():
        event = json_depth.loads(line, max_depth=JSON_DEPTH)
        if event.get("type") != "user":
            continue
        for block in event["message"]["content"]:
            content = block.get("content", "") if isinstance(block, dict) else ""
            text = content if isinstance(content, str) else "".join(item.get("text", "") for item in content)
            if match := re.search(r'"session_id":"(\w+)"', text):
                logs[match[1]] = text
    return logs


def join_parts(parts: Mapping[int, str], total: int) -> dict | None:
    """The shard's result once every part is there."""
    if not total or set(parts) != set(range(1, total + 1)):
        return None
    text = "".join(parts[n] for n in range(1, total + 1))
    try:
        result: dict = json_depth.loads(zlib.decompress(base64.b64decode(text)), max_depth=JSON_DEPTH)
    except (ValueError, RecursionError, zlib.error) as exc:
        return {"error": f"the result cannot be read ({type(exc).__name__})"}
    # The script comes from another branch than this tool, so it can be of another version.
    if not isinstance(result, dict) or not (isinstance(result.get("error"), str) or result.keys() >= RESULT_KEYS):
        return {"error": "the result has a form this tool does not know"}
    return result


def checked(result: dict, asked: Mapping[str, object]) -> dict:
    """The session's model types the command, so a result counts only for the tests that were asked for."""
    if "error" in result or all(result.get(key) == value for key, value in asked.items()):
        return result
    return {"error": "the session ran other tests than it was asked to"}


def collect(sessions: Sequence[str], run_id: str, *, deadline: float, read, quiet: bool = False,
            on_result: Callable[[str, dict], None] = lambda session, result: None) -> tuple[dict[str, dict], set[str]]:
    """Wait for every session's result; one that stopped early, or has none at the last read, gets an error. The last
    read starts at the deadline.

    Also returns the sessions that are free for the next run: they handed out a whole result, be it an error,
    which says that their container is gone, and their turn has ended. Each line of the script names its run, so an earlier result in the log never counts."""
    part, free = re.compile(PART.format(run_id)), set()
    parts: dict[str, dict[int, str]] = {session: {} for session in sessions}
    totals = dict.fromkeys(sessions, 0)
    results: dict[str, dict] = {}
    while waiting := [session for session in sessions if session not in results]:
        time.sleep(max(0, min(POLL_S, deadline - time.monotonic())))  # nosemgrep: python.lang.best-practice.arbitrary-sleep
        last = time.monotonic() >= deadline
        try:
            logs = read(waiting)
        except (subprocess.TimeoutExpired, ValueError, RecursionError) as exc:
            print(f"reading the logs failed ({type(exc).__name__})", file=sys.stderr)
            logs = {}
        for session in waiting:
            log = logs.get(session, "")
            for number, total, text in part.findall(log):
                parts[session][int(number)] = text
                totals[session] = int(total)
            _, seen, rest = log.rpartition(run_id)  # the prompt and every command name the run
            if seen and ENDED.search(rest):
                result = join_parts(parts[session], totals[session])
                if result and result.get("stopped") is True:
                    free.add(session)
                results[session] = result or {"error": "the session ended without a complete result"}
                on_result(session, results[session])
                if not quiet:
                    print(f"{len(results)}/{len(sessions)} done: {summary(results[session])}", flush=True)
            elif last:
                results[session] = {"error": "no result before the time limit"}
    return results, free


def summary(result: Mapping) -> str:
    if "error" in result:
        return f"no result: {result['error'].strip()[-200:]}"
    counts = ", ".join(f"{count} {outcome}" for outcome, count in sorted(result["counts"].items()))
    return f"shard {result['shard']}/{result['shards']}: {counts}; tests {result['test_seconds']}s, total {result['seconds']}s"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", help="test files or folders (default: the full suite)")
    parser.add_argument("--branch", help="a pushed branch (default: the current one)")
    parser.add_argument("--script-branch", default="main", help="the pushed branch whose cloud_tests.sh is used (default: main)")
    parser.add_argument("--out", type=Path, required=True, help="result file (JSON)")
    parser.add_argument("--timeout-minutes", type=int, default=60, help="when to read the logs for the last time")  # not-a-parameter: the full suite took at most 21
    args = parser.parse_args(argv)

    def git(*command: str) -> str:
        return subprocess.run(["git", *command], capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=True).stdout.strip()

    started = time.monotonic()
    read_until = datetime.now(UTC) + timedelta(minutes=args.timeout_minutes)
    try:
        if not args.out.parent.is_dir():
            raise CloudRunError("the folder of --out does not exist")
        root = Path(git("rev-parse", "--show-toplevel"))
        paths = manifest_paths(args.paths, root=root)
        branch = args.branch or git("branch", "--show-current")
        remote = git("remote", "get-url", "origin")
        repository, commit = public_head(remote, branch)
        runner = public_head(remote, args.script_branch)[1]
        if policy := managed_policy(cli_environment(os.environ)):
            raise CloudRunError(f"cannot rule out an upload of local files: {policy}")
        shards = 1 if paths else FULL_SUITE_SHARDS
        run_id = f"run-{uuid4().hex[:12]}"
        slots = take_slots(repository, shards)
        record = {"repository": repository, "commit": commit, "shards": shards, "read_until": read_until.isoformat(),
                  "started_at": datetime.now(UTC).replace(microsecond=0).isoformat()}

        def start(shard: int) -> dict:
            try:
                prompt = session_prompt(run_id, runner, commit, shard, shards, paths)
                session = session_for(slots[shard - 1], run_id, prompt, f"tests {commit[:9]} {shard}/{shards}", cwd=root,
                                      record=record | {"shard": shard})
            except (CloudRunError, OSError, ValueError, subprocess.SubprocessError) as exc:
                return {"shard": shard, "error": f"not started: {exc}"}
            note(slots[shard - 1], session, record | {"shard": shard})
            return {"shard": shard, "session": session}

        with ThreadPoolExecutor(shards) as pool:
            runs = list(pool.map(start, range(1, shards + 1)))
        for shard in runs:
            place = SESSION_URL + shard["session"] if "session" in shard else shard["error"]
            print(f"shard {shard['shard']}/{shards}: {place}", flush=True)
        if not any("session" in shard for shard in runs):
            raise CloudRunError("no session started")
    except (CloudRunError, OSError, subprocess.SubprocessError) as exc:
        print(f"cloud_test_run: {exc}", file=sys.stderr)
        return 2
    sessions = [shard["session"] for shard in runs if "session" in shard]
    asked = {"commit": commit, "shards": shards, "paths": paths}
    shard_of = {shard["session"]: shard["shard"] for shard in runs if "session" in shard}

    def finished(session: str, result: dict) -> None:
        shard = shard_of[session]
        stopped = result.get("stopped") is True
        result = checked(result, {**asked, "shard": shard})
        outcome = "no result" if "error" in result else "failed" if result["exit"] else "passed"
        note(slots[shard - 1], session,
             record | {"shard": shard, "stopped": stopped, "result": outcome, "counts": result.get("counts", {})})

    results, free = collect(sessions, run_id, deadline=started + args.timeout_minutes * 60, read=read_logs, on_result=finished)
    runs = [shard | checked(results[shard["session"]], {**asked, "shard": shard["shard"]}) if "session" in shard else shard
            for shard in runs]
    counts: Counter[str] = Counter()
    for slot, shard in zip(slots, runs, strict=True):
        if shard.get("session") in free:
            remember(slot, shard["session"])
    for shard in runs:
        counts.update(shard.get("counts", {}))
    report = {
        "repository": repository, "branch": branch, "commit": commit, "paths": paths,
        "seconds": round(time.monotonic() - started), "counts": counts,
        "failures": [failure for shard in runs for failure in shard.get("failures", [])],
        "shards": runs,
    }
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{dict(counts)} in {report['seconds']}s: {args.out}")
    if any("error" in shard for shard in runs):
        return 3
    return 1 if any(shard["exit"] for shard in runs) else 0


if __name__ == "__main__":
    sys.exit(main())
