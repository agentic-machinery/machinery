"""Review gate, correction turns and supervisor lifecycle: cancel, stop, deadline, crash."""

import concurrent.futures
import contextlib
import hashlib
import json
import os
import selectors
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from lu_machinery.common import task_log_io
from lu_machinery.dispatcher import environment, scratch, store, worker
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.dispatcher.write_boundary import verify as verify_write_boundary
from tests.dispatcher.conftest import SOURCE, await_file, run_git
from tests.helpers.product_tree import configured_roots  # noqa: F401

_SCHEMA_REJECTED = "review_structured_reply_invalid"


@pytest.mark.parametrize("text,model,required,error", [
    ("\nReview details\nVERDICT: APPROVE\n  \t", "file", True, _SCHEMA_REJECTED),
    ("VERDICT: REQUEST_CHANGES", "echo", True, _SCHEMA_REJECTED),
    ("VERDICT: APPROVE\nVERDICT: APPROVE", "echo", True, _SCHEMA_REJECTED),
    ("Review has no decision", "echo", True, _SCHEMA_REJECTED),
    ("VERDICT: APPROVE\nVERDICT: REQUEST_CHANGES", "echo", True, _SCHEMA_REJECTED),
    ("> VERDICT: APPROVE\nI might report VERDICT: APPROVE later", "echo", True, _SCHEMA_REJECTED),
    ("VERDICT: APPROVE", "fail", True, "provider exited unsuccessfully"),
    ("Review has no decision", "fail", True, "provider exited unsuccessfully"),
    ("Review has no decision", "echo", False, None),
])
def test_review_gate_prevents_false_completion_and_preserves_results(sandbox, text, model, required, error):
    """Defect classes: false completion, failure promotion, result corruption and opt-in leakage."""
    # Use the production shared parser and its dependencies in the disposable CLI repo.
    (sandbox.repo / "lu_machinery/fleet/__init__.py").touch()
    (sandbox.repo / "lu_machinery/__init__.py").write_text(f"__path__.append({str(SOURCE / 'lu_machinery')!r})\n")
    dispatched = sandbox.cli(
        "dispatch", "--agent", "sol", "--model", model, "--prompt", text,
        *(["--require-review-verdict", *sandbox.review_target(model)] if required else []),
    )
    task = dispatched.stdout.splitlines()
    record = sandbox.settle(task, expected=1 if error else 0)
    assert record["status"] == ("failed" if error else "done")
    assert record["write_boundary"]["mode"] == "read-only"
    assert record["error"] == error
    assert record.get("schema_rejection_detail") == (
        "structured output is not valid JSON" if error == _SCHEMA_REJECTED else None
    )
    assert record["returncode"] == (17 if model == "fail" else 0)
    assert Path(record["result_file"]).read_bytes() == text.encode()
    assert record["result_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert json.loads(sandbox.cli("status", task[0]).stdout)["status"] == record["status"]
    assert json.loads(sandbox.cli("list", "--status", record["status"]).stdout)[0]["task_id"] == task[0]


@pytest.mark.parametrize(
    "second", ["kept", "changed", "invalid", "ambiguous", "quoted", "meaning", "unconfident"]
)
def test_schemaless_reviewer_missing_verdict_gets_one_correction_turn(sandbox, second):
    """Case 3: a reply from a reviewer that cannot bind a schema, with no recognised VERDICT line, gets one
    format correction. The dormant Muse adapter supplies this protocol through a local stub;
    its model is admitted only in this disposable sandbox, never the production catalog.

    The second reply is accepted only when it is valid findings JSON and keeps the
    first reply's decision. A changed or still-invalid second reply fails closed,
    and there is no third launch.
    """
    catalog_path = sandbox.repo / "lu_machinery/config/model_catalog.yaml"
    catalog = yaml.safe_load(catalog_path.read_text())
    model = "muse-wonder-full-1.0"
    catalog["models"][model].update(lifecycle="active", transports=["native_muse"],
                                     routing_wire_ids={"native_muse": model})
    catalog["seats"]["stub_reviewer"] = {
        "model_id": model, "bindings": ["legacy_review_candidate"], "priority": 100,
        "decision_reference": "schemaless correction fixture",
        "routes": {"native": {
            "legacy_name": model, "route": "muse", "transport": "native_muse", "effort": "high",
            "invocation": ".venv/bin/python -m lu_machinery.dispatch dispatch --agent muse "
                          "--model {wire_id} --effort high --contributor-mode off",
            "review_profiles": ["code"], "capabilities": ["code_review"],
        }},
    }
    catalog["review_candidates"][model] = {
        "role": "legacy_reviewers", "seat": "stub_reviewer", "route_name": "native", "field": "candidate",
    }
    catalog["review_scheduler"]["endpoints"]["muse"]["models"] = [model]
    catalog_path.write_text(yaml.safe_dump(catalog, sort_keys=False))
    findings = (
        '{"schema_version":"code-review-findings.v1",'
        '"overall":{"correctness":"correct","explanation":"No defects.","confidence":0.9,"review_complete":true},'
        '"findings":[]}'
    )
    other = findings.replace('"correctness":"correct"', '"correctness":"incorrect"', 1)
    conflict = findings.replace(
        '"explanation":"No defects."',
        '"explanation":"VERDICT: REQUEST_CHANGES. Cannot approve this change."',
    )
    reply = findings
    if second == "ambiguous":
        first = "VERDICT: APPROVE\n" + findings + "\n" + other
    elif second == "quoted":
        first = "Example only, not my review:\n> " + findings
    elif second == "meaning":
        first = "The change is sound.\n" + conflict
    elif second == "unconfident":
        first = (
            "The change is sound.\n"
            '{"schema_version":"code-review-findings.v1",'
            '"overall":{"correctness":"correct",'
            '"explanation":"VERDICT: REQUEST_CHANGES. Cannot approve this change."},'
            '"findings":[]}'
        )
    elif second == "changed":
        first = "The change is sound.\n" + findings
        reply = other
    elif second == "invalid":
        first = "The change is sound.\n" + findings
        reply = "Still commentary without a verdict."
    else:
        # The strict reader reads it (one bare object) and it attests completion, but it lacks confidence.
        first = findings.replace(',"confidence":0.9', "", 1)
    binary_dir = sandbox.repo.parent / "bin"
    binary_dir.mkdir()
    version = "0.0.0-R1"
    (binary_dir / ".muse-version").write_text(version)
    executable = binary_dir / "muse"
    executable.write_text('#!/bin/sh\nexec "$(dirname "$0")/muse-bin-0.0.0-R1" "$@"\n')
    native = binary_dir / f"muse-bin-{version}"
    first_event = json.dumps({"payload_type": "run.terminal.completed", "payload": {"text": first}})
    correction_event = json.dumps({"payload_type": "run.terminal.completed", "payload": {"text": reply + '\nchanges: "none"'}})
    # The real sandbox permits no host counter writes. The dispatcher already
    # captures stderr across launches, so use it to observe the native calls.
    native.write_text(r'''#!/bin/sh
set -eu
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--prompt-file" ]; then
        shift
        prompt=$(cat "$1")
        break
    fi
    shift
done
printf 'TEST_PROMPT_BEGIN\n%s\nTEST_PROMPT_END\n' "$prompt" >&2
case "$prompt" in
''' + f"*'Keep the same verdict'*) printf '%s\\n' {shlex.quote(correction_event)} ;;\n"
        + f"*) printf '%s\\n' {shlex.quote(first_event)} ;;\nesac\n")
    executable.chmod(0o755)
    native.chmod(0o755)
    home = sandbox.repo.parent / "synthetic-home"
    home.mkdir()
    sandbox.env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
    schema_dir = sandbox.repo / "schemas"
    schema_dir.mkdir(exist_ok=True)
    shutil.copy(SOURCE / "lu_machinery/schemas/code-review-findings.v1.schema.json", schema_dir)
    sandbox.env["PATH"] = str(binary_dir) + os.pathsep + os.defpath
    head = run_git(
        sandbox.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m",
        "authored change\n\nX-Agent: claude/claude-opus-5-5",
    )
    run_git(sandbox.repo, "branch", "review-source", head)
    run_git(sandbox.repo, "push", "origin", "review-source")
    dispatched = sandbox.cli(
        "dispatch", "--agent", "muse", "--model", model,
        "--prompt", "Review the change", "--mode", "read-only",
        "--branch", "review-source", "--require-review-verdict", "--review-profile", "code",
        "--review-author-model", "claude-opus-5-5",
    )
    record = sandbox.settle(dispatched.stdout.splitlines(), expected=0 if second == "kept" else 1)
    launches = 1 if second in {"ambiguous", "quoted"} else 2
    trace = task_log_io.read_task_log_bytes(
        sandbox.tasks / "logs" / f"{record['task_id']}.stderr.log",
    )[0].decode("utf-8")
    frames = trace.split("TEST_PROMPT_BEGIN\n")[1:]
    assert len(frames) == launches
    assert all("\nTEST_PROMPT_END\n" in frame for frame in frames)
    prompts = [frame.split("\nTEST_PROMPT_END\n", 1)[0] for frame in frames]
    if launches == 2:
        correction = prompts[1]
        assert correction.startswith('<rules-core seat="core"')
        assert "</rules-core>" in correction
        assert "Keep the same verdict" in correction
        if second == "unconfident":
            assert "REQUEST_CHANGES" in correction
        else:
            assert first in correction
    if second == "kept":
        assert record["status"] == "done"
        assert json.loads(record["result_file"] and Path(record["result_file"]).read_text())["overall"]["correctness"] == "correct"
    elif second in {"changed", "meaning", "unconfident"}:
        assert record["status"] == "failed"
        assert record["error"] == "review_ambiguous_verdict"
    elif second == "ambiguous":
        assert record["status"] == "failed"
        assert record["error"] == "review_gate_error"
    else:
        assert record["status"] == "failed"
        assert record["error"] == "review_missing_verdict_line"


def _cursor_correction_replay(first, corrected, stderr):
    from lu_machinery.dispatcher.providers import cursor

    record = {"schema_version": 2, "require_review_verdict": True, "review_profile": "code"}

    def reply(text):
        stream = json.dumps({"type": "result", "subtype": "success", "result": text})
        parsed = cursor.parse(stream, stderr, 0, None)
        assert parsed.error is None and parsed.text == text
        return parsed.text

    first = reply(first)
    initial_failure = worker._receipt_failure(record, first)
    assert initial_failure is not None
    correction = worker._format_correction(record, first, 0)
    if correction is None:
        return initial_failure
    _, lock = correction
    return worker._receipt_failure(record, reply(json.dumps(corrected)), lock=lock)


@pytest.mark.parametrize(("provider", "corrected"), [
    ("gemini-a", False), ("gemini-b", False), ("deepseek", True), (None, True)])
def test_a_gemini_api_review_gets_no_second_launch_for_its_format(rejected_findings, provider, corrected):
    """Defect class (#3162): a second launch corrects the reply's format, and its receipt and token count replace
    the model proof and the cost of the review itself."""
    record = {"schema_version": 2, "require_review_verdict": True, "review_profile": "code", "agent": "opencode",
              "provider": provider}
    reply = "The review is finished.\n" + json.dumps({**rejected_findings, "extra": 1}) + "\nVERDICT: CHANGES_REQUESTED"
    assert (worker._format_correction(record, reply, 0) is not None) is corrected


@pytest.fixture
def rejected_findings():
    return {
        "schema_version": "code-review-findings.v1",
        "overall": {
            "correctness": "incorrect",
            "explanation": "A failed reply is recorded as successful.",
            "confidence": 0.9,
            "review_complete": True,
        },
        "findings": [{
            "id": "F1",
            "title": "Failed reply is recorded as successful",
            "body": "The status is set to done even when the provider fails.",
            "priority": "P1",
            "confidence": 0.9,
            "category": "bug",
            "location": {"path": "review.py", "start_line": 1, "end_line": 1, "claim_type": "present"},
            "verbatim": "return 'done'",
            "why_wrong": "Failure becomes success at the CLI.",
            "smallest_fix": "Preserve the failure status.",
            "sources": ["none"],
        }],
    }

@pytest.fixture
def approved_findings(rejected_findings):
    return {
        **rejected_findings,
        "overall": {**rejected_findings["overall"], "correctness": "correct", "explanation": "The change is sound."},
        "findings": [],
    }


# The first 14 strings are quoted verbatim in the round-one review's F1.
_REVIEWER_SUFFIXES = (
    "Not yet complete.",
    "Still reviewing the tests.",
    "I will continue in the next message.",
    "Not done yet.",
    "Review in progress.",
    "More findings to follow.",
    "I ran out of time.",
    "CI is still pending.",
    "I could not read the schema.",
    "This is a draft review.",
    "Перевірку не завершено.",
    "Changes requested.",
    "Request changes please.",
    "Reject.",
)

_RECONSTRUCTED_SUFFIXES = (
    "The last check is still outstanding.",
    "The review has yet to start.",
    "This is a placeholder until I can see the test result.",
    "I cannot sign off on this.",
    "My recommendation is to decline this patch.",
    "I would approve after the fixture passes.",
    "I approve the tests but reject the implementation.",
    "Treat the preceding object as a draft.",
    "My final verdict is __REQUEST_CHANGES__.",
    "Actual outcome is `BLOCKED` until the source is available.",
)


@pytest.mark.parametrize("stderr", ["", "credential-save: EBUSY"], ids=["clean", "stderr-noise"])
@pytest.mark.parametrize(("case", "failure", "suffix"), [
    ("reject", None, ""),
    ("approve-with-suffix", "review_completion_not_attested", "I checked the settlement path."),
    ("approve-with-suffix", "review_completion_not_attested", " I checked the settlement path."),
    ("completion-added", "review_completion_not_attested", ""),
    ("security-added", "review_security_attestation_refused", ""),
    ("security-upgraded", "review_security_attestation_refused", ""),
    ("security-objection-removed", "review_security_attestation_refused", ""),
    ("security-kept", None, ""),
    *(
        pytest.param("approve-with-suffix", "review_completion_not_attested", suffix, id=f"verbatim-{index}")
        for index, suffix in enumerate(_REVIEWER_SUFFIXES, 1)
    ),
    *(
        pytest.param("approve-with-suffix", "review_completion_not_attested", suffix, id=f"reconstructed-{index}")
        for index, suffix in enumerate(_RECONSTRUCTED_SUFFIXES, 1)
    ),
])
def test_same_verdict_first_and_corrected_replies_settle_as_that_verdict(
    approved_findings, rejected_findings, stderr, case, failure, suffix,
):
    """Defect class: a format correction changes the attestation supporting the verdict."""
    from lu_machinery.fleet_comms.review_publication import resolve_verdict_and_evidence

    original = rejected_findings if case == "reject" else approved_findings
    corrected = json.loads(json.dumps(original))
    if case.startswith("security-"):
        original["overall"].pop("confidence")
        if case in {"security-upgraded", "security-objection-removed"}:
            original["overall"]["explanation"] = "SECURITY_VERDICT: FAIL\nThe review has an open concern."
        elif case == "security-kept":
            original["overall"]["explanation"] = "SECURITY_VERDICT: PASS\nThe review is complete."
        if case != "security-objection-removed":
            corrected["overall"]["explanation"] = "SECURITY_VERDICT: PASS\nThe review is complete."
    elif case == "completion-added":
        original["overall"].pop("review_complete")

    first = json.dumps(original)
    if case == "approve-with-suffix":
        first += suffix
    elif case == "reject":
        first = "I finished checking the settlement path.\n\n" + first
    assert resolve_verdict_and_evidence(corrected)[0] == ("CHANGES_REQUESTED" if case == "reject" else "APPROVED")
    assert _cursor_correction_replay(first, corrected, stderr) == failure


@pytest.mark.parametrize("stderr", ["", "credential-save: EBUSY"], ids=["clean", "stderr-noise"])
@pytest.mark.parametrize(("conflict", "completion"), [
    ("changed-verdict", True),
    ("second-json", True),
    ("suffix-verdict", True),
    ("rejection-to-approval", None),
    ("rejection-to-approval", False),
    ("rejection-line-to-approval", None),
    ("blocked-line-to-approval", None),
])
def test_conflicting_first_and_corrected_verdicts_still_fail_ambiguous(
    approved_findings, rejected_findings, stderr, conflict, completion,
):
    """Defect class: format correction accepts conflicting review declarations."""
    if conflict == "changed-verdict":
        first = "I finished checking the settlement path.\n\n" + json.dumps(rejected_findings)
        corrected = {
            **rejected_findings,
            "overall": {
                **rejected_findings["overall"], "correctness": "uncertain", "explanation": "The target is unavailable.",
            },
            "findings": [],
        }
    else:
        corrected = approved_findings
        approval = json.dumps(corrected)
        if conflict == "rejection-to-approval":
            first = "I finished checking the settlement path.\n\n" + json.dumps(rejected_findings)
        elif conflict == "rejection-line-to-approval":
            first = "VERDICT: REQUEST_CHANGES"
        elif conflict == "blocked-line-to-approval":
            first = "VERDICT: BLOCKED"
        elif conflict == "second-json":
            first = f"```json\n{approval}\n```\n\n```json\n{json.dumps(rejected_findings)}\n```"
        else:
            first = approval + "\nVERDICT: REQUEST_CHANGES"
    if completion is None:
        corrected["overall"].pop("review_complete")
    else:
        corrected["overall"]["review_complete"] = completion
    assert _cursor_correction_replay(first, corrected, stderr) == "review_ambiguous_verdict"


def test_review_gate_exception_cannot_leave_supervisor_running(sandbox):
    """Defect class: receipt parser exceptions lose terminal failure or expose exception contents."""
    review = sandbox.repo / "lu_machinery/review"
    review.mkdir(exist_ok=True)
    (review / "__init__.py").touch()
    parser = review / "review_contract.py"
    parser.write_text(
        parser.read_text() + "\n\ndef canonical_receipt_payload(text):\n    raise RuntimeError('sensitive parser diagnostic')\n"
    )
    receipt = (
        '{"schema_version":"code-review-findings.v1","overall":{"correctness":"correct",'
        '"explanation":"No defects.","confidence":0.9},"findings":[]}'
    )
    record = sandbox.settle(
        sandbox.cli(
            "dispatch", "--agent", "sol", "--model", "echo", "--prompt", receipt,
            "--require-review-verdict", *sandbox.review_target("echo"),
        ).stdout.splitlines(),
        expected=1,
    )
    assert record["status"] == "failed"
    assert record["error"] == "review_gate_error"
    assert record["returncode"] == 0
    assert record["finished_at"] is not None
    assert json.loads(Path(record["result_file"]).read_text()) == json.loads(receipt)
    assert "sensitive scanner diagnostic" not in json.dumps(record)


def test_correction_relaunch_build_refusal_settles_as_typed_failure(tmp_path, monkeypatch, rejected_findings):
    """Defect class (#1997): a build refusal on the correction relaunch is recorded as crashed,
    hiding the cause from the resolver and telemetry.

    Exercises real ``cursor.build`` / ``cursor.cli_build`` / ``cursor.admit_build`` through
    ``worker.supervise`` when the Cursor CLI build changes between launch 1 and the correction
    relaunch, verifies the initial-launch refusal path stays unchanged (``never_started_reason``
    set to ``setup_refusal``), and verifies the sibling continuation relaunch path settles as a
    typed failure too.
    """
    from lu_machinery.dispatcher.types import Invocation

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "logs").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    worktree = tmp_path / "tree"
    worktree.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_allowance_reading", lambda _pool: "unknown")
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_in_boundary", lambda _spec: False)
    monkeypatch.setattr(worker.git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(worker.git, "snapshot_delivery", lambda *_a, **_k: {})

    unified_banner = "grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]"
    unknown_banner = "grok 1.0.122 (6601fc1d2a9d) [stable]"
    first_reply = "I finished checking the diff.\n\n" + json.dumps(rejected_findings)
    init_event = json.dumps({"type": "system", "subtype": "init", "model": "grok-4.7-high"})
    result_event = json.dumps({
        "type": "result", "subtype": "success", "result": first_reply, "usage": {"input_tokens": 10},
    })

    def make_cursor_bin(case: str, *, mode: str) -> Path:
        root = tmp_path / f"cursor-{case}"
        bin_dir = root / "bin"
        bin_dir.mkdir(parents=True)
        unified_dir = root / "unified"
        unified_dir.mkdir()
        agent_host = unified_dir / "agent-host-2.0.31-linux-x86_64"
        alias = bin_dir / "cursor-agent"
        if mode == "initial-unqualified":
            agent_host.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(unified_banner)}\n", encoding="utf-8")
            agent_host.chmod(0o755)
            alias.symlink_to(agent_host)
            return bin_dir
        bad_entry = unified_dir / "cursor-agent"
        bad_entry.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(unified_banner)}\n", encoding="utf-8")
        bad_entry.chmod(0o755)
        marker = root / "ran-once"
        if mode == "relaunch-ambiguous":
            after = f"ln -sfn {shlex.quote(str(bad_entry))} {shlex.quote(str(alias))}"
            version_branch = f"printf '%s\\n' {shlex.quote(unified_banner)}"
        else:  # relaunch-unknown: banner switches to legacy 1.x after launch 1
            after = f"printf '1\\n' > {shlex.quote(str(marker))}"
            version_branch = (
                f"if [ -f {shlex.quote(str(marker))} ]; then "
                f"printf '%s\\n' {shlex.quote(unknown_banner)}; "
                f"else printf '%s\\n' {shlex.quote(unified_banner)}; fi"
            )
        agent_host.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            f'if [ "${{1:-}}" = "--version" ]; then {version_branch}; exit 0; fi\n'
            f"{after}\n"
            f"printf '%s\\n' {shlex.quote(init_event)}\n"
            f"printf '%s\\n' {shlex.quote(result_event)}\n",
            encoding="utf-8",
        )
        agent_host.chmod(0o755)
        alias.symlink_to(agent_host)
        return bin_dir

    def run_cursor(task_id: str, bin_dir: Path, *, formal: bool) -> dict:
        monkeypatch.setenv("PATH", os.pathsep.join((str(bin_dir), "/usr/bin", "/bin")))
        prompt = tmp_path / f"{task_id}.prompt"
        prompt.write_bytes(b"Review this change.")
        options = (
            {"branch": "agy/review-target", "require_review_verdict": "True", "review_profile": "code"}
            if formal
            else {"pinned_head": "a" * 40, "require_review_verdict": "True", "review_profile": "code"}
        )
        spec = TaskSpec(task_id, "cursor", "grok-4.7-high", None, "read-only", worktree, prompt,
                        tasks / f"{task_id}.result", options=options)
        record = store.new_record(
            spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
            {"research_owned_path": [], "require_review_verdict": True, "review_profile": "code"},
        )
        record["prompt_file"] = str(tasks / f"{task_id}.prompt")
        path = store.create(record, b"Review this change.")
        worker.supervise(path, options, 10)
        return json.loads(path.read_text())

    # 1. Correction relaunch hits CliBuildError (both ambiguous entry-point and unknown banner transitions).
    for case, expected_code in (
        ("relaunch-ambiguous", "cursor_cli_build_ambiguous"),
        ("relaunch-unknown", "cursor_cli_build_unknown"),
    ):
        settled = run_cursor(case, make_cursor_bin(case, mode=case), formal=False)
        assert settled["status"] == "failed", settled
        assert settled["error"] == f"provider_setup_refused: {expected_code} (CliBuildError)"
        assert settled["never_started_reason"] is None
        assert settled["returncode"] == 0
        assert settled["resolved_model"] == "grok-4.7-high"
        assert settled["usage"] == {"input_tokens": 10}
        assert Path(settled["result_file"]).read_text() == first_reply
        assert str(tmp_path) not in settled["error"]

    # 2. Initial-launch formal-review refusal on unified build stays pre-start setup_refusal.
    initial = run_cursor("initial-unqualified", make_cursor_bin("initial-unqualified", mode="initial-unqualified"), formal=True)
    assert initial["status"] == "failed", initial
    assert initial["error"] == "provider_setup_refused: cursor_cli_build_unqualified (CliBuildError)"
    assert initial["never_started_reason"] == "setup_refusal"
    assert initial["returncode"] is None
    assert initial["usage"] is None
    assert not Path(initial["result_file"]).exists()

    # 3. Sibling relaunch path (AGY continuation) also settles as a typed failure, not crashed.
    class _TypedRelaunchError(ValueError):
        code = "relaunch_setup_blocked"

    build_calls = {"count": 0}

    def fake_build(spec, env, *, launch_prompt=None, conversation=None):
        build_calls["count"] += 1
        if conversation is not None:
            raise _TypedRelaunchError(f"blocked under {tmp_path}/secret")
        return Invocation([sys.executable, "-c", "print('first')"], b"", env, None)

    monkeypatch.setattr(worker.runtime_context, "build", fake_build)
    monkeypatch.setattr(worker.providers, "load", lambda _agent: SimpleNamespace(
        parse=lambda *_a, **_k: worker.ParsedResult("partial", None, None),
    ))
    monkeypatch.setattr(
        worker, "_agy_follow_up",
        lambda _spec, _rec, parsed, *_a, **_k: ("conv-1", parsed),
    )
    cont_prompt = tmp_path / "cont-relaunch.prompt"
    cont_prompt.write_bytes(b"Run task.")
    cont_spec = TaskSpec("cont-relaunch", "agy", "gemini-4-neon-high", None, "workspace-write",
                         worktree, cont_prompt, tasks / "cont-relaunch.result")
    cont_record = store.new_record(cont_spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
                                   {"research_owned_path": []})
    cont_record["prompt_file"] = str(tasks / "cont-relaunch.prompt")
    cont_path = store.create(cont_record, b"Run task.")
    monkeypatch.setattr(worker.scratch, "start", lambda *_a, **_k: None)
    worker.supervise(cont_path, {}, 10)
    cont_settled = json.loads(cont_path.read_text())
    assert build_calls["count"] == 2
    assert cont_settled["status"] == "failed", cont_settled
    assert cont_settled["error"] == "provider_setup_refused: relaunch_setup_blocked (_TypedRelaunchError)"
    assert cont_settled["never_started_reason"] is None
    assert str(tmp_path) not in cont_settled["error"]


