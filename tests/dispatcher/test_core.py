"""Private-input policy, child environment, CLI flags, timeouts and worker identity."""

import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import yaml
from lu_machinery.dispatcher import agy_sandbox, checks, cli, git, providers, store, worker
from lu_machinery.dispatcher.cli import ALIASES, build_parser
from lu_machinery.dispatcher.environment import child_env
from lu_machinery.dispatcher.providers import muse
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.lib import rules_core
from tests.dispatcher.conftest import await_file, run_git
from tests.helpers.product_tree import configured_roots  # noqa: F401
from lu_machinery.common.repo_root import machinery_root
from tests.helpers import current_sol

CURRENT_SOL = current_sol()





# ---- ported from tests/test_delegate.py (C-2188 unit D) ----


def test_legacy_archive_is_read_only_and_nonce_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    archive = tmp_path / "archive"
    archive.mkdir()
    result = archive / "old.result"
    result.write_text("archived report")
    path = archive / "old.json"
    path.write_text(
        json.dumps(
            dict(task_id="old", status="needs_finalize", run_nonce="n", result_file=str(tmp_path / "old.result"))
        )
    )
    before = path.read_bytes()
    assert store.read("old", "n")["result_file"] == str(result)
    assert store.list_tasks() == []
    assert len(store.list_tasks(include_archive=True)) == 1
    with pytest.raises(ValueError, match="nonce mismatch"):
        store.read("old", "wrong")
    with pytest.raises(ValueError, match="legacy task"):
        worker.cancel("old", "n")
    assert path.read_bytes() == before


@pytest.fixture
def spec(tmp_path):
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, timeout=30)
    workspace = tmp_path / ".worktrees/dispatch/muse/task"
    workspace.mkdir(parents=True)
    prompt = tmp_path / "brief.txt"
    prompt.write_text("public input")
    return TaskSpec("task", "muse", "model", None, "read-only", workspace, prompt, tmp_path / "task.result")


def assert_private_input_policy(spec, repo_key, error):
    if spec.agent == "muse":
        spec = dataclasses.replace(spec, options={**spec.options, "contributor_mode": "on"})
        checks.check_private_input(spec, repo_key)
        if spec.mode == "workspace-write":
            with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
                muse.build(spec, {})
            assert spec.options["contributor_mode"] == "off"
        else:
            argv = muse.build(spec, {}).argv
            assert argv[argv.index("--contributor-mode") + 1] == "off"
    else:
        with pytest.raises(ValueError, match=error):
            checks.check_private_input(spec, repo_key)


@pytest.mark.parametrize("agent", ["muse", "opencode"])
@pytest.mark.parametrize("classification", [{"role": "private-product"}, {"role": "product", "private": True}])
def test_private_repo_and_prompt_origin_cannot_bypass_private_policy(spec, private_repos, agent):
    private, alias = private_repos
    spec = dataclasses.replace(spec, agent=agent)
    assert_private_input_policy(spec, "private", "private input")
    for origin in (private / "secret.txt", alias / "secret.txt"):
        assert_private_input_policy(
            dataclasses.replace(spec, options={"prompt_file": str(origin)}), "public", "private prompt file"
        )


@pytest.fixture
def classification():
    return {"role": "private-product"}


@pytest.fixture
def private_repos(tmp_path, monkeypatch, classification):
    config = tmp_path / "repos.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "public": {"default": True, "local_name": "public", "role": "public-monorepo"},
                    "private": {
                        "local_name": "vault-data",
                        "github": "ExampleOrg/SealedNotes",
                        **classification,
                    },
                }
            }
        )
    )
    monkeypatch.setattr(git, "machinery_path", lambda _rel: config)
    monkeypatch.setattr(checks, "machinery_path", lambda _rel: config)
    (tmp_path / "public").mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q", str(tmp_path / "public")], check=True)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path / "public"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(tmp_path / "public"))
    private = tmp_path / "vault-data"
    private.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(private, target_is_directory=True)
    return private, alias


@pytest.mark.parametrize("classification", [{"role": "private-product"}, {"role": "product", "private": True}])
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.parametrize("source", ["repo", "prompt-origin", "symlink-origin", "owned-path", "encoded-identifier"])
def test_private_muse_never_receives_contributor_on(spec, private_repos, mode, source):
    private, alias = private_repos
    options = {"contributor_mode": "on", "unrelated": "preserved"}
    if source in {"prompt-origin", "symlink-origin"}:
        root = private if source == "prompt-origin" else alias
        options["prompt_file"] = str(root / "brief.txt")
    elif source == "owned-path":
        spec.prompt_file.write_text(f"Owned paths: {private}/notes.md")
    elif source == "encoded-identifier":
        spec.prompt_file.write_text("Owned paths: %56AULT%2dDATA/notes.md")
    expected_options = {**options, "contributor_mode": "off"}
    spec = dataclasses.replace(spec, mode=mode, options=options)
    before = spec.prompt_file.read_bytes()

    checks.check_private_input(spec, "private" if source == "repo" else "public")

    if mode == "workspace-write":
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            muse.build(spec, {})
    else:
        argv = muse.build(spec, {}).argv
        assert argv[argv.index("--contributor-mode") + 1] == "off"
    assert spec.options == expected_options
    assert spec.prompt_file.read_bytes() == before


def test_public_muse_worker_forces_contributor_off(spec, private_repos):
    """Defect class: a public worker enables unqualified contributor data use."""
    spec = dataclasses.replace(spec, options={"contributor_mode": "on"})
    checks.check_private_input(spec, "public")
    argv = muse.build(spec, {}).argv
    assert argv[argv.index("--contributor-mode") + 1] == "off"


@pytest.mark.parametrize("agent", ["muse", "opencode"])
@pytest.mark.parametrize(
    "prompt",
    [
        pytest.param('Read "{private}/a=b.txt".', id="quoted-equals-private-path"),
        pytest.param("Read ({private}/a=b.txt).", id="parenthesized-equals-private-path"),
        pytest.param("Read file://{private}/secret.txt?v=1", id="file-uri-query-equals"),
        pytest.param("Read source:{encoded}", id="encoded-source-private-path"),
    ],
)
def test_private_path_equals_and_encoded_source_cannot_bypass_private_policy(spec, private_repos, agent, prompt):
    """Old tokenizer lost the private path after '=' or left source: escapes undecoded."""
    private, _ = private_repos
    prompt = prompt.format(private=private, encoded=str(private / "secret.txt").replace("/", "%2F"))
    spec = dataclasses.replace(spec, agent=agent)
    spec.prompt_file.write_text(prompt)
    assert_private_input_policy(spec, "public", "private path")
    assert spec.prompt_file.read_text() == prompt


@pytest.mark.parametrize("agent", ["muse", "opencode"])
@pytest.mark.parametrize(
    "prompt",
    [
        pytest.param("Discuss VAULT-DATA notes.", id="plain-directory"),
        pytest.param("Discuss EXAMPLEORG/SEALEDNOTES.", id="plain-slug"),
        pytest.param("Read file://{private}/secret.txt", id="file-uri-private-root"),
        pytest.param("Read file:///ExampleOrg/SealedNotes/secret.txt", id="file-uri-slug"),
        pytest.param("Discuss %56AULT%2dDATA notes.", id="once-encoded-directory"),
        pytest.param("Discuss %45XAMPLEORG%2f%53EALEDNOTES.", id="once-encoded-slug"),
        pytest.param("Read {encoded}", id="once-encoded-path"),
        pytest.param("Read --input={private}/secret.txt", id="option-private-path"),
    ],
)
def test_private_identifier_substring_contract(spec, private_repos, agent, prompt):
    """CTO policy replaces path tokenization with conservative identifier substrings."""
    private, _ = private_repos
    prompt = prompt.format(private=private, encoded=str(private / "secret.txt").replace("/", "%2F"))
    spec = dataclasses.replace(spec, agent=agent)
    spec.prompt_file.write_text(prompt)
    assert_private_input_policy(spec, "public", "private path")
    assert spec.prompt_file.read_text() == prompt


@pytest.mark.parametrize("agent", ["muse", "opencode"])
@pytest.mark.parametrize("prompt", ["[notes](100%.md)", "Read file:///public/100%.md"])
def test_public_literal_percent_is_not_a_malformed_escape_refusal(spec, private_repos, agent, prompt):
    """Old tokenizer incorrectly refused public100percent CommonMark and file URI inputs."""
    spec = dataclasses.replace(spec, agent=agent)
    spec.prompt_file.write_text(prompt)
    checks.check_private_input(spec, "public")
    assert spec.prompt_file.read_text() == prompt


@pytest.mark.parametrize("agent", ["muse", "opencode"])
@pytest.mark.parametrize(
    "prompt",
    [
        "./alias/secret.txt",
        "'alias/a file.txt'",
        "--input=alias/secret.txt",
        "%2556AULT%252dDATA",
        "https://example.invalid/guide?q=100%25",
        "Public input with 100% progress, %GG, and an unfinished [link](",
    ],
)
def test_lexical_contract_allows_aliases_double_encoding_and_public_text(spec, private_repos, agent, prompt):
    """Approved policy change: old alias refusals now pass; no alias resolution or recursive decoding."""
    spec = dataclasses.replace(spec, agent=agent, options={"prompt_file": "-"})
    spec.prompt_file.write_text(prompt)
    checks.check_private_input(spec, "public")
    assert spec.prompt_file.read_text() == prompt


@pytest.mark.parametrize("agent", ["codex", "claude", "cursor", "agy"])
def test_private_input_policy_leaves_other_providers_unchanged(spec, private_repos, agent):
    private, _ = private_repos
    spec = dataclasses.replace(spec, agent=agent, options={"prompt_file": str(private / "brief.txt")})
    spec.prompt_file.write_text("Read ExampleOrg/SealedNotes with 100% progress.")
    checks.check_private_input(spec, "private")


@pytest.mark.parametrize("agent", ["muse", "opencode"])
def test_empty_private_identifiers_do_not_refuse_all_public_prompts(spec, tmp_path, monkeypatch, agent):
    config = tmp_path / "repos.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "private": {"default": True, "local_name": "", "github": "", "private": True},
                    "public": {"local_name": "public"},
                }
            }
        )
    )
    monkeypatch.setattr(git, "machinery_path", lambda _rel: config)
    monkeypatch.setattr(checks, "machinery_path", lambda _rel: config)
    root = tmp_path / "protected-root"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(root))
    spec = dataclasses.replace(spec, agent=agent)
    checks.check_private_input(spec, "public")
    spec.prompt_file.write_text(f"Read {root}/secret.txt")
    assert_private_input_policy(spec, "public", "private path")


@pytest.mark.parametrize("character", ["\n", "\u202e", "\u2028"])
def test_worktree_path_contract_defers_unicode_characters_to_git(sandbox, character):
    """Approved policy change: remove extra Unicode refusal while retaining dispatch containment."""
    path = sandbox.repo / ".worktrees/dispatch/codex" / f"name{character}part"
    planned, branch, sha = git.worktree_plan(sandbox.repo, "codex", "path-policy", "main", worktree=path)
    assert planned == path
    assert branch == "codex/path-policy"
    assert sha == run_git(sandbox.repo, "rev-parse", "main")


def test_worktree_plan_retains_containment_symlinks_repo_identity_and_git_failures(sandbox):
    parent = sandbox.repo / ".worktrees/dispatch/codex"
    parent.mkdir(parents=True)
    alias = parent / "alias"
    alias.symlink_to(parent, target_is_directory=True)
    for path in (sandbox.repo / "outside", alias / "child"):
        with pytest.raises(ValueError, match="dispatch directory without symlinks"):
            git.worktree_plan(sandbox.repo, "codex", "safe-path", "main", worktree=path)
    with pytest.raises(subprocess.CalledProcessError):
        git.worktree_plan(sandbox.repo, "codex", "missing-cwd", "main", cwd=parent / "missing")
    path = parent / "existing"
    sha = run_git(sandbox.repo, "rev-parse", "main")
    git.create_worktree(sandbox.repo, path, "codex/existing", sha)
    assert git.worktree_plan(sandbox.repo, "codex", "existing", "main", cwd=path) == (path, "codex/existing", sha)
    with pytest.raises(ValueError, match="existing dispatch worktree root"):
        git.worktree_plan(sandbox.repo, "codex", "nested", "main", cwd=path / "scripts")
    foreign = parent / "foreign"
    foreign.mkdir()
    run_git(foreign, "init", "-b", "main")
    with pytest.raises(ValueError, match="different repository"):
        git.worktree_plan(sandbox.repo, "codex", "foreign", "main", cwd=foreign)


def test_review_family_uses_model_family_not_harness_and_refuses_unknown():
    checks.check_review_family(CURRENT_SOL, "claude-opus-5-5")
    checks.check_review_family("claude-opus-5-5", "grok-4.7-high")
    for author, reviewer in (
        (CURRENT_SOL, "gpt-6-luna"),
        ("claude-opus-5-5", "claude-sonnet-5-5"),
        ("unknown", CURRENT_SOL),
        (CURRENT_SOL, "unknown"),
    ):
        with pytest.raises(ValueError, match="known, different"):
            checks.check_review_family(author, reviewer)


