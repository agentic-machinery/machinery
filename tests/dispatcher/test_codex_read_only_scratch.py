"""A dispatched Codex read-only task gets a per-task writable scratch; the checkout stays read-only."""



import os
import shutil
import subprocess
import sys
from pathlib import Path
import pytest
from lu_machinery.agent_runtime.read_only_tmp import create_dispatch_lease, discard_dispatch_lease, dispatch_lease
from lu_machinery.dispatcher.environment import child_env, probe_env, task_scratch_path
from lu_machinery.dispatcher.providers import load
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.dispatcher import write_boundary
from tests.helpers.product_tree import configured_roots as configured_roots
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock
from lu_machinery.dispatcher import agy_sandbox
from lu_machinery.dispatcher import checks
from lu_machinery.dispatcher import cli
from lu_machinery.dispatcher import git
from lu_machinery.dispatcher import providers
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher import worker
from lu_machinery.dispatcher.providers import agy
from lu_machinery.dispatcher.providers import codex
from tests.agent_runtime.product_roots import agent_runtime_roots as agent_runtime_roots
from tests.helpers import current_sol

CURRENT_SOL = current_sol()

TASK_ID = "review-demo-r1"


@pytest.fixture(autouse=True)
def git_commands_name_their_repository(monkeypatch):
    """Drop the repository-selection names Git reads before ``configured_roots`` builds its primary.

    That fixture runs ``git init`` in a temporary directory. A caller's ``GIT_DIR`` would record
    ``core.worktree`` in another repository. The schema cases mock the dispatcher Git boundary.
    """
    from lu_machinery.common.git_context import GIT_REDIRECT_ENV_KEYS

    for name in (
        *GIT_REDIRECT_ENV_KEYS,
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    # Home and system Git config are also inputs. Point both at an empty file so a
    # caller's core.worktree cannot select a repository after the names above are gone.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in list(os.environ):
        if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_path / "runtime"))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    return checkout


def spec_for(worktree, mode="read-only"):
    prompt = worktree.parent / "prompt.txt"
    prompt.write_text("Review the change")
    return TaskSpec(TASK_ID, "codex", "explicit-model", None, mode, worktree, prompt, worktree.parent / "final.txt")


def test_scratch_is_present_private_and_outside_the_checkout(worktree):
    lease = create_dispatch_lease(TASK_ID, worktree)
    assert lease.is_dir()
    assert lease.stat().st_mode & 0o777 == 0o700
    assert not lease.is_relative_to(worktree.resolve()) and not worktree.resolve().is_relative_to(lease)
    assert lease == dispatch_lease(TASK_ID).resolve()
    assert child_env(spec_for(worktree))["TMPDIR"] == str(lease)
    with pytest.raises(FileExistsError):
        create_dispatch_lease(TASK_ID, worktree)  # one task's scratch is never shared or reused
    assert discard_dispatch_lease(TASK_ID) is None
    assert not lease.exists()
    # A symlinked namespace would place the writable scratch wherever it points.
    namespace = lease.parent
    shutil.rmtree(namespace)
    elsewhere = namespace.parent / "elsewhere"
    elsewhere.mkdir()
    namespace.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="symlink"):
        create_dispatch_lease(TASK_ID, worktree)
    assert not any(elsewhere.iterdir())
    # Cleanup never deletes through it either: a same-named directory at the target survives.
    survivor = elsewhere / lease.name
    survivor.mkdir()
    (survivor / "keep.txt").write_text("kept")
    assert "symlink" in discard_dispatch_lease(TASK_ID)
    assert (survivor / "keep.txt").read_text() == "kept"


def test_discard_removes_the_lease_where_it_was_created_after_the_scratch_root_moves(worktree, tmp_path, monkeypatch):
    """Defect class: settlement resolved the lease root again, so a changed scratch root made it look in another
    directory, report nothing and leak the lease (#100 R80)."""
    created = dispatch_lease(TASK_ID)
    create_dispatch_lease(TASK_ID, worktree)
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_path / "elsewhere"))
    assert discard_dispatch_lease(TASK_ID, str(created)) is None
    assert not created.exists()
    # A recorded path that is not this task's lease is refused, never deleted.
    other = created.parent / "codex-read-only-other"
    other.mkdir(parents=True)
    assert "not this task's lease" in discard_dispatch_lease(TASK_ID, str(other))
    assert other.is_dir()


def test_checkout_stays_read_only_and_only_the_scratch_is_writable(worktree, monkeypatch):
    spec = spec_for(worktree)
    lease = dispatch_lease(TASK_ID)
    invocation = load("codex").build(spec, child_env(spec))
    # The common boundary's syscall tests prove mount enforcement. This dispatch contract binds
    # Codex to that read-only mode and its own scratch rather than starting an incompatible inner sandbox.
    monkeypatch.setattr(write_boundary.shutil, "which", lambda *args, **kwargs: str(Path(sys.executable).resolve()))
    argv = write_boundary.launcher(spec, invocation, worktree.parent / "task.json")
    assert argv[argv.index("--mode") + 1] == "read-only"
    assert argv[argv.index("--runtime") + 1] == str(lease)
    # The launcher projects a task-local CODEX_HOME beside that lease, linking only the selected account's login.
    selected = Path(invocation.env.get("CODEX_HOME") or Path(invocation.env["HOME"]) / ".codex")
    assert argv[argv.index("--codex-auth") + 1] == str(selected / "auth.json")
    assert "--dangerously-bypass-approvals-and-sandbox" in invocation.argv
    assert invocation.argv[invocation.argv.index("--disable") + 1] == "apps"
    assert invocation.env["TMPDIR"] == str(lease)
    # A write task's TMPDIR is its own task scratch, which settlement removes (CLEANUP-WORKFILES-1118).
    write = spec_for(worktree, "workspace-write")
    assert child_env(write)["TMPDIR"] == child_env(write)["LU_TASK_SCRATCH"] == str(task_scratch_path(TASK_ID))
    # A provider check before the scratch exists (the OpenRouter endpoint probe) keeps the caller's TMPDIR.
    assert probe_env(write).get("TMPDIR") == os.environ.get("TMPDIR")
    assert "permissions=" not in " ".join(load("codex").build(write, child_env(write)).argv)