def test_nonce_refuses_status_wait_and_cancel(sandbox):
    task = sandbox.dispatch("blocked")
    await_file(sandbox.tasks / f"{task[0]}.started")
    for command in ("status", "wait", "cancel"):
        result = sandbox.cli(command, task[0], "--run-nonce", "stale", expected=2)
        assert result.stderr == "dispatcher: run nonce mismatch\n"
    assert json.loads(sandbox.cli("status", task[0], "--run-nonce", task[1]).stdout)["status"] == "running"
    sandbox.cli("cancel", task[0], "--run-nonce", task[1])


def test_cancel_kills_child_process_group(sandbox):
    task = sandbox.dispatch("tree")
    child = int(await_file(sandbox.tasks / f"{task[0]}.started"))
    grandchild = int(await_file(sandbox.tasks / f"{task[0]}.grandchild"))
    record = json.loads(sandbox.cli("cancel", task[0], "--run-nonce", task[1]).stdout)
    assert record["status"] == "cancelled"
    assert worker._identity(child) is None
    assert worker._identity(grandchild) is None


def test_settling_a_task_terminates_a_descendant_in_another_process_group(sandbox):
    """Defect (#12520): a descendant outside the provider's process group (GNU ``timeout`` puts its child
    in one) or reparented away from it (a double fork) outlived a cancelled task on a Popen-fallback launch."""
    task = sandbox.dispatch("escape")
    own_session = int(await_file(sandbox.tasks / f"{task[0]}.grandchild"))
    daemon = int(await_file(sandbox.tasks / f"{task[0]}.daemon"))
    assert os.getpgid(own_session) != os.getpgid(int(await_file(sandbox.tasks / f"{task[0]}.started")))
    assert worker._identity(own_session) is not None and worker._identity(daemon) is not None
    record = json.loads(sandbox.cli("cancel", task[0], "--run-nonce", task[1]).stdout)
    assert record["status"] == "cancelled"
    assert worker._identity(own_session) is None
    assert worker._identity(daemon) is None