def test_resource_floor_and_both_filesystems_with_injected_values(tmp_path, monkeypatch):
    real_read = Path.read_text
    available = 8.5 * 1024**3
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path, *a, **kw: (
            f"MemAvailable: {int(available / 1024)} kB\n"
            if path == Path("/proc/meminfo")
            else real_read(path, *a, **kw)
        ),
    )
    probes = []
    monkeypatch.setattr(
        checks.shutil, "disk_usage", lambda path: probes.append(path) or SimpleNamespace(used=89, total=100)
    )
    checks.check_resources([tmp_path, tmp_path / "nonexistent"])
    assert probes == [tmp_path, tmp_path]
    available -= 1024
    with pytest.raises(ValueError, match=r"8\.5 GiB"):
        checks.check_resources([tmp_path])
    available += 1024
    monkeypatch.setattr(checks.shutil, "disk_usage", lambda path: SimpleNamespace(used=90, total=100))
    with pytest.raises(ValueError, match="90%"):
        checks.check_resources([tmp_path])


def test_environment_contains_only_context_and_selected_auth(spec, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("GH_TOKEN", "SSH_AUTH_SOCK", "INFRA_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "MUSE_API_KEY"):
        monkeypatch.setenv(name, f"test-{name.lower()}")
    env = child_env(spec)
    assert env["MUSE_API_KEY"] == "test-muse_api_key"
    assert not {"GH_TOKEN", "SSH_AUTH_SOCK", "INFRA_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"} & env.keys()
    for account, directory in (("a", ".claude"), ("b", ".claude-b")):
        env = child_env(dataclasses.replace(spec, agent="claude", claude_account=account))
        assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / directory)
        assert "MUSE_API_KEY" not in env


def test_cursor_child_env_present_process_key_wins_over_env_file(spec, monkeypatch):
    loader = Mock(return_value="stub-file-key")
    monkeypatch.setattr("lu_machinery.agent_runtime.adapters.cursor._load_cursor_api_key_from_env_file", loader)
    monkeypatch.setenv("CURSOR_API_KEY", "stub-process-key")

    env = child_env(dataclasses.replace(spec, agent="cursor"))

    assert env["CURSOR_API_KEY"] == "stub-process-key"
    loader.assert_not_called()


@pytest.mark.parametrize("process_key", [None, "", " \t\n"], ids=["missing", "blank", "whitespace_only"])
def test_cursor_child_env_missing_or_blank_process_key_falls_back_to_env_file(spec, monkeypatch, process_key):
    loader = Mock(return_value="stub-file-key")
    monkeypatch.setattr("lu_machinery.agent_runtime.adapters.cursor._load_cursor_api_key_from_env_file", loader)
    if process_key is None:
        monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    else:
        monkeypatch.setenv("CURSOR_API_KEY", process_key)

    env = child_env(dataclasses.replace(spec, agent="cursor"))

    assert env["CURSOR_API_KEY"] == "stub-file-key"
    assert os.environ.get("CURSOR_API_KEY") == process_key
    loader.assert_called_once_with()


@pytest.mark.parametrize("process_key", [None, "", " \t\n"], ids=["missing", "blank", "whitespace_only"])
def test_cursor_child_env_missing_or_blank_key_without_file_key_forwards_nothing(spec, monkeypatch, process_key):
    loader = Mock(return_value=None)
    monkeypatch.setattr("lu_machinery.agent_runtime.adapters.cursor._load_cursor_api_key_from_env_file", loader)
    if process_key is None:
        monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    else:
        monkeypatch.setenv("CURSOR_API_KEY", process_key)

    assert "CURSOR_API_KEY" not in child_env(dataclasses.replace(spec, agent="cursor"))
    loader.assert_called_once_with()


@pytest.mark.parametrize("agent", ["codex", "claude", "agy", "muse", "opencode"])
@pytest.mark.parametrize("process_key", [None, "stub-process-key", "", " \t\n"])
def test_non_cursor_child_env_never_loads_or_forwards_cursor_key(spec, monkeypatch, agent, process_key):
    loader = Mock(return_value="stub-file-key")
    monkeypatch.setattr("lu_machinery.agent_runtime.adapters.cursor._load_cursor_api_key_from_env_file", loader)
    if process_key is None:
        monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    else:
        monkeypatch.setenv("CURSOR_API_KEY", process_key)

    assert "CURSOR_API_KEY" not in child_env(dataclasses.replace(spec, agent=agent))
    loader.assert_not_called()


def test_cursor_child_env_corrupt_invalid_utf8_file_forwards_no_key_without_raising(spec, monkeypatch, tmp_path, capsys):
    key_file = tmp_path / "api.key.env"
    key_file.write_bytes(b"CURSOR_API_KEY=stub-\xff-key\n")
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.setattr("lu_machinery.agent_runtime.adapters.cursor._cursor_api_key_env_path", lambda: key_file)

    assert "CURSOR_API_KEY" not in child_env(dataclasses.replace(spec, agent="cursor"))
    assert capsys.readouterr() == ("", "")


def test_grok_build_is_no_alias_and_an_unknown_agent_names_the_supported_agents(sandbox):
    """Operator 2026-10-27: an agent alias silently launched another CLI. Grok runs as its own provider (#2133);
    the historical seat name grok-build is no alias for it and is refused, naming the supported agents."""
    result = sandbox.cli("dispatch", "--agent", "grok-build", "--model", "grok-4.7", "--prompt", "Explain X",
                         expected=2)
    assert "unknown agent 'grok-build'; supported agents: codex, claude, cursor, grok, agy, muse, opencode" in result.stderr
    assert not sandbox.tasks.exists()


@pytest.mark.parametrize("agent", providers.PROVIDERS)
def test_read_only_mode_denies_edits_on_every_provider(sandbox, tmp_path, monkeypatch, agent):
    """C-2916 P6 removed the lexical refusal; read-only is now held by each CLI's own write lock or refused."""
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Fix the bug in X.\n")
    model = (
        "xai-grok5" if agent == "grok"
        else "grok-4.7-high" if agent == "cursor"
        else "vendor/model"
    )  # native Grok and unified Grok Build 2.x Cursor refuse third-party models by default
    spec = TaskSpec("ro", agent, model, None, "read-only", tmp_path, prompt, tmp_path / "final", "a")
    if agent == "muse":
        workspace = sandbox.repo / ".worktrees/dispatch/muse/ro"
        workspace.mkdir(parents=True)
        spec = dataclasses.replace(spec, worktree=workspace)
    refused: dict[str, str] = {}
    if agent in refused:
        with pytest.raises(ValueError, match=f"read_only_unenforceable: {agent} cannot run --mode read-only"):
            providers.load(agent).build(spec, {})
        result = sandbox.cli("dispatch", "--agent", agent, "--model", "vendor/model", "--prompt", "Fix X", expected=2)
        assert f"read_only_unenforceable: {agent} cannot run --mode read-only" in result.stderr
        assert refused[agent] in result.stderr
        assert not sandbox.tasks.exists()
        return
    if agent == "agy":
        # AGY has no write lock of its own: read-only is refused where its bubblewrap boundary cannot
        # start, and otherwise every build returns that boundary, never a bare agy (C-3027).
        monkeypatch.setattr("lu_machinery.dispatcher.agy_sandbox.unavailable", lambda: "bubblewrap (bwrap) is not installed")
        with pytest.raises(ValueError, match="read_only_unenforceable: agy cannot run --mode read-only: bubblewrap"):
            providers.load(agent).build(spec, {})
        monkeypatch.setattr("lu_machinery.dispatcher.agy_sandbox.unavailable", lambda: None)
    env = {}
    if agent in {"cursor", "grok"}:  # unified Grok Build 2.x stand-in: both binaries symlink to agent-host-2.0.31
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        host_bin = bin_dir / "agent-host-2.0.31-linux-x86_64"
        host_bin.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 'grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]'\n")
        host_bin.chmod(0o755)
        (bin_dir / ("cursor-agent" if agent == "cursor" else "grok")).symlink_to(host_bin)
        env = {"PATH": str(bin_dir)}
    invocation = providers.load(agent).build(spec, env)
    argv = invocation.argv
    if agent == "agy":
        split = argv.index("--")
        assert argv[1:4] == ["-I", "-c", agy_sandbox._BOOTSTRAP] and argv[4] == str(machinery_root().parent)
        assert argv[argv.index("--worktree") + 1] == str(tmp_path) and argv[split + 1] == "agy"
        assert argv[argv.index("--receipt") + 1] == str(tmp_path / "final.sandbox.json")
        assert argv[argv.index("--add-dir") + 1] == str(tmp_path)
        assert argv[argv.index("--log-file") + 1] == str(agy_sandbox.log_file("ro"))  # private scratch
        assert argv.index("--dangerously-skip-permissions") > split
    elif agent == "codex":
        assert "--dangerously-bypass-approvals-and-sandbox" in argv  # supervisor's read-only OS mounts hold the policy
    elif agent == "cursor":
        # The read-only permission profile the write boundary projects holds the policy, never a bypass flag.
        # Grok Build 2.x rejects --disable-project-configs.
        assert "--approve-mcps" in argv and "--disable-project-configs" not in argv and not {"--mode", "--force", "--yolo", "--sandbox"} & set(argv)
    elif agent == "muse":
        assert {"--disable-write", "--disable-shell"} <= set(argv)
    elif agent == "grok":
        # Headless: every tool is approved without a prompt, and the denies win over that approval. The write
        # boundary holds the policy; Grok's own sandbox profile is its built-in ``off``.
        denies = {argv[index + 1] for index, part in enumerate(argv) if part == "--deny"}
        assert {"Write", "Edit", "Bash(git push *)", "Bash(gh pr merge *)"} <= denies and "Bash" not in denies
        assert {"--always-approve", "--no-plan"} <= set(argv)
        assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
        assert argv[argv.index("--sandbox") + 1] == "off"  # the CLI's built-in no-sandbox profile
        assert argv[argv.index("--disallowed-tools") + 1].split(",") == [
            "ask_user_question", "scheduler_create", "monitor", "workflow", "search_replace"]
        assert invocation.env["GROK_DISABLE_AUTOUPDATER"] == "1" and invocation.stdin is None
    elif agent == "claude":
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        # A direct provider build publishes no per-shell prefix. The supervisor's write boundary holds Bash.
        assert "Bash" in argv[argv.index("--allowedTools") + 1].split(",")
        assert "CLAUDE_CODE_SHELL_PREFIX" not in invocation.env
        assert not any(key.startswith("LU_REVIEW_SHELL_") for key in invocation.env)
        assert {"Edit", "Write", "NotebookEdit"} <= set(argv[argv.index("--disallowedTools") + 1].split(","))
        # dontAsk still runs what a loaded settings file allows, and a worktree loads the main checkout's
        # local file (Grok F4). Lists merge across sources, so no source's write allow may take effect.
        write_rule = "Bash(touch *)"
        policy = json.dumps({"permissions": {"allow": [write_rule]}})
        # --restricted still loads managed settings (Sol F5): a managed file or a server-managed cache refuses.
        managed, config = tmp_path / "etc-claude-code", tmp_path / "config"
        monkeypatch.setattr("lu_machinery.agent_runtime.env_sanitize._CLAUDE_MANAGED_SETTINGS_DIR", managed)
        config.mkdir()
        run_env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config)}
        for source, expected in ((managed / "managed-settings.json", "managed policy in /etc/claude-code is present"),
                                 (config / "remote-settings.json", "the server-managed settings cache holds a policy")):
            source.parent.mkdir(exist_ok=True)
            source.write_text(policy)
            assert providers.read_only_refusal(agent, run_env) == (
                f"read_only_unenforceable: claude cannot run --mode read-only: {expected}; "
                "use codex, cursor, grok, agy, muse, opencode"
            )
            source.unlink()
        assert providers.read_only_refusal(agent, run_env) is None
        for account in ("a", "b"):
            argv = providers.load(agent).build(dataclasses.replace(spec, claude_account=account), run_env).argv
            assert argv[argv.index("--append-system-prompt-file") + 1] == str(
                rules_core.source_path(rules_core.CORE_REL))  # --restricted skips CLAUDE.md (Sol F6)
            if "--restricted" in argv:  # loads only managed settings, absent above, and --settings
                sources = []
            elif "--setting-sources" in argv:
                sources = argv[argv.index("--setting-sources") + 1].split(",")
            else:
                sources = ["user", "project", "local"]
            allows = set(argv[argv.index("--allowedTools") + 1].split(","))
            if sources:  # each settings file loaded from these sources allows write_rule
                allows.add(write_rule)
            if "--settings" in argv:
                allows |= set(json.loads(argv[argv.index("--settings") + 1]).get("permissions", {}).get("allow", []))
            assert write_rule not in allows, account
            assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob,Bash,WebFetch,WebSearch"
        plan = sandbox.cli("dispatch", "--agent", agent, "--model", "vendor/model", "--prompt", "Fix X", "--dry-run")
        assert "--restricted" in json.loads(plan.stdout)["argv"]
    else:
        assert agent == "opencode" and "--auto" not in argv
        permission = json.loads(invocation.env["OPENCODE_PERMISSION"])
        assert permission["edit"] == permission["task"] == "deny"
        assert permission["bash"] == "allow"


