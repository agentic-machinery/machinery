"""Behavior tests for lu_machinery/ci/cloud_test_run.py and cloud_tests.sh (#3283)."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.ci import cloud_test_run as run
from lu_machinery.common.repo_root import machinery_path

COMMIT = "a" * 40
RUN = "run-0123456789ab"
RESULT = {"commit": COMMIT, "shard": 1, "shards": 1, "paths": ["tests/a.py"], "exit": 1, "test_seconds": 7, "seconds": 60, "files": 1,
          "counts": {"passed": 2, "failed": 1},
          "failures": [{"test": "tests/a.py::test_b", "outcome": "failed", "reason": "assert 0"}]}


def _log(result: dict, *, size: int = 40, only: slice = slice(None), ended: bool = True) -> str:
    text = base64.b64encode(zlib.compress(json.dumps(result).encode())).decode()
    chunks = [text[i:i + size] for i in range(0, len(text), size)]
    lines = [f"[2026-01-01T00:00:00Z] tool_result: CLOUD-TESTS {RUN} part {n}/{len(chunks)} {c}" for n, c in enumerate(chunks, 1)]
    end = ["[2026-01-01T00:00:00Z] result: success is_error=false"] if ended else []
    return "\n".join([f"[2026-01-01T00:00:00Z] user: {RUN}: run a test suite", *lines[only], *end])


@pytest.fixture(autouse=True)
def _run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run, "uuid4", lambda: SimpleNamespace(hex=RUN.removeprefix("run-")))


@pytest.fixture
def fake_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A git that records its environment and answers as told."""
    def install(stdout: str, code: int) -> Path:
        tool, seen = tmp_path / "bin" / "git", tmp_path / "seen"
        tool.parent.mkdir()
        tool.write_text(f"#!/bin/sh\n{{ env; pwd; echo \"$@\"; }} > {seen}\nprintf '{stdout}'\nexit {code}\n")
        tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
        return seen
    return install


def test_private_repository_is_refused(fake_git) -> None:
    """Defect class: a repository that needs a login is handed to a cloud session."""
    fake_git("", 128)
    with pytest.raises(run.CloudRunError, match="only public repositories"):
        run.public_head("https://github.com/owner/private.git", "main")