def test_fallback_survivor_recorded_by_a_failed_stop_keeps_the_tree_until_it_exits(sandbox):
    """Defect (#12520): a descendant that left the provider's group and survived the stop was forgotten, so a
    later retry saw the group gone and released the tree under it."""
    ended = subprocess.Popen(["true"])
    ended.wait(timeout=30)
    survivor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    try:
        record = {"launch_mode": "popen-fallback", "provider_pgid": ended.pid,
                  "fallback_survivors": {str(survivor.pid): worker._identity(survivor.pid)}}
        assert worker._provider_alive(record) is True
        survivor.kill()
        survivor.wait(timeout=30)
        assert worker._provider_alive(record) is False
    finally:
        survivor.kill()
        survivor.wait(timeout=30)


def test_failed_fallback_stop_retains_the_worktree_without_settling_it(monkeypatch):
    """Defect (#12520): a scan that could not be completed was read as no descendant, and the tree went."""
    from lu_machinery.orchestration import worker_leftovers

    monkeypatch.setattr(worker, "_end_own_scope", lambda _record: worker_leftovers.StopResult(ok=False, error="x"))
    monkeypatch.setattr(worker.git, "settle_worktree", Mock(side_effect=AssertionError("settled under a live scan")))
    record = {"task_id": "t", "launch_mode": "popen-fallback", "provider_pgid": None}
    worker._reap_settled(record)
    assert (record["worktree_disposition"], record["worktree_disposition_reason"]) == (
        "retained", "provider_liveness_unknown")


def _settle_with_worktree(monkeypatch, tmp_path, state):
    """Settle task ``scratch-task`` against a temporary scratch base, its worktree disposition being ``state``."""
    base = tmp_path / "var-tmp"
    base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)  # the test base is longer than a real one
    monkeypatch.setattr(worker, "_end_own_scope", lambda _record: None)
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    monkeypatch.setattr(worker.git, "settle_worktree", lambda *_args, **_kwargs: {
        "worktree_disposition": state, "worktree_disposition_reason": "clean" if state == "removed" else "dirty"})
    record = {"task_id": "scratch-task", "launch_mode": "scope"}
    return base, record


def test_settlement_stops_a_task_scoped_transient_service(monkeypatch, tmp_path):
    """Defect class: transient service still running after settlement.

    A review-candidate API started with systemd-run stayed up for about 30 hours
    after its task ended, because nothing stopped it at settlement. A service an
    older record lists is still stopped and checked; a unit that is still active
    is not recorded as stopped, and reset-failed is not used.
    """
    from lu_machinery.orchestration import dispatch_isolation as iso

    nonce = "0123456789abcdef0123456789abcdef"
    scope = iso.scope_unit_name("scratch-task", nonce)
    base = tmp_path / "var-tmp"
    base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    record = {
        "task_id": "scratch-task", "launch_mode": "scope", "launch_unit": scope, "run_nonce": nonce,
    }
    # What an older dispatcher's service start left: the unit on the record and in the task scratch.
    unit = f"lu-task-{iso._task_service_tag('scratch-task')}-0123abcd"
    record["task_services"] = [unit]
    (base / "scratch-task").mkdir()
    (base / "scratch-task" / "task-services.txt").write_text(f"{unit}\n")

    live_calls: list[list[str]] = []

    def still_active(argv):
        live_calls.append(list(argv))
        if "reset-failed" in argv:
            raise AssertionError("reset-failed")
        if "is-active" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="active\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    alerts: list[tuple[str, ...]] = []
    foreign = {"task_id": "scratch-task", "task_services": ["lu-worker-not-this-task"]}
    iso.stop_task_services(foreign, run=still_active, alert=lambda *args: alerts.append(args))
    assert foreign["task_service_stops"][-1]["result"] == "refused"
    assert not any("lu-worker-not-this-task" in part for call in live_calls for part in call)
    for other_id in ("scratch-task-", "scratch-task_", "scratch-task."):
        assert iso._service_stem(unit, task_id=other_id) is None
        other = {"task_id": other_id, "task_services": [unit]}
        before = len(live_calls)
        iso.stop_task_services(other, run=still_active, alert=lambda *args: alerts.append(args))
        assert other["task_service_stops"][-1]["result"] == "refused"
        assert len(live_calls) == before

    iso.stop_task_services(record, run=still_active, alert=lambda *args: alerts.append(args))
    assert record["task_service_stops"][-1]["postcondition"] == "false"
    assert any(item[1] == unit for item in alerts)
    assert not any("reset-failed" in part for call in live_calls for part in call)

    stopped: list[list[str]] = []

    def gone(argv):
        stopped.append(list(argv))
        if "is-active" in argv:
            return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    fresh = {
        "task_id": "scratch-task", "launch_mode": "scope", "launch_unit": scope, "run_nonce": nonce,
        "task_services": [unit],
    }
    monkeypatch.setattr(iso, "_systemctl", gone)
    monkeypatch.setattr(worker, "_end_own_scope", lambda _record: None)
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    monkeypatch.setattr(worker.git, "settle_worktree", lambda *_args, **_kwargs: {
        "worktree_disposition": "removed", "worktree_disposition_reason": "clean"})
    suffixed = {
        "task_id": "scratch-task", "launch_mode": "scope", "launch_unit": scope, "run_nonce": nonce,
        "task_services": [f"{unit}.service"],
    }
    iso.stop_task_services(suffixed, run=gone, alert=lambda *args: alerts.append(args))
    assert ["systemctl", "--user", "stop", f"{unit}.service"] in stopped
    assert ["systemctl", "--user", "stop", f"{unit}.service.service"] not in stopped
    assert suffixed["task_service_stops"][-1]["postcondition"] == "true"
    stopped.clear()
    worker._reap_settled(fresh)
    assert ["systemctl", "--user", "stop", f"{unit}.service"] in stopped
    assert fresh["task_service_stops"][-1]["postcondition"] == "true"
    assert "task_service_alert" not in fresh
    again = len(stopped)
    worker._reap_settled(fresh)
    assert len(stopped) == again