def test_aliases_and_all_retained_metadata_flags_parse():
    assert dict(sol="codex", gemini="agy", deepseek="opencode") == ALIASES
    args = build_parser().parse_args(
        [
            "dispatch",
            "--agent",
            "sol",
            "--model",
            CURRENT_SOL,
            "--prompt",
            "x",
            "--owned-path",
            "scripts",
            "--research-owned-path",
            "tests",
            "--risk",
            "critical",
            "--review-mode",
            "red_team",
            "--language-lane",
            "en",
            "--output-schema",
            "schema.json",
        ]
    )
    assert args.owned_path == ["scripts"]
    assert args.research_owned_path == ["tests"]


def test_initial_response_timeout_default_is_600():
    """Ported from tests/test_delegate.py::test_initial_response_timeout_default_is_600."""
    args = build_parser().parse_args(["dispatch", "--agent", "codex", "--model", CURRENT_SOL, "--prompt", "hi"])
    assert args.initial_response_timeout == 600
    assert args.silence_timeout == 3600


def test_task_record_names_provider_log_for_every_mode(spec, configured_roots, monkeypatch, tmp_path):
    """Defect class: a live task's log location is undiscoverable."""
    from lu_machinery.agent_runtime.adapters import agy as runtime_agy
    from lu_machinery.agent_runtime.attempt_boundary import AttemptBoundary
    from lu_machinery.agent_runtime.review_mcp import SUPPORTED_HARNESSES
    from lu_machinery.dispatcher import review_attempt
    from lu_machinery.dispatcher.providers import agy, claude
    from lu_machinery.dispatcher.types import Invocation

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.delenv("LU_RUNTIME_TMP_BASE_ROOT", raising=False)
    monkeypatch.setattr(agy, "workspace_sources_refusal", lambda *_: None)
    monkeypatch.setattr(agy, "has_ambient_sources_config", lambda *_, **__: False)
    monkeypatch.setattr(agy, "_workspace_sources_settings", lambda **_: None)
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    monkeypatch.setattr(agy_sandbox, "launcher", lambda _spec, argv: argv)
    monkeypatch.setattr(claude, "managed_policy", lambda _: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_, **__: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_, **__: None)
    monkeypatch.setattr(worker.git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(worker.git, "snapshot_delivery", lambda *_: {})
    monkeypatch.setattr(worker, "_allowance", lambda *_: {})
    monkeypatch.setattr(worker, "_provider_env", lambda _: {})
    monkeypatch.setattr(worker, "_enforce_delivery", lambda _: None)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_, **__: None)
    monkeypatch.setattr(worker, "_turn_tree_unproven", lambda _: False)
    monkeypatch.setattr(worker, "_release_stream", lambda *_, **__: None)
    monkeypatch.setattr(worker.scratch, "start", lambda *_: None)
    monkeypatch.setattr(worker.write_boundary, "launcher", lambda _, invocation, __: invocation.argv)
    monkeypatch.setattr(worker.write_boundary, "verify", lambda *_: ({}, None))
    monkeypatch.setattr(worker.write_boundary, "discard", lambda _: None)
    monkeypatch.setattr(worker.admission, "spawn_supervisor", lambda *_, **__: (
        SimpleNamespace(pid=os.getpid(), stdin=Mock()), {}
    ))
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "print('provider stderr', file=sys.stderr, flush=True)\n"
        "if '--log-file' in sys.argv:\n"
        "    log = Path(sys.argv[sys.argv.index('--log-file') + 1])\n"
        "    log.parent.mkdir(parents=True, exist_ok=True)\n"
        "    log.write_text('provider diagnostic')\n"
        "print('provider stdout', flush=True)\n"
        "while not Path(sys.argv[1]).exists():\n"
        "    time.sleep(0.02)\n"
    )

    def build(task, env):
        argv = agy.build(task, env).argv if task.agent == "agy" else []
        release = tmp_path / f"{task.task_id}.release"
        return Invocation([sys.executable, "-c", code, str(release), *argv], None, env, None)

    observed = []
    communicate = worker.communicate

    def observe_running(child, invocation, *args, **kwargs):
        *wait_args, checkpoint = args

        def watch():
            checkpoint()
            live = store.read(task_id)
            if not observed and live["last_output_at"] is not None:
                paths = live["log_paths"]
                contents = {name: Path(path).read_text() for name, path in paths.items() if path is not None}
                observed.append((live["status"], paths, contents))
                (tmp_path / f"{task_id}.release").touch()

        return communicate(child, invocation, *wait_args, watch, **kwargs)

    monkeypatch.setattr(worker.runtime_context, "build", build)
    monkeypatch.setattr(worker, "communicate", observe_running)
    boundary = object.__new__(AttemptBoundary)
    boundary.consumer = False
    boundary.sources_enabled = False
    monkeypatch.setattr(runtime_agy, "require_hook_config", lambda *_, **__: None)
    monkeypatch.setattr(runtime_agy, "_require_background_wait_support", lambda _: None)
    monkeypatch.setattr(runtime_agy, "_write_review_permissions", lambda *_, **__: None)

    def run_bound(task, record, prompt, _deadlines):
        if task.agent != "agy":
            live = store.read(task.task_id)
            observed.append((live["status"], live["log_paths"], None))
            return review_attempt.Outcome("done", None, "done", None, {})
        config = {"review_attempt_boundary": boundary, "review_write_root": str(tmp_path / "attempt"),
                  "run_nonce": record["run_nonce"]}
        adapter = runtime_agy.AgyAdapter()
        stdout, stderr = tmp_path / "bound.stdout", tmp_path / "bound.stderr"
        stdout.touch()
        stderr.touch()

        def make_plan():
            return adapter.build_invocation(
                prompt=prompt, mode=task.mode, cwd=task.worktree, model=task.model,
                task_id=task.task_id, session_id=None, tool_config=config,
            )

        for _ in range(2):  # Each launched retry gets its own diagnostic file.
            stdout.write_text("")
            tick = 0
            first = None
            clock = SimpleNamespace(monotonic=lambda: tick)

            def observe_bound(log):
                nonlocal tick, first
                tick += 1
                live = store.read(task.task_id)
                if tick == 2:
                    first = live["last_output_at"]
                    assert isinstance(first, str)
                if 2 < tick <= 6:
                    assert live["last_output_at"] == first
                if tick <= 5:
                    with stdout.open("a") as stream:
                        stream.write("provider stdout\n")
                if tick == 7:
                    assert live["last_output_at"] > first
                    observed.append((live["status"], live["log_paths"], str(log)))
                    return True
                return False

            with monkeypatch.context() as bounds:
                bounds.setattr(store, "time", clock)
                _watch_bound_agy(tmp_path, bounds, stdout, stderr, clock, observe_bound,
                                 plan=make_plan(), task_id=task.task_id, run_nonce=record["run_nonce"])
        unlaunched = make_plan().liveness_paths[0]
        observed.append(("unlaunched", store.read(task.task_id)["log_paths"], str(unlaunched)))
        return review_attempt.Outcome("done", None, "done", None, {})

    monkeypatch.setattr(review_attempt, "run", run_bound)
    cases = [(agent, mode) for agent in providers.PROVIDERS for mode in ("read-only", "workspace-write")]
    cases += [(agent, "manifest-bound") for agent in sorted(SUPPORTED_HARNESSES)]
    cases.append(("agy", "orchestrator"))
    for agent, launch_mode in cases:
        task_id = f"{agent}-{launch_mode}"
        bound = launch_mode == "manifest-bound"
        orchestrator = launch_mode == "orchestrator"
        mode = "read-only" if bound else "workspace-write" if orchestrator else launch_mode
        task = dataclasses.replace(spec, task_id=task_id, agent=agent, mode=mode, model="gemini-4-neon-high",
                                   final_file=tasks / f"{task_id}.result")
        record = store.new_record(task, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
                                  {"research_owned_path": []})
        record["prompt_file"] = str(tasks / f"{task_id}.prompt")
        if bound:
            record["review_attempt"] = {"attempt_id": "example"}
            monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", task_id)
        if orchestrator:
            record["orchestrator"] = {"stream": "epic:123"}
        scope_limits = (60, 5, time.monotonic() + 10) if orchestrator else None
        worker.start(task, record, spec.prompt_file.read_bytes(), 10, scope_limits=scope_limits)

        expected = {
            "stdout": str(tasks / "logs" / f"{task_id}.stdout.log"),
            "stderr": str(tasks / "logs" / f"{task_id}.stderr.log"),
            "provider": None,
        }
        assert store.read(task_id)["log_paths"] == expected, task_id
        observed.clear()
        worker.supervise(store.record_path(task_id))
        if bound:
            logs = [entry[2] for entry in observed]
            if agent == "agy":
                assert len(logs) == len(set(logs)) == 3 and all(logs)
                first, last, abandoned = logs
                assert observed == [
                    ("running", {**expected, "provider": first}, first),
                    ("running", {**expected, "provider": last}, last),
                    ("unlaunched", {**expected, "provider": last}, abandoned),
                ]
            else:
                assert observed == [("running", expected, None)], task_id
                last = None
            assert store.read(task_id)["log_paths"] == {**expected, "provider": last}
            if agent == "agy":
                assert isinstance(store.read(task_id)["last_output_at"], str)
        else:
            contents = {"stdout": "provider stdout\n", "stderr": "provider stderr\n"}
            if agent == "agy":
                expected["provider"] = str(
                    tmp_path / "scratch" / f"agy-read-only-{task_id}" / "runtime" / "logs" / "agy.log"
                    if mode == "read-only" else tasks / f"{task_id}.log"
                )
                contents["provider"] = "provider diagnostic"
            assert observed == [("running", expected, contents)], (task_id, store.read(task_id)["error"])


def test_run_worker_silence_timeout_kills_silent_subprocess(sandbox):
    """Ported from tests/test_delegate.py with the same test name, including process-tree cleanup.

    Defect class: a silent tree kept until the hard timeout.

    The silence timer is 1s. Dispatch and reaping took the sibling startup check to 6.06s
    on a loaded runner, past a bound of 6. The hard timeout is 60s and the bound is 15s:
    above that run, and below a run that misses the silence timer.
    """
    started = time.monotonic()
    task = sandbox.dispatch("tree", "--hard-timeout", "60", "--silence-timeout", "1")
    record = sandbox.settle(task, expected=1)
    elapsed = time.monotonic() - started
    assert elapsed < 15, f"elapsed={elapsed:.2f}s; a run held to the 60s hard timeout must not pass"
    assert record["returncode"] == -signal.SIGTERM  # the contained launcher's graceful shutdown runs first
    assert record["status"] == "timeout"
    assert record["kill_reason"] == "stdout_silence_timeout"
    assert record["last_output_at"] is None
    assert "stdout_silence_timeout" in record["stderr_excerpt"]
    assert record["silence_timeout"] == 1
    grandchild = int(Path(record["prompt_file"]).with_suffix(".grandchild").read_text())
    assert worker._identity(grandchild) is None