def test_socket_created_by_a_plugin_lands_under_the_scratch(worktree):
    spec = spec_for(worktree)
    lease = create_dispatch_lease(TASK_ID, worktree)
    # The test base can exceed the sockaddr_un limit, so bind by a relative name from inside the directory.
    child = (
        "import os, socket, tempfile\n"
        "directory = tempfile.mkdtemp(prefix='plugin-')\n"
        "os.chdir(directory)\n"
        "socket.socket(socket.AF_UNIX).bind('plugin.sock')\n"
        "print(os.path.realpath('plugin.sock'))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", child],
        env={**child_env(spec), "PATH": os.defpath},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).is_relative_to(lease)
    assert not any(worktree.iterdir())


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, dict(key="public", github="example/public")))
    monkeypatch.setattr(git, "worktree_plan", lambda *a: (tmp_path, "codex/schema", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(checks, "check_resources", lambda _: None)
    start = Mock(side_effect=lambda spec, record, prompt, timeout: store.create(record, prompt))
    monkeypatch.setattr(worker, "start", start)
    # The checkout is tmp_path itself, so the scratch under the test's scratch root would nest in it.
    monkeypatch.setattr(worker, "create_dispatch_lease", lambda *a: None)
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    monkeypatch.setattr(agy_sandbox, "launcher", lambda spec, argv: argv)
    schema = tmp_path / "schema.json"
    schema.write_text('{"type":"object","required":["verdict"]}')

    def invoke(path="schema.json", agent="sol", expected=0, review=False, review_profile="code", task_id="schema"):
        model = {"agy": "gemini-4-neon-high", "claude": "claude-opus-5-6"}.get(agent, CURRENT_SOL)
        args = ["dispatch", "--agent", agent, "--model", model, "--task-id", task_id, "--prompt", "Review"]
        if agent == "agy" and review_profile is not None:
            args += ["--review-profile", review_profile]
        if path is not None:
            args += ["--output-schema", str(path)]
        if review:
            args += ["--require-review-verdict"]
        assert cli.main(args) == expected
        if expected:
            start.assert_not_called()
            git.create_worktree.assert_not_called()
            assert not (tmp_path / "tasks").exists()
            return None
        return start.call_args.args[0], store.read(task_id)

    return SimpleNamespace(invoke=invoke, schema=schema)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("absolute", [False, True])
@pytest.mark.parametrize("agent", ["sol", "agy"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_schema_loss_record_and_real_codex_argv(dispatch, absolute, agent):
    spec, record = dispatch.invoke(dispatch.schema if absolute else "schema.json", agent=agent)
    assert record["output_schema_path"] == str(dispatch.schema)
    assert record["output_schema_sha256"] == store.digest(dispatch.schema.read_bytes())
    provider = providers.load(spec.agent)
    from lu_machinery.dispatcher import runtime_context

    argv = runtime_context.build(spec, {}).argv
    if agent == "agy":
        wire = json.loads(argv[argv.index("--json-schema") + 1])
    else:
        wire = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
    assert wire["required"] == ["payload", "changes"]
    assert wire["properties"]["payload"] == {"type": "object", "required": ["verdict"]}
    dispatch.schema.write_text('{}')
    with pytest.raises(ValueError, match="SHA-256 changed"):
        provider.build(spec, {})


def _assert_root_references(wire):
    """Codex refuses nested definitions and references outside the root definition map."""
    def check(node):
        if isinstance(node, list):
            for item in node:
                check(item)
        if isinstance(node, dict):
            assert node is wire or "$defs" not in node
            if "$ref" in node:
                assert node["$ref"] in {f"#/$defs/{name}" for name in wire["$defs"]}
            for item in node.values():
                check(item)

    check(wire)


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
@pytest.mark.parametrize("path", sorted((Path(codex.__file__).parents[2] / "schemas").glob("*.schema.json")),
                         ids=lambda path: path.name)
def test_providers_never_send_nested_or_dangling_schema_references(dispatch, path):
    """Check the Codex file and both inline provider arguments for every packaged schema."""
    from lu_machinery.dispatcher.output_schema import provider_options
    from lu_machinery.dispatcher.providers import claude

    dispatch.schema.write_bytes(path.read_bytes())
    spec, _ = dispatch.invoke()
    options = provider_options(spec.options)
    if path.name == "rollover-registry.v1.schema.json":
        # Only the rollover registry has a second resource bound for task-identity.v1.
        with pytest.raises(ValueError, match="unresolved"):
            codex.build(spec, {})
        for provider in (agy, claude):
            with pytest.raises(ValueError, match="unresolved"):
                provider.schema_argument(options)
        return
    argv = codex.build(spec, {}).argv
    _assert_root_references(json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text()))
    for provider in (agy, claude):
        _assert_root_references(json.loads(provider.schema_argument(options)))


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
@pytest.mark.parametrize("strict", [False, True])
def test_codex_wrapping_does_not_redirect_recursive_or_colliding_definitions(dispatch, strict):
    from jsonschema import Draft202012Validator

    dispatch.schema.write_text(json.dumps({
        **({"$schema": "https://json-schema.org/draft/2020-12/schema"} if strict else {}),
        "type": "object", "$defs": {"value": {"type": "integer"}},
        "properties": {
            "number": {"$ref": "#/$defs/value"},
            "text": {"$defs": {"value": {"type": "string"}}, "$ref": "#/properties/text/$defs/value"},
            "copy": {"$ref": "#/properties/number"},
            "child": {"anyOf": [{"$ref": "#"}, {"type": "null"}]},
        },
    }))
    spec, _ = dispatch.invoke()
    argv = codex.build(spec, {}).argv
    wire = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
    _assert_root_references(wire)
    validator = Draft202012Validator(wire)
    leaf = {"number": 1, "text": "a", "copy": 2, "child": None}
    good = {**leaf, "child": leaf}
    validator.validate({"payload": good, "changes": "none"})
    for bad in ({"number": "a"}, {"text": 1}, {"copy": "a"}, {"child": {**leaf, "text": 1}}):
        assert not validator.is_valid({"payload": {**good, **bad}, "changes": "none"})


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_explicit_external_absolute_schema_allowed(dispatch):
    """An absolute schema outside the checkout is bound as given, and the task stays read-only.

    Restored from learn-ukrainian ``tests/dispatcher/test_output_schema.py`` at 5aba2adb (machinery #904).
    The product asserted Codex's own ``sandbox_mode="read-only"``; read-only Codex now runs inside the
    supervisor's write boundary instead (machinery #472, #629), so the mode is read from the spec.
    Defect class: an explicit external schema is refused, rebound to another path, or turns the task writable.
    """
    path = dispatch.schema.parent.parent / "external.json"
    path.write_text('{}')
    spec, record = dispatch.invoke(path)
    assert record["output_schema_path"] == str(path)
    assert record["output_schema_sha256"] == store.digest(b"{}")
    assert (spec.mode, record["mode"]) == ("read-only", "read-only")
    argv = codex.build(spec, {}).argv
    assert json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())["properties"]["payload"] == {}


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_claude_review_binds_findings_schema(dispatch):
    """Case 4: a native Claude code review must bind the findings schema.

    A VERDICT-only reply still cannot become a receipt. Restored from learn-ukrainian
    ``tests/dispatcher/test_output_schema.py`` at 5aba2adb (machinery #904); the product's own
    Codex schema validator (``scripts.audit.post_build_review``) stays with the product.
    Defect class: a Claude or Codex code review launches without the findings schema, binds the
    meta-schema Claude refuses, or settles a reply whose structured output is missing.
    """
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.review.review_contract import ContractError, canonical_receipt_payload

    spec, record = dispatch.invoke(path=None, agent="claude", review=True, task_id="claude-schema")
    assert record["require_review_verdict"] is True
    assert record["output_schema_path"].endswith("/schemas/code-review-findings.v1.schema.json")
    from lu_machinery.dispatcher import runtime_context

    argv = runtime_context.build(spec, {}).argv
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    canonical = json.loads(Path(record["output_schema_path"]).read_text(encoding="utf-8"))
    assert "$schema" in canonical and "$schema" not in schema  # Claude Code refuses the meta-schema reference
    from lu_machinery.dispatcher.change_report import transport

    assert schema == transport(canonical)
    assert schema["required"] == ["payload", "changes"]
    schema = schema["properties"]["payload"]
    assert schema["properties"]["schema_version"]["const"] == "code-review-findings.v1"
    assert schema["required"] == ["schema_version", "overall", "findings"]
    with pytest.raises(ContractError, match="review_envelope_requires_one_json_block"):
        canonical_receipt_payload("VERDICT: APPROVE\nSCORE: 9/10 No defects.\nNo findings.\n")
    receipt = {
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "correct", "explanation": "No defects.", "confidence": 0.9},
        "findings": [],
    }
    bound = json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
        "result": "", "structured_output": receipt,
    })
    parsed = claude.parse(bound, "", 0, None, output_schema=schema)
    assert parsed.error is None
    assert json.loads(parsed.text) == receipt
    preamble = json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
        "result": "VERDICT: APPROVE", "structured_output": receipt,
    })
    parsed = claude.parse(preamble, "", 0, None, output_schema=schema)
    assert json.loads(parsed.text) == receipt
    missing = claude.parse(
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "VERDICT: APPROVE"}),
        "", 0, None, output_schema=schema,
    )
    assert missing.error == "claude: missing structured output"
    failed = claude.parse(bound, "", 1, None, output_schema=schema)
    assert failed.error == "claude: exited with status 1"
    codex_spec, codex_record = dispatch.invoke(path=None, agent="sol", review=True, task_id="codex-schema")
    assert codex_record["output_schema_path"].endswith("/schemas/code-review-findings.v1.schema.json")
    codex_argv = codex.build(codex_spec, {}).argv
    assert codex_argv.count("--output-schema") == 1
    bound_path = Path(codex_argv[codex_argv.index("--output-schema") + 1])
    assert bound_path.parent.name == ".codex-schemas"
    assert bound_path.parent.parent == codex_spec.final_file.parent
    assert codex_spec.options.get("provider_output_schema_sha256") is not None
    bound = json.loads(bound_path.read_text())
    _assert_root_references(bound)
    assert bound["required"] == ["payload", "changes"]
    bound = bound["properties"]["payload"]
    assert "if" not in bound and "oneOf" not in json.dumps(bound) and "not" not in bound
    assert "missing_capabilities" not in bound.get("properties", {})
    assert bound["properties"]["schema_version"]["type"] == "string"
    receipt_schema = json.loads(Path(codex_record["output_schema_path"]).read_text())
    assert "if" in receipt_schema
    refused = {**receipt, "missing_capabilities": ["shell"]}
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import ValidationError

    with pytest.raises(ValidationError, match="missing_capabilities"):
        Draft202012Validator(receipt_schema).validate(refused)
    Draft202012Validator(receipt_schema).validate(receipt)
    failed_codex = codex.parse("", "HTTP 400 schema.if is not permitted when strict is true", 1, None)
    assert failed_codex.error == (
        "codex: exited with status 1: HTTP 400 schema.if is not permitted when strict is true"
    )

    dry_spec = TaskSpec(
        "codex-dry-schema", "sol", CURRENT_SOL, None, "read-only",
        codex_spec.worktree, codex_spec.prompt_file, codex_spec.final_file,
        options={**codex_spec.options, "dry_run": "True"},
    )
    dry_argv = codex.build(dry_spec, {}).argv
    dry_path = Path(dry_argv[dry_argv.index("--output-schema") + 1])
    assert not dry_path.exists()

    name_map_schema = {
        "type": "object",
        "properties": {
            "const": {"type": "string"},
            "if": {"type": "integer"},
            "not": {"type": "boolean"},
        },
        "required": ["const", "if", "not"],
    }
    projected = codex.openai_strict_schema(name_map_schema)
    assert "const" in projected["properties"]
    assert "if" in projected["properties"]
    assert "not" in projected["properties"]
    assert projected["properties"]["const"]["type"] == "string"
    assert codex._needs_openai_strict(name_map_schema) is False


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("agent", ["cursor", "muse", "opencode"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_unsupported_schema_refused_before_launch(dispatch, capsys, agent):
    dispatch.invoke(agent=agent, expected=2)
    assert "--output-schema is supported only with the effective codex, agy, or claude agent" in capsys.readouterr().err


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("kind", ["missing", "non-json", "non-object", "invalid-schema", "symlink", "relative-escape"])
@pytest.mark.parametrize("agent", ["sol", "agy"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_unsafe_schema_refused_before_launch(dispatch, capsys, kind, agent):
    path = dispatch.schema
    if kind == "missing":
        path = path.with_name("missing.json")
    elif kind in {"non-json", "non-object", "invalid-schema"}:
        path.write_text({"non-json": "prose", "non-object": "[]", "invalid-schema": '{"type":42}'}[kind])
    else:
        outside = path.parent.parent / "outside.json"
        outside.write_text('{}')
        if kind == "symlink":
            path = path.with_name("link.json")
            path.symlink_to(outside)
        else:
            path = "../outside.json"
    dispatch.invoke(path, agent=agent, expected=2)
    assert "schema" in capsys.readouterr().err


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("agent", ["sol", "agy"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_schema_symlink_substitution_after_binding_refused(dispatch, agent):
    spec, _record = dispatch.invoke(agent=agent)
    target = dispatch.schema.with_name("target.json")
    dispatch.schema.rename(target)
    dispatch.schema.symlink_to(target)
    with pytest.raises(ValueError, match="unsafe"):
        providers.load(spec.agent).build(spec, {})


VALID_REVIEW = (
    '{"schema_version":"code-review-findings.v1","findings":[],'
    '"overall":{"correctness":"correct","explanation":"No defects.","confidence":0.9,"review_complete":true}}'
)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("output,status,report", [
    ("{}", "failed", {"changes": "none"}),
    ("prose", "failed", {"changes": "none"}),
    (VALID_REVIEW, "done", {"changes": "none"}),
    (VALID_REVIEW, "done", {}),  # the report beside a valid review never decides it (#3167)
    (VALID_REVIEW, "done", {"changes": {"files": ["a"]}}),
])
@pytest.mark.parametrize("agent", ["sol", "agy"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_invalid_schema_result_cannot_settle_done(dispatch, monkeypatch, output, status, report, agent):
    """Defect classes: a schema-bound read-only review settles done on output its schema refuses; and a read-only
    Codex review crashes in the supervisor before its provider starts because building the launch depends on a
    product module, which a machinery-only runtime cannot import (the stand-in product tree here has no such hook)."""
    spec, _record = dispatch.invoke(path=None, agent=agent, review=True)
    path = store.record_path(spec.task_id)
    (path.parent / "logs").mkdir()
    wire = json.dumps({"payload": json.loads(output), **report}) if output.startswith("{") else output
    spec.final_file.write_text(wire)
    provider = providers.load(spec.agent)
    invocation = provider.build(spec, {})
    monkeypatch.setattr(provider, "build", lambda *a: invocation)
    monkeypatch.setattr(agy_sandbox, "verify", lambda *a: ({}, None, None))
    monkeypatch.setattr(worker.signal, "signal", lambda *a: None)
    monkeypatch.setattr(worker.signal, "pthread_sigmask", lambda *a: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *a: {})
    monkeypatch.setattr(worker, "_reap_settled", lambda *a, **k: None)

    launch = worker.subprocess.Popen

    def popen(*a, **kw):
        if a and a[0][0] == git.EXECUTION_SAFE_GIT:
            return launch(*a, **kw)
        if agent == "agy":
            try:
                payload = json.loads(wire)
            except ValueError:
                payload = output
            events = [
                {"event": "init", "init": {"model": spec.model}},
                {"event": "result", "result": {"status": "SUCCESS", "structured_output": payload}},
            ]
            kw["stdout"].write(("\n".join(json.dumps(event) for event in events) + "\n").encode())
        else:
            kw["stdout"].write(b'{"type":"turn.completed"}\n')
            kw["stderr"].write(
                br'CreateProcess { message: "Rejected(\"Failed to create unified exec process: '
                br'fixture-private-command (os error 7)\")" }' + b"\n"
            )
        return SimpleNamespace(pid=None, returncode=0, wait=lambda *a, **kw: 0)

    monkeypatch.setattr(worker.write_boundary, "launcher", lambda _spec, invocation, _task: list(invocation.argv))
    monkeypatch.setattr(worker.write_boundary, "verify", lambda _task, _id, mode="workspace-write": ({"status": "test-double", "mode": mode}, None))
    monkeypatch.setattr(worker.subprocess, "Popen", popen)
    worker.supervise(path, spec.options, 10)
    settled = json.loads(path.read_text())
    assert settled["status"] == status, settled.get("error")
    assert ("changes_report_warning" in settled) is (report != {"changes": "none"})
    if agent == "sol":
        assert settled["codex_exec_rejection_reasons"] == ["exec_launch_failed_os_error_7"]
        assert "fixture-private-command" not in json.dumps(settled)
    if status == "failed":
        assert settled["error"] == "review_structured_reply_invalid"
        detail = "structured output does not match schema (required)" if output == "{}" else (
            "structured output does not match schema (type)" if agent == "agy" else "structured output is not valid JSON"
        )
        assert settled["schema_rejection_detail"] == detail
        assert Path(settled["result_file"]).read_text() == ("" if agent == "agy" else output)


_THREAD = "01a1ffab-2851-7251-9966-9ba9d341eb62"  # UUIDv7, as codex-cli 0.171.0 prints it


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize(("recorded", "error"), [
    ({"thread_id": _THREAD, "code": "cyber_policy"}, "codex: provider_policy_refusal (cyber_policy)"),
    ({"thread_id": "01a1ffab-2851-7251-9966-9ba9d341eb63", "code": "cyber_policy"}, "codex: exited with status 1"),
    ({"thread_id": _THREAD, "code": "provider text"}, "codex: exited with status 1"),
    (None, "codex: exited with status 1"),
], ids=["bound", "other-thread", "unknown-code", "plain-exit"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_read_only_codex_policy_refusal_is_the_recorded_terminal_cause(dispatch, monkeypatch, capsys, recorded, error):
    """Defect class: a read-only Codex run's typed policy refusal is lost with the boundary's scratch and reported
    as a plain exit, so the driver re-dispatches to the refused route (#1083). Only the boundary's code for this
    stream's own thread names the cause; an ordinary exit keeps its classification."""
    spec, _record = dispatch.invoke(path=None)
    path = store.record_path(spec.task_id)
    (path.parent / "logs").mkdir()
    provider = providers.load(spec.agent)
    invocation = provider.build(spec, {})
    monkeypatch.setattr(provider, "build", lambda *a: invocation)
    monkeypatch.setattr(worker.signal, "signal", lambda *a: None)
    monkeypatch.setattr(worker.signal, "pthread_sigmask", lambda *a: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *a: {})
    monkeypatch.setattr(worker, "_reap_settled", lambda *a, **k: None)
    stream = [{"type": "thread.started", "thread_id": _THREAD}, {"type": "turn.started"},
              {"type": "turn.failed", "error": {"message": "provider text"}}]

    launch = worker.subprocess.Popen

    def popen(*a, **kw):
        if a and a[0][0] == git.EXECUTION_SAFE_GIT:
            return launch(*a, **kw)
        kw["stdout"].write("".join(json.dumps(event) + "\n" for event in stream).encode())
        return SimpleNamespace(pid=None, returncode=1, wait=lambda *a, **kw: 1)

    summary = {"status": "test-double", "mode": "read-only", "codex_policy": recorded}
    monkeypatch.setattr(worker.write_boundary, "launcher", lambda _spec, invocation, _task: list(invocation.argv))
    monkeypatch.setattr(worker.write_boundary, "verify", lambda _task, _id, mode="read-only": (summary, None))
    monkeypatch.setattr(worker.subprocess, "Popen", popen)
    worker.supervise(path, spec.options, 10)
    settled = json.loads(path.read_text())
    assert (settled["status"], settled["error"], settled["provider_terminal_error"]) == ("failed", error, error)
    capsys.readouterr()
    assert cli.main(["status", spec.task_id]) == 0
    assert json.loads(capsys.readouterr().out)["error"] == error


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_codex_stderr_excerpt_redacts_secret_and_home_path():
    secret = "key_" + "aB09" * 16
    home_path = "/home/fixture/.codex/config.toml"
    failed = codex.parse("", f"open {home_path} failed with {secret}  rejected", 1, None)
    assert failed.error is not None
    assert secret not in failed.error
    assert home_path not in failed.error
    assert "/home/" not in failed.error
    assert failed.error == "codex: exited with status 1: open <path> failed with [REDACTED_SECRET] rejected"
    assert len(failed.error) <= len("codex: exited with status 1: ") + 500


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("character", ["\x00", "\x1b", "\x7f", "\x85", "\u200b", "\u202e", "\u2066", "\ufeff", "\t", "\r", "\n", "\r\n"])
@pytest.mark.parametrize("placement", ["split_token", "split_key", "separated", "trailing"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_control_format_characters_removed_from_stderr_excerpt(character, placement):
    secret = "key_" + "aB09" * 16
    if placement == "split_token":
        raw = "notice" + character + secret[:8] + character + secret[8:]
    elif placement == "split_key":
        raw = "notice" + character + "PASS" + character + "WORD: " + secret[4:12]
    elif placement == "separated":
        raw = "notice" + character + "PASSWORD: " + secret[4:12] + character + "TOKEN: " + secret[4:12]
    else:
        raw = "notice " + secret + character
    parsed = codex.parse("", raw, 1, None)
    if placement == "trailing" and character in {"\t", "\r", "\n", "\r\n", "\x85"}:
        expected = "codex: exited with status 1: notice [REDACTED_SECRET]"
    else:
        expected = "codex: exited with status 1: [stderr excerpt withheld: control or format characters] [stderr_cause=unknown]"
    assert parsed.error == expected
    assert character not in parsed.error
    assert secret[:8] not in parsed.error
    assert secret[8:] not in parsed.error
    assert secret[4:12] not in parsed.error


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
@pytest.mark.parametrize(("diagnostic", "cause"), [
    ("You've hit your usage limit", "rate_limit"),
    ("rate limit exceeded", "rate_limit"),
    ("unexpected status 429", "rate_limit"),
    ("Not logged in", "auth"),
    ("Authentication failed", "auth"),
    ("unexpected status 401", "auth"),
    ("Temporary failure in name resolution", "network"),
    ("Failed to resolve host", "network"),
    ("Connection refused", "network"),
    ("Permission denied", "permission"),
    ("\x1b[31mPermission denied\x1b[0m", "permission"),
    ("\x9b31mPermission denied\x9b0m", "permission"),
    ("Operation not permitted", "permission"),
    ("Sandbox refused", "permission"),
    ("process killed by signal", "process_terminated"),
    ("signal: 9 (SIGKILL)", "process_terminated"),
    ("signal: 15 (SIGTERM)", "process_terminated"),
    ("an unrecognized diagnostic", "unknown"),
    ("Permission denied\nAuthentication failed", "unknown"),
    ("unexpected status 4290", "unknown"),
])
def test_codex_withheld_stderr_records_only_a_fixed_cause(diagnostic, cause):
    """Withheld stderr must retain a cause without copying raw diagnostic text."""
    raw = f"{diagnostic}\nsource /home/fixture/config.toml TOKEN: private fixture value"
    parsed = codex.parse("", raw, 1, None)
    assert parsed.error == (
        "codex: exited with status 1: [stderr excerpt withheld: control or format characters] "
        f"[stderr_cause={cause}]"
    )
    assert not parsed.rate_limited


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("signal", ["credit balance is too low", "insufficient_quota", "billing error 429"])
@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_stderr_text_alone_cannot_mark_pool_exhausted(tmp_path, monkeypatch, signal, structured):
    from lu_machinery.dispatcher import pool_selector

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    task_id = "stderr-pool"
    path = store.record_path(task_id).parent / "logs" / f"{task_id}.stdout.log"
    path.parent.mkdir(parents=True)
    stdout = json.dumps({"type": "turn.failed", "error": {"message": signal}}) if structured else ""
    path.write_text(stdout)
    parsed = codex.parse(stdout, signal, 1, None)
    assert pool_selector._provider_exhausted({"task_id": task_id, "agent": "codex", "error": parsed.error}) is structured


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_review_binds_findings_schema(dispatch):
    """Defect class: review dispatch silently omits its structured verdict schema."""
    spec, record = dispatch.invoke(path=None, agent="agy", review=True)
    assert record["require_review_verdict"] is True
    assert record["output_schema_path"].endswith("/schemas/code-review-findings.v1.schema.json")
    from lu_machinery.dispatcher import runtime_context

    argv = runtime_context.build(spec, {}).argv
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    assert schema["required"] == ["payload", "changes"]
    schema = schema["properties"]["payload"]
    assert schema["properties"]["schema_version"]["const"] == "code-review-findings.v1"
    assert schema["required"] == ["schema_version", "overall", "findings"]


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_ukrainian_review_omits_findings_schema(dispatch):
    """Defect class: Ukrainian review is forced to bind the code-review findings schema."""
    spec, record = dispatch.invoke(path=None, agent="agy", review=True, review_profile="ukrainian")
    assert record["require_review_verdict"] is True
    assert record.get("output_schema_path") is None
    assert record.get("output_schema_sha256") is None
    argv = agy.build(spec, {}).argv
    assert "--json-schema" not in argv


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("case", ["valid", "missing-block", "malformed-json", "wrong-schema"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_ukrainian_review_preserves_item_judgments_and_refuses_malformed(case):
    """Defect class: Ukrainian item judgments are dropped by schema enforcement, or invalid blocks are accepted."""
    from lu_machinery.review.review_contract import ContractError
    from lu_machinery.review.review_contract import build_item_packet
    from lu_machinery.review.review_contract import judge_item_reply

    packet = build_item_packet([{"id": "item-1", "text": "слово"}])
    if case == "valid":
        reply = (
            "VERDICT: APPROVE\n\n"
            "```ukrainian-item-judgments\n"
            '{"schema": "ukrainian-item-judgments.v1", "items": [{"id": "item-1", "verdict": "APPROVE", "finding": "", "sources": "VESUM", "quote": "слово"}]}\n'
            "```\n"
        )
    elif case == "missing-block":
        reply = "VERDICT: APPROVE\n\nNo item judgments block provided."
    elif case == "malformed-json":
        reply = "VERDICT: APPROVE\n\n```ukrainian-item-judgments\n{not valid json\n```\n"
    elif case == "wrong-schema":
        reply = (
            "VERDICT: APPROVE\n\n"
            "```ukrainian-item-judgments\n"
            '{"schema": "code-review-findings.v1", "items": [{"id": "item-1", "verdict": "APPROVE"}]}\n'
            "```\n"
        )

    stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": reply}}) + "\n"
    parsed = agy.parse(stream, "", 0, reply, output_schema=None)
    assert parsed.error is None
    assert parsed.text == reply

    if case == "valid":
        chunk = judge_item_reply(packet, parsed.text, stated="APPROVED", ukrainian=True)
        assert chunk.coverage == ("item-1",)
        assert chunk.void is None
    elif case == "missing-block":
        with pytest.raises(ContractError, match="ITEM_JUDGMENTS_MISSING"):
            judge_item_reply(packet, parsed.text, stated="APPROVED", ukrainian=True)
    else:
        with pytest.raises(ContractError, match="ITEM_JUDGMENTS_MALFORMED"):
            judge_item_reply(packet, parsed.text, stated="APPROVED", ukrainian=True)


def _item_review_record(tmp_path, profile="ukrainian"):
    import hashlib

    from lu_machinery.review.review_contract import build_item_packet
    from lu_machinery.review.review_contract import render_item_packet

    brief = tmp_path / "brief.prompt"
    brief.write_text("Review.\n\n" + render_item_packet(build_item_packet([{"id": "item-1", "text": "слово"}])))
    return {"schema_version": 2, "require_review_verdict": True, "review_profile": profile,
            "prompt_file": str(brief), "prompt_sha256": hashlib.sha256(brief.read_bytes()).hexdigest()}


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_verdict_gate_accepts_ukrainian_item_judgments_block(tmp_path):
    """Defect class (#12417): a contract-only Ukrainian item-judgments reply fails the verdict gate."""
    reply = (
        "```ukrainian-item-judgments\n"
        '{"schema": "ukrainian-item-judgments.v1", "items": [{"id": "item-1", "verdict": "APPROVE", '
        '"finding": "", "sources": "VESUM", "quote": "слово"}]}\n'
        "```\n"
    )
    assert worker._receipt_failure(_item_review_record(tmp_path), reply) is None


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_verdict_gate_refuses_ukrainian_reply_without_block_or_verdict(tmp_path):
    """Defect class (#12417): a Ukrainian reply with neither a valid block nor a verdict passes the gate."""
    reply = "```ukrainian-item-judgments\n{not valid json\n```\n"
    assert worker._receipt_failure(_item_review_record(tmp_path), reply) == "review_missing_verdict_line"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_verdict_gate_code_review_without_verdict_still_fails(tmp_path):
    """Defect class (#12417): the item-judgments path leaks into code-review profiles."""
    reply = (
        "```ukrainian-item-judgments\n"
        '{"schema": "ukrainian-item-judgments.v1", "items": [{"id": "item-1", "verdict": "APPROVE", '
        '"finding": "", "sources": "VESUM", "quote": "слово"}]}\n'
        "```\n"
    )
    assert worker._receipt_failure(_item_review_record(tmp_path, "code"), reply) == "review_missing_verdict_line"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("case", ["valid", "conflicting-response", "missing", "null", "invalid",
                                 "terminal-error", "duplicate-terminal", "exit-failure"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_structured_terminal_not_response(case):
    """Defect class: response prose or an unsuccessful terminal substitutes for structured findings."""
    from lu_machinery.review.review_contract import load_schema
    from lu_machinery.review.verdict_parser import recognized_verdicts

    payload = {"schema_version": "code-review-findings.v1", "findings": [],
               "overall": {"correctness": "correct", "explanation": "No defect found.", "confidence": 0.9,
                           "review_complete": True}}
    terminal = {"status": "SUCCESS", "structured_output": payload, "response": json.dumps(payload)}
    if case == "conflicting-response":
        terminal["response"] = "VERDICT: REQUEST_CHANGES"
    elif case == "missing":
        terminal.pop("structured_output")
    elif case == "null":
        terminal["structured_output"] = None
    elif case == "invalid":
        terminal["structured_output"] = {"verdict": "APPROVE"}
    elif case == "terminal-error":
        terminal["status"] = "ERROR"
    stream = json.dumps({"event": "result", "result": terminal}) + "\n"
    if case == "duplicate-terminal":
        stream += stream
    parsed = agy.parse(stream, "", int(case == "exit-failure"), json.dumps(payload), output_schema=load_schema())
    if case in {"valid", "conflicting-response"}:
        assert parsed.error is None
        assert json.loads(parsed.text) == payload
        assert recognized_verdicts(parsed.text) == ["APPROVE"]
        assert worker._receipt_failure({"schema_version": 2, "require_review_verdict": True}, parsed.text) is None
    else:
        assert parsed.error is not None


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_schema_argument_too_large_refused(dispatch, capsys):
    """Defect class: an oversized inline schema reaches process spawn rather than a typed refusal."""
    dispatch.schema.write_text(json.dumps({"type": "object", "description": "x" * (128 * 1024)}))
    dispatch.invoke(agent="agy", expected=2)
    assert "agy_output_schema_unsupported" in capsys.readouterr().err


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_structured_missing_capability_preserved():
    """Defect class: native schema erases an existing capability-failure declaration."""
    from lu_machinery.review.review_contract import load_schema
    from lu_machinery.review.verdict_parser import recognized_verdicts

    payload = {"schema_version": "code-review-findings.v1", "findings": [],
               "overall": {"correctness": "uncertain", "explanation": "Required capability unavailable.",
                           "confidence": 1}}
    schema = load_schema()
    for capability in ("sources-mcp", "test-execution", "shell", "browser", "checkout-data"):
        payload["missing_capabilities"] = [capability]
        stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": payload}})
        parsed = agy.parse(stream, "", 0, None, output_schema=schema)
        assert parsed.error is None
        assert json.loads(parsed.text)["missing_capabilities"] == [capability]
        assert recognized_verdicts(parsed.text) == ["BLOCKED"]
    for declaration in ([], ["shell", "shell"], ["unknown"], "shell", None, [1]):
        payload["missing_capabilities"] = declaration
        stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": payload}})
        parsed = agy.parse(stream, "", 0, None, output_schema=schema)
        assert parsed.error is not None
        assert "structured_output_invalid" in parsed.error
        assert isinstance(parsed, agy.AgyParsedResult) and parsed.schema_rejection is not None
        assert not parsed.text
    payload["missing_capabilities"] = ["shell"]
    payload["overall"]["correctness"] = "correct"
    stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": payload}})
    parsed = agy.parse(stream, "", 0, None, output_schema=schema)
    assert parsed.error is not None
    assert "additionalProperties" in parsed.error
    assert not parsed.text


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.usefixtures("agent_runtime_roots")
def test_review_path_pattern_portable_equivalence():
    """Defect class: a portable-schema rewrite changes which repository paths are accepted."""
    from lu_machinery.review.review_contract import load_schema

    original = re.compile(r"^(?!/)(?![A-Za-z]:)(?!.*(?:^|/)\.\.(?:/|$))"
                          r"[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*$")
    portable = re.compile(load_schema()["$defs"]["repo_relative_path"]["pattern"])
    cases = [
        ("a", True), (".", True), ("./a", True), ("a/.", True), ("...", True),
        ("..hidden", True), ("a/..hidden", True), (".agent/file", True),
        ("scripts/dispatcher/agy.py", True), ("+a/@b_1-c.txt", True),
        ("", False), ("..", False), ("../a", False), ("a/..", False),
        ("a/../b", False), ("a//b", False), ("/a", False), ("a/", False),
        ("C:/a", False), ("a\\b", False), ("a:b", False), ("~/.ssh", False),
        ("a b", False), ("a\nb", False), ("./..", False),
    ]
    for path, expected in cases:
        assert (original.search(path) is not None, portable.search(path) is not None) == (expected, expected), path


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("phase", ["before-init", "after-init", "success"])
@pytest.mark.usefixtures("agent_runtime_roots")
def test_agy_schema_rejection_is_typed_before_model_init(phase):
    """Defect class: a native schema refusal loses its reason or is misclassified after initialization."""
    from lu_machinery.review.review_contract import load_schema

    message = ("invalid --json-schema: standard validation failed\n\n"
               "- at schema: invalid regular expression\n    - unsupported Perl syntax: `(?!`")
    stderr = f"Error: {message}\n\nUsage of agy:\n  --json-schema Optional schema\n"
    payload = {"schema_version": "code-review-findings.v1", "findings": [],
               "overall": {"correctness": "correct", "explanation": "No defect found.", "confidence": 0.9,
                           "review_complete": True}}
    stdout = "" if phase == "before-init" else json.dumps(
        {"event": "init", "init": {"model": "gemini-3.8-flash-high"}}
    ) + "\n"
    if phase == "success":
        stdout += json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": payload}})
    parsed = agy.parse(stdout, stderr, 0 if phase == "success" else 1, None, output_schema=load_schema())
    if phase == "before-init":
        assert parsed.error == (
            "agy_output_schema_unsupported: AGY rejected the --json-schema argument; "
            "its text is in the task's retained stream"
        )
        assert parsed.text is None and parsed.resolved_model is None
    elif phase == "after-init":
        assert parsed.error == "agy: exited with status 1"
    else:
        assert parsed.error is None and json.loads(parsed.text) == payload


def _installed_review_schema_fixture(tmp_path: Path):
    """Build an isolated venv with an installed ``lu_machinery`` and disposable Git checkouts.

    The installed schema has a distinct payload (and uv-style hard link) from the machinery
    worktree's copy, so any dispatch that reads a worktree copy produces a different SHA-256.
    """
    import hashlib
    import sysconfig
    import venv

    from lu_machinery import host_context

    repo_root = Path(__file__).resolve().parents[2]
    pkg_root = Path(host_context.__file__).resolve().parent
    agents_ext_root = pkg_root.parent / "agents_extensions"
    venv_dir = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
    python = venv_dir / "bin" / "python"
    purelib = Path(
        subprocess.run(
            [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
    )
    shutil.copytree(
        pkg_root,
        purelib / "lu_machinery",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        agents_ext_root,
        purelib / "agents_extensions",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    version_tag = "99.1.0"
    dist_info = purelib / f"lu_machinery-{version_tag}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Name: lu-machinery\nVersion: {version_tag}\n", encoding="utf-8")
    links = venv_dir / "test-dependencies"
    links.mkdir()
    for host_site in dict.fromkeys(Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")):
        for entry in sorted(host_site.iterdir()):
            name = entry.name
            if (
                name in {"lu_machinery", "agents_extensions"}
                or name.startswith(("lu_machinery", "__editable__"))
                or name.endswith(".pth")
                or name == "__pycache__"
                or (links / name).exists()
            ):
                continue
            (links / name).symlink_to(entry)
    (purelib / "test-dependencies.pth").write_text(f"{links}\n", encoding="utf-8")

    installed_schema = (
        purelib / "lu_machinery" / "schemas" / "code-review-findings.v1.schema.json"
    ).resolve(strict=True)
    # Hard-link the installed schema to mirror a uv wheel install (st_nlink >= 2).
    os.link(installed_schema, tmp_path / "uv-cache-hardlink.json")
    installed_bytes = installed_schema.read_bytes()
    installed_sha = store.digest(installed_bytes)

    def _git(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["/usr/bin/git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()

    checkouts = tmp_path / "checkouts"
    primary = checkouts / "learn-ukrainian"
    shutil.copytree(repo_root / "tests" / "fixtures" / "product_tree", primary)
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "remote", "add", "origin", "https://github.com/learn-ukrainian/learn-ukrainian.github.io.git")
    _git(primary, "config", "extensions.worktreeConfig", "true")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "product")

    product_worktree = tmp_path / "product-linked"
    _git(primary, "worktree", "add", "-q", "-b", "feature", str(product_worktree))

    machinery_primary = checkouts / "machinery"
    shutil.copytree(
        pkg_root,
        machinery_primary / "lu_machinery",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        agents_ext_root,
        machinery_primary / "agents_extensions",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    _git(machinery_primary, "init", "-q", "-b", "main")
    _git(machinery_primary, "remote", "add", "origin", "https://github.com/agentic-machinery/machinery.git")
    _git(machinery_primary, "config", "extensions.worktreeConfig", "true")
    _git(machinery_primary, "add", "-A")
    _git(machinery_primary, "commit", "-q", "-m", "machinery")

    machinery_worktree = tmp_path / "machinery-worktree"
    _git(machinery_primary, "worktree", "add", "-q", "-b", "schema-bump", str(machinery_worktree))
    worktree_schema = (
        machinery_worktree / "lu_machinery" / "schemas" / "code-review-findings.v1.schema.json"
    )
    modified = json.loads(installed_bytes.decode("utf-8"))
    modified["$defs"]["overall"]["properties"]["worktree_only_probe"] = {"type": "boolean"}
    worktree_bytes = (json.dumps(modified, indent=2) + "\n").encode("utf-8")
    worktree_schema.write_bytes(worktree_bytes)
    assert store.digest(worktree_bytes) != installed_sha

    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    tool = tmp_path / "tool.py"
    tool.write_bytes(b"raise RuntimeError('unused')\n")
    cto_dir = tmp_path / "cto"
    cto_dir.mkdir()
    starter = cto_dir / "start"
    starter.touch(mode=0o700)
    selector = tmp_path / "selector.yaml"
    selector.write_text("version: 1\nactive_slugs: {}\n", encoding="utf-8")
    host_file = tmp_path / "host.v1.json"
    host_file.write_text(
        json.dumps({
            "schema": host_context.SCHEMA,
            "state_root": str(state),
            "runtime": {"python": str(python), "lu_machinery": version_tag, "wheel_sha256": "a" * 64},
            "repos": {"public": str(primary), "machinery": str(machinery_primary)},
            "products": {"public": {"repo": "public", "python": str(python)}},
            "default_product": "public",
            "private_tools": {"example": {"path": str(tool), "sha256": hashlib.sha256(tool.read_bytes()).hexdigest()}},
            "cto": {"workspace": str(cto_dir), "starter": str(starter), "config_dir": str(cto_dir)},
            "selector_file": str(selector),
            "monitor_url": "http://127.0.0.1:8765",
        }),
        encoding="utf-8",
    )

    def run_dry(cwd: Path, *extra_args: str, repo_key: str = "public", expected: int = 0) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "TMPDIR": str(scratch),
            "LANG": "C.UTF-8",
            host_context.CONTEXT_ENV: str(host_file),
            "LEARN_UKRAINIAN_PYTHON": str(python),
            "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(machinery_primary),
            "LU_STATE_ROOT": str(state),
            "LU_PRODUCT_ROOT": str(primary),
            "LU_DISPATCH_ISOLATION": "fallback",
            "PYTEST_CURRENT_TEST": os.environ["PYTEST_CURRENT_TEST"],
            "LU_TEST_DISPATCH_HEALTHY_HOST": os.environ["LU_TEST_DISPATCH_HEALTHY_HOST"],
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        proc = subprocess.run(
            [
                str(python),
                "-m",
                "lu_machinery.dispatch",
                "dispatch",
                "--agent",
                "sol",
                "--model",
                CURRENT_SOL,
                "--effort",
                "high",
                "--mode",
                "read-only",
                "--repo",
                repo_key,
                "--worktree",
                "--base",
                "main",
                "--review-profile",
                "code",
                "--require-review-verdict",
                "--prompt",
                "Review the change.",
                "--dry-run",
                *extra_args,
            ],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == expected, (proc.stdout, proc.stderr)
        return proc

    return SimpleNamespace(
        python=python,
        primary=primary,
        product_worktree=product_worktree,
        machinery_worktree=machinery_worktree,
        installed_schema=installed_schema,
        installed_sha=installed_sha,
        worktree_schema=worktree_schema,
        worktree_bytes=worktree_bytes,
        run_dry=run_dry,
    )


def test_review_schema_binds_through_a_link_above_the_package_not_inside_it(tmp_path, monkeypatch):
    """Defect class (#2325): the packaged review schema is refused when its package is imported through a link
    above it. A peer server imports its release through ``.venv -> .releases/runtime/<release>``, so every placed
    formal review (``--require-review-verdict``) failed before launch with a bare ``ValueError``. A link at the
    package directory or below it is still refused, with a typed reason, by both packaged-schema readers."""
    from lu_machinery.dispatcher import output_schema
    from lu_machinery.review import review_contract

    name = "code-review-findings.v1.schema.json"
    payload = review_contract._packaged_review_schema().read_bytes()
    release = tmp_path / "releases" / "runtime"
    (release / "lu_machinery" / "schemas").mkdir(parents=True)
    (release / "lu_machinery" / "schemas" / name).write_bytes(payload)
    (tmp_path / "venv").symlink_to(release)
    monkeypatch.setattr(output_schema, "_shadowed_installed_package_root", lambda: None)
    monkeypatch.setattr(review_contract, "_packaged_review_schema",
                        lambda: tmp_path / "venv" / "lu_machinery" / "schemas" / name)
    options = output_schema.bind_review_schema(None, tmp_path)
    assert options["output_schema_path"] == str(release / "lu_machinery" / "schemas" / name)
    assert output_schema.load({**options, "require_review_verdict": "True", "review_profile": "code"})

    inside = tmp_path / "inside" / "lu_machinery"
    inside.mkdir(parents=True)
    (inside / "schemas").symlink_to(release / "lu_machinery" / "schemas")
    (tmp_path / "root-link").mkdir()
    (tmp_path / "root-link" / "lu_machinery").symlink_to(release / "lu_machinery")  # the package directory itself
    dangling = tmp_path / "dangling" / "lu_machinery" / "schemas"
    dangling.mkdir(parents=True)
    (dangling / name).symlink_to(tmp_path / "absent.json")
    (tmp_path / "missing-link").mkdir()
    (tmp_path / "missing-link" / "lu_machinery").symlink_to(tmp_path / "absent-package")
    # Present, missing behind a linked package, and a dangling schema link: each is the link refusal (round 3 F2).
    for linked in (inside / "schemas" / name, tmp_path / "root-link" / "lu_machinery" / "schemas" / name,
                   tmp_path / "missing-link" / "lu_machinery" / "schemas" / name, dangling / name):
        monkeypatch.setattr(review_contract, "_packaged_review_schema", lambda linked=linked: linked)
        with pytest.raises(ValueError, match="review_output_schema_symlink"):
            output_schema.bind_review_schema(None, tmp_path)
    # The installed copy a checkout run selects (shadowed package) keeps the same boundary.
    parts = ("schemas", name)
    assert output_schema._read_packaged_under(release / "lu_machinery", parts)[1] == payload
    linked_parent = output_schema._read_packaged_under(tmp_path / "venv" / "lu_machinery", parts)
    assert linked_parent == (release / "lu_machinery" / "schemas" / name, payload)
    for root in (tmp_path / "root-link" / "lu_machinery", inside):
        monkeypatch.setattr(output_schema, "_shadowed_installed_package_root", lambda root=root: root)
        with pytest.raises(ValueError, match="review_output_schema_symlink"):
            output_schema.bind_review_schema(None, tmp_path)


def test_review_schema_binds_installed_release_from_primary_checkout(tmp_path):
    """Denominator case 1 (#1648): primary checkout binds installed review schema and refuses differing --output-schema.

    Defect class: a review output schema bound from a worktree or checkout copy whose bytes differ
    from the installed release.
    """
    fx = _installed_review_schema_fixture(tmp_path)
    plan = json.loads(fx.run_dry(fx.primary).stdout)
    assert plan["output_schema_path"] == str(fx.installed_schema)
    assert plan["output_schema_sha256"] == fx.installed_sha

    checkout_copy = fx.primary / "lu_machinery" / "schemas" / "code-review-findings.v1.schema.json"
    checkout_copy.parent.mkdir(parents=True)
    checkout_copy.write_bytes(fx.worktree_bytes)
    refused = fx.run_dry(
        fx.primary,
        "--output-schema",
        "lu_machinery/schemas/code-review-findings.v1.schema.json",
        expected=2,
    )
    assert "review_output_schema_mismatch" in refused.stderr


def test_review_schema_binds_installed_release_from_product_worktree(tmp_path):
    """Denominator case 2 (#1648): product worktree binds installed review schema and refuses differing --output-schema.

    Defect class: a review output schema bound from a worktree whose bytes differ from the installed release.
    """
    fx = _installed_review_schema_fixture(tmp_path)
    plan = json.loads(fx.run_dry(fx.product_worktree).stdout)
    assert plan["output_schema_path"] == str(fx.installed_schema)
    assert plan["output_schema_sha256"] == fx.installed_sha

    refused = fx.run_dry(
        fx.product_worktree,
        "--output-schema",
        str(fx.worktree_schema),
        expected=2,
    )
    assert "review_output_schema_mismatch" in refused.stderr


def test_review_schema_binds_installed_release_from_machinery_worktree_with_differing_schema(tmp_path):
    """Denominator case 3 (#1648): machinery worktree (even without -P) binds installed schema, never worktree copy.

    Defect class: a review output schema bound from a worktree whose bytes differ from the installed release.
    """
    from lu_machinery.dispatcher import output_schema

    fx = _installed_review_schema_fixture(tmp_path)
    # Without -P, sys.path[0] shadows lu_machinery with the machinery worktree copy.
    plan = json.loads(fx.run_dry(fx.machinery_worktree).stdout)
    assert plan["output_schema_path"] == str(fx.installed_schema)
    assert plan["output_schema_sha256"] == fx.installed_sha
    assert plan["output_schema_path"] != str(fx.worktree_schema)

    # Explicit worktree schema path (absolute via CLI, relative via bind_review_schema) is refused with a typed reason.
    refused_abs = fx.run_dry(
        fx.machinery_worktree,
        "--output-schema",
        str(fx.worktree_schema),
        expected=2,
    )
    assert "review_output_schema_mismatch" in refused_abs.stderr
    # A hard link of the installed schema at another path is also refused.
    refused_link = fx.run_dry(
        fx.machinery_worktree,
        "--output-schema",
        str(tmp_path / "uv-cache-hardlink.json"),
        expected=2,
    )
    assert "review_output_schema_mismatch" in refused_link.stderr
    # Passing the exact installed packaged schema path succeeds and binds its digest.
    explicit_ok = json.loads(
        fx.run_dry(
            fx.machinery_worktree,
            "--output-schema",
            str(fx.installed_schema),
        ).stdout
    )
    assert explicit_ok["output_schema_path"] == str(fx.installed_schema)
    assert explicit_ok["output_schema_sha256"] == fx.installed_sha
    with pytest.raises(ValueError, match="review_output_schema_mismatch"):
        output_schema.bind_review_schema("lu_machinery/schemas/code-review-findings.v1.schema.json", fx.machinery_worktree)

    # Load-time guard (used by the isolated supervisor) also refuses a worktree schema bound on a review-verdict task.
    with pytest.raises(ValueError, match="review_output_schema_mismatch"):
        output_schema.load({
            "require_review_verdict": "True",
            "review_profile": "code",
            "output_schema_path": str(fx.worktree_schema),
            "output_schema_sha256": store.digest(fx.worktree_bytes),
            "review_write_root": str(fx.worktree_schema.parent),
        })


_CYBER_REFUSAL_MESSAGE = (
    "This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request. "
    "If you\u2019re doing authorized security work that requires more cyber permissive safeguards, apply for Daybreak "
    "access via https://example.invalid/daybreak before retrying."
)


def test_codex_turn_failed_safety_refusal_replays_named_runs_without_withheld_text(tmp_path):
    """Defect class (#3170 AC-01/AC-04): Codex turn.failed cybersecurity refusals with no rollout code or on placed
    peers fell back to withheld stderr cause unknown instead of codex: provider_policy_refusal (cyber_policy)."""
    from lu_machinery.dispatcher.types import SafetyFilterRefusal, TaskSpec

    stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started", "thread_id": _THREAD},
            {"type": "turn.started"},
            {"type": "error", "message": _CYBER_REFUSAL_MESSAGE},
            {"type": "turn.failed", "error": {"message": _CYBER_REFUSAL_MESSAGE}},
        )
    ) + "\n"
    raw_stderr = f"\x1b[31mERROR:\x1b[0m {_CYBER_REFUSAL_MESSAGE}\nsecret /home/ops/private/token"
    parsed = codex.parse(stdout, raw_stderr, 1, None)
    assert parsed.error == "codex: provider_policy_refusal (cyber_policy)"
    assert parsed.text is None
    assert parsed.rate_limited is False
    assert parsed.safety_refusal == SafetyFilterRefusal(cause="provider_policy_refusal", provider="openai")
    for forbidden in ("Daybreak", "example.invalid", "withheld", "rephrasing", "/home/ops"):
        assert forbidden not in parsed.error

    # Bio and misalignment terminal refusals keep their closed codes without storing raw text.
    bio_stdout = json.dumps({"type": "turn.failed", "error": {"message": "This content was flagged for possible biological risk."}})
    bio = codex.parse(bio_stdout, raw_stderr, 1, None)
    assert bio.error == "codex: provider_policy_refusal (bio_policy)"
    assert bio.safety_refusal == SafetyFilterRefusal(cause="provider_policy_refusal", provider="openai")

    mis_stdout = json.dumps({"type": "turn.failed", "error": {"message": "This request violated the misalignment policy."}})
    mis = codex.parse(mis_stdout, raw_stderr, 1, None)
    assert mis.error == "codex: provider_policy_refusal (misalignment_policy_violation)"
    assert mis.safety_refusal == SafetyFilterRefusal(cause="provider_policy_refusal", provider="openai")

    # Placed settlement preserves both turn.failed refusals and boundary codex_policy receipts without leaking stderr.
    class _FakeRun:
        def __init__(self, stream_body: str, boundary_policy: dict[str, str] | None, abandoned: list[tuple[str, str | None]]):
            self._stream_body = stream_body
            self._boundary_policy = boundary_policy
            self._abandoned = abandoned

        def imported_output(self, _n, name):
            if name == "stdout":
                return self._stream_body.encode("utf-8")
            if name == "stderr":
                return raw_stderr.encode("utf-8")
            return None

        def read(self):
            return {"launches": {"1": {"boundary": {"codex_policy": self._boundary_policy} if self._boundary_policy else {}}}}

        def abandon(self, status, error):
            self._abandoned.append((status, error))

    for stream_body, boundary_policy in (
        (stdout, None),
        (
            "\n".join(
                json.dumps(event)
                for event in (
                    {"type": "thread.started", "thread_id": _THREAD},
                    {"type": "turn.started"},
                    {"type": "turn.failed", "error": {"message": "provider text"}},
                )
            ) + "\n",
            {"thread_id": _THREAD, "code": "cyber_policy"},
        ),
    ):
        abandoned: list[tuple[str, str | None]] = []
        record: dict[str, object] = {"task_id": "debt28-guard-reads-r1b", "run_nonce": "a" * 32}
        spec = TaskSpec(
            task_id="debt28-guard-reads-r1b", agent="codex", model=CURRENT_SOL, effort="high",
            mode="read-only", worktree=tmp_path, prompt_file=tmp_path / "p", final_file=tmp_path / "f",
        )
        stdout_log = tmp_path / "stdout.log"
        stderr_log = tmp_path / "stderr.log"
        worker._settle_placed_provider(
            _FakeRun(stream_body, boundary_policy, abandoned), spec, record,
            SimpleNamespace(n=1, returncode=1), stdout_log, stderr_log, None,
        )
        assert abandoned == [("failed", "codex: provider_policy_refusal (cyber_policy)")]
        assert record["provider_safety_refusal"] == {"cause": "provider_policy_refusal", "provider": "openai"}
        assert "Daybreak" not in stderr_log.read_text(encoding="utf-8")
        assert "/home/ops" not in stderr_log.read_text(encoding="utf-8")


def test_agy_output_copyright_filter_is_named_apart_without_withheld_text():
    """Defect class (#3170 AC-01): AGY output copyright filter fell through to unclassified error instead of a
    closed output_content_filter cause separate from subject policy refusals."""
    from lu_machinery.dispatcher.providers import agy
    from lu_machinery.dispatcher.types import SafetyFilterRefusal

    stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"event": "init", "model": "gemini-4-neon-high"},
            {
                "event": "result",
                "result": {
                    "status": "ERROR",
                    "response": "",
                    "error": (
                        "agent executor error: generating and executing: A response attempt was blocked by content "
                        "safety filters: The generated content was filtered because it may contain material that "
                        "resembles existing copyrighted works. verbatim-excerpt-secret"
                    ),
                },
            },
        )
    ) + "\n"
    parsed = agy.parse(stdout, "raw stderr text", 3, None)
    assert parsed.error == "agy: output_content_filter (copyright)"
    assert parsed.text is None
    assert parsed.safety_refusal == SafetyFilterRefusal(cause="output_content_filter", provider="google")
    assert "verbatim-excerpt-secret" not in parsed.error
    assert "copyrighted works" not in parsed.error


def test_ordinary_failure_quoting_safety_refusal_words_is_not_classified_as_refusal():
    """Defect class (#3170 AC-05): ordinary failures whose commands, replies, notices, or stderr quote safety-filter
    wording (e.g. a review of this change or cto-triage4) are misclassified as provider refusals."""
    from lu_machinery.dispatcher.providers import agy

    quoted_items_stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started", "thread_id": _THREAD},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": f"grep '{_CYBER_REFUSAL_MESSAGE}' lu_machinery/",
                    "aggregated_output": _CYBER_REFUSAL_MESSAGE,
                },
            },
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": _CYBER_REFUSAL_MESSAGE},
            },
            {"type": "error", "message": _CYBER_REFUSAL_MESSAGE},
            {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}},
        )
    ) + "\n"
    parsed_cmd = codex.parse(quoted_items_stdout, f"\x1b[31m{_CYBER_REFUSAL_MESSAGE}\x1b[0m", 1, None)
    assert parsed_cmd.safety_refusal is None
    assert "provider_policy_refusal" not in (parsed_cmd.error or "")

    # Mid-sentence quote inside turn.failed is not a provider refusal either (anchored match).
    quoted_mid = json.dumps({
        "type": "turn.failed",
        "error": {"message": f"unexpected status 400 Bad Request: {_CYBER_REFUSAL_MESSAGE}"},
    })
    parsed_mid = codex.parse(quoted_mid, "", 1, None)
    assert parsed_mid.safety_refusal is None
    assert "provider_policy_refusal" not in (parsed_mid.error or "")

    # AGY quoting the copyright filter text inside a different error or stderr is not classified as output_content_filter.
    agy_quoted = json.dumps({
        "event": "result",
        "result": {
            "status": "ERROR",
            "response": "",
            "error": (
                "API error: test quoted 'A response attempt was blocked by content safety filters: "
                "The generated content was filtered because it may contain material that resembles existing copyrighted works.'"
            ),
        },
    })
    parsed_agy = agy.parse(agy_quoted, "A response attempt was blocked by content safety filters", 3, None)
    assert parsed_agy.safety_refusal is None
    assert "output_content_filter" not in (parsed_agy.error or "")


pytestmark = [pytest.mark.usefixtures('configured_roots')]