def test_settlement_removes_the_task_scratch_including_a_read_only_directory(monkeypatch, tmp_path):
    """Defect class: scratch leak. A settled task whose worktree went left /var/tmp/<task-id> behind, and a
    0500 directory a test left inside it refused deletion. A readable directory without search permission
    (0400, 0600) hid its entries from the walk, so every retry failed the same way (C4)."""
    base, record = _settle_with_worktree(monkeypatch, tmp_path, "removed")
    record["task_scratch"] = scratch.create("scratch-task")
    locked = base / "scratch-task" / "fixture" / "locked"
    locked.mkdir(parents=True)
    (locked / "data").write_bytes(b"x" * 65536)
    for mode in (0o400, 0o600):
        unsearchable = base / "scratch-task" / f"mode-{mode:o}"
        unsearchable.mkdir()
        (unsearchable / "data").write_bytes(b"y" * 4096)
        unsearchable.chmod(mode)
    locked.chmod(0o500)
    base.joinpath("scratch-task").chmod(0o500)
    worker._reap_settled(record)
    assert not (base / "scratch-task").exists(), record.get("task_scratch_disposition_reason")
    assert record["task_scratch_disposition"] == "removed" and record["task_scratch_bytes"] >= 65536


def test_settlement_refuses_a_symlinked_task_scratch_and_leaves_its_target(monkeypatch, tmp_path):
    """Defect class: symlink-following deletion. A symlink at /var/tmp/<task-id> led settlement to delete
    the directory it points to.

    Defect class (CLEANUP-WORKFILES-1118, F1): removing a directory the run did not create. A task id can name
    any entry of the base, so an entry already at the name is never adopted, and a directory swapped in before
    the run held its own is accepted only when it is the fresh, empty, private directory the run would have had.
    """
    base, record = _settle_with_worktree(monkeypatch, tmp_path, "removed")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("kept")
    (base / "scratch-task").symlink_to(target, target_is_directory=True)
    worker._reap_settled(record)
    assert (base / "scratch-task").is_symlink() and (target / "keep").read_text() == "kept"
    assert record["task_scratch_disposition"] == "refused"
    assert record["worktree_disposition"] == "removed"  # the refusal never fails settlement
    (base / "lu").mkdir()  # another service's directory at a task id's name
    (base / "lu" / "shared").write_text("other service")
    for taken in ("scratch-task", "lu"):
        with pytest.raises(FileExistsError):
            scratch.create(taken)
    created = scratch.create("fresh-task")
    info = (base / "fresh-task").stat()
    assert info.st_mode & 0o777 == 0o700 and (created["dev"], created["ino"]) == (info.st_dev, info.st_ino)
    for recorded in (None, {**created, "path": str(base / "lu")}, {**created, "dev": True}):
        other = {"task_id": "lu", "launch_mode": "scope", "task_scratch": recorded}
        worker._settle_task_scratch(other)
        assert other["task_scratch_disposition"] == "refused" and (base / "lu" / "shared").exists()
    real_mkdir = os.mkdir

    def swapped(name, mode=0o777, *, dir_fd=None):  # another process fills the name before the run holds it
        real_mkdir(name, mode, dir_fd=dir_fd)
        os.close(os.open(f"{name}/planted", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=dir_fd))

    monkeypatch.setattr(scratch.os, "mkdir", swapped)
    with pytest.raises(ValueError, match="not a fresh private directory"):
        scratch.create("swapped-task")
    # F13: a TMPDIR too long for a Unix socket below it is refused before anything is created, with its reason.
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", len(str(base)) + 1 + len("short-id"))
    with pytest.raises(ValueError, match="budget that leaves room for Unix sockets"):
        scratch.create("short-id-but-longer")
    assert not (base / "short-id-but-longer").exists()


def test_task_scratch_goes_once_the_provider_is_proven_gone_whatever_the_worktree(monkeypatch, tmp_path):
    """Defect class: temp leak (CLEANUP-WORKFILES-1118). The scratch is the write worker's TMPDIR, so keeping it
    with a worktree retained for unpublished work kept its temp files for good.

    Defect class (F9): deleting it under a provider that may still run. Only a fresh proof from the run's own
    identity removes it, never a recorded disposition: a hold or damaged-record reason written while the
    provider ran, or a supervisor that died first, still gets the probe, and a stale liveness reason is
    probed again even when the worktree is gone.
    """
    base, record = _settle_with_worktree(monkeypatch, tmp_path, "retained")
    record["task_scratch"] = scratch.create("scratch-task")
    (base / "scratch-task" / "pytest-of-user").write_bytes(b"x" * 65536)
    worker._reap_settled(record)
    assert not (base / "scratch-task").exists()
    assert record["task_scratch_disposition"] == "removed" and record["task_scratch_bytes"] >= 65536
    for reason in ("retention_hold", "task_record_damaged", None):
        for alive in (True, None):
            monkeypatch.setattr(worker, "_provider_alive", lambda _record, alive=alive: alive)
            held = {"task_id": "scratch-task", "status": "crashed", "worktree_disposition_reason": reason,
                    "launch_mode": "scope", "task_scratch": scratch.create("scratch-task")}
            (base / "scratch-task" / "in-use").write_text("live")
            assert scratch.pending(held)
            worker._settle_task_scratch(held)
            assert (base / "scratch-task" / "in-use").read_text() == "live"
            assert (held["task_scratch_disposition"], held["task_scratch_disposition_reason"]) == (
                "retained", "the provider is not proven gone")
            assert scratch.pending(held)
            shutil.rmtree(base / "scratch-task")
    # This pass's own verdict that the provider may run keeps the scratch even if a later probe would pass.
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    stale = {"task_id": "scratch-task", "status": "done", "worktree_disposition": "retained", "launch_mode": "scope",
             "worktree_disposition_reason": "provider_processes_alive", "task_scratch": scratch.create("scratch-task")}
    worker._settle_task_scratch(stale, liveness_kept=True)
    assert stale["task_scratch_disposition"] == "retained" and (base / "scratch-task").is_dir()
    # A fallback launch's tree is never proven gone, so no pass (its supervisor's, the hourly sweep's, crash
    # recovery's) releases its scratch, whatever the probe says: it is kept for tmp_sweep's settled-task rule.
    for fallback_reason in ("provider_liveness_unknown", "borrowed_worktree", None):
        fallback = {**stale, "launch_mode": "popen-fallback", "worktree_disposition_reason": fallback_reason}
        worker._settle_task_scratch(fallback)
        assert (fallback["task_scratch_disposition"], fallback["task_scratch_disposition_reason"]) == (
            "kept", "a fallback launch's process tree is never proven gone; kept for tmp_sweep's settled-task rule")
        assert (base / "scratch-task").is_dir() and not scratch.pending(fallback)
    # The scratch holds task-services.txt, the list of services still to stop: one not proven stopped keeps it.
    for stops in ([{"unit": "u", "postcondition": "false"}], [{"unit": "", "postcondition": "unknown"}], "damaged"):
        unstopped = {**stale, "task_service_stops": stops}
        worker._settle_task_scratch(unstopped)
        assert (unstopped["task_scratch_disposition"], unstopped["task_scratch_disposition_reason"]) == (
            "retained", "task services not proven stopped")
        assert (base / "scratch-task").is_dir()
    # A scope launch's later sweep pass probes again, whatever the stale reason, and the gone provider releases it.
    stale["task_service_stops"] = [{"unit": "u", "postcondition": "true"}]
    # F19: a service registered after the earlier stop is read from the scratch once the provider is proven gone,
    # never before, and is stopped and checked before removal. One still active, or still deactivating after a
    # failed stop (is-active exit 3), keeps the scratch.
    from lu_machinery.orchestration import dispatch_isolation as iso

    late = f"lu-task-{iso._task_service_tag('scratch-task')}-89abcdef"
    (base / "scratch-task" / "task-services.txt").write_text(f"{late}\n")
    alerts: list[tuple[str, ...]] = []
    monkeypatch.setattr(iso, "_publish_task_service_alert", lambda *args: alerts.append(args))
    for code, state in ((0, "active"), (3, "deactivating")):
        calls: list[list[str]] = []
        monkeypatch.setattr(iso, "_systemctl", lambda argv, code=code, state=state, calls=calls: calls.append(
            list(argv)) or subprocess.CompletedProcess(argv, 1 if "stop" in argv else code, stdout=f"{state}\n",
                                                       stderr=""))
        for alive, expected in ((True, "the provider is not proven gone"), (False, "task services not proven stopped")):
            monkeypatch.setattr(worker, "_provider_alive", lambda _record, alive=alive: alive)
            registered = {**stale, "task_service_stops": list(stale["task_service_stops"])}
            worker._settle_task_scratch(registered)
            assert (registered["task_scratch_disposition"], registered["task_scratch_disposition_reason"]) == (
                "retained", expected), state
            assert (base / "scratch-task").is_dir() and bool(calls) is (not alive)
        assert ["systemctl", "--user", "stop", f"{late}.service"] in calls
    assert len(alerts) == 2  # one alert for each record whose service was left running
    (base / "scratch-task" / "task-services.txt").unlink()
    worker._settle_task_scratch(stale)
    assert stale["task_scratch_disposition"] == "removed" and not (base / "scratch-task").exists()
    assert not scratch.pending(stale)