def _watch_agy(tmp_path, monkeypatch, mode, tick):
    from lu_machinery.agent_runtime import watchdog as runtime_watchdog
    from lu_machinery.dispatcher import watchdog
    from lu_machinery.dispatcher.providers import agy

    tmp_path.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path))
    monkeypatch.setattr(agy, "workspace_sources_refusal", lambda *_args: None)
    monkeypatch.setattr(agy, "has_ambient_sources_config", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(agy, "_workspace_sources_settings", lambda **_kwargs: None)
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    monkeypatch.setattr(agy_sandbox, "launcher", lambda _spec, argv: ["sandbox", "--", *argv])
    stdout, stderr = tmp_path / "stdout", tmp_path / "stderr"
    stdout.touch()
    stderr.touch()
    now = 0

    def advance(log):
        nonlocal now
        now += 1
        if now == 1:
            stdout.write_bytes(b'{"event":"init","init":{"model":"gemini-4-neon-high"}}\n')
        return tick(now, log, stdout, stderr)

    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(runtime_watchdog, "time", clock)
    if mode == "manifest-bound":
        reason = _watch_bound_agy(tmp_path, monkeypatch, stdout, stderr, clock, advance)
        return reason, now

    prompt = tmp_path / "prompt"
    prompt.write_text("Test prompt")
    spec = TaskSpec("watch-agy", "agy", "gemini-4-neon-high", None, mode,
                    tmp_path, prompt, tmp_path / "result")
    invocation = agy.build(spec, {})
    log = Path(invocation.argv[invocation.argv.index("--log-file") + 1])
    log.parent.mkdir(parents=True, exist_ok=True)

    def wait(timeout):
        if advance(log):
            return 0
        raise subprocess.TimeoutExpired(invocation.argv, timeout)

    monkeypatch.setattr(watchdog, "time", clock)
    try:
        watchdog.communicate(
            SimpleNamespace(wait=wait), invocation, stdout, hard_timeout=11,
            silence_timeout=3, initial_response_timeout=2,
            activity=watchdog.activity_observer(spec, invocation), stdout_offset=0,
        )
    except watchdog.DeadlineExpired as expired:
        return expired.kind, now
    return None, now


def _watch_bound_agy(tmp_path, monkeypatch, stdout, stderr, clock, advance, *,
                     plan=None, task_id="watch-agy", run_nonce=None, hard_timeout=11, silence_timeout=3):
    from lu_machinery.agent_runtime import runner
    from lu_machinery.agent_runtime import watchdog as runtime_watchdog
    from lu_machinery.agent_runtime.adapters.base import InvocationPlan
    from lu_machinery.agent_runtime.result import ParseResult
    from lu_machinery.agent_runtime.watchdog import WatchdogState, _emit_line

    if plan is None:
        log = tmp_path / "agy.log"
        plan = InvocationPlan(cmd=["agy", "--log-file", str(log)], cwd=tmp_path, liveness_paths=(log,))
    else:
        log = plan.liveness_paths[0]
    child = SimpleNamespace(pid=100, returncode=None)
    child.poll = lambda: child.returncode
    monkeypatch.setattr(runner, "_spawn_subprocess", lambda *_args, **_kwargs: (child, None, None))
    monkeypatch.setattr(runner, "_kill_process_tree", lambda _: setattr(child, "returncode", -signal.SIGTERM))
    monkeypatch.setattr(runner, "_agy_process_group_exited", lambda _: True)
    monkeypatch.setattr(runner._ChildCwdPin, "start", lambda **_kwargs: None)
    monkeypatch.setattr(runner.PrimaryTreeWatch, "start", lambda **_kwargs: None)

    def start_watchdog(_child, **_kwargs):
        state = WatchdogState(0, 0)
        offsets = {stdout: 0, stderr: 0}

        def sleep(_seconds):
            if advance(log):
                child.returncode = 0
            for path, is_stderr in ((stdout, False), (stderr, True)):
                with path.open() as stream:
                    stream.seek(offsets[path])
                    for line in stream:
                        _emit_line(state, line, is_stderr=is_stderr)
                    offsets[path] = stream.tell()

        clock.sleep = sleep
        return state, []

    monkeypatch.setattr(runner, "time", clock)
    monkeypatch.setattr(runtime_watchdog, "time", clock)
    monkeypatch.setattr(runner, "start_watchdog", start_watchdog)
    monkeypatch.setattr(runner, "stop_watchdog", lambda *_args, **_kwargs: None)
    boundary = SimpleNamespace(workspace=tmp_path, verify_seat=lambda *_args: None,
                               wrap=lambda cmd, _env: (cmd, {}))
    adapter = SimpleNamespace(liveness_signal_paths=lambda plan: plan.liveness_paths,
                              parse_response=lambda **_kwargs: ParseResult(ok=False, response=""))
    execute = runner._execute_invocation_plan if run_nonce is not None else runner._execute_invocation_once
    outcome = execute(
        agent_name="agy", adapter=adapter, plan=plan, prompt="Test prompt", mode="read-only", cwd=tmp_path,
        model="gemini-4-neon-high", task_id=task_id, session_id=None, entrypoint="dispatch",
        hard_timeout=hard_timeout, stall_timeout=0, stdout_silence_timeout=silence_timeout, initial_response_timeout=2,
        tool_config={"review_attempt_boundary": boundary, "run_nonce": run_nonce},
    )
    return outcome.kill_reason


def test_agy_housekeeping_log_lines_do_not_reset_silence(tmp_path, monkeypatch):
    """Defect: AGY housekeeping keeps a model-silent worker alive until the hard timeout."""

    def housekeeping(now, log, _stdout, stderr):
        line = b"fetchAvailableModels\n" if now % 2 else b"loadCodeAssist\n"
        for path in (log, stderr):
            with path.open("ab") as stream:
                stream.write(line)
        return False

    for mode in ("workspace-write", "read-only", "manifest-bound"):
        assert _watch_agy(tmp_path / mode, monkeypatch, mode, housekeeping) == ("stdout_silence_timeout", 5), mode


def test_agy_model_activity_keeps_worker_alive(tmp_path, monkeypatch):
    """Model requests and tool events keep an AGY run alive past its silence window."""

    def model_and_tool(now, log, stdout, _stderr):
        if now == 2:
            log.write_bytes(b"POST /v1internal:streamGenerate")
        elif now == 3:
            with log.open("ab") as stream:
                stream.write(b"Content\n")
        elif now == 6:
            with stdout.open("ab") as stream:
                stream.write(b'{"event":"step_update","step_update":{"state":"DONE","tool_name":"run_command"}}\n')
        return now == 9

    for mode in ("workspace-write", "read-only", "manifest-bound"):
        assert _watch_agy(tmp_path / mode, monkeypatch, mode, model_and_tool) == (None, 9), mode


def test_provider_process_lingering_after_its_final_result_settles_with_that_result(sandbox, monkeypatch):
    """Defect class: a finished run held open until timeout.

    The supervisor waits one 1s terminal grace, then ``_end_lingering`` waits up to one more,
    so the fixed path is a little over 2s. A loaded merge-group runner took 3.06s and missed a
    bound of 3. The hard timeout is 60s and the bound is 15s: above that run, and below a run
    that stays open until the timeout.
    """
    from lu_machinery.dispatcher import watchdog
    from lu_machinery.dispatcher.providers import agy
    from lu_machinery.dispatcher.types import Invocation

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(watchdog, "TERMINAL_EXIT_GRACE_S", 1)
    monkeypatch.setattr(worker, "TERMINAL_EXIT_GRACE_S", 1)
    monkeypatch.setattr(worker.agy_sandbox, "verify", lambda *_args: ({}, None, None))
    monkeypatch.setattr(worker.agy_sandbox, "unavailable", lambda: None)
    spec = TaskSpec("agy-final-hang", "agy", "gemini-4-hydrogen-medium", None, "read-only", sandbox.repo,
                    sandbox.repo / "agy-final-hang.prompt", sandbox.tasks / "agy-final-hang.result",
                    options={"hard_timeout": "60", "silence_timeout": "0.5"})
    spec.prompt_file.write_bytes(b"literal final response")
    log = sandbox.repo / "provider.log"
    code = (
        "import json, sys, time\n"
        "print(json.dumps({'event': 'init', 'init': {'model': 'gemini-4-hydrogen-medium'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', "
        "'response': 'literal final response\\nchanges: \"none\"'}}), flush=True)\n"
        "with open(sys.argv[2], 'a') as log:\n"
        "    while True:\n"
        "        log.write('idle housekeeping\\n'); log.flush(); time.sleep(0.02)\n"
    )
    monkeypatch.setattr(agy, "build", lambda _spec, env: Invocation(
        [sys.executable, "-c", code, "--log-file", str(log)],
        b'{"event":"user","message":{"role":"user","content":[{"type":"text","text":""}]}}\n', env, None))
    head = run_git(sandbox.repo, "rev-parse", "HEAD")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main", head,
                              {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "agy-final-hang.prompt")
    path = store.create(record, b"literal final response")
    (sandbox.tasks / "logs").mkdir()

    started = time.monotonic()
    worker.supervise(path)
    elapsed = time.monotonic() - started

    result = json.loads(path.read_text())
    assert result["status"] == "done", (
        f"status={result['status']} error={result.get('error')} elapsed={elapsed:.2f}"
    )
    assert result["error"] is None
    assert "kill_reason" not in result
    assert isinstance(result["last_output_at"], str)
    assert result["running_at"] <= result["last_output_at"] <= result["provider_exited_at"]
    assert elapsed < 15, f"elapsed={elapsed:.2f}s; a run held to the 60s timeout must not pass"
    assert worker._identity(result["provider_pgid"]) is None
    assert log.stat().st_size > 0
    assert spec.final_file.read_text() == "literal final response"


@pytest.mark.parametrize(("mode", "status"), [("read-only", "done"), ("workspace-write", "no_deliverable")])
def test_a_run_settling_while_a_task_it_dispatched_still_runs_names_that_task(sandbox, mode, status):
    """Defect class: a worker's result orphaned by its own end read as a bare no_deliverable (#12156)."""
    sandbox.env.pop("LEARN_UKRAINIAN_DISPATCH_TASK_ID", None)  # the parent is dispatched from outside any run
    parent = sandbox.dispatch("blocked", "--mode", mode)
    await_file(sandbox.tasks / f"{parent[0]}.started")
    # The child is dispatched from inside the parent's run, which hands its commands the parent's task id.
    result = subprocess.run(
        [sandbox.python, "lu_machinery/dispatch.py", "dispatch", "--agent", "sol", "--model", "blocked",
         "--prompt", "literal child request"],
        cwd=sandbox.repo, env={**sandbox.env, "LEARN_UKRAINIAN_DISPATCH_TASK_ID": parent[0]},
        text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    child = tuple(result.stdout.splitlines())
    await_file(sandbox.tasks / f"{child[0]}.started")
    child_record = json.loads((sandbox.tasks / f"{child[0]}.json").read_text())
    assert child_record["parent_task_id"] == parent[0]
    assert (child_record["owner"], child_record["deputy"]) == (child[0], parent[0])
    assert "parent_task_id" not in json.loads((sandbox.tasks / f"{parent[0]}.json").read_text())
    running = json.loads(sandbox.cli("status", parent[0]).stdout)
    assert (running["owner"], running["deputy"]) == (parent[0], "claude-cto")

    (sandbox.tasks / f"{parent[0]}.release").touch()
    record = sandbox.settle(parent, expected=0 if status == "done" else 1)
    assert record["status"] == status
    assert record["orphaned_child_tasks"] == [child[0]]
    # The waiter reads the new owner at once: only a delivered reply stays with its finished task.
    assert record["owner"] == (parent[0] if status == "done" else "claude-cto")
    if status == "done":
        assert record["error"] is None
    else:
        assert record["error"] == f"orphaned_child_tasks: {child[0]}; {record['no_deliverable_reason']}"

    (sandbox.tasks / f"{child[0]}.release").touch()
    assert "orphaned_child_tasks" not in sandbox.settle(child)


def test_agy_open_command_without_terminal_result_cannot_use_merged_rescue(sandbox, monkeypatch):
    """An interrupted AGY stream with an ACTIVE command must not settle done through merged rescue."""
    from lu_machinery.dispatcher.providers import agy
    from lu_machinery.dispatcher.types import Invocation

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    rescue = Mock(return_value={"repo": "org/repo", "number": 7, "merge_sha": "a" * 40, "paths": []})
    monkeypatch.setattr(worker.git, "merged_delivery", rescue)
    code = (
        "import json\n"
        "print(json.dumps({'event': 'init', 'init': {'model': 'gemini-4-hydrogen-medium'}}), flush=True)\n"
        "print(json.dumps({'event': 'step_update', 'step_update': "
        "{'step_index': 4, 'state': 'ACTIVE', 'tool_name': 'run_command'}}), flush=True)\n"
        "raise SystemExit(9)\n"
    )
    monkeypatch.setattr(agy, "build", lambda _spec, env: Invocation(
        [sys.executable, "-c", code],
        b'{"event":"user","message":{"role":"user","content":[{"type":"text","text":""}]}}\n', env, None))
    spec = TaskSpec("agy-open-command", "agy", "gemini-4-hydrogen-medium", None, "workspace-write", sandbox.repo,
                    sandbox.repo / "agy-open-command.prompt", sandbox.tasks / "agy-open-command.result")
    spec.prompt_file.write_bytes(b"literal parent request")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "agy-open-command.prompt")
    path = store.create(record, b"literal parent request")
    (sandbox.tasks / "logs").mkdir()
    worker.supervise(path, {}, 2)
    result = json.loads(path.read_text())
    assert (result["status"], result["error"]) == ("failed", "agy: exited with status 9")
    assert result["provider_terminal_failure"] is False
    assert "delivery_pr" not in result
    rescue.assert_not_called()


@pytest.mark.parametrize(("reply", "status"), [('{"verdict": "ok"}', "done"), ('{"other": 1}', "failed")])
def test_schema_bound_write_failure_is_rescued_only_by_its_reply_content(sandbox, monkeypatch, reply, status):
    """Defect class: a schema-bound write run whose provider exits nonzero after its PR merged is refused on the
    exit code alone, so merged delivery can never rescue it and the refusal names a schema defect it does not have.
    """
    from lu_machinery.dispatcher import output_schema
    from lu_machinery.dispatcher.providers import codex
    from tests.dispatcher import stub_provider

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(codex, "build", stub_provider.build)
    monkeypatch.setattr(codex, "parse", stub_provider.parse)
    rescue = Mock(return_value={"repo": "org/repo", "number": 7, "merge_sha": "a" * 40, "paths": []})
    monkeypatch.setattr(worker.git, "merged_delivery", rescue)
    schema = sandbox.repo.parent / "schemas" / "verdict.json"
    schema.parent.mkdir()
    schema.write_text('{"type": "object", "required": ["verdict"]}')
    options = output_schema.bind(str(schema), sandbox.repo)
    # The stub "fail" model echoes the request as its reply and exits 17.
    spec = TaskSpec("schema-fail", "codex", "fail", None, "workspace-write", sandbox.repo,
                    sandbox.repo / "schema-fail.prompt", sandbox.tasks / "schema-fail.result", options=options)
    spec.prompt_file.write_bytes(reply.encode())
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "schema-fail.prompt")
    path = store.create(record, reply.encode())
    (sandbox.tasks / "logs").mkdir()
    worker.supervise(path, options, 2)
    result = json.loads(path.read_text())
    assert result["status"] == status
    assert result["provider_terminal_error"] == "provider exited unsuccessfully"
    assert result["returncode"] == 17  # the provider's own exit stays recorded for lane health
    if status == "done":
        assert (result["error"], result["delivery_pr"]) == (None, "org/repo#7")
        assert "provider_failure_rescue_refusal" not in result
    else:
        assert result["provider_failure_rescue_refusal"] == (
            "structured_output_invalid: structured output does not match schema (required)")
        assert "delivery_pr" not in result
        rescue.assert_not_called()