def test_visibility_is_read_without_any_credential(fake_git, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: our own login makes a private repository look public."""
    monkeypatch.setenv("GH_TOKEN", "secret-value")
    monkeypatch.setenv("GIT_ASKPASS", "/bin/helper")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    seen = fake_git(f"{COMMIT}\\trefs/heads/topic\\n", 0)
    assert run.public_head("git@github.com:owner/repo.git", "topic") == ("owner/repo", COMMIT)
    record = seen.read_text()
    assert "secret-value" not in record and "GIT_ASKPASS" not in record and "GIT_CONFIG_COUNT" not in record
    assert "GIT_CONFIG_GLOBAL=/dev/null" in record and str(Path.cwd()) not in record
    assert "ls-remote https://github.com/owner/repo.git refs/heads/topic" in record


@pytest.mark.parametrize("remote", ["https://example.com/owner/repo.git", "https://user:pw@github.com/owner/repo", "/srv/repo"])
def test_other_remotes_are_refused(remote: str) -> None:
    with pytest.raises(run.CloudRunError, match=r"not a github\.com repository"):
        run.public_head(remote, "main")


def test_only_the_exact_branch_counts(fake_git) -> None:
    """Defect class: the commit of a longer branch name that ends the same way is tested and reported."""
    fake_git(f"{'b' * 40}\\trefs/heads/old/refs/heads/topic\\n{COMMIT}\\trefs/heads/topic\\n", 0)
    assert run.public_head("https://github.com/owner/repo", "topic") == ("owner/repo", COMMIT)


@pytest.mark.parametrize("answer", ["", f"{COMMIT}\\trefs/heads/old/refs/heads/topic\\n"])
def test_unpushed_branch_is_refused(fake_git, answer: str) -> None:
    fake_git(answer, 0)
    with pytest.raises(run.CloudRunError, match="push it first"):
        run.public_head("https://github.com/owner/repo", "topic")


def test_result_is_joined_across_log_pages_and_failures_reach_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a failing shard is reported as passed, or its failures are lost."""
    pages = iter([{}, {"session_x": _log(RESULT, only=slice(0, 2), ended=False)}, {"session_x": _log(RESULT, only=slice(2, None))}])
    monkeypatch.setattr(run, "public_head", lambda remote, branch: ("owner/repo", COMMIT))
    monkeypatch.setattr(run, "managed_policy", lambda env: None)
    monkeypatch.setattr(run, "start_session", lambda prompt, name, cwd: "session_x")
    monkeypatch.setattr(run, "read_logs", lambda sessions: next(pages))
    monkeypatch.setattr(run, "POLL_S", 0)
    out = tmp_path / "result.json"
    assert run.main(["--branch", "topic", "--out", str(out), "tests/a.py"]) == 1
    report = json.loads(out.read_text())
    assert report["failures"] == RESULT["failures"] and report["counts"] == RESULT["counts"]
    assert "1 failed, 2 passed" in capsys.readouterr().out


@pytest.mark.parametrize("log", [
    _log(RESULT, only=slice(0, 1)),
    f"{RUN}\n[2026-01-01T00:00:00Z] result: error is_error=true",
])
def test_session_that_stops_early_is_not_a_pass(log: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run, "POLL_S", 0)
    results = run.collect(["s"], RUN, deadline=time.monotonic() + 60, read=lambda sessions: {"s": log})
    assert "without a complete result" in results["s"]["error"]


@pytest.mark.parametrize(("text", "error"), [
    ("AAAA", "cannot be read"),
    *((base64.b64encode(zlib.compress(json.dumps(other).encode())).decode(), "does not know") for other in (
        ["passed"], {"commit": COMMIT, "exit": 0}, {"error": None}))])
def test_damaged_or_unknown_result_is_not_a_pass(monkeypatch: pytest.MonkeyPatch, text: str, error: str) -> None:
    """Defect class: one shard that is unreadable, or from another version of the script, ends the command and loses the
    results of the others."""
    monkeypatch.setattr(run, "POLL_S", 0)
    logs = {"good": _log(RESULT), "bad": f"{RUN}\n[2026-01-01T00:00:00Z] tool_result: CLOUD-TESTS {RUN} part 1/1 {text}\n"
            "[2026-01-01T00:00:00Z] result: success"}
    results = run.collect(["good", "bad"], RUN, deadline=time.monotonic() + 60, read=lambda sessions: logs)
    assert results["good"] == RESULT and error in results["bad"]["error"]


@pytest.mark.parametrize(("reading", "reads"), [(0, [60, 90]), (50, [60, 110])])
def test_last_read_starts_at_the_time_limit(monkeypatch: pytest.MonkeyPatch, reading: int, reads: list[int]) -> None:
    """Defect class: a full sleep passes the limit, or a slow read uses up the time and a finished result is missed."""
    clock, seen = [0], []
    monkeypatch.setattr(run, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))

    def read(sessions: list[str]) -> dict[str, str]:
        seen.append(clock[0])
        clock[0] += reading
        return {"s": _log(RESULT)} if len(seen) == len(reads) else {}

    assert run.collect(["s"], RUN, deadline=90, read=read) == {"s": RESULT} and seen == reads