def test_settlement_keeps_a_scratch_holding_a_socket_fifo_agent_entry_or_held_path_whole(monkeypatch, tmp_path):
    """Defect (2026-11-18): an age-only temp cleanup deleted a tmux server's socket directory and stranded the
    live server. A server finds its socket or FIFO by path, so a scratch holding one (including a tmux-*/ssh-*
    socket directory) or anything another live process holds stays whole; the sweep retries it.

    Defect class (F4): a holder matched by name misses a file literally named ``report (deleted)``, which /proc
    spells like an unlinked one, and a process view misses a file a surviving thread holds after its leader
    exited. Holders are matched by device and inode, through each thread's view too.
    """
    _settle_with_worktree(monkeypatch, tmp_path, "removed")
    (tmp_path / "linked").symlink_to(tmp_path, target_is_directory=True)
    base = tmp_path / "linked" / "var-tmp"  # /proc names the real path; the base is reached through a link
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    tree = base / "scratch-task"

    def settle(expected):
        record = {"task_id": "scratch-task", "status": "done", "launch_mode": "scope", "task_scratch": identity}
        worker._settle_task_scratch(record)
        assert record["task_scratch_disposition"] == expected, record
        return record

    identity = scratch.create("scratch-task")
    (tree / "pytest-of-user").mkdir()
    (tree / "pytest-of-user" / "junk").write_bytes(b"j" * 65536)
    (tree / "agents" / "tmux-1000").mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with listener:
        monkeypatch.chdir(tree / "agents" / "tmux-1000")  # bind by relative name: the base can exceed sun_path
        listener.bind("default")
        listener.listen(1)
        monkeypatch.chdir(tmp_path)
        record = settle("in_use")
        assert "socket or FIFO" in record["task_scratch_disposition_reason"]
        assert scratch.pending(record) and (tree / "pytest-of-user" / "junk").exists()
        monkeypatch.chdir(tree / "agents" / "tmux-1000")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect("default")  # the live server is still reachable
        monkeypatch.chdir(tmp_path)
    shutil.rmtree(tree / "agents")
    os.mkfifo(tree / "pytest-of-user" / "pipe")
    settle("in_use")
    (tree / "pytest-of-user" / "pipe").unlink()
    held = tree / "report (deleted)"
    held.write_text("open")
    # The first holder keeps the file in its main thread; the second in a thread that outlives its leader.
    for code in ("import sys, time; f = open(sys.argv[1]); print(flush=True); time.sleep(120)",
                 ("import ctypes, sys, threading, time\n"
                  "ready = threading.Event()\n"
                  "def hold():\n    f = open(sys.argv[1]); ready.set(); time.sleep(120)\n"
                  "threading.Thread(target=hold).start(); ready.wait(); print(flush=True)\n"
                  "ctypes.CDLL(None).pthread_exit(None)\n")):
        holder = subprocess.Popen([sys.executable, "-c", code, str(held)], stdout=subprocess.PIPE)
        try:
            assert holder.stdout is not None
            with selectors.PollSelector() as selector:
                selector.register(holder.stdout, selectors.EVENT_READ)
                ready = selector.select(30)
            assert ready and holder.stdout.readline() == b"\n", "the holder never reported its open file"
            record = settle("in_use")
            assert record["task_scratch_disposition_reason"].endswith("1 live process(es) hold part of it")
            assert held.read_text() == "open"
        finally:
            holder.kill()
            holder.wait(timeout=30)
            holder.stdout.close()
    # A file hard-linked in from outside (a package cache's link) keeps its outside name and data. A process that
    # opened it through the scratch name holds a scratch path and keeps the scratch; one that opened it through
    # the outside name holds nothing removal takes.
    held.unlink()
    cache = tmp_path / "cache.so"
    cache.write_bytes(b"c" * 4096)
    os.link(cache, tree / "linked.so")
    code = "import sys, time; f = open(sys.argv[1]); print(flush=True); time.sleep(120)"
    for opened, expected in ((tree / "linked.so", "in_use"), (cache, "removed")):
        holder = subprocess.Popen([sys.executable, "-c", code, str(opened)], stdout=subprocess.PIPE)
        try:
            assert holder.stdout is not None
            with selectors.PollSelector() as selector:
                selector.register(holder.stdout, selectors.EVENT_READ)
                ready = selector.select(30)
            assert ready and holder.stdout.readline() == b"\n", "the holder never reported its open file"
            record = settle(expected)
        finally:
            holder.kill()
            holder.wait(timeout=30)
            holder.stdout.close()
    assert not tree.exists() and record["task_scratch_bytes"] >= 65536 and cache.read_bytes() == b"c" * 4096
    for name in ("ssh-XXXXabcd", "tmux-1000"):  # plain files with agent prefixes are not rendezvous (#1994)
        task_id = f"plain-{name}"
        identity = scratch.create(task_id)
        (base / task_id / name).write_text("")
        record = {"task_id": task_id, "status": "done", "launch_mode": "scope", "task_scratch": identity}
        worker._settle_task_scratch(record)
        assert record["task_scratch_disposition"] == "removed" and not (base / task_id).exists()
    for name in ("tmux-task", "ssh-task"):  # a task id with an agent prefix names the scratch, not an entry in it
        identity = scratch.create(name)
        record = {"task_id": name, "status": "done", "launch_mode": "scope", "task_scratch": identity}
        worker._settle_task_scratch(record)
        assert record["task_scratch_disposition"] == "removed" and not (base / name).exists()


def test_scratch_retry_survives_malformed_record_fields_and_keeps_partial_bytes(monkeypatch, tmp_path):
    """Defect class (F12): a damaged record stopped the scheduled sweep or passed for proof. An array disposition or
    status raised TypeError in a membership test, ending the pass before later records; such fields now read as
    final or live. A recorded cgroup under the wrong parent made a missing cgroup file read as an exited provider,
    and so did a missing or empty one, through a unit not bound to the task and run nonce, or a stale unit while a
    scope of the same task and run nonce under a fresh token still ran. An out-of-range process-group id raised
    OverflowError and ended the sweep.

    Defect class (F10): bytes lost from the receipt. A removal that failed partway reported no bytes for the tree it
    had found. The receipt is what the pass that recorded it found before removal, so a partial pass keeps it.
    """
    from lu_machinery.orchestration import dispatch_isolation as iso

    base, _record = _settle_with_worktree(monkeypatch, tmp_path, "removed")
    (tmp_path / "tasks").mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    identity = scratch.create("scratch-task")
    for damaged in ({"task_scratch_disposition": ["failed"]}, {"status": ["done"]}, {"status": None},
                    {"status": "corrupt"}, {"task_scratch_disposition": {"in_use": 1}}):
        record = {"task_id": "scratch-task", "status": "done", "task_scratch": identity, **damaged}
        assert not scratch.pending(record)
        assert not worker._holds_task_caches(record) or "status" not in damaged
    for damaged in ({"status": ["done"]}, {"status": "corrupt"}, {"worktree_disposition_reason": ["dirty"]}):
        assert not worker._unsettled({"task_id": "t", "status": "done", "worktree_disposition": "retained",
                                      **damaged})
        if "status" in damaged:  # read as live: nothing is walked or removed
            assert worker._clear_task_caches({"task_id": "t", **damaged}) is False
    assert not worker._same_tree(["damaged"], str(tmp_path)) and not worker._same_tree(str(tmp_path), 123)
    # A recorded cgroup proves exit only as this launch's own scope; anything else is unknown, never gone.
    monkeypatch.undo()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setattr(worker, "_end_own_scope", lambda _record: None)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    nonce = "0123456789abcdef0123456789abcdef"
    unit = iso.scope_unit_name("scratch-task", nonce)
    launch = {"task_id": "scratch-task", "run_nonce": nonce, "launch_mode": "scope", "launch_unit": unit}
    canonical = iso.scope_cgroup(unit, uid=os.getuid())
    for cgroup in (f"/nonexistent-parent/{unit}.scope", f"{canonical}/..", ["damaged"], [], ""):
        assert worker._provider_alive({**launch, "launch_cgroup": cgroup}) is None
    # The unit is bound to the task and run nonce before either lookup, so an unbound one is never looked up.
    with monkeypatch.context() as bound:
        bound.setattr(worker, "_scope_cgroups", lambda _unit: pytest.fail("an unbound unit was looked up"))
        bound.setattr(worker, "_run_scope_cgroups", lambda *_args: pytest.fail("an unbound unit's run was looked up"))
        for unbound in (iso.scope_unit_name("other-task", nonce), iso.scope_unit_name("scratch-task", "f" * 32),
                        f"lu-worker-scratch-task-{nonce}", ["damaged"], None):
            for cgroup in ({}, {"launch_cgroup": None}, {"launch_cgroup": []}, {"launch_cgroup": canonical}):
                assert worker._provider_alive({**launch, "launch_unit": unbound, **cgroup}) is None
    cgroup_v2 = Path("/sys/fs/cgroup/cgroup.controllers").exists()
    if cgroup_v2:  # a gone canonical scope still proves exit
        assert worker._provider_alive({**launch, "launch_cgroup": canonical}) is False
    # A re-dispatch that reuses the run nonce gets a fresh token: the recorded scope's absence proves nothing while
    # another scope of this task and run nonce, whatever its token, holds a process (F12, round 1).
    slice_dir = canonical.rpartition("/")[0]
    sibling, foreign = iso.scope_unit_name("scratch-task", nonce), iso.scope_unit_name("other-task", nonce)
    with monkeypatch.context() as listed:
        listed.setattr(worker.os, "listdir", lambda path: [f"{sibling}.scope", f"{foreign}.scope", sibling, "x.scope"]
                       if path == "/sys/fs/cgroup" + slice_dir else pytest.fail(f"listed {path}"))
        assert worker._run_scope_cgroups(unit, "scratch-task", nonce) == [f"{slice_dir}/{sibling}.scope"]
    with monkeypatch.context() as unlisted:
        unlisted.setattr(worker, "_run_scope_cgroups", lambda *_args: None)  # the slice cannot be listed
        assert worker._provider_alive({**launch, "launch_cgroup": canonical}) is None
    if cgroup_v2:
        own = next(line.split("::", 1)[1] for line in Path("/proc/self/cgroup").read_text().splitlines()
                   if line.startswith("0::"))
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            with monkeypatch.context() as live:
                live.setattr(worker, "_run_scope_cgroups", lambda *_args: [own])  # a sibling scope with a live process
                assert worker._provider_alive({**launch, "launch_cgroup": canonical}) is True
        finally:
            holder.kill()
            holder.wait(timeout=30)
    # F18: a damaged process-group id is unknown liveness, never an OverflowError that ends the sweep.
    for pgid in (2**63, -1, 0, "12", True, 1.5):
        assert worker._provider_alive({"task_id": "t", "launch_mode": "popen-fallback", "provider_pgid": pgid}) is None
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)
    # A damaged record is skipped, and the sweep still reaches the records after it.
    reached = []
    real_settle_left = worker._settle_left

    def settle_left(record, salvage, borrower_paths):
        reached.append(record.get("task_id"))
        real_settle_left(record, salvage, borrower_paths)

    damaged_records = [
        {"schema_version": 2, "task_id": "bad-path", "status": "done", "worktree_path": ["bad"]},
        {"schema_version": 2, "status": "done", "task_scratch": identity},
        {"schema_version": 2, "task_id": "healthy", "status": "done"},
        {"schema_version": 2, "task_id": "active", "status": "running"},
    ]
    monkeypatch.setattr(worker.store, "list_tasks", lambda: damaged_records)
    monkeypatch.setattr(worker, "_observe", lambda record: record)
    monkeypatch.setattr(worker, "_settle_left", settle_left)
    worker.settle_left_worktrees()
    assert reached == ["bad-path", None, "healthy"]
    # Mount information a later pass may read is retried, a proven mount is final, at every check.
    locked = base / "scratch-task" / "locked"
    locked.mkdir()
    info = locked.stat()
    held = os.open(base / "scratch-task", os.O_RDONLY | os.O_DIRECTORY)
    try:
        device, mount_id = info.st_dev, scratch.task_scratch.fd_mount_id(held)
        with monkeypatch.context() as unavailable:
            unavailable.setattr(scratch.task_scratch, "fd_mount_id", lambda _fd: None)
            with pytest.raises(scratch.task_scratch.ContainmentError) as error:
                scratch._grant_owner_rwx(held, "locked", info, device=device, mount_id=mount_id)
        assert scratch._census_outcome(error.value) == "failed"
        with pytest.raises(scratch.task_scratch.ContainmentError) as error:
            scratch._grant_owner_rwx(held, "locked", info, device=device, mount_id=mount_id + 1)
        assert scratch._census_outcome(error.value) == "refused"
    finally:
        os.close(held)
    locked.rmdir()
    real_remove = scratch.task_scratch._remove_invocation_dir
    for error in (scratch.task_scratch.ContainmentError("mount information unavailable for the namespace"),
                  scratch.task_scratch.ContainmentError("refusing to repair permissions across a mount at 'x'")):
        monkeypatch.setattr(scratch.task_scratch, "_remove_invocation_dir",
                            lambda *_args, error=error, **_kwargs: (_ for _ in ()).throw(error))
        record = {"task_id": "scratch-task", "status": "done", "launch_mode": "scope", "task_scratch": identity}
        worker._settle_task_scratch(record)
        assert record["task_scratch_disposition"] == "failed" and scratch.pending(record)  # the census re-judges
    (base / "scratch-task" / "first").write_bytes(b"a" * 65536)
    (base / "scratch-task" / "second").write_bytes(b"b" * 65536)

    def fails_partway(namespace_fd, name, **_kwargs):
        os.unlink(f"{name}/first", dir_fd=namespace_fd)
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(scratch.task_scratch, "_remove_invocation_dir", fails_partway)
    record = {"task_id": "scratch-task", "status": "done", "launch_mode": "scope", "task_scratch": identity}
    worker._settle_task_scratch(record)
    assert record["task_scratch_disposition"] == "failed" and scratch.pending(record)
    assert record["task_scratch_bytes"] >= 2 * 65536  # what the failed pass found, its partial removal included
    monkeypatch.setattr(scratch.task_scratch, "_remove_invocation_dir", real_remove)
    worker._settle_task_scratch(record)
    assert record["task_scratch_disposition"] == "removed", record["task_scratch_disposition_reason"]
    assert not (base / "scratch-task").exists() and 65536 <= record["task_scratch_bytes"] < 2 * 65536