def test_agy_write_run_does_not_settle_while_its_child_is_running(sandbox, monkeypatch):
    """Defect class: an AGY workspace-write run that exits 0 on an interim reply while a child task is still active settles done or no_deliverable,
    including when a merged pull request is offered as its delivery (R16).

    The supervisor returns at its 2s deadline, a little over 2s. A bound of 8 sat a few
    seconds above that. The bound is 15s: above that deadline on a loaded runner, and below
    a run held to the 30s terminal grace or the default hard timeout.
    """
    from lu_machinery.dispatcher.providers import agy
    from lu_machinery.dispatcher.types import Invocation

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    # Merged work is offered as the delivery; an unfinished run must not take it as its result.
    monkeypatch.setattr(worker.git, "merged_delivery", lambda _record: {
        "repo": "org/repo", "number": 7, "merge_sha": "a" * 40, "paths": []})
    code = (
        "import json\n"
        "print(json.dumps({'event': 'init', 'init': {'model': 'gemini-4-hydrogen-medium'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', "
        "'response': 'I will pause to await the review verdict.'}}), flush=True)\n"
    )
    monkeypatch.setattr(agy, "build", lambda _spec, env: Invocation(
        [sys.executable, "-c", code],
        b'{"event":"user","message":{"role":"user","content":[{"type":"text","text":""}]}}\n', env, None))
    head = run_git(sandbox.repo, "rev-parse", "HEAD")
    remote = {"key": "public", "github": str(sandbox.remote)}
    spec = TaskSpec("agy-write-child", "agy", "gemini-4-hydrogen-medium", None, "workspace-write", sandbox.repo,
                    sandbox.repo / "agy-write-child.prompt", sandbox.tasks / "agy-write-child.result")
    spec.prompt_file.write_bytes(b"literal parent request")
    record = store.new_record(spec, remote, "main", head, {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "agy-write-child.prompt")
    path = store.create(record, b"literal parent request")
    child_spec = TaskSpec("agy-write-review", "sol", "blocked", None, "read-only", sandbox.repo,
                          sandbox.repo / "agy-write-review.prompt", sandbox.tasks / "agy-write-review.result")
    child_spec.prompt_file.write_bytes(b"literal child request")
    child = store.new_record(child_spec, remote, "main", head, {"research_owned_path": []})
    child["prompt_file"] = str(sandbox.tasks / "agy-write-review.prompt")
    child_path = store.create(child, b"literal child request")
    child = json.loads(child_path.read_text())
    child.update(status="running", parent_task_id="agy-write-child")
    store.replace(child, child_path, require_existing=True)
    (sandbox.tasks / "logs").mkdir()

    started = time.monotonic()
    worker.supervise(path, {}, 2)
    elapsed = time.monotonic() - started

    result = json.loads(path.read_text())
    assert result["status"] not in {"done", "no_deliverable"}
    assert "agy-write-review" in (result.get("error") or "")
    assert "delivery_pr" not in result
    assert elapsed < 15, (
        f"elapsed={elapsed:.2f}s; a run held to the 30s terminal grace or the default hard timeout must not pass"
    )


@pytest.mark.parametrize(("inherited", "parent"), [("dispatching-run", "dispatching-run"), ("self-run", None),
                                                    (None, None)])
def test_dispatch_records_the_run_it_was_dispatched_from_never_itself(sandbox, inherited, parent):
    """Defect class: orphan detection silently disabled, or a task that names itself as its parent (#12156)."""
    sandbox.env.pop("LEARN_UKRAINIAN_DISPATCH_TASK_ID", None)
    if inherited is not None:
        sandbox.env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] = inherited
    task = sandbox.dispatch("echo", "--task-id", "self-run")
    assert sandbox.settle(task).get("parent_task_id") == parent


@pytest.mark.parametrize("field", ["requested_at", "admitted_at", "running_at", "provider_exited_at"])
def test_settled_run_carries_each_stage_time_in_order(sandbox, field):
    """Defect class: a stage time is missing or wrong, so a trace cannot name the slow stage of a run.

    Each stage time is a UTC instant no earlier than the one before it and no later than the one after it (the
    dispatch request first, settlement last), and the run's settlement event carries the record's own value.
    """
    from datetime import UTC, datetime

    from lu_machinery.telemetry import emit

    task = sandbox.dispatch("echo")
    record = sandbox.settle(task)
    assert record["status"] == "done"
    order = list(emit.STAGE_TIMES)
    index = order.index(field)
    times = {name: datetime.fromisoformat(record[name]) for name in order[max(0, index - 1):index + 2]}
    assert times[field].utcoffset() == UTC.utcoffset(None)
    assert sorted(times.values()) == list(times.values()), times
    events = [json.loads(line) for segment in emit.events_root(sandbox.tasks.parent).rglob("*.jsonl")
              for line in segment.read_text().splitlines()]
    settlements = [e for e in events if e["event_type"] == emit.SETTLEMENT_EVENT and e["task_id"] == task[0]]
    assert settlements  # every terminal write re-emits the event; each carries the record's value
    assert {e[field] for e in settlements} == {record[field]}


def test_run_worker_initial_response_timeout_still_reaps_silent_startup(sandbox):
    """Ported from tests/test_delegate.py with the same test name.

    Defect class: a silent startup kept until the silence or hard timeout.

    The initial-response timer is 1s. A loaded merge-group runner took 6.06s and missed a
    bound of 6. Silence and hard timeout are 60s and the bound is 15s: above that run, and
    below a run that misses the 1s timer.
    """
    started = time.monotonic()
    task = sandbox.dispatch("tree", "--hard-timeout", "60", "--silence-timeout", "60",
                            "--initial-response-timeout", "1")
    record = sandbox.settle(task, expected=1)
    elapsed = time.monotonic() - started
    assert elapsed < 15, f"elapsed={elapsed:.2f}s; a run held to the 60s timeouts must not pass"
    assert record["returncode"] == -signal.SIGTERM  # the contained launcher's graceful shutdown runs first
    assert record["status"] == "timeout"
    excerpt = record["stderr_excerpt"]
    assert "initial_response_timeout" in excerpt
    assert "fired after 1s" in excerpt
    assert "no first observable startup activity" in excerpt
    assert "--initial-response-timeout" in excerpt


@pytest.mark.parametrize("output", ["sys.stdout", "sys.stderr"])
def test_run_worker_only_stdout_resets_silence_timeout(sandbox, output):
    """Stdout output resets silence timeout and records last_output_at; stderr-only noise does not (#1718)."""
    stub = sandbox.repo / "lu_machinery/dispatcher/providers/codex.py"
    if output == "sys.stdout":
        injected = (
            "    for i in range(5):\n"
            "        print('tick', file=sys.stdout, flush=True)\n"
            "        time.sleep(0.2)\n"
        )
    else:
        injected = (
            "    print('started', file=sys.stdout, flush=True)\n"
            "    for i in range(15):\n"
            "        print('tick', file=sys.stderr, flush=True)\n"
            "        time.sleep(0.2)\n"
        )
    stub.write_text(stub.read_text().replace(
        '    model, prompt, final = sys.argv[1:]',
        f"{injected}    model, prompt, final = sys.argv[1:]",
    ))
    task = sandbox.dispatch("echo", "--hard-timeout", "10", "--silence-timeout", "1",
                            "--initial-response-timeout", "5")
    record = sandbox.settle(task, expected=0 if output == "sys.stdout" else 1)
    assert isinstance(record["last_output_at"], str)
    assert record["running_at"] <= record["last_output_at"] <= record["provider_exited_at"]
    assert record["silence_timeout"] == 1
    assert record["initial_response_timeout"] == 5
    if output == "sys.stdout":
        assert record["status"] == "done"
        assert Path(record["result_file"]).read_text() == "tick\n" * 5 + "literal final response"
    else:
        assert record["status"] == "timeout"
        assert record["kill_reason"] == "stdout_silence_timeout"
        assert "stdout_silence_timeout" in record["stderr_excerpt"]
        assert record["last_output_at"] in record["stderr_excerpt"]


def test_dispatch_status_publishes_last_output_only_when_provider_writes(sandbox):
    """A task record's last output time can stall during output or advance during silence."""
    stub = sandbox.repo / "lu_machinery/dispatcher/providers/codex.py"
    gate = sandbox.repo / "output-gate"
    injected = (
        f"    gate = Path({str(gate)!r})\n"
        "    for stage in ('first', 'second', 'finish'):\n"
        "        print(stage, file=sys.stderr, flush=True)\n"
        "        while gate.read_text() != stage:\n"
        "            time.sleep(0.02)\n"
        "        if stage != 'finish':\n"
        "            print(stage, flush=True)\n"
    )
    stub.write_text(stub.read_text().replace(
        '    model, prompt, final = sys.argv[1:]',
        f"{injected}    model, prompt, final = sys.argv[1:]",
    ))
    gate.write_text("silent")
    task, nonce = sandbox.dispatch("echo", "--hard-timeout", "40")
    stderr = sandbox.tasks / "logs" / f"{task}.stderr.log"

    def status():
        result = json.loads(sandbox.cli("status", task, "--run-nonce", nonce).stdout)
        assert result["status"] == "running"
        return result["last_output_at"]

    await_file(stderr, ready=lambda content: "first\n" in content)
    assert status() is None
    gate.write_text("first")
    record_path = sandbox.tasks / f"{task}.json"
    first = json.loads(await_file(record_path, ready=lambda data: bool(json.loads(data)["last_output_at"])))
    assert status() == first["last_output_at"]
    gate.write_text("second")
    await_file(stderr, ready=lambda content: "finish\n" in content)
    second = json.loads(await_file(
        record_path, ready=lambda data: (json.loads(data)["last_output_at"] or "") > first["last_output_at"],
    ))
    assert status() == second["last_output_at"]
    gate.write_text("finish")
    assert sandbox.settle((task, nonce))["status"] == "done"


# Ports of the legacy status-or-fail and child identity contracts in tests/test_delegate.py.
def test_status_or_fail_running_task_exits_zero_quiet(tmp_path, monkeypatch, capsys):
    """Ported from tests/test_delegate.py::test_status_or_fail_running_task_exits_zero_quiet."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    (tmp_path / "sleep-task.json").write_text(json.dumps(dict(
        task_id="sleep-task", status="running", started_at=store.now(),
        pid=os.getpid(), process_start=worker._identity(os.getpid()),
    )))

    rc = cli.main(["status-or-fail", "sleep-task"])

    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize("case, expected_status, nonce", [
    ("dead-pid", "stale", "record-nonce"),
    ("mismatched-process-start", "stale", "record-nonce"),
    ("missing-process-start", "stale", "record-nonce"),
    ("nonce-mismatch", "stale_run_nonce", "wrong-nonce"),
])
def test_status_or_fail_dead_supervisor_never_reported_alive(
    tmp_path, monkeypatch, capsys, case, expected_status, nonce,
):
    """Reject stale supervisor identities and nonces without rewriting the record."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    record = dict(
        task_id="sleep-task", status="running", started_at=store.now(),
        run_nonce="record-nonce", pid=os.getpid(), process_start=worker._identity(os.getpid()),
    )
    if case == "dead-pid":
        with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
            process.wait(timeout=10)
        record["pid"] = process.pid
    elif case == "mismatched-process-start":
        record["process_start"] = "different-process-start"
    elif case == "missing-process-start":
        record.pop("process_start")
    path = tmp_path / "sleep-task.json"
    original = json.dumps(record).encode()
    path.write_bytes(original)

    rc = cli.main(["status-or-fail", "sleep-task", "--verbose", "--run-nonce", nonce])

    assert rc == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == expected_status
    assert payload["alive"] is False
    assert payload["run_nonce"] == (None if case == "nonce-mismatch" else "record-nonce")
    assert f"task sleep-task is not running (status={expected_status}, age=" in captured.err
    assert path.read_bytes() == original