def test_only_one_read_starts_at_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, seen = [0], []
    monkeypatch.setattr(run, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    results = run.collect(["s"], RUN, deadline=90, read=lambda sessions: seen.append(clock[0]) or {})
    assert "time limit" in results["s"]["error"] and seen == [60, 90]


def test_log_text_cannot_steer_a_model_with_our_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: output of the tested branch makes the log reader create or start a scheduled cloud task."""
    log = {"type": "user", "message": {"content": [{"content": '{"session_id":"session_1"} the log'}]}}
    tool = tmp_path / "bin" / "claude"
    tool.parent.mkdir()
    tool.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {tmp_path}/seen\necho '{json.dumps(log)}'\nexit 1\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    assert run.read_logs(["session_1"]) == {"session_1": '{"session_id":"session_1"} the log'}
    options = (tmp_path / "seen").read_text().splitlines()
    assert options[options.index("--max-turns") + 1] == "1"  # the turn ends before the model reads a result
    assert options[options.index("--permission-mode") + 1] == "dontAsk" and options[options.index("--tools") + 1] == "RemoteTrigger"
    assert not {"--allowedTools", "--allowed-tools", "--dangerously-skip-permissions"} & set(options)


@pytest.mark.parametrize("ran", [{"commit": "b" * 40}, {"shard": 2}, {"shards": 9}, {"paths": []}])
def test_result_of_other_tests_is_not_a_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: dict) -> None:
    """Defect class: the session's model mistypes the command and one shard counts twice while another never ran."""
    monkeypatch.setattr(run, "public_head", lambda remote, branch: ("owner/repo", COMMIT))
    monkeypatch.setattr(run, "managed_policy", lambda env: None)
    monkeypatch.setattr(run, "start_session", lambda prompt, name, cwd: "session_x")
    monkeypatch.setattr(run, "read_logs", lambda sessions: {"session_x": _log({**RESULT, "exit": 0, **ran})})
    monkeypatch.setattr(run, "POLL_S", 0)
    out = tmp_path / "result.json"
    assert run.main(["--branch", "topic", "--out", str(out), "tests/a.py"]) == 3
    assert "other tests" in json.loads(out.read_text())["shards"][0]["error"]


def test_session_is_started_on_a_terminal_and_never_answers_the_trust_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the CLI gets no terminal, a session ID that arrives in pieces is cut, or trust is accepted for the owner."""
    tool = tmp_path / "bin" / "claude"
    tool.parent.mkdir()
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    for rest in ("Ab?from=cli", "Ab"):  # the second one ends with the output
        tool.write_text(f'#!/bin/sh\n[ -t 0 ] && [ -t 1 ] && printf "View: https://claude.ai/code/session_01"; sleep 0.5; printf "{rest}"\n')
        tool.chmod(0o755)
        assert run.start_session("prompt", "name", cwd=tmp_path) == "session_01Ab"
    tool.write_text(f'#!/bin/sh\necho "Trust this repository?"\nread answer && echo "$answer" > {tmp_path}/answered\n')
    with pytest.raises(run.CloudRunError, match="owner must answer"):
        run.start_session("prompt", "name", cwd=tmp_path)
    assert not (tmp_path / "answered").exists()


def test_only_the_default_login_folder_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a run is charged to another account than the worker's."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert "CLAUDE_CONFIG_DIR" not in run.cli_environment({"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude")})
    other = str(tmp_path / "account-b")
    assert run.cli_environment({"CLAUDE_CONFIG_DIR": other})["CLAUDE_CONFIG_DIR"] == other


def test_local_files_are_never_uploaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the CLI sends the local repository, with unpublished work, when it cannot clone from GitHub.

    Its settings files replace inherited variables, and can choose an environment with secrets, so none is loaded."""
    tool = tmp_path / "bin" / "claude"
    tool.parent.mkdir()
    tool.write_text(f"#!/bin/sh\n{{ env; echo \"$@\"; }} > {tmp_path}/seen\necho https://claude.ai/code/session_1\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("CCR_FORCE_BUNDLE", "1")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_FEATURE_FLAGS", "0")
    run.start_session("prompt", "name", cwd=tmp_path)
    seen = (tmp_path / "seen").read_text().splitlines()
    assert {"CLAUDE_CODE_DISABLE_FEATURE_FLAGS=1", "DISABLE_GROWTHBOOK=1"} <= set(seen)
    assert "CCR_FORCE_BUNDLE=" in seen
    assert "--setting-sources  --settings" in seen[-1]
    assert json.loads(seen[-1].partition("--settings ")[2]) == {"env": {
        "CLAUDE_CODE_DISABLE_FEATURE_FLAGS": "1", "DISABLE_GROWTHBOOK": "1", "CCR_FORCE_BUNDLE": ""}}


def test_managed_settings_refuse_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a policy that outranks the command line switches the upload on again."""
    monkeypatch.setattr(run, "public_head", lambda remote, branch: ("owner/repo", COMMIT))
    monkeypatch.setattr(run, "managed_policy", lambda env: "managed policy is present")
    monkeypatch.setattr(run, "start_session", lambda prompt, name, cwd: pytest.fail("a session was started"))
    assert run.main(["--branch", "topic", "--out", str(tmp_path / "result.json")]) == 2
    assert "managed policy is present" in capsys.readouterr().err


def test_a_session_sees_no_path_of_this_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an absolute path given by an editor reaches the cloud prompt."""
    (tmp_path / "tests").mkdir()
    monkeypatch.chdir(tmp_path)
    given = [str(tmp_path / "tests" / "ci"), "tests/a.py", "./tests/"]
    assert run.manifest_paths(given, root=tmp_path) == ["tests/ci", "tests/a.py", "tests"]
    monkeypatch.chdir(tmp_path / "tests")
    assert run.manifest_paths(["a.py"], root=tmp_path) == ["tests/a.py"]
    for outside in ("/etc/passwd", "../../other/tests", str(tmp_path / "docs")):
        with pytest.raises(run.CloudRunError, match="below tests/"):
            run.manifest_paths([outside], root=tmp_path)


def test_shards_that_started_are_reported_when_another_did_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: one failed start loses the running sessions and the result file, or hides the missing shard."""
    def start(prompt: str, name: str, cwd: Path) -> str:
        if name.endswith(" 2/3"):
            raise run.CloudRunError("refused")
        return f"session_{name[-3]}"

    passed = {**RESULT, "paths": [], "shards": 3, "exit": 0, "failures": [], "counts": {"passed": 2}}
    monkeypatch.setattr(run, "FULL_SUITE_SHARDS", 3)
    monkeypatch.setattr(run, "public_head", lambda remote, branch: ("owner/repo", COMMIT))
    monkeypatch.setattr(run, "managed_policy", lambda env: None)
    monkeypatch.setattr(run, "start_session", start)
    monkeypatch.setattr(run, "read_logs", lambda sessions: {
        session: _log({**passed, "shard": int(session[-1])}) for session in sessions})
    monkeypatch.setattr(run, "POLL_S", 0)
    out = tmp_path / "result.json"
    assert run.main(["--branch", "topic", "--out", str(out)]) == 3
    report = json.loads(out.read_text())
    assert report["counts"] == {"passed": 4}
    assert [shard.get("error") for shard in report["shards"]] == [None, "not started: refused", None]


def test_long_result_survives_a_log_that_dropped_its_beginning(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a shard with many failures is reported as timed out, because the log kept only its newest lines."""
    monkeypatch.setattr(run, "POLL_S", 0)
    lines = _log(RESULT, size=8).splitlines()
    pages = iter([{"s": "\n".join(lines[:12])}, {"s": "\n".join(lines[10:])}])
    results = run.collect(["s"], RUN, deadline=time.monotonic() + 60, read=lambda sessions: next(pages))
    assert results == {"s": RESULT}


def test_result_with_many_failures_fits_the_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a shard with many failures is reported as "no result", because the log dropped its first parts."""
    state, text, start = tmp_path / "state", machinery_path("ci/cloud_tests.sh").read_text(encoding="utf-8"), 'bash "$self" on-host "$@"'
    (state / "runner").mkdir(parents=True)
    rows = [{"test": f"tests/a.py::test_{os.urandom(60).hex()}", "outcome": "failed", "reason": os.urandom(120).hex()} for _ in range(150)]
    (state / "runner" / "result.json").write_text(json.dumps({**RESULT, "failures": rows, "failures_omitted": 5}))
    assert text.count("state=/tmp/cloud-tests ") == 1 and text.count(start) == 1
    (tmp_path / "script.sh").write_text(text.replace("state=/tmp/cloud-tests ", f"state={state} ").replace(start, "true"))
    subprocess.run(["bash", str(tmp_path / "script.sh"), "detached", COMMIT, "1", "1"], check=True, timeout=30)
    events = [f"[t] event {RUN}\n[t] tool_result: CLOUD-TESTS {RUN} {line}" for line in (state / "parts").read_text().splitlines()]
    log = "\n".join(["\n".join(events), "[t] result: x"]).splitlines()[-200:]
    results = run.collect(["s"], RUN, deadline=0, read=lambda sessions: {"s": "\n".join(log)})
    result = results["s"]
    assert result["counts"] == RESULT["counts"] and result["exit"] == 1 and result["failures"] == rows[:len(result["failures"])]
    assert len(result["failures"]) + result["failures_omitted"] == 155


def test_any_branch_is_tested_with_the_script_of_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a branch cut before the last change of the script gives results this tool cannot read."""
    prompts: list[str] = []
    monkeypatch.setattr(run, "public_head", lambda remote, branch: ("owner/repo", "c" * 40 if branch == "main" else COMMIT))
    monkeypatch.setattr(run, "managed_policy", lambda env: None)
    monkeypatch.setattr(run, "start_session", lambda prompt, name, cwd: prompts.append(prompt) or "session_x")
    monkeypatch.setattr(run, "read_logs", lambda sessions: {"session_x": _log(RESULT)})
    monkeypatch.setattr(run, "POLL_S", 0)
    assert run.main(["--branch", "old", "--out", str(tmp_path / "result.json"), "tests/a.py"]) == 1
    assert f"git show {'c' * 40}:lu_machinery/ci/cloud_tests.sh" in prompts[0]
    assert f"bash ../cloud_tests-{RUN}.sh {RUN} {COMMIT} 1 1 tests/a.py" in prompts[0]


def test_help_runs() -> None:
    """Defect class: an option's help text or an import breaks the command at the module path the runbook names."""
    done = subprocess.run([sys.executable, "-m", "lu_machinery.ci.cloud_test_run", "--help"],
                          capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0 and "--branch" in done.stdout


def _script(*arguments: str, remote: str | None) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if name != "CLAUDE_CODE_REMOTE"}
    if remote is not None:
        env["CLAUDE_CODE_REMOTE"] = remote
    return subprocess.run(["bash", str(machinery_path("ci/cloud_tests.sh")), *arguments],
                          env=env, capture_output=True, text=True, timeout=30, check=False)


def test_script_refuses_to_run_outside_a_cloud_session() -> None:
    """Defect class: a worker starts the container setup on one of our own machines."""
    done = _script(RUN, COMMIT, "1", "1", remote=None)
    assert done.returncode == 2 and "only in a Claude cloud session" in done.stderr


@pytest.mark.parametrize("arguments", [
    (), (COMMIT, "1", "1"), (RUN, "main", "1", "1"), (RUN, COMMIT, "1"), (RUN, COMMIT, "one", "1"), (RUN, COMMIT, "0", "2"),
    (RUN, COMMIT, "3", "2")])
def test_script_refuses_an_inexact_target(arguments: tuple[str, ...]) -> None:
    """Defect class: a run is reported for a branch name that moved, or for no shard."""
    done = _script(*arguments, remote="true")
    assert done.returncode == 2 and "usage:" in done.stderr


def test_script_never_hands_out_the_result_of_another_run(tmp_path: Path) -> None:
    """Defect class: asking for the next part starts the tests again, or a new run gets the kept result of another one."""
    state, script = tmp_path / "state", tmp_path / "cloud_tests.sh"
    text = machinery_path("ci/cloud_tests.sh").read_text(encoding="utf-8")
    start = 'setsid nohup bash "$self" detached "$@"'
    assert text.count("state=/tmp/cloud-tests ") == 1 and text.count(start) == 1
    script.write_text(text.replace("state=/tmp/cloud-tests ", f"state={state} ").replace(
        start, f"bash -c 'echo part 1/1 $* >> {state}/parts' -- \"$@\""))

    def call(run_id: str) -> str:
        return subprocess.run(["bash", str(script), run_id, COMMIT, "1", "1"], env={**os.environ, "CLAUDE_CODE_REMOTE": "true"},
                              capture_output=True, text=True, timeout=30, check=True).stdout

    def parts() -> int:
        return len((state / "parts").read_text().splitlines())

    other = "run-ba9876543210"
    assert call(RUN) == f"CLOUD-TESTS {RUN} part 1/1 {COMMIT} 1 1\n"
    (state / "parts").write_text("part 1/1 kept\n")
    assert call(RUN) == f"CLOUD-TESTS {RUN} part 1/1 kept\n"
    assert call(other) == f"CLOUD-TESTS {other} part 1/1 {COMMIT} 1 1\n" and parts() == 1


@pytest.mark.parametrize(("case", "code"), [
    ('<testcase classname="tests.test_a.PlainName" name="test_b"/>', 0),
    ('<testcase classname="tests.test_a" name="test_b"><skipped message="no tool"/></testcase>', 1),
    ('<testcase classname="tests.test_c" name="test_b"/>', 1),
    ('<testcase classname="tests.test_a.test_d" name="test_b"/>', 1),  # tests/test_a/test_d.py, not this file
])
def test_file_without_a_passing_test_fails_the_run(tmp_path: Path, case: str, code: int) -> None:
    """Defect class: a file whose tests all skipped, or never ran, is reported as passed because pytest exits 0."""
    writer = machinery_path("ci/cloud_tests.sh").read_text(encoding="utf-8").split("result.json\" <<'PY'\n")[1].split("\nPY\n")[0]
    (tmp_path / "files").write_text("tests/test_a.py\n")
    for name in ("test_a.py", "test_c.py", "test_a/test_d.py"):
        (tmp_path / "tests" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "tests" / name).touch()
    (tmp_path / "junit.xml").write_text(f"<testsuites><testsuite>{case}</testsuite></testsuites>")
    (tmp_path / "psql").write_text("#!/bin/sh\n")
    (tmp_path / "psql").chmod(0o755)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    done = subprocess.run(
        [sys.executable, "-c", writer, COMMIT, "1", "1", "0", "5", str(tmp_path / "files"), str(tmp_path / "junit.xml"), "true"],
        cwd=tmp_path, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=30, check=True,
    )
    result = json.loads(done.stdout)
    assert result["exit"] == code and [f["test"] for f in result["failures"]] == ["tests/test_a.py"] * code