def test_settlement_removes_only_recreatable_caches_from_the_task_output_directories(sandbox):
    """Defect (C-4946(a)): settled tasks kept venv, node_modules and __pycache__ copies in their .artifacts and
    .evidence directories for good. Settlement and the scheduled sweep remove those caches from a finished
    task only, keep every other file, and remove a cache-named link without following it.

    Defect (PR298-F3): the hourly sweep walked both output trees of every finished task on every run,
    long after settlement had found them empty. Settlement's empty result ends those walks; only
    recorded residue is retried."""
    task = sandbox.dispatch("blocked")
    await_file(sandbox.tasks / f"{task[0]}.started")
    artifacts, evidence = sandbox.tasks / f"{task[0]}.artifacts", sandbox.tasks / f"{task[0]}.evidence"
    caches = [artifacts / "venv", artifacts / "node_modules", artifacts / "probe/__pycache__"]
    for cache in caches:
        (cache / "sub").mkdir(parents=True)
        (cache / "sub/file").write_text("re-creatable")
    kept = {artifacts / "run.log": "log", artifacts / "probe/result.json": "{}", evidence / "receipt.json": "{}"}
    evidence.mkdir()
    for path, text in kept.items():
        path.write_text(text)
    elsewhere = sandbox.tasks.parent / "linked-cache"
    elsewhere.mkdir()
    (elsewhere / "outside.txt").write_text("not the task's")
    (evidence / ".cache").symlink_to(elsewhere, target_is_directory=True)

    sandbox.sweep()
    assert all((cache / "sub/file").exists() for cache in caches)
    assert (evidence / ".cache").is_symlink()

    (sandbox.tasks / f"{task[0]}.release").touch()
    record = sandbox.settle(task)
    assert record["status"] == "done" and record["task_cache_residue"] == []
    assert not any(os.path.lexists(cache) for cache in [*caches, evidence / ".cache"])
    assert {path: path.read_text() for path in kept} == kept
    assert (elsewhere / "outside.txt").read_text() == "not the task's"

    # The sweep does not walk a task whose settlement found no caches left.
    (artifacts / ".venv/lib").mkdir(parents=True)
    sandbox.sweep()
    assert (artifacts / ".venv/lib").is_dir()
    # Recorded residue is retried and, once removed, recorded as gone.
    _record_residue(sandbox, task, [f"{task[0]}.artifacts/.venv: PermissionError"])
    sandbox.sweep()
    assert not (artifacts / ".venv").exists()
    assert json.loads((sandbox.tasks / f"{task[0]}.json").read_text())["task_cache_residue"] == []
    # A record without a result (settled before results were recorded) is walked once and gets one.
    disk = json.loads((sandbox.tasks / f"{task[0]}.json").read_text())
    del disk["task_cache_residue"]
    (sandbox.tasks / f"{task[0]}.json").write_text(json.dumps(disk))
    sandbox.sweep()
    assert json.loads((sandbox.tasks / f"{task[0]}.json").read_text())["task_cache_residue"] == []
    assert {path: path.read_text() for path in kept} == kept


def test_cache_result_is_recorded_only_once_the_provider_is_proven_gone(monkeypatch, tmp_path):
    """Defect class (PR298-F3): an empty cache result that ends the hourly walks was recorded while the
    provider could still write a cache, or never recorded for a record without one, so its walks never
    ended. A live or unknown provider leaves no result and the sweep keeps the task; a gone provider
    records the empty result, and the sweep then decides without a walk."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    cache = tmp_path / "task-1.artifacts" / "node_modules"
    cache.mkdir(parents=True)
    record = {"task_id": "task-1", "status": "done", "provider_pgid": os.getpgrp()}  # this live group
    assert worker._holds_task_caches(record)  # no recorded result yet
    assert worker._clear_task_caches(record) is False
    assert not cache.exists() and "task_cache_residue" not in record
    assert worker._holds_task_caches(record)

    record["task_cache_residue"] = [f"{cache}: PermissionError"]
    assert worker._clear_task_caches(record) is True and "task_cache_residue" not in record

    record["provider_pgid"] = None  # the provider is proven gone
    assert worker._clear_task_caches(record) is True and record["task_cache_residue"] == []
    walks = []
    monkeypatch.setattr(worker, "_task_caches", lambda *args, **kwargs: walks.append(args) or ([], []))
    assert not worker._holds_task_caches(record) and walks == []


def _record_residue(sandbox, task, residue: list[str]) -> None:
    """Record cache residue on a settled task, as a failed removal would, so the sweep retries it."""
    path = sandbox.tasks / f"{task[0]}.json"
    record = json.loads(path.read_text())
    record["task_cache_residue"] = residue
    path.write_text(json.dumps(record))


def _owner_rwx(path: Path) -> None:
    """Give owner rwx so a failed case cannot leave a mode-0555 tree for tmp cleanup."""
    if path.is_symlink() or not path.exists():
        return
    path.chmod(0o755)
    if path.is_dir():
        for child in path.iterdir():
            _owner_rwx(child)


def test_settlement_removes_a_read_only_cache_subtree(sandbox):
    """Defect class: read-only cache residue. A cache directory whose children are mode 0555
    (the Go module-cache layout) made removal raise PermissionError, so the residue was
    retried every hour and never cleared. Settlement and the hourly sweep remove that tree
    from a finished task, leave an active task's tree in place, and do not change a sibling
    directory's mode or a file outside the task outputs."""
    task = sandbox.dispatch("blocked")
    await_file(sandbox.tasks / f"{task[0]}.started")
    artifacts, evidence = sandbox.tasks / f"{task[0]}.artifacts", sandbox.tasks / f"{task[0]}.evidence"
    evidence.mkdir()
    (evidence / "receipt.json").write_text("{}")
    trees = []
    for root_name, cache_name in ((artifacts, ".cache"), (evidence, "pip-cache")):
        sub = root_name / cache_name / "ro" / "sub"
        sub.mkdir(parents=True)
        (sub / "mod").write_text("module")
        (root_name / cache_name / "ro").chmod(0o555)
        sub.chmod(0o555)
        trees.append(root_name / cache_name)
    (artifacts / "run.log").write_text("log")
    sibling = artifacts / "notes"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep")
    outside = sandbox.tasks.parent / "outside-keep.txt"
    outside.write_text("outside")
    try:
        sibling.chmod(0o555)
        sandbox.sweep()
        assert all((tree / "ro/sub/mod").read_text() == "module" for tree in trees)
        assert sibling.stat().st_mode & 0o777 == 0o555

        (sandbox.tasks / f"{task[0]}.release").touch()
        record = sandbox.settle(task)
        assert record["status"] == "done"
        assert [tree.exists() for tree in trees] == [False, False], record.get("task_cache_residue")
        assert record["task_cache_residue"] == []
        for root_name, cache_name in ((artifacts, ".cache"), (evidence, "pip-cache")):
            sub = root_name / cache_name / "ro" / "sub"
            sub.mkdir(parents=True)
            (sub / "mod").write_text("module")
            (root_name / cache_name / "ro").chmod(0o555)
            sub.chmod(0o555)
        _record_residue(sandbox, task, [f"{task[0]}.artifacts/.cache: PermissionError"])
        sandbox.sweep()
        disk = json.loads((sandbox.tasks / f"{task[0]}.json").read_text())
        assert [tree.exists() for tree in trees] == [False, False], disk.get("task_cache_residue")
        assert disk["task_cache_residue"] == []
        assert (artifacts / "run.log").read_text() == "log"
        assert (evidence / "receipt.json").read_text() == "{}"
        assert (sibling / "keep.txt").read_text() == "keep"
        assert sibling.stat().st_mode & 0o777 == 0o555
        assert outside.read_text() == "outside"
    finally:
        _owner_rwx(sibling)
        for tree in trees:
            _owner_rwx(tree)


def test_settlement_leaves_an_empty_cache_inside_a_read_only_non_cache_parent(sandbox, monkeypatch):
    """Defect class: empty cache directory and hourly residue under a read-only non-cache parent.

    A cache directory inside an owner-read-only parent that is not itself a cache cannot be
    unlinked without chmod on that parent. Settlement removes the cache contents, leaves the
    empty directory, does not change the parent's mode, and does not record
    ``task_cache_residue``. The hourly sweep does not record one either.
    """
    task = sandbox.dispatch("blocked")
    await_file(sandbox.tasks / f"{task[0]}.started")
    artifacts = sandbox.tasks / f"{task[0]}.artifacts"
    evidence = sandbox.tasks / f"{task[0]}.evidence"
    evidence.mkdir()
    (evidence / "receipt.json").write_text("{}")
    parent = artifacts / "notes"
    payload = parent / ".cache" / "ro" / "sub"
    payload.mkdir(parents=True)
    (payload / "mod").write_text("module")
    (artifacts / "run.log").write_text("log")
    (parent / ".cache" / "ro").chmod(0o555)
    payload.chmod(0o555)
    cache = parent / ".cache"
    try:
        parent.chmod(0o555)
        # RV298-F1: a listed mount below the cache must retain its payload and parent mode.
        with monkeypatch.context() as mounted:
            mounted.setattr(worker.task_scratch, "mount_points", lambda: frozenset({str(payload)}))
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with pytest.raises(worker.task_scratch.ContainmentError, match="mount point"):
                    worker._remove_cache_entry(fd, ".cache")
            finally:
                os.close(fd)
        assert (payload / "mod").read_text() == "module"
        assert parent.stat().st_mode & 0o777 == 0o555
        sandbox.sweep()
        assert (payload / "mod").read_text() == "module"
        assert parent.stat().st_mode & 0o777 == 0o555

        (sandbox.tasks / f"{task[0]}.release").touch()
        record = sandbox.settle(task)
        assert record["status"] == "done"
        assert cache.is_dir() and not any(cache.iterdir()), record.get("task_cache_residue")
        assert record["task_cache_residue"] == []
        assert parent.stat().st_mode & 0o777 == 0o555
        assert (artifacts / "run.log").read_text() == "log"
        assert (evidence / "receipt.json").read_text() == "{}"

        _record_residue(sandbox, task, [f"{task[0]}.artifacts/notes/.cache: PermissionError"])
        sandbox.sweep()
        disk = json.loads((sandbox.tasks / f"{task[0]}.json").read_text())
        assert cache.is_dir() and not any(cache.iterdir()), disk.get("task_cache_residue")
        assert disk["task_cache_residue"] == []
        assert parent.stat().st_mode & 0o777 == 0o555
    finally:
        _owner_rwx(parent)