@pytest.mark.parametrize("status", [
    "done", "failed", "timeout", "rate_limited", "cancelled", "crashed", "dry_run",
    "needs_finalize", "no_deliverable",
])
def test_status_or_fail_completed_task_exits_one(tmp_path, monkeypatch, capsys, status):
    """Ported from tests/test_delegate.py::test_status_or_fail_completed_task_exits_one."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    (tmp_path / "sleep-task.json").write_text(json.dumps(dict(
        task_id="sleep-task", status=status, started_at=store.now(),
    )))

    rc = cli.main(["status-or-fail", "sleep-task"])

    assert rc == 1
    captured = capsys.readouterr()
    assert f"task sleep-task is not running (status={status}, age=" in captured.err
    assert captured.err.rstrip().endswith("s)")


def test_status_or_fail_unknown_task_exits_one(tmp_path, monkeypatch, capsys):
    """Ported from tests/test_delegate.py::test_status_or_fail_unknown_task_exits_one."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))

    rc = cli.main(["status-or-fail", "missing"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "task missing is not running" in captured.err
    assert "task not found" in captured.err


def test_status_or_fail_monitor_api_down_exits_two(monkeypatch, capsys):
    """Ported from tests/test_delegate.py::test_status_or_fail_monitor_api_down_exits_two.

    V2's unavailable authority is its task store, rather than the Monitor API.
    """
    monkeypatch.setattr(store, "read", Mock(side_effect=OSError("unavailable")))

    rc = cli.main(["status-or-fail", "sleep-task"])

    assert rc == 2
    captured = capsys.readouterr()
    assert "Dispatcher state unavailable" in captured.err


def test_status_or_fail_verbose_byte_compatible_without_run_nonce(tmp_path, monkeypatch, capsys):
    """Ported from tests/test_delegate.py::test_status_or_fail_verbose_byte_compatible_without_run_nonce."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    (tmp_path / "test-sof-task.json").write_text(json.dumps(dict(
        task_id="test-sof-task", status="running", started_at="2026-08-20T10:00:00Z",
        run_nonce="sof-nonce-12345", pid=os.getpid(), process_start=worker._identity(os.getpid()),
    )))

    rc = cli.main(["status-or-fail", "test-sof-task", "--verbose"])
    assert rc == 0
    data_no_nonce = json.loads(capsys.readouterr().out)
    assert list(data_no_nonce.keys()) == ["task_id", "status", "age_s", "alive"]
    assert "run_nonce" not in data_no_nonce

    rc2 = cli.main(["status-or-fail", "test-sof-task", "--verbose", "--run-nonce", "sof-nonce-12345"])
    assert rc2 == 0
    data_with_nonce = json.loads(capsys.readouterr().out)
    assert data_with_nonce["run_nonce"] == "sof-nonce-12345"


@pytest.mark.parametrize("agent", ["codex", "claude", "cursor", "agy", "muse", "opencode"])
def test_dispatch_worker_env_carries_dispatch_identity_markers(spec, monkeypatch, agent):
    """Ported from tests/test_delegate.py::test_dispatch_worker_env_carries_dispatch_identity_markers."""
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "parent-task")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_AGENT", "parent-agent")

    env = child_env(dataclasses.replace(spec, task_id="dispatch-marker-check", agent=agent))

    assert env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] == "dispatch-marker-check"
    assert env["LEARN_UKRAINIAN_DISPATCH_AGENT"] == agent
    assert os.environ["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] == "parent-task"
    assert os.environ["LEARN_UKRAINIAN_DISPATCH_AGENT"] == "parent-agent"

    process = SimpleNamespace(pid=os.getpid(), stdin=SimpleNamespace(write=Mock(), close=Mock()))
    launch = Mock(return_value=process)
    monkeypatch.setattr(worker.subprocess, "Popen", launch)
    monkeypatch.setenv("LU_DISPATCH_ISOLATION", "fallback")
    monkeypatch.setattr(worker.admission.dispatch_isolation, "_caller_in_driver_scope", lambda: False)
    monkeypatch.setattr(store, "create", Mock(return_value=spec.worktree / "record.json"))
    monkeypatch.setattr(store, "replace", Mock())

    worker.start(dataclasses.replace(spec, task_id="dispatch-marker-check", agent=agent),
                 {"run_nonce": "n" * 32}, b"test", 3600)

    supervisor_env = launch.call_args.kwargs["env"]
    assert supervisor_env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] == "dispatch-marker-check"
    assert supervisor_env["LEARN_UKRAINIAN_DISPATCH_AGENT"] == agent


def _slot_pool(tmp_path, monkeypatch):
    from lu_machinery.common import test_slots

    path = tmp_path / "pool"
    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.DIR_ENV, str(path))
    monkeypatch.setenv(test_slots.COUNT_ENV, "4")
    monkeypatch.setenv(test_slots.WAIT_ENV, "5")
    monkeypatch.delenv(test_slots.HOLDER_ENV, raising=False)
    monkeypatch.delenv(test_slots.SESSION_ENV, raising=False)
    monkeypatch.delenv("CI", raising=False)
    return path


def _review_pool_mounts(tmp_path):
    from argparse import Namespace
    from lu_machinery.dispatcher.write_boundary import _Boundary

    boundary = _Boundary(Namespace(worktree=tmp_path, scratch=tmp_path, mode="read-only"), {})
    mounts, settings = boundary._test_slots(tmp_path)
    return mounts, settings, boundary.receipt


def test_a_review_mounts_only_the_pool_entries_without_holding_slots(tmp_path, monkeypatch) -> None:
    from lu_machinery.common import test_slots
    pool = _slot_pool(tmp_path, monkeypatch)
    mounts, settings, receipt = _review_pool_mounts(tmp_path)
    target = test_slots._default_pool()
    assert mounts == [
        ("--ro-bind", tmp_path / "test-slots", target),
        ("--bind", pool / "queue", target / "queue"),
        ("--bind", pool / "holders", target / "holders"),
        ("--ro-bind", pool / test_slots.RELEASE_QUEUE_DIR, target / test_slots.RELEASE_QUEUE_DIR),
        *(("--bind", pool / name, target / name)
          for name in ("pool.lock", *(f"slot-{i:03d}.lock" for i in range(4)))),
    ]
    assert settings == {test_slots.ENABLE_ENV: "on", test_slots.COUNT_ENV: "4", test_slots.WAIT_ENV: "5.0"}
    assert receipt["test_slots"] == {"bound": False, "reason": "canary_unproven"}
    assert test_slots.status()["slots_in_use"] == 0


def test_agy_account_slot_args_bind_release_queue_readonly_and_strip_priority_env(tmp_path, monkeypatch) -> None:
    """Defect class: agy_sandbox mounts queue-release writable or forwards ambient LU_TEST_SLOTS_PRIORITY into the sandbox."""
    from lu_machinery.common import test_slots
    from lu_machinery.dispatcher import agy_sandbox

    pool = _slot_pool(tmp_path, monkeypatch)
    monkeypatch.setenv(test_slots.TASK_ENV, "agy-worker-1")
    monkeypatch.setenv(test_slots.PRIORITY_ENV, "release")
    target = test_slots._default_pool()
    monkeypatch.setattr(test_slots, "_ensure_default_pool_mountpoint", lambda: target)

    import itertools

    args = agy_sandbox._account_slot_args(os.environ, ())
    pairs = list(itertools.pairwise(args))
    triples = list(zip(args, args[1:], args[2:], strict=False))
    assert ("--ro-bind", str(pool / test_slots.RELEASE_QUEUE_DIR), str(target / test_slots.RELEASE_QUEUE_DIR)) in triples
    assert ("--bind", str(pool / test_slots.RELEASE_QUEUE_DIR), str(target / test_slots.RELEASE_QUEUE_DIR)) not in triples
    assert ("--unsetenv", test_slots.PRIORITY_ENV) in pairs
    assert ("--setenv", test_slots.PRIORITY_ENV, test_slots.PRIORITY_NORMAL) in triples


def test_placed_agy_account_launch_routes_through_slots_verify_broker(tmp_path, monkeypatch) -> None:
    """Defect class: placed AGY account B workers lack a host slot verifier (F2) or export LU_WRITE_BOUNDARY_BROKER and break Fleet Comms / publisher reads (F3)."""
    from lu_machinery.common import test_slots
    from lu_machinery.dispatcher import agy_sandbox, ownership, write_boundary

    monkeypatch.setenv(ownership.TASK_ID_ENV, "placed-agy-1")
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.PRIORITY_ENV, "release")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(agy_sandbox, "_account_argv", lambda *_a, **_kw: (["bwrap", "--", "true"], []))
    routed: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        agy_sandbox,
        "_account_with_slots_broker",
        lambda argv, _fds, env: (routed.append((list(argv), dict(env))), 0)[1],
    )
    assert agy_sandbox.account_main(["--agy-account", "b", "--", "true"]) == 0
    assert len(routed) == 1
    _, child_env = routed[0]
    assert test_slots.PRIORITY_ENV not in child_env
    assert write_boundary.BROKER_ENV not in child_env
    assert write_boundary.AGY_REVIEW_BROKER_ENV not in child_env

    # Drive the real _account_with_slots_broker with a real host _Broker and child process:
    # verify LU_WRITE_BOUNDARY_BROKER is absent, LU_AGY_REVIEW_BROKER is set, and the broker
    # returns an authoritative test-slots-release-verify verdict to the child.
    monkeypatch.undo()
    out_file = tmp_path / "child-probe.json"
    probe_script = (
        "import json, os, sys; from pathlib import Path; from lu_machinery.common import test_slots; "
        "state = test_slots._broker_verified_release_state(os.environ); "
        f"Path({str(out_file)!r}).write_text(json.dumps({{"
        f"'has_wb': {write_boundary.BROKER_ENV!r} in os.environ, "
        f"'has_agy': {write_boundary.AGY_REVIEW_BROKER_ENV!r} in os.environ, "
        "'state': [sorted(state[0]), sorted(state[1])] if state is not None else None"
        "}), encoding='utf-8')"
    )
    monkeypatch.setattr(
        test_slots,
        "verified_release_state",
        lambda _env=None: {"queue": ["0001-rel.ticket"], "holders": ["0002-hold.ticket"]},
    )
    real_popen = subprocess.Popen
    seen_argv: list[str] = []

    def run_probe(argv, **kwargs):
        seen_argv[:] = list(argv)
        return real_popen([sys.executable, "-c", probe_script], env=kwargs["env"])

    monkeypatch.setattr(subprocess, "Popen", run_probe)
    probe_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(machinery_root()),
        "LU_TASK_SCRATCH": str(tmp_path),
    }
    rc = agy_sandbox._account_with_slots_broker(["bwrap", "--", "true"], [], probe_env)
    assert rc == 0
    assert "--ro-bind" in seen_argv and seen_argv.index("--ro-bind") < seen_argv.index("--")
    result = json.loads(out_file.read_text(encoding="utf-8"))
    assert result["has_wb"] is False
    assert result["has_agy"] is True
    assert result["state"] == [["0001-rel.ticket"], ["0002-hold.ticket"]]


def test_a_disabled_pool_is_not_mounted(tmp_path, monkeypatch) -> None:
    from lu_machinery.common import test_slots

    pool = _slot_pool(tmp_path, monkeypatch)
    monkeypatch.delenv(test_slots.ENABLE_ENV)
    monkeypatch.setenv("CI", "true")
    assert _review_pool_mounts(tmp_path) == ([], {}, {"test_slots": {"bound": False, "reason": "disabled"}})
    assert not pool.exists()


def test_an_unusable_pool_is_recorded_without_a_mount(tmp_path, monkeypatch) -> None:
    from lu_machinery.common import test_slots

    _slot_pool(tmp_path, monkeypatch)
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o777)
    shared.chmod(0o777)  # another user could redirect a pool below it
    monkeypatch.setenv(test_slots.DIR_ENV, str(shared / "pool"))

    assert _review_pool_mounts(tmp_path) == ([], {}, {"test_slots": {"bound": False, "reason": "pool_unavailable"}})
    assert not (shared / "pool").exists()


def test_a_dispatched_worker_never_inherits_its_dispatchers_marker(spec, monkeypatch) -> None:
    from lu_machinery.common import test_slots

    monkeypatch.setenv(test_slots.HOLDER_ENV, "2:/elsewhere/holders/x.ticket")
    monkeypatch.setenv(test_slots.SESSION_ENV, "/s")
    env = child_env(dataclasses.replace(spec, agent="codex"))
    assert test_slots.HOLDER_ENV not in env and test_slots.SESSION_ENV not in env


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.parametrize("agent", ["codex", "claude", "cursor", "agy", "muse", "opencode"])
def test_worker_env_disables_the_node_compile_cache(spec, monkeypatch, tmp_path, agent, mode):
    """#12474: a worker's lint or tsc run must not add to the shared on-disk Node compile cache."""
    monkeypatch.setenv("NODE_COMPILE_CACHE", str(tmp_path / "shared-cache"))
    monkeypatch.delenv("NODE_DISABLE_COMPILE_CACHE", raising=False)

    env = child_env(dataclasses.replace(spec, agent=agent, mode=mode))

    assert env["NODE_DISABLE_COMPILE_CACHE"] == "1"
    assert "NODE_COMPILE_CACHE" not in env


pytestmark = pytest.mark.usefixtures("sources_product_root")


def test_a_dispatch_whose_shell_ends_after_its_record_exists_still_runs_and_is_found(sandbox):
    """Defect class (#3320): a caller that is gone when the dispatch prints its nonce stops the launch, or the run it
    started cannot be found without that nonce."""
    reader, writer = os.pipe()
    os.close(reader)  # the shell that would read the two lines has ended
    try:
        launched = subprocess.run(
            [sandbox.python, "lu_machinery/dispatch.py", "dispatch", "--agent", "sol", "--model", "echo", "--prompt",
             "literal final response", "--task-id", "lost-shell"],
            cwd=sandbox.repo, env=sandbox.env, stdout=writer, stderr=subprocess.PIPE, text=True, timeout=30,
            check=False)
    finally:
        os.close(writer)
    assert launched.returncode == 0, launched.stderr
    found = json.loads(sandbox.cli("wait", "lost-shell", "--timeout", "15", "--poll-interval", "0.02").stdout)
    assert sandbox.settle(("lost-shell", found["run_nonce"]))["status"] == "done"


@pytest.mark.parametrize("detail", ["git_failed", "git_timeout"])
def test_failed_git_comparison_before_status_does_not_blame_a_dirty_tree_or_rescue(spec, monkeypatch, detail):
    """A failed rev-list leaves both observations missing. Preserve its reason without exposing Git output."""
    spec = dataclasses.replace(spec, mode="workspace-write")
    run_git(spec.worktree, "init", "-q")
    run_git(spec.worktree, "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
            "commit", "--allow-empty", "-qm", "start")
    if detail == "git_timeout":
        execute = git.execution_safe_git

        def timeout(args, **kwargs):
            if args[0] == "rev-list":
                raise subprocess.TimeoutExpired(args, 30, stderr="private diagnostic")
            return execute(args, **kwargs)

        monkeypatch.setattr(git, "execution_safe_git", timeout)
    record = dict(task_id="comparison", mode=spec.mode, status="done", worktree_base_sha="a" * 40)
    record.update(git.snapshot_delivery(spec, record))
    assert record["commits_ahead"] is None and record["worktree_dirty_on_exit"] is None
    worker._enforce_delivery(record)
    assert record["status"] == "no_deliverable"
    assert record["error"] == record["no_deliverable_reason"] == f"commit_count_unknown: {detail}"
    assert "merged_delivery_recheck_until" not in record


@pytest.mark.parametrize(("ahead", "expected"), [
    (0, "no_commits_no_changes"),
    (None, "commit_count_unknown: count_missing"),
])
def test_empty_comparison_is_not_missing_evidence_and_both_keep_pr_rescue(monkeypatch, ahead, expected):
    """A missing count must not accuse the worker of doing nothing or lose either delivery lookup."""
    record = dict(task_id="comparison", mode="workspace-write", status="done", worktree_dirty_on_exit=False,
                  commits_ahead=ahead, pr_scope=["42"])
    merged = Mock(return_value=None)
    scoped = Mock(return_value=None)
    monkeypatch.setattr(git, "merged_delivery", merged)
    monkeypatch.setattr(git, "open_scoped_pr_delivery", scoped)
    worker._enforce_delivery(record)
    assert record["status"] == "no_deliverable"
    assert record["error"] == record["no_deliverable_reason"] == expected
    merged.assert_called_once_with(record)
    scoped.assert_called_once_with(record)
    assert "merged_delivery_recheck_until" in record
    scoped.return_value = {"repo": "example/project", "number": 42, "paths": ["file"]}
    record.update(status="done")
    worker._enforce_delivery(record)
    assert record["status"] == "done" and "no_deliverable_reason" not in record
    assert record["delivery_pr"] == "example/project#42"


@pytest.mark.parametrize("case", [
    "valid",
    "updated_from_newer_main",
    "unchanged_midrun_accepted_pr",
    "outside_owned",
    "outside_owned_without_trailer",
    "second_pr_closed",
    "no_pre_start_refs",
    "no_task_commit",
])
def test_open_pr_scope_delivery_settles_done_and_enforces_owned_paths(tmp_path, monkeypatch, case):
    """Defect class (#3167 / #3494 / #3505 R1-F2, R3-F9, cto-opus56-livesfix): a write task given explicit --pr-scope
    numbers that pushes X-Agent commits to those open PRs and exits on a clean worktree settles as no_deliverable
    (no_commits_no_changes), refuses valid work when another mid-run accepted scoped PR is left unchanged, or
    fails to enforce owned_paths across unattributed post-start commits and all scoped PRs."""
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")

    def run_git(cwd: Path, *args: str) -> str:
        git_bin = worker.git.GIT_BINARY or "git"
        return subprocess.run(
            [git_bin, "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args],
            check=True, capture_output=True, text=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        ).stdout.strip()

    remote = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    repo = tmp_path / "work"
    run_git(tmp_path, "clone", "-q", str(remote), str(repo))
    (repo / "base.txt").write_text("base\n")
    run_git(repo, "add", "base.txt")
    run_git(repo, *identity, "commit", "-qm", "base")
    run_git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    start = run_git(repo, "rev-parse", "HEAD")

    # Pre-start state of PR #14532 and PR #14533 captured before the worker starts (task_start_remote_refs).
    run_git(repo, "checkout", "-q", "-b", "pr-14532", start)
    (repo / "predecessor.txt").write_text("other worker\n")
    run_git(repo, "add", "predecessor.txt")
    run_git(repo, *identity, "commit", "-qm", "Predecessor\n\nX-Agent: codex/other-task")
    pre_14532 = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "push", "-q", "origin", "HEAD:refs/heads/pr-14532")

    run_git(repo, "checkout", "-q", "-b", "pr-14533", start)
    (repo / "other2.txt").write_text("other\n")
    run_git(repo, "add", "other2.txt")
    run_git(repo, *identity, "commit", "-qm", "Other\n\nX-Agent: codex/other-task")
    pre_14533 = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "push", "-q", "origin", "HEAD:refs/heads/pr-14533")

    # Worker commits on PR #14532 and PR #14533 after task start.
    if case == "updated_from_newer_main":
        # Independent work lands on main after task start; the scoped PR merges newer main cleanly.
        run_git(repo, "checkout", "-q", "main")
        (repo / "someone-elses.txt").write_text("merged on main after start\n")
        run_git(repo, "add", "someone-elses.txt")
        run_git(repo, *identity, "commit", "-qm", "Upstream commit after start")
        run_git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    run_git(repo, "checkout", "-q", "pr-14532")
    if case == "updated_from_newer_main":
        run_git(repo, *identity, "merge", "-q", "--no-edit", "main")
    if case != "no_task_commit":
        target = "unowned.txt" if case == "outside_owned" else "owned-a.txt"
        (repo / target).write_text("fix a\n")
        run_git(repo, "add", target)
        run_git(repo, *identity, "commit", "-qm", "Fix 14532\n\nX-Agent: claude/livesfix-test")
    if case == "outside_owned_without_trailer":
        # Unowned commit pushed WITHOUT an X-Agent trailer above the pre-start head must still be caught.
        (repo / "sneaky-unowned.txt").write_text("no trailer\n")
        run_git(repo, "add", "sneaky-unowned.txt")
        run_git(repo, *identity, "commit", "-qm", "Sneaky unowned commit without trailer")
    head_14532 = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "push", "-q", "origin", "HEAD:refs/heads/pr-14532")

    run_git(repo, "checkout", "-q", "pr-14533")
    if case == "unchanged_midrun_accepted_pr":
        # Another task advances PR #14533 after task start; this task then accepts it unchanged while fixing #14532.
        (repo / "other-midrun.txt").write_text("other worker mid-run\n")
        run_git(repo, "add", "other-midrun.txt")
        run_git(repo, *identity, "commit", "-qm", "Other mid-run\n\nX-Agent: codex/other-task-2")
    elif case not in ("no_task_commit", "second_pr_closed"):
        (repo / "owned-b.txt").write_text("fix b\n")
        run_git(repo, "add", "owned-b.txt")
        run_git(repo, *identity, "commit", "-qm", "Fix 14533\n\nX-Agent: claude/livesfix-test")
    head_14533 = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "push", "-q", "origin", "HEAD:refs/heads/pr-14533")
    run_git(repo, "checkout", "-q", "main")

    slug = "learn-ukrainian/learn-ukrainian.github.io"
    monkeypatch.setattr(worker.git, "_repo_and_base", lambda _rec: (slug, "main"))
    monkeypatch.setattr(worker.git, "merged_delivery", lambda _rec: None)
    monkeypatch.setattr(worker.store, "record_path", lambda tid: tmp_path / f"{tid}.json")

    def fake_gh(*args, **_kwargs):
        if args[:3] == ("pr", "view", "14532"):
            return json.dumps({
                "state": "OPEN", "baseRefName": "main", "headRefOid": head_14532,
                "headRefName": "pr-14532", "isCrossRepository": False,
            })
        if args[:3] == ("pr", "view", "14533"):
            return json.dumps({
                "state": "CLOSED" if case == "second_pr_closed" else "OPEN",
                "baseRefName": "main", "headRefOid": head_14533,
                "headRefName": "pr-14533", "isCrossRepository": False,
            })
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(worker.git, "_gh", fake_gh)

    record = {
        "task_id": "livesfix-test",
        "agent": "claude",
        "mode": "workspace-write",
        "status": "done",
        "error": None,
        "started_at": "2026-12-25T01:00:00+00:00",
        "worktree_path": str(repo),
        "worktree_branch": "claude/livesfix-test",
        "worktree_base_ref": "origin/main",
        "worktree_base_sha": start,
        "worktree_start_sha": start,
        "worktree_remote_url": str(remote),
        "head_sha": start,
        "commits_ahead": 0,
        "worktree_dirty_on_exit": False,
        "push_state": "not_pushed",
        "owned_paths": ["owned-a.txt", "owned-b.txt"],
        "pr_scope": ["14532", "14533"],
        "task_start_remote_refs": None if case == "no_pre_start_refs" else [start, pre_14532, pre_14533],
    }
    if case == "unchanged_midrun_accepted_pr":
        record["run_nonce"] = "n" * 32
        record["owned_path_grants"] = [{
            "task_id": "livesfix-test",
            "run_nonce": "n" * 32,
            "grant_id": "grant-14533",
            "owned_paths": ["other-midrun.txt"],
            "pull_request": {"number": 14533, "branch": "pr-14533", "head": head_14533},
        }]
    worker._enforce_delivery(record)
    if case in ("valid", "updated_from_newer_main"):
        assert (record["status"], record["error"]) == ("done", None)
        assert record["delivery_prs"] == [f"{slug}#14532", f"{slug}#14533"]
        assert "delivery_merge_sha" not in record
    elif case == "unchanged_midrun_accepted_pr":
        assert (record["status"], record["error"]) == ("done", None)
        assert record["delivery_prs"] == [f"{slug}#14532"]
        assert "delivery_merge_sha" not in record
    elif case == "outside_owned":
        assert record["status"] == "no_deliverable"
        assert record["error"] == "outside_owned_paths: unowned.txt"
    elif case == "outside_owned_without_trailer":
        assert record["status"] == "no_deliverable"
        assert record["error"] == "outside_owned_paths: sneaky-unowned.txt"
    else:
        assert record["status"] == "no_deliverable"
        assert record["error"] == "no_commits_no_changes"


def test_a_review_takes_the_page_of_the_change_it_reads_but_keeps_its_own(tmp_path, monkeypatch):
    """Defect class: a review of a page's change cannot be found by the page, a private author's page makes a public
    review record, or the author's page replaces the one the review was started for."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    (tmp_path / "tasks").mkdir()

    def labels(own_page=None, **fields):
        record = {"schema_version": 2, "task_id": "author", "run_nonce": "n", "repo": "public", **fields}
        (tmp_path / "tasks" / "author.json").write_text(json.dumps(record))
        return cli._review_labels("author", "public", own_page)

    page = {"page": "bio/oleksa-dovbush"}
    assert labels(**page) == {**page, "ticket_source_private": False}
    assert labels(**page, data_class="private") == {**page, "ticket_source_private": True}
    assert labels("hist/kyiv", **page) == labels(**page, repo="machinery") == labels() == {}


def _silent_run(root, task, at, **fields):
    record = dict(task_id=task, run_nonce="b" * 32, schema_version=2, status="running",
                  parent_task_id="orderer", owner=task, agent="codex", pid=os.getpid(),
                  started_at=at, provider_started_at=at, last_output_at=at)
    record.update(fields)
    path = root / f"{task}.json"
    store.name_stream_logs(record, path)
    path.write_text(json.dumps(record))
    return record


def test_silent_workers_replay_once_and_count_outcomes(tmp_path, monkeypatch):
    """Rebuild the five reported gaps and twenty healthy streams. A stale settlement must keep the notice."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery import dispatch_settle as silence
    from lu_machinery.dispatcher import item_owner
    from lu_machinery.fleet_comms.notify import DeliveryReceipt, FleetCommsNotifier

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setattr(item_owner, "_live", lambda name: name == "orderer")
    sent = []

    def send(self, **payload):
        sent.append(payload)
        return DeliveryReceipt(True, "fleet-comms", payload["recipient"], "sent")

    monkeypatch.setattr(FleetCommsNotifier, "send", send)
    start = datetime(2026, 12, 28, 2, 10, tzinfo=UTC)
    cases = ["cto-triage2", "cto-pagetruth1", "lead2-e03", "uk-pages3-review-1", "uk-pages6-review-1"]
    stamp = start + timedelta(minutes=43)

    def replay(name, index):
        from lu_machinery.agent_runtime import watchdog as runtime_watchdog
        from lu_machinery.dispatcher import watchdog
        from lu_machinery.dispatcher.types import Invocation

        record = _silent_run(tmp_path, name, start.isoformat(), last_output_at=None)
        watch = silence.SilenceWatch(name, record["run_nonce"], "codex")
        stream = tmp_path / f"{name}.stdout"
        minute = -1

        def wait(timeout):
            nonlocal minute
            minute += 1
            if minute == 44:
                return 0
            if minute == 0 or (name not in cases and index % 2 and minute % (index % 13 + 1) == 0):
                with stream.open("ab") as out:
                    out.write(b'{"type":"item.completed"}\n')
            raise subprocess.TimeoutExpired(["provider"], timeout)

        def observed(at):
            watch.observe(at)
            record["last_output_at"] = at
            store.replace(record)

        def sample():
            watch.check(123, watch.latest, clock.now(UTC))
            assert len(sent) == min(index + int(minute >= 15), 5)

        busy = name not in cases and index % 2 == 0
        monkeypatch.setattr(silence, "provider_idle", lambda *_: not busy)
        clock = SimpleNamespace(monotonic=lambda: minute * 60, now=lambda _: start + timedelta(minutes=minute))
        monkeypatch.setattr(runtime_watchdog, "time", clock)
        monkeypatch.setattr(watchdog, "time", clock)
        monkeypatch.setattr(watchdog, "datetime", clock)
        worker.communicate(SimpleNamespace(wait=wait), Invocation(["provider"], None, {}, None), stream,
                           7200, 3600, 600, on_output=observed, on_context_check=sample)
        return record

    for index, name in enumerate(cases + [f"healthy-{i}" for i in range(20)]):
        stale = replay(name, index)
        output = stale["last_output_at"]
        if name in cases:
            assert sent[-1]["recipient"] == "orderer"
            assert all(part in sent[-1]["body"] for part in (name, output, "tail", f"{name}.stdout.log"))
            assert store.read(name)["silence_alert"]["sent_at"] == (start + timedelta(minutes=15)).isoformat()
            if index < 2:
                stale["last_output_at"] = stamp.isoformat()
            stale.update(status="cancelled" if index == 2 else "done", finished_at=stamp.isoformat())
            store.replace(stale)
    assert len({message["idempotency_key"] for message in sent}) == 5
    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "lead2-e03.json").rename(archive / "lead2-e03.json")
    for number, value in enumerate((None, "bad", (start + timedelta(days=1)).isoformat())):
        _silent_run(tmp_path, f"unknown-{number}", start.isoformat(), status="done", finished_at=stamp.isoformat(),
                    last_output_at=value, placement={"server": "peer"})
    _silent_run(tmp_path, "old", None, status="done", finished_at=(start - timedelta(days=8)).isoformat())
    counts = silence.weekly_counts(stamp)
    assert counts["alerts"] == {"resumed": 2, "ended": 2, "cancelled": 1, "pending": 0}
    assert counts["not_known"] == 3 and counts["ended_runs"] == 8
    assert counts["unknown_by_route"] == {"placed": 3}