def test_rv298_f2_cache_walk_does_not_enter_a_non_cache_mount(monkeypatch, tmp_path):
    """Defect class: cache walk descends through an ordinary parent into a non-cache mount.

    RV298-F2. The synthetic mount-info fake names ``elsewhere`` a mount. The walk
    must not enter it, so the cache inside that mount stays and the cache beside
    the ordinary parent is still removed.
    """
    task_id = "rv298-f2"
    tasks = tmp_path / "tasks"
    artifacts = tasks / f"{task_id}.artifacts"
    foreign = artifacts / "notes" / "elsewhere"
    hidden = foreign / ".cache"
    hidden.mkdir(parents=True)
    (hidden / "secret").write_text("stay")
    sibling = artifacts / ".cache"
    sibling.mkdir()
    (sibling / "local").write_text("go")
    monkeypatch.setattr(worker.store, "record_path", lambda _task: tasks / f"{task_id}.json")
    monkeypatch.setattr(worker.task_scratch, "mount_points", lambda: frozenset({str(foreign)}))

    found, failed = worker._task_caches(task_id, remove=False)
    assert failed == []
    assert found == [f"{task_id}.artifacts/.cache"]

    found, failed = worker._task_caches(task_id, remove=True)
    assert failed == []
    assert found == [f"{task_id}.artifacts/.cache"]
    assert not sibling.exists()
    assert (hidden / "secret").read_text() == "stay"


def test_settlement_removes_a_dangling_or_file_cache_link(sandbox):
    """Defect class: cache-named link kept. fwalk puts a dangling link and a link to a file in
    ``files``, which cache removal never inspected, so both stayed. Settlement and the hourly
    sweep unlink those names and leave the file target, a non-cache symlink, and an active
    task's links in place."""
    task = sandbox.dispatch("blocked")
    await_file(sandbox.tasks / f"{task[0]}.started")
    artifacts, evidence = sandbox.tasks / f"{task[0]}.artifacts", sandbox.tasks / f"{task[0]}.evidence"
    artifacts.mkdir()
    evidence.mkdir()
    (evidence / "receipt.json").write_text("{}")
    (artifacts / "run.log").write_text("log")
    target = sandbox.tasks.parent / "cache-file-target"
    target.write_text("target-bytes")
    note_target = sandbox.tasks.parent / "note-target"
    note_target.write_text("note")
    dangling = artifacts / "node_modules"
    file_link = evidence / "venv"
    other = artifacts / "notes"
    dangling.symlink_to("/nonexistent")
    file_link.symlink_to(target)
    other.symlink_to(note_target)
    links = (dangling, file_link)

    sandbox.sweep()
    assert all(link.is_symlink() for link in links)
    assert target.read_text() == "target-bytes"

    (sandbox.tasks / f"{task[0]}.release").touch()
    record = sandbox.settle(task)
    assert record["status"] == "done"
    assert [os.path.lexists(link) for link in links] == [False, False], record.get("task_cache_residue")
    assert record["task_cache_residue"] == []
    dangling.symlink_to("/nonexistent")
    file_link.symlink_to(target)
    _record_residue(sandbox, task, [f"{task[0]}.artifacts/node_modules: OSError"])
    sandbox.sweep()
    disk = json.loads((sandbox.tasks / f"{task[0]}.json").read_text())
    assert [os.path.lexists(link) for link in links] == [False, False], disk.get("task_cache_residue")
    assert disk["task_cache_residue"] == []
    assert target.read_text() == "target-bytes"
    assert note_target.read_text() == "note"
    assert other.is_symlink() and other.read_text() == "note"
    assert (artifacts / "run.log").read_text() == "log"
    assert (evidence / "receipt.json").read_text() == "{}"


def test_stop_never_signals_a_marked_non_descendant_that_appears_mid_stop():
    """Defect (#12520, review F1): the sweep takes the task's marker for ownership, so an unrelated client that
    inherits it, and appears after an earlier ownership scan, must still be left alone."""
    from lu_machinery.orchestration import worker_leftovers
    from tests.orchestration.worker_leftovers_fakes import (
        FAKE_PID_BASE,
        TASK_ID,
        FakeProc,
        FakeProcs,
        scope_of,
        stop_kwargs,
    )

    class LateClient(FakeProcs):
        def pids(self):
            listed = super().pids()
            self.procs.setdefault(FAKE_PID_BASE + 2, FakeProc(task=TASK_ID))  # appears between two listings
            return listed

    table = LateClient()
    mine, client = FAKE_PID_BASE + 1, FAKE_PID_BASE + 2
    table.procs[mine] = FakeProc(task=TASK_ID)
    result = worker_leftovers.stop_leftovers(scope_of(), reader=table, owned=lambda pid: pid == mine,
                                             **stop_kwargs(table))
    assert result.ok and table.signalled() == {mine} and client in table.procs
    # The supervisor's own tree is judged live: a child is its descendant, its parent is not.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        assert worker._is_own_descendant(child.pid) and not worker._is_own_descendant(os.getppid())
    finally:
        child.kill()
        child.wait(timeout=30)


def test_unresolved_ancestry_is_unknown_never_a_non_descendant(monkeypatch):
    """Defect (#12520, review F5): an ancestor that exits mid-walk, or an unreadable ancestry, hid a live
    descendant from the sweep as if it were a stranger."""
    from lu_machinery.orchestration import worker_leftovers

    me = os.getpid()
    parents = {5_000_001: 5_000_002, 5_000_002: me}  # a sleeper whose parent is a provider the supervisor adopts
    calls = []

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def ppid(self):
            calls.append(self.pid)
            if self.pid == 5_000_002 and calls.count(5_000_002) == 1:
                raise worker.psutil.NoSuchProcess(self.pid)  # the provider exits mid-walk; the sleeper reparents
            if self.pid == 5_000_001 and 5_000_002 in calls:
                return me
            if self.pid == 9_000_001:
                raise worker.psutil.AccessDenied(self.pid)
            return parents.get(self.pid, 1)

    monkeypatch.setattr(worker.psutil, "Process", Process)
    assert worker._is_own_descendant(5_000_001) is True
    assert worker._is_own_descendant(5_000_777) is False  # a proven stranger: its parent is init
    with pytest.raises(worker_leftovers.ScanUnknown):
        worker._is_own_descendant(9_000_001)
    # A descendant deeper than the walk's limit is unknown too: the limit proves nothing about it.
    parents.update({6_000_000 + hop: 6_000_001 + hop for hop in range(worker.ANCESTRY_DEPTH + 1)})
    parents[6_000_000 + worker.ANCESTRY_DEPTH + 1] = me
    with pytest.raises(worker_leftovers.ScanUnknown):
        worker._is_own_descendant(6_000_000)


@pytest.mark.parametrize("libc", [SimpleNamespace(prctl=lambda *_args: -1), SimpleNamespace()],
                         ids=["refused", "unavailable"])
def test_fallback_run_fails_before_any_provider_when_orphan_adoption_fails(sandbox, monkeypatch, libc):
    """Defect (#12520, review F4): without PR_SET_CHILD_SUBREAPER a double-forked descendant escapes the sweep
    unseen, so the run must fail before it starts a provider."""
    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker.ctypes, "CDLL", lambda *_args, **_kwargs: libc)
    monkeypatch.setattr(worker.providers, "load", Mock(side_effect=AssertionError("a provider was started")))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    spec = TaskSpec("no-adoption", "codex", "echo", None, "read-only", sandbox.repo,
                    sandbox.repo / "no-adoption.prompt", sandbox.tasks / "no-adoption.result")
    spec.prompt_file.write_bytes(b"literal final response")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record.update(prompt_file=str(sandbox.tasks / "no-adoption.prompt"), launch_mode="popen-fallback")
    path = store.create(record, b"literal final response")
    (sandbox.tasks / "logs").mkdir()
    worker.supervise(path, {}, 10)
    settled = json.loads(path.read_text())
    assert settled["status"] == "failed" and settled["error"].startswith("fallback_adoption_unavailable")


def test_shared_boundary_sources_count_is_written_to_task_record(sandbox, monkeypatch):
    """Defect: settlement omits the boundary's Sources count or prefers provider stream telemetry."""
    from lu_machinery.dispatcher import write_boundary
    from tests.dispatcher import stub_provider

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker.providers, "load", lambda _agent: stub_provider)
    monkeypatch.setattr(write_boundary, "verify", verify_write_boundary)
    parse = stub_provider.parse
    monkeypatch.setattr(stub_provider, "parse", lambda *args: replace(parse(*args), sources_mcp_call_count=99))
    spec = TaskSpec("sources-count", "codex", "echo", None, "read-only", sandbox.repo,
                    sandbox.repo / "sources-count.prompt", sandbox.tasks / "sources-count.result")
    prompt = b"literal final response"
    spec.prompt_file.write_bytes(prompt)
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "sources-count.prompt")
    path = store.create(record, prompt)
    (sandbox.tasks / "logs").mkdir()
    write_boundary.receipt_file(path).write_text(json.dumps({
        "schema": write_boundary.SCHEMA, "task_id": spec.task_id, "mode": "read-only",
        "status": "ran", "canary": {"passed": True}, "import": {"status": "unchanged"},
        "sources": {"completed": 2},
    }))

    worker.supervise(path, {}, 10)

    settled = json.loads(path.read_text())
    assert settled["status"] == "done", settled["error"]
    assert settled["sources_mcp_call_count"] == 2
    assert settled["write_boundary"]["sources"] == {"completed": 2}


def test_deadline_settles_as_timeout(sandbox):
    task = sandbox.dispatch("blocked", "--hard-timeout", "0.2")
    record = sandbox.settle(task, expected=1)
    assert record["status"] == "timeout"
    assert record["returncode"] == -signal.SIGTERM  # contained launchers settle their receipt on termination


def test_immediate_cancel_and_duplicate_id_do_not_leave_a_second_run(sandbox):
    task = sandbox.dispatch("blocked", "--task-id", "one-run")
    cancelled = json.loads(sandbox.cli("cancel", task[0], "--run-nonce", task[1]).stdout)
    assert cancelled["status"] == "cancelled"
    branches = run_git(sandbox.repo, "branch", "--list")
    result = sandbox.cli(
        "dispatch", "--agent", "sol", "--model", "echo", "--prompt", "x", "--task-id", "one-run", expected=2
    )
    assert result.stderr == "dispatcher: task id already exists; choose a new task id\n"
    assert run_git(sandbox.repo, "branch", "--list") == branches
    assert json.loads((sandbox.tasks / "one-run.json").read_text())["run_nonce"] == task[1]


def test_supervisor_crash_is_reconciled_without_claiming_success(sandbox):
    task = sandbox.dispatch("blocked")
    child = int(await_file(sandbox.tasks / f"{task[0]}.started"))
    record = json.loads(sandbox.cli("status", task[0]).stdout)
    os.kill(record["pid"], signal.SIGKILL)
    # The provider remains separately identifiable for test cleanup after a supervisor SIGKILL.
    os.killpg(child, signal.SIGKILL)
    record = sandbox.settle(task, expected=1)
    assert record["status"] == "crashed"
    assert record["finished_at"]


def _killed_review_supervisor(sandbox, tmp_path, model):
    """Kill a read-only review's supervisor after its fixture provider signals that it started."""
    from lu_machinery.common import test_slots

    for name in (test_slots.HOLDER_ENV, test_slots.SESSION_ENV, "CI"):
        sandbox.env.pop(name, None)
    sandbox.env.update({test_slots.ENABLE_ENV: "on", test_slots.DIR_ENV: str(tmp_path / "pool"),
                        test_slots.COUNT_ENV: "4", test_slots.WAIT_ENV: "5"})
    task = sandbox.dispatch(model, "--require-review-verdict", *sandbox.review_target(model))
    child = int(await_file(sandbox.tasks / f"{task[0]}.started"))
    if model == "governed":
        assert await_file(sandbox.tasks / f"{task[0]}.joined") == "held"
    record = json.loads(await_file(
        sandbox.tasks / f"{task[0]}.json", ready=lambda content: "provider_pgid" in json.loads(content)
    ))
    assert "review_test_slots" not in record
    os.kill(record["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 10
    while worker._identity(record["pid"]) == record["process_start"]:
        assert time.monotonic() < deadline, "supervisor survived SIGKILL"
        time.sleep(0.02)
    assert worker._identity(child) is not None, "the provider must outlive its supervisor here"
    return task, child


def _pool_report(sandbox):
    from lu_machinery.common import test_slots

    report = test_slots.status(sandbox.env)
    assert report["error"] is None, report
    return report


def _provider_environment(pid, sandbox):
    """The provider's own environment, on the test's pool (the provider environment carries no override)."""
    from lu_machinery.common import test_slots

    entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    environment = dict(entry.decode().split("=", 1) for entry in entries if b"=" in entry)
    return {**environment, test_slots.DIR_ENV: sandbox.env[test_slots.DIR_ENV]}


def test_a_slot_holding_preload_starts_no_thread_pool_that_keeps_the_review_hold(tmp_path):
    """Defect: the native review preload imports the build engine and starts an OpenBLAS pool.

    ``scripts.build.fresh.manifest`` reaches NumPy. Its threads share the process's file table and can
    delay release of locks after SIGKILL. Only the bound review path needs the build-engine imports.
    """
    from lu_machinery.common import test_slots

    pool = tmp_path / "pool"
    ready = tmp_path / "ready"
    code = """
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
os.environ["LU_TEST_SLOTS"] = "on"
os.environ["LU_TEST_SLOTS_DIR"] = sys.argv[2]
os.environ["LU_TEST_SLOTS_COUNT"] = "4"
os.environ["LU_TEST_SLOTS_WAIT_S"] = "5"
os.environ.pop("CI", None)
os.environ.pop("LU_TEST_SLOTS_HOLDER", None)
os.environ.pop("LU_TEST_SLOTS_SESSION", None)
from lu_machinery.dispatcher.worker import load_post_start_code
load_post_start_code(False)
threads = len(list(Path("/proc/self/task").iterdir()))
from lu_machinery.common import test_slots
test_slots.acquire(2, kind="pytest", task_id="preload-threads")
ready_tmp = Path(sys.argv[3] + ".tmp")
ready_tmp.write_text(json.dumps({"threads": threads}))
os.replace(ready_tmp, sys.argv[3])
time.sleep(30)
"""
    err = tmp_path / "child.err"
    with err.open("w") as stream:
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(SOURCE), str(pool), str(ready)],
            stdout=subprocess.DEVNULL, stderr=stream,
        )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            if proc.poll() is not None:
                raise AssertionError(err.read_text() or f"preload child exited {proc.returncode}")
            assert time.monotonic() < deadline, "the preload child did not take its slots"
            time.sleep(0.02)
        assert json.loads(ready.read_text())["threads"] == 1
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        status = test_slots.status({
            test_slots.ENABLE_ENV: "on", test_slots.DIR_ENV: str(pool),
            test_slots.COUNT_ENV: "4", test_slots.WAIT_ENV: "5",
        })
        assert status["error"] is None, status
        assert status["slots_in_use"] == 0
        assert status["slots_draining"] == 0
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def test_a_killed_supervisors_review_hold_ends_with_it_and_its_provider_holds_no_pool_descriptor(sandbox, tmp_path):
    """Defect class: an idle review takes slots or inherits a pool descriptor or holder marker."""
    from lu_machinery.common import test_slots

    task, child = _killed_review_supervisor(sandbox, tmp_path, "blocked")
    try:
        pool = os.path.realpath(tmp_path / "pool")
        links = [os.readlink(entry) for entry in Path(f"/proc/{child}/fd").iterdir()]
        assert not [link for link in links if link == pool or link.startswith(pool + os.sep)]
        report = _pool_report(sandbox)
        assert report["slots_in_use"] + report["slots_draining"] == 0
        environment = _provider_environment(child, sandbox)
        assert test_slots.HOLDER_ENV not in environment
        assert test_slots.inherited_hold(environment) is None
        assert worker._identity(child) is not None
        assert sandbox.settle(task, expected=1)["status"] == "crashed"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child, signal.SIGKILL)


def test_a_governed_turn_in_flight_keeps_its_slots_past_a_killed_supervisor_and_nothing_new_joins(sandbox, tmp_path):
    """Defect class: a killed supervisor frees an independent test run's slots while the test is still running."""
    from lu_machinery.common import test_slots

    task, child = _killed_review_supervisor(sandbox, tmp_path, "governed")
    try:
        governed = int(await_file(sandbox.tasks / f"{task[0]}.grandchild"))
        report = _pool_report(sandbox)
        assert (report["slots_in_use"], report["slots_draining"]) == (2, 0)
        assert [(holder["task_id"], holder["kind"]) for holder in report["holders"]] == [(task[0], "pytest")]
        assert test_slots.join_inherited(_provider_environment(child, sandbox), wait_s=0.3) is None
        (sandbox.tasks / f"{task[0]}.child-release").touch()
        deadline = time.monotonic() + 10
        while worker._identity(governed) is not None:
            assert time.monotonic() < deadline, "the governed run did not end once released"
            time.sleep(0.02)
        report = _pool_report(sandbox)
        assert report["slots_in_use"] + report["slots_draining"] == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child, signal.SIGKILL)


def test_concurrent_dispatches_use_distinct_records(sandbox):
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        tasks = list(pool.map(lambda _: sandbox.dispatch(), range(2)))
    assert len({task[0] for task in tasks}) == 2
    assert len({task[1] for task in tasks}) == 2
    assert all(sandbox.settle(task)["status"] == "done" for task in tasks)


@pytest.mark.parametrize(("upgrade_binding", "failed"), [(False, False), (True, False), (True, True)])
def test_release_switch_keeps_provider_result(sandbox, tmp_path, upgrade_binding, failed):
    """An old supervisor must still settle when a release extends the host binding (#2831)."""
    from tests.conftest import HOST_BINDING_ENV_VARS
    from tests.host_context.conftest import build_host_layout

    layout = build_host_layout(tmp_path)
    state = Path(layout.data["state_root"])
    tasks = state / "batch_state" / "tasks"
    layout.data["repos"] = {"machinery": str(sandbox.repo)}
    layout.data["products"]["public"]["repo"] = "machinery"
    layout.data["monitor_url"] = sandbox.env["LU_MONITOR_LOOPBACK"]
    layout.write()
    for key in HOST_BINDING_ENV_VARS:
        if key not in {"LU_MONITOR_LOOPBACK", "DELEGATE_MONITOR_API", "LU_PRODUCT_ROOT",
                       "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"}:
            sandbox.env.pop(key, None)
    sandbox.env.update(layout.env, LU_STATE_ROOT=str(state), LU_TASKS_DIR=str(tasks))

    # Launch through the moving venv, with a separate installed copy of the dispatcher on each side.
    live = Path(sandbox.python).parents[1]
    first, second = tmp_path / "first", tmp_path / "second"
    live.rename(first)
    live.symlink_to(first)
    site = next(first.glob("lib/python*/site-packages"))
    shutil.copytree(sandbox.repo / "lu_machinery", site / "lu_machinery")
    shutil.copytree(sandbox.repo / "agents_extensions", site / "agents_extensions")
    shutil.copy(SOURCE / "lu_machinery/host_context.py", site / "lu_machinery")
    shutil.copy(SOURCE / "lu_machinery/config/fleet_repos.yaml", site / "lu_machinery/config")
    shutil.copytree(first, second, symlinks=True)
    reply = "PARSE_ERROR" if failed else "literal final response"
    task = sandbox.cli("dispatch", "--agent", "sol", "--model", "blocked", "--prompt", reply).stdout.splitlines()
    await_file(tasks / f"{task[0]}.started")
    switch = tmp_path / "switch"
    switch.symlink_to(second)
    switch.replace(live)
    if upgrade_binding:
        # Keep the observer independent of the old reader under test.
        observer = tmp_path / "observer.json"
        shutil.copy(layout.file, observer)
        sandbox.env["LU_HOST_CONTEXT"] = str(observer)
        layout.data["cto"]["future_option"] = True
        layout.write()
    (tasks / f"{task[0]}.release").touch()
    record = sandbox.settle(task, expected=int(failed))
    assert record["status"] == ("failed" if failed else "done")
    assert record["error"] == ("terminal error" if failed else None)
    assert record["returncode"] == 0
    assert Path(record["result_file"]).read_text() == reply
    assert record["result_sha256"] == hashlib.sha256(reply.encode()).hexdigest()
    assert record["worktree_disposition"] == "removed"


def test_settlement_exception_survives_crash_recovery_without_sensitive_text(sandbox):
    """An exception escaping the final write must leave a safe cause for the observer."""
    module = sandbox.repo / "lu_machinery/dispatcher/store.py"
    with module.open("a") as source:
        source.write("\n\ndef begin_settlement(record):\n    raise RuntimeError('sensitive task text')\n")
    record = sandbox.settle(sandbox.dispatch(), expected=1)
    assert record["status"] == "crashed"
    assert "RuntimeError" in record["error"]
    assert "begin_settlement" in record["error"]
    assert "sensitive task text" not in json.dumps(record)


@pytest.mark.parametrize("change", [{"run_nonce": "other"}, {"pid": 2}, {"status": "done"}])
def test_supervisor_diagnostic_never_overwrites_a_replacement_or_terminal_result(tmp_path, change):
    """A late exception cannot annotate another supervisor's record or rewrite a settled task."""
    path = tmp_path / "task.json"
    record = dict(task_id="task", status="running", run_nonce="original", pid=1)
    original = json.dumps({**record, **change})
    path.write_text(original)
    store.note_supervisor_error(path, record, RuntimeError("sensitive"))
    assert path.read_text() == original


pytestmark = pytest.mark.usefixtures("configured_roots")