def test_silence_requires_live_observed_output_and_child_free_window(tmp_path, monkeypatch):
    """Unknown, busy, waiting, cancelled, queued or closing runs cannot wake a seat."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery import dispatch_settle as silence
    from lu_machinery.fleet_comms.notify import FleetCommsNotifier

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    send = Mock()
    monkeypatch.setattr(FleetCommsNotifier, "send", send)
    now = datetime.now(UTC)
    at = (now - timedelta(hours=1)).isoformat()
    busy = False
    monkeypatch.setattr(silence, "provider_idle", lambda *_: not busy)
    for i, patch in enumerate((
        {"last_output_at": None}, {"last_output_at": "bad"}, {"status": "spawning"}, {"settling_at": at},
        {"provider_exited_at": at}, {"waiting_for": "command"}, {"client_cancel_nonce": "b" * 32},
        {"run_nonce": "c" * 32}, {"last_output_at": (now + timedelta(seconds=1)).isoformat()},
    )):
        name = f"skip-{i}"
        record = _silent_run(tmp_path, name, at, **patch)
        silence.SilenceWatch(name, "b" * 32, "codex").check(123, record["last_output_at"], now)
    rec = _silent_run(tmp_path, "busy", at)
    watch = silence.SilenceWatch("busy", rec["run_nonce"], "codex")
    busy = True
    watch.check(123, at, now)
    busy = False
    watch.check(123, at, now + timedelta(seconds=15))
    send.assert_not_called()


@pytest.mark.parametrize("boundary", ["direct", "forwarder", "sources", "local-sources", "agy-write"])
def test_waiting_child_blocks_real_silent_provider_notice(tmp_path, monkeypatch, boundary, request):
    """A waiting command blocks the alert. The resident sandbox forwarder and Sources relay do not."""
    import socket
    from datetime import UTC, datetime, timedelta

    from lu_machinery import dispatch_settle as silence
    from lu_machinery.agent_runtime import attempt_forwarder, attempt_proxy
    from lu_machinery.dispatcher.types import Invocation
    from lu_machinery.fleet_comms.notify import DeliveryReceipt, FleetCommsNotifier

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    send = Mock(return_value=DeliveryReceipt(True, "fleet-comms", "orderer", "sent"))
    monkeypatch.setattr(FleetCommsNotifier, "send", send)
    monkeypatch.chdir(tmp_path)
    spec = SimpleNamespace(task_id="real", agent="agy" if boundary == "agy-write" else "codex",
                           mode="workspace-write" if boundary in ("direct", "agy-write") else "read-only",
                           agy_account="b" if boundary == "agy-write" else None)
    code = """
import socket, subprocess, sys
if len(sys.argv) > 1:
    listener = socket.socket(socket.AF_UNIX)
    listener.bind("sources.sock")
    listener.listen()
    relay = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE)
    connection, _ = listener.accept()
child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
print("one", flush=True)
input()
child.communicate(b"go\\n")
print("two", flush=True)
input()
if len(sys.argv) > 1:
    connection.close()
    relay.wait(timeout=5)
"""
    rec = _silent_run(tmp_path, "real", None)
    watch = worker._silence_watch(spec, rec["run_nonce"])
    stream = Path(rec["log_paths"]["stdout"])
    stream.parent.mkdir()
    cmd = [sys.executable, "-c", code]
    if spec.mode == "read-only":
        egress = socket.socket(socket.AF_UNIX)
        request.addfinalizer(egress.close)
        egress.bind("egress.sock")
        egress.listen()
        (tmp_path / "forwarder.py").write_bytes(Path(attempt_forwarder.__file__).read_bytes())
        cmd = [sys.executable, "-I", str(tmp_path / "forwarder.py"), str(tmp_path / "egress.sock"), *cmd]
        if boundary in ("sources", "local-sources"):
            (tmp_path / "stdio.py").write_bytes(Path(attempt_proxy.__file__).read_bytes())
            cmd.extend([sys.executable, "-I", str(tmp_path / "stdio.py"), str(tmp_path / "sources.sock")])
    if boundary in ("local-sources", "agy-write"):
        launcher = """
import subprocess, sys
# A local Sources connection leaves one resident process beside bwrap.
server = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) if sys.argv[1] == "local-sources" else None
try:
    sys.exit(subprocess.call(sys.argv[2:], timeout=10))
finally:
    if server:
        server.communicate(b"go\\n", timeout=5)
"""
        cmd = [sys.executable, "-c", launcher, boundary, "bwrap", "--die-with-parent", "--unshare-net",
               "--unshare-pid", "--ro-bind", "/", "/", "--bind", str(tmp_path), str(tmp_path),
               "--dev", "/dev", "--proc", "/proc", "--", *cmd]
    with stream.open("wb") as out, subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out) as provider:
        seen = []

        def observed(at):
            rec["last_output_at"] = at
            rec["provider_started_at"] = rec["provider_started_at"] or at
            store.replace(rec)
            seen.append(at)

        def sample():
            if len(seen) == 1 and not send.called:
                assert not silence.provider_idle(provider.pid, spec.agent, watch.wrapped)
                watch.check(provider.pid, seen[-1], datetime.now(UTC) + timedelta(minutes=16))
                send.assert_not_called()
                provider.stdin.write(b"go\n")
                provider.stdin.flush()
                seen.append(None)
            elif len(seen) == 3:
                assert silence.provider_idle(provider.pid, spec.agent, watch.wrapped)
                watch.check(provider.pid, seen[-1], datetime.now(UTC) + timedelta(minutes=32))
                send.assert_called_once()
                assert provider.poll() is None
                provider.stdin.write(b"go\n")
                provider.stdin.flush()
                seen.append(None)

        worker.communicate(provider, Invocation(cmd, None, {}, None), stream, 10, 3600, 5,
                           on_output=observed, on_context_check=sample, context_check_interval_s=0.05)
    assert provider.returncode == 0 and store.read("real")["silence_alert"]["message_id"] == "sent"


def test_silent_worker_retries_lost_receipt_without_duplicate_delivery(tmp_path, monkeypatch):
    """A task write can fail after Fleet accepted the message. Retrying must recover that delivery."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery import dispatch_settle as silence
    from lu_machinery.fleet_comms import notify
    from lu_machinery.fleet_comms.authority import AuthorityService

    plane = tmp_path / "plane"
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setattr(notify, "default_plane_root", lambda: plane)
    monkeypatch.setattr(silence, "provider_idle", lambda *_: True)
    now = datetime.now(UTC)
    at = (now - timedelta(minutes=16)).isoformat()
    record = _silent_run(tmp_path, "recover", at, parent_task_id="claude-cto")
    watch = silence.SilenceWatch("recover", record["run_nonce"], "codex")
    with AuthorityService(root=plane) as service:
        service.create_channel("cto", subscribers=("claude-cto",))
    with monkeypatch.context() as failed:
        failed.setattr(store, "replace", Mock(side_effect=OSError()))
        watch.check(123, at, now)
    assert "silence_alert" not in store.read("recover")
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "owner")
        assert lease is not None
    watch.check(123, at, now + timedelta(seconds=15))
    assert store.read("recover")["silence_alert"]["message_id"] == lease.delivery.message_id
    with AuthorityService(root=plane) as service:
        assert service.claim_next_delivery("claude-cto", "owner") is None


def test_silent_bound_review_names_its_live_diagnostic_log(tmp_path, monkeypatch):
    """The bound runtime retains raw stdout. Its private redacted trace does not exist until settlement."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery import dispatch_settle as silence
    from lu_machinery.agent_runtime import runner, watchdog
    from lu_machinery.fleet_comms.notify import DeliveryReceipt, FleetCommsNotifier

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "bound")
    record = _silent_run(tmp_path, "bound", None, agent="agy", review_attempt={"id": "test"})
    monkeypatch.setattr(silence, "provider_idle", lambda *_: True)
    sent = Mock(return_value=DeliveryReceipt(True, "fleet-comms", "orderer", "receipt"))
    monkeypatch.setattr(FleetCommsNotifier, "send", sent)
    stdout, stderr = tmp_path / "out", tmp_path / "err"
    stdout.touch()
    stderr.touch()
    tick = 0

    def advance(log):
        nonlocal tick
        tick += 1
        if tick == 1:
            stdout.write_text("private stream\n")
            log.write_text("diagnostic line\n")
        return tick == 4

    start = datetime.now(UTC)
    clock = SimpleNamespace(monotonic=lambda: tick * 450, now=lambda _: start + timedelta(seconds=tick * 450))
    monkeypatch.setattr(runner, "datetime", clock)
    monkeypatch.setattr(watchdog, "datetime", clock)
    _watch_bound_agy(tmp_path, monkeypatch, stdout, stderr, clock, advance, task_id="bound",
                     run_nonce=record["run_nonce"], hard_timeout=7200, silence_timeout=3600)
    sent.assert_called_once()
    body = sent.call_args.kwargs["body"]
    assert "private stream" not in body and "diagnostic line" not in body
    assert str(tmp_path / "agy.log") in body
    assert store.read("bound")["silence_alert"]["outcome"] == "pending"


def test_silence_uses_configured_interval_and_skips_missing_policy(monkeypatch):
    """The watchdog must follow the configured interval and skip alerts without a policy."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery import config_layer, dispatch_settle

    now = datetime.now(UTC)
    at = (now - timedelta(minutes=16)).isoformat()
    monkeypatch.setattr(dispatch_settle, "provider_idle", lambda *_: True)
    policy = {"worker_silence_s": 1200}
    monkeypatch.setattr(config_layer, "load_config_data", {"fleet_communications.yaml": policy}.__getitem__)
    watch = dispatch_settle.SilenceWatch("worker", "b" * 32, "codex")
    assert not watch.due(123, at, now)
    assert watch.due(123, at, now + timedelta(minutes=4))
    policy.clear()
    assert not dispatch_settle.SilenceWatch("worker", "b" * 32, "codex").due(123, at, now)
