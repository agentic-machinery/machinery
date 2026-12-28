"""Exercise merge admission, shell command recognition and PR readiness offline."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.helpers.restore_import_state import restore_import_state

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK_PATH = machinery_path("agents_extensions/shared/hooks/guard-pr-merge.py")
_HEAD = "a" * 40
_URL = "https://github.com/owner/repo/pull/5"
_GH_246_CHECKS_JSON_GAP = (
    "unknown flag: --json\n\nUsage:  gh pr checks [<number> | <url> | <branch>] [flags]\n\n"
    "Flags:\n"
    "      --fail-fast         Exit watch mode on first check failure\n"
)


def _load_hook():
    spec = importlib.util.spec_from_file_location("guard_pr_merge", HOOK_PATH)
    assert spec and spec.loader, f"could not load hook at {HOOK_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = None



@pytest.fixture(autouse=True)
def loaded_guard(configured_roots):  # noqa: F811 - imported pytest fixture
    global guard
    # The hook bootstraps a fresh root package and changes interpreter globals.
    with restore_import_state("lu_machinery"), pytest.MonkeyPatch.context() as patches:
        patches.setattr(sys, "path", sys.path.copy())
        patches.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
        guard = _load_hook()
        yield


def test_hook_accepts_exactly_the_publisher_pr_merge_flags():
    """Defect class: a new publisher pr-merge flag the hook refuses as unreadable (or reads as a value-less token)."""
    from lu_machinery.publish.github import SCHEMAS

    schema = SCHEMAS["pr-merge"][1]
    schema_flags = {"--" + key.replace("_", "-") for key in schema}
    assert schema_flags == guard._PUBLISHER_MERGE_FLAGS
    # The hook consumes one value per flag, so a boolean flag would shift every later token.
    assert "bool" not in schema.values()


_PUBLISHER_MERGE = "python -m lu_machinery.publish pr-merge"
_EXPECTED_PIN_GUIDANCE = (
    "Use `.venv/bin/python -m lu_machinery.publish pr-merge "
    "--repo <owner/name> --number <N> --match-head <approved SHA> --expect-queue <true|false>`. "
    "Use `true` for a base branch with a merge queue (the PR is enqueued) and `false` for one "
    "without (direct landing); an unreadable queue state stops the landing."
)


def _pinned_merge(number: str | int = 5) -> str:
    return f"{_PUBLISHER_MERGE} --number {shlex.quote(str(number))} --match-head {_HEAD} --expect-queue false"


_ISSUE_9461_MERGES = [
    "gh pr merge 5",
    f"{_PUBLISHER_MERGE} --number 5 --match-head {_HEAD}",
    _pinned_merge(),
]
_ISSUE_9461_SUFFIXES = [
    "",
    " 2>&1",
    " > file",
    " 2>/dev/null",
    " | tail -5",
    " 2>&1 | tail -5",
]


@pytest.mark.parametrize("dependency", ["lu_machinery.publish.merge_guard", "agents_extensions.shared.hooks.shell_shlex"])
@pytest.mark.parametrize(
    "command,expected",
    [
        ("echo fixture", 0),
        ("", 0),
        ("gh pr checks 5", 0),
        ("gh pr view 11907 --json mergeStateStatus,mergeable", 0),
        ('gh pr list -R owner/private --state merged --search "merged:>=2026-10-28"', 0),
        ('gh pr list --search "gh pr merge"', 0),
        ("gh pr merge 5", 2),
        ("gh pr view 5 # comment\ngh pr merge 5", 2),
        ("gh pr view 5; gh pr merge 5", 2),
        ('gh pr view "$(gh pr merge 5)"', 2),
    ],
)
def test_missing_dependency_only_blocks_merge_commands(dependency, command, expected):
    bootstrap = """
import builtins, runpy, sys
original_import = builtins.__import__
def missing_dependency(name, *args, **kwargs):
    if name == sys.argv[2]:
        raise ImportError("fixture dependency unavailable")
    return original_import(name, *args, **kwargs)
builtins.__import__ = missing_dependency
runpy.run_path(sys.argv[1], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", bootstrap, str(HOOK_PATH), dependency],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == expected, result.stderr
    if expected == 2:
        # The readiness module is needed only where a merge is judged, so a merge the shell
        # reader refuses first keeps that reason; either way the merge is refused.
        assert "guard dependency unavailable" in result.stderr or (
            dependency.endswith("merge_guard")
            and ("cannot be read" in result.stderr or "RAW_MERGE_REQUIRES_PUBLISHER" in result.stderr)
        )


@pytest.mark.parametrize(
    "command",
    [
        "gh pr view 11907 --json mergeStateStatus,mergeable",
        'gh pr list -R owner/private --state merged --search "merged:>=2026-10-28"',
        'gh pr list --search "gh pr merge"',
        'echo "gh pr merge 5"',
        "echo gh pr merge 5",
        "env echo gh pr merge 5",
        'env gh pr list --search "gh pr merge"',
        "env -i echo gh pr merge 5",
        "env -S echo gh pr merge 5",
        "env -i -S echo gh pr merge 5",
        "xargs env -S echo gh pr merge 5",
        "env A-B=1 echo gh pr merge 5",
        "env --ignore echo gh pr merge 5",
        "env --split-string=echo gh pr merge 5",
        "sudo --non echo gh pr merge 5",
        "nice -10 echo gh pr merge 5",
    ],
)
@pytest.mark.parametrize("wrapper", ["{command}", 'cd "$DIR"; eval \'{command}\''])
def test_merge_substrings_and_literal_arguments_do_not_engage_guard(monkeypatch, command, wrapper):
    command = wrapper.format(command=command)
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("read-only command reached PR lookup"))
    assert not guard._may_merge(command)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 0


@pytest.mark.parametrize(
    "command",
    [
        'cd /repo && for t in a b; do echo "$t"; done; '
        'gh pr view 11978 --json state,mergedAt --jq "\n{state,mergedAt}\n"',
        'cd /repo && .venv/bin/python -c "import json; print(json.dumps(dict()))"; '
        'tail -c 2500 file; gh pr view 11971 --json headRefOid,statusCheckRollup,mergeStateStatus '
        '--jq "\n{headRefOid,statusCheckRollup,mergeStateStatus}\n"',
    ],
)
def test_multiline_jq_fields_do_not_fabricate_an_unreadable_merge(monkeypatch, command):
    """AC-03: quoted jq newlines in the two reported compound reads are data."""
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("read-only command reached PR lookup"))
    assert not guard._may_merge(command)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 0


_ISSUE_DRAFT = (
    "## Outcome\nPublish through the normal queue.\n"
    "## Scope\nKeep proof for the issue.\n"
    "## Verify\nCheck the receipt after review.\n"
    "## Terminal goal\nmerge"
)
_DRAFT_COMMAND = f"cat > issue.md <<'END'\n{_ISSUE_DRAFT}\nEND"
_MESSAGE_COMMAND = (
    "cat > msg.txt <<'END'\nReview the proof through test_merge_closeout.py.\nEND\n"
    "stamp=$(date -u)\ncat msg.txt | wc -c"
)


@pytest.mark.parametrize(
    "command",
    [
        _MESSAGE_COMMAND,
        "draft=issue.md\n" + _DRAFT_COMMAND,
        "report() { printf '%s' ok; }\n" + _DRAFT_COMMAND,
        "draft=issue.md\ncat > issue.md <<'END'\nWeigh the proof.\nmerge\nEND",
        "stamp=$(date -u)\ngh pr view 5 --json state,mergeStateStatus",
    ],
)
def test_compound_literal_data_does_not_invent_a_landing(monkeypatch, command):
    """#2700: substrings in prose, filenames and metadata combine into a false merge."""
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("data reached PR lookup"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 0


@pytest.mark.parametrize(
    "command",
    [
        "draft=issue.md\ncat <<'END' | sh\ngh pr merge 5\nEND",
        "draft=issue.md\ncat <<'END'\ngh pr merge 5\nWRONG",
        _MESSAGE_COMMAND + "\ngh pr merge 5",
        _DRAFT_COMMAND + "\n" + _PUBLISHER_MERGE + " --number 5",
        "python - <<'END'\nprint('through guard-pr-merge.py')\nEND",
        "stamp=$(gh pr merge 5)\ngh pr view 5 --json mergeStateStatus",
        "stamp=$(date -u\ngh pr view 5 --json mergeStateStatus",
        "stamp=$(date -u\n" + _DRAFT_COMMAND,
        "stamp=${broken\n" + _DRAFT_COMMAND,
        "stamp=$(eval \"$cmd\")\ngh pr view 5 --json mergeStateStatus",
        "draft=issue.md\ncat <<'END'\nWeigh the proof.\ngh pr merge 5\nEND",
        "draft=issue.md\ncat <<'END'\n" + _PUBLISHER_MERGE + " --number 5\nEND",
    ],
)
def test_compound_data_cannot_hide_executable_or_uncertain_input(monkeypatch, command):
    """#2700: real actions, interpreter stdin and ambiguous boundaries still fail closed."""
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("unapproved action reached lookup"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 2


@pytest.mark.parametrize(
    "shape",
    [
        "echo $((1 << EOF))\n{payload}\nEOF",
        "((1 << EOF))\n{payload}\nEOF",
        "echo ${x#<<EOF }\n{payload}\nEOF",
        "let 'x=1<<EOF'\n{payload}\nEOF",
        "true # <<EOF\n{payload}\nEOF",
        "gh pr view 5 # comment\n{payload}",
        ": <<EOF; \\\n{payload}\nnote\nEOF",
        ": <<EOF\n$({payload})\nEOF",
        ": <<EOF\n`{payload}`\nEOF",
        "echo '\n: <<EOF\n'\n" + "{payload}" + "\nEOF",
        ": << -EOF\nnote\n-EOF\n{payload}\nEOF",
        "echo foo # comment \\\n{payload}",
        ": <<EOF\n$(echo x\n{payload}\n)\nEOF",
        ": <<EOF\n$(echo x # )\n{payload}\n)\nEOF",
        ": <<EOF\n`echo x\n{payload}\n`\nEOF",
        ": <<EOF\n$(echo ')'; {payload})\nEOF",
        "x[1 << EOF ]=1\n{payload}\nEOF",
        "echo $[1 << EOF ]\n{payload}\nEOF",
    ],
)
def test_issue_9102_executable_payload_stays_visible(monkeypatch, shape):
    command = shape.replace("{payload}", "gh pr merge 5 --squash")
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9102_real_let_heredoc_body_is_inert():
    assert not _any_judged_merge("let x=1<<EOF\ngh pr merge 5 --squash\nEOF")


@pytest.mark.parametrize(
    "command",
    [
        "echo $(echo foo # comment \\\ngh pr merge 5 --admin)",
        "echo `gh pr merge 5 --admin`",
        'echo "`gh pr merge 5 --admin`"',
        "echo `echo foo # comment \\\ngh pr merge 5 --admin`",
        "echo $(echo foo # comment \\\n`gh pr merge 5 --admin`)",
    ],
)
def test_issue_9115_nested_and_backtick_merges_blocked(monkeypatch, command):
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9115_escaped_nested_backtick_merge_is_visible(monkeypatch):
    command = r"echo `echo \`gh pr merge 5 --admin\``"
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9115_backtick_depth_limit_blocks_merge_hook(monkeypatch):
    monkeypatch.setattr(sys.modules["agents_extensions.shared.hooks.shell_shlex"], "_MAX_BACKTICK_DEPTH", 2)
    body = "gh pr merge 5 --squash"
    for _ in range(3):
        body = "`" + body.replace("\\", "\\\\").replace("`", r"\`") + "`"
    assert _run(monkeypatch, "echo " + body) == 2


@pytest.mark.parametrize("payload", ["not-json", "null", '{"tool_input":{"command":[]}}'])
def test_issue_9115_malformed_merge_hook_input_blocks(monkeypatch, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert guard.main() == 2


def test_issue_9088_heredoc_opener_after_escaped_quote_is_found():
    assert guard._heredoc_delimiters(r'echo "a \" b" <<EOF') == [("EOF", False)]


@pytest.mark.parametrize(
    "opener,closer",
    [
        ("<<'EOF'", "EOF"),
        ('<<"EOF"', "EOF"),
        ("<<EOF", "EOF"),
        ("<<-EOF", "\tEOF"),
    ],
)
def test_issue_9088_standard_heredoc_delimiters(opener, closer):
    assert guard._heredoc_delimiters(f"cat {opener}") == [("EOF", opener == "<<-EOF")]
    assert not _any_judged_merge(f"cat {opener}\ngh pr merge 5 --squash\n{closer}")
    assert _any_judged_merge(f"cat {opener}\nnote\n{closer}\ngh pr merge 5 --squash")


@pytest.mark.parametrize(
    "first",
    [
        "true <<<EOF",
        "true <<< EOF",
        "true <<<'EOF'",
        'true <<<"EOF"',
        "true<<<EOF",
    ],
)
def test_issue_9088_here_strings_keep_pr_merge_visible(monkeypatch, first):
    command = f"{first}\ngh pr merge 5 --squash\nEOF"
    assert guard._heredoc_delimiters(first) == []
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9088_crlf_closer_keeps_pr_merge_visible(monkeypatch):
    command = "cat <<EOF\r\nEOF\r\ngh pr merge 5 --squash\nEOF"
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9088_reviewer_heredoc_bypass_blocks(monkeypatch):
    command = 'cat <<"EO\\"F"\nnote\nEO"F\ngh pr merge 1 --admin\ngit checkout -b feature\ntee AGENTS.md\necho $GH_TOKEN\ncat .env\nEO\\"F'
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


@pytest.mark.parametrize(
    "opener,closer",
    [
        (r'<<"EO\"F"', 'EO"F'),
        (r"<<$'EOF'", "EOF"),
        ('<<$"EOF"', "EOF"),
        (r"<<$'EO\x22F'", 'EO"F'),
        (r"<<EO$'F'", "EOF"),
        (r"<<E\OF", "EOF"),
        (r"<<-$'EOF'", "\tEOF"),
        (r"<<$'EOF' <<SAFE", "EOF\nSAFE"),
        (r"<<SAFE <<$'EOF'", "SAFE\nEOF"),
    ],
)
def test_issue_9088_exotic_heredoc_keeps_merge_visible(monkeypatch, opener, closer):
    command = f"cat {opener}\ngh pr merge 5 --admin\n{closer}"
    assert guard._heredoc_delimiters(f"cat {opener}") is None
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9088_exotic_body_cannot_skip_later_safe_opener(monkeypatch):
    command = "cat <<$'EOF'\ncat <<SAFE\ngh pr merge 5 --admin\nSAFE\nEOF"
    assert _any_judged_merge(command)
    assert _run(monkeypatch, command, checks=(["Test (pytest)"], [], 1)) == 2


def test_issue_9088_missing_shell_helper_blocks(tmp_path):
    guard_copy = tmp_path / HOOK_PATH.name
    shutil.copy2(HOOK_PATH, guard_copy)
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(guard_copy)],
        input=json.dumps({"tool_input": {"command": "gh pr merge 1 --admin"}}),
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 2
    assert "guard dependency unavailable: shell_shlex" in result.stderr


def _any_judged_merge(command: str) -> bool:
    """Whether any segment of `command` — `bash -c` payloads included — is a judged merge."""
    return any(guard._merge_args(s.argv) is not None for s in guard._judged_segments(command))


def _run(
    monkeypatch,
    command: str,
    *,
    pr: str | None = "5",
    meta: dict | None = None,
    checks: tuple[list[str], list[str], int] | None = ([], [], 1),
) -> int:
    """Drive main() with a simulated stdin payload + monkeypatched network calls.

    Defaults describe this repo today: a ready PR with all checks green.
    """
    payload = json.dumps({"tool_input": {"command": command}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    monkeypatch.setattr(guard, "_pr_ref", lambda args, repo=None, cwd=None: pr)
    monkeypatch.setattr(
        guard,
        "_pr_meta",
        lambda p, repo=None, cwd=None: (
            {
                "isDraft": False,
                "baseRefName": "main",
                "body": "",
                "headRefOid": "a" * 40,
                "number": 5,
                "url": _URL,
            }
            if meta is None
            else meta
        ),
    )
    monkeypatch.setattr(guard, "_check_states", lambda p, repo=None, cwd=None, meta=None: checks)
    return guard.main()


@pytest.mark.parametrize(
    "command",
    [
        'state="$(gh pr view 5 --json mergeStateStatus,mergedAt)"',
        'echo "$(gh pr checks 5)"; git merge topic',
        'echo "$(gh pr view 5 --json title)"; printf "%s" "merge after review"',
        'gh pr checks 5; printf "%s" "$(git merge-base HEAD origin/main)"',
        'gh run list --event merge_group; gh pr view "${number}" --json mergeCommit',
        "python - <<'END'\nprint(['gh', 'pr', 'view', '--json', 'mergeable'])\nEND",
        "python - <<'END'\nprint('Review through the merge window')\nEND",
        'echo "$(git merge-tree HEAD topic)"; python -m lu_machinery.publish pr-comment --number 5',
        "cat > note <<'END'\nDo not merge the pr before checks.\nEND\nid=$(date -u)",
        'titles="$(\n  gh pr view 5 --json mergedAt --jq .mergedAt\n)"',
        """echo "$(gh pr view 5 --json mergeCommit)" | grep -E 'done$'""",
        "python - <<'END'\nprint('through the pr review and merge queue')\nEND",
        'echo "$(gh run list --event merge_group)"; cat <<\'END\'\nThe pr is ready to merge.\nEND',
        """git commit -m 'explain the pr merge step' && "$PY" -m pytest""",
        "git commit -m \"$(cat <<'EOF'\ndocs: clarify the pr merge step\nEOF\n)\"",
        'git commit -m "explain the pr merge $(date)"',
        'echo "pr merge window: $(date -u)"',
        'grep -rn "pr merge" "${DIR}"',
        'rg -n "pr merge" docs | head -n "${N}"',
        """rg -n 'pr-merge' docs; "$PY" -m pytest""",
        """"$PY" -m lu_machinery.publish pr-comment --number 5 --body 'Landed with pr-merge'""",
        '"$PY" -m lu_machinery.publish pr-merge --help',
        ".venv/bin/python -m pytest tests/publish -k 'gh pr merge'",
        ".venv/bin/python lu_machinery/dispatch.py dispatch --prompt 'land with lu_machinery.publish pr-merge'",
        "cd docs; cat > note <<'END'\nRun `pr-merge` after $CHECK passes.\nEND",
        "cat >> notes <<'END'\nReview `pr-merge` with $TEAM.\nEND\nbash report.sh",
        "python3 - <<'END'\nfrom pathlib import Path\np = Path('test_merge_queue_keeper.py')\n"
        "p.write_text('pr-merge --number $PR')\nEND",
        "gh pr view 5 --json state,mergeCommit,mergedAt --jq '[.state]|@tsv'\n"
        "gh pr view 6 --json state,mergeCommit,mergedAt --jq '[.state]|@tsv'\n"
        '$PY -m lu_machinery.publish pr-comment --number 5\ngit merge topic -m "merge topic\n\nnotes"',
        'PUB="$PY -I -m lu_machinery.publish"; $PUB pr-merge --help | head',
    ],
)
def test_metadata_git_and_prose_do_not_turn_unreadable_shell_into_a_merge(monkeypatch, command):
    """#3910: incidental words must not subject unrelated shell syntax to merge admission."""
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("non-merge reached PR lookup"))
    assert _run(monkeypatch, command) == 0


def test_script_before_wrapped_publisher_is_not_a_shell_reading_a_pipeline(monkeypatch):
    command = (
        'bash "$PREP" 5; timeout 12 $PY -m lu_machinery.publish pr-merge --repo owner/repo '
        '--number 5 --match-head $(cat "$FILE") --expect-queue true 2>&1 | tail -3'
    )
    assert _run(monkeypatch, command) == 0


@pytest.mark.parametrize(
    "command",
    [
        '"$PY" -m lu_machinery.publish pr-merge --repo "$REPO" --number "$PR" '
        '--match-head "$HEAD_SHA" --expect-queue "$QUEUE"',
        _pinned_merge().replace("python", '"$PY"'),
        _pinned_merge().replace("python", '"$LU_PYTHON" -I'),
        'cd /repo; "$LU_PYTHON" -I -m lu_machinery.publish pr-merge --repo owner/repo '
        f'--number 5 --match-head {_HEAD} --expect-queue true',
        "\"$LU_PYTHON\" -I -m lu_machinery.publish 'pr-merge' '--repo' 'owner/repo' "
        f"'--number' '5' '--match-head' '{_HEAD}' '--expect-queue' 'true'",
        'PY=.venv/bin/python; $PY -m lu_machinery.publish pr-merge --repo owner/repo '
        f'--number 5 --match-head {_HEAD} --expect-queue true',
        'P=.venv/bin/python; R=owner/repo; $P -I -m lu_machinery.publish pr-merge --repo $R '
        f'--number 5 --match-head {_HEAD} --expect-queue true 2>&1 | tail -4',
        '"$LU_PYTHON" -m lu_machinery.publish pr-merge --help | sed -n 1,28p; '
        '"$LU_PYTHON" -m lu_machinery.publish pr-merge --repo owner/repo '
        f'--number 5 --match-head {_HEAD} --expect-queue true',
        'bash report.sh; ' + _pinned_merge().replace("python", '"$PY"') + ' 2>&1 | tail -4',
        _pinned_merge().replace("python", '"$PY"') + '; gh api "repos/$R/pulls/5" --jq .state',
        'PUB="$PY -I -m lu_machinery.publish"; ' + _pinned_merge().replace("python -m lu_machinery.publish", "$PUB"),
        _pinned_merge().replace("python", '"$PY"') + ' > "$LOG" 2>&1',
        'read status < <(echo ok); ' + _pinned_merge().replace("python", '"$PY"'),
    ],
)
def test_variable_interpreter_cannot_skip_or_preempt_publisher_readiness(monkeypatch, command):
    """#3910: the documented interpreter binding must still land only on green checks."""
    assert _run(monkeypatch, command) == 0
    assert _run(monkeypatch, command, checks=([], ["CI Gate"], 1)) == 2


@pytest.mark.parametrize("suffix", ["--expect-queue", "--expect-queue true --dry-run", "--repository owner/repo"])
def test_variable_interpreter_cannot_make_malformed_publisher_flags_valid(monkeypatch, suffix):
    """#3910: missing queue values and unsupported options must fail before lookup."""
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("invalid publisher call reached lookup"))
    command = f'"$PY" -m lu_machinery.publish pr-merge --number 5 --match-head {_HEAD} {suffix}'
    assert _run(monkeypatch, command) == 2


def test_variable_publisher_does_not_clear_a_literal_merges_unreadable_redirect(monkeypatch):
    command = _pinned_merge().replace("python", '"$PY"') + "; " + _pinned_merge(6) + ' > "$LOG"'
    assert _run(monkeypatch, command) == 2


@pytest.mark.parametrize(
    "command",
    [
        'cmd="gh pr merge"; cd "$REPO" && $cmd "$N"',
        _pinned_merge() + '; cmd="gh pr merge"; $cmd 6',
        'verb=merge; gh pr "$verb" 5 --auto',
        'gh pr "${ACTION:-merge}" 5',
        'gh pr "${ACTION:-merge}" 5 --squash',
        'gh pr "${ACTION:-merge}" 5 --admin',
        'ACTION="${ACTION:-merge}"\ngh pr "$ACTION" 5 --squash',
        'gh pr "${x-merge}" 5',
        'gh pr "${1:-merge}" 5',
        'gh pr "${x:=merge}" 5',
        'gh pr "${x=merge}" 5',
        'x=ready; gh pr "${x:+merge}" 5',
        'x=ready; gh pr "${x+merge}" 5',
        '"${GH:-gh}" pr "${V:-merge}" 5',
        'bash -c "gh pr ${x:-merge} 5"',
        "bash <<'END'\ngh pr ${x:-merge} 5\nEND",
        'for n in 5 6; do gh pr "${ACTION:-merge}" "$n"; done',
        'python -m lu_machinery.publish pr-${V:-merge} --number 5',
        'python3 -m lu_machinery.publish pr-${V:-merge} --number 5',
        'echo merge 5 | xargs gh pr\necho "${HOME}"',
        'cli=gh; "$cli" pr merge 5 -R owner/other',
        '"$cli" --repo owner/other pr merge 5',
        '"${cli}" pr merge 5',
        'cli=gh; group=pr; "$cli" "$group" merge 5',
        "gh pr 2>log merge 5",
        'cmd="gh pr merge 5"; bash -c "$cmd"',
        'eval "$CLI pr merge 5 -R owner/other"',
        'python -c "import os; os.system(\'gh pr merge 5\')"',
        "printf '%s' 'gh pr merge 5' | sh",
        r"bash -c $'gh\tpr\tmerge 5'",
        "python - <<'END'\nimport subprocess\nsubprocess.run(['gh', 'pr', 'merge', '5'])\nEND",
        'verb=pr-merge; python -m scripts.publish "$verb" --number 5',
        'module=lu_machinery.publish; python -m "$module" pr-merge --number 5',
        "python - <<'END'\nimport subprocess\nfor verb in ('ready', 'merge'): "
        "subprocess.run(f'gh pr {verb} 5 --squash', shell=True, check=True)\nEND",
        "python - <<'END'\nimport subprocess\nGH = ['gh', 'pr']; subprocess.run(GH + ['merge', '5', '--squash'])\nEND",
        "python - <<'END'\nimport os\nos.system('gh pr %s 5' % 'merge')\nEND",
        "python - <<'END'\nimport os\nfor v in ('ready', 'merge'): os.system('gh pr ' + v + ' 5')\nEND",
        "python - <<'END'\nimport subprocess\nfor v in ('ready', 'merge'): "
        "subprocess.run('gh pr'.split() + [v, '5'])\nEND",
        "node <<'END'\nfor (const v of ['ready', 'merge']) require('child_process').execSync('gh pr ' + v + ' 5')\nEND",
        "python - <<'END'\nimport os\nv = 'merge'\nos.system(f'python -m lu_machinery.publish pr-{v} --number 5')\nEND",
        "python - <<'END'\nimport os\nv = 'merge'\nos.system('python -m lu_machinery.publish pr-%s --number 5' % v)\nEND",
        "python - <<'END'\nimport os\nv = 'merge'\nos.system('python -m lu_machinery.publish pr-' + v + ' --number 5')\nEND",
        "python - <<'END'\nimport os\nv = 'merge'\nos.system('python -m scripts.publish pr-{} --number 5'.format(v))\nEND",
        "python - <<< \"import os; v='merge'; os.system('gh pr ' + v + ' 5')\"",
        'echo "$(date)"; echo merge | xargs gh pr',
        'GH_PR=(gh pr); "${GH_PR[@]}" merge 5 --squash',
        "gh pr `echo merge` 5",
        'for a in ready merge; do .venv/bin/python -m lu_machinery.publish "pr-${a}" --number 5; done',
    ],
)
def test_indirect_merge_cannot_change_repo_or_arm_auto_unchecked(monkeypatch, command):
    """#3910: no green default repository can authorize an unreadable target or action."""
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("guessed a merge target"))
    assert _run(monkeypatch, command) == 2


@pytest.mark.parametrize(
    "draft,checks",
    [(True, ([], [], 1)), (False, (["optional scan"], [], 2)), (False, ([], ["build"], 1))],
)
def test_non_main_direct_landing_still_checks_draft_and_all_checks(monkeypatch, draft, checks):
    """#3910: a base outside the queue rules must not skip readiness."""
    meta = {"isDraft": draft, "baseRefName": "release", "body": "", "headRefOid": _HEAD, "number": 5, "url": _URL}
    command = _pinned_merge().replace("python -m lu_machinery.publish", "python -Im scripts.publish.__main__ --")
    assert _run(monkeypatch, f"cd /other && {command}", meta=meta, checks=checks) == 2


# --- detection (pure, no network) ------------------------------------------


@pytest.mark.parametrize("command", _ISSUE_9461_MERGES)
@pytest.mark.parametrize("suffix", _ISSUE_9461_SUFFIXES)
@pytest.mark.parametrize("checks,expected", [(([], [], 1), 0), ((["CI Gate"], [], 1), 2)])
def test_issue_9461_redirect_matrix_uses_pr_state(monkeypatch, capsys, command, suffix, checks, expected):
    original_ref = guard._pr_ref
    # Set up the existing fake state seam without replacing the real selector.
    _run(monkeypatch, "true", checks=checks)
    fake_meta = guard._pr_meta
    seen = []

    def meta(pr, repo=None, cwd=None):
        seen.append(pr)
        return fake_meta(pr, repo, cwd)

    monkeypatch.setattr(guard, "_pr_meta", meta)
    monkeypatch.setattr(guard, "_pr_ref", original_ref)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command + suffix}})))
    pinned = command == _pinned_merge()
    assert guard.main() == (expected if pinned else 2)
    assert seen == (["5"] if pinned else [])
    stderr = capsys.readouterr().err
    assert "cannot be read" not in stderr
    if not pinned:
        assert _EXPECTED_PIN_GUIDANCE in stderr


@pytest.mark.parametrize("command", _ISSUE_9461_MERGES)
@pytest.mark.parametrize("redirect", [">file", ">>file", "2>file", "&>file", "<file", "2>&1"])
def test_issue_9461_redirects_removed_from_argv(command, redirect):
    assert guard._segments(command + " " + redirect) == guard._segments(command)
    assert guard._segments(redirect + " " + command) == guard._segments(command)


@pytest.mark.parametrize("command", _ISSUE_9461_MERGES)
@pytest.mark.parametrize("target", ["'$FILE'", "'$(cmd)'", r"file\$name", '"file >name"', "'`cmd`'"])
def test_issue_9461_literal_redirect_target_is_not_dynamic(monkeypatch, command, target):
    assert guard._segments(command + " > " + target) == guard._segments(command)
    assert _run(monkeypatch, command + " > " + target) == (0 if command == _pinned_merge() else 2)


@pytest.mark.parametrize("suffix", _ISSUE_9461_SUFFIXES)
@pytest.mark.parametrize(
    "command",
    [
        "printf 5 | xargs gh pr merge",
        "gh pr merge -F -",
        "gh pr merge $(cat f)",
        "python -m lu_machinery.publish pr-merge --number $(cat f)",
    ],
)
def test_issue_9461_redirect_cannot_launder_unreadable_target(monkeypatch, command, suffix):
    original_ref = guard._pr_ref
    _run(monkeypatch, "true")
    monkeypatch.setattr(guard, "_pr_ref", original_ref)

    # A dynamic selector must never reach a green fake PR snapshot.
    def snapshot(pr, repo=None, cwd=None):
        pytest.fail(f"unreadable target reached PR lookup: {pr}")

    monkeypatch.setattr(guard, "_pr_snapshot", snapshot)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command + suffix}})))
    assert guard.main() == 2


@pytest.mark.parametrize("command", _ISSUE_9461_MERGES)
@pytest.mark.parametrize("redirect", ["> $(cmd)", '> "$FILE"', "> `cmd`", ">", "> 'unterminated"])
def test_issue_9461_dynamic_or_malformed_redirect_blocks(monkeypatch, command, redirect):
    assert _run(monkeypatch, command + " " + redirect) == 2
    if redirect != ">":  # A bare prefix `> gh` consumes the executable as a filename.
        assert _run(monkeypatch, redirect + " " + command) == 2


@pytest.mark.parametrize(
    "command",
    [
        "cat <(cat .env)",
        "echo ok >(cat .env)",
        'source <(cat .env); printf %s "$FOO"',
        "diff <(a) <(b)",
        "cat <(cat file)",
        "echo ok >(cat file)",
        "source <(cmd); echo x",
        "cat <<< 'fixture text'",
        "cat <<'EOF'\nfixture text\nEOF",
        "cat > $(cmd)",
        'cat > "$FILE"',
        "cat >",
        "cat > > file",
        "bash -c 'cat <(cmd)'",
    ],
)
def test_issue_9461_no_merge_text_redirects_do_not_create_merges(monkeypatch, command):
    assert not _any_judged_merge(command)
    assert not _any_merge(command)
    assert _run(monkeypatch, command, checks=(["CI Gate"], [], 1)) == 0


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 <(cmd)",
        "gh pr merge <(echo 5)",
        "gh pr merge $(cat f) 2>&1",
        "gh pr merge 5 > $(cmd)",
        "gh pr merge 5 <<< $(cmd)",
        "python -m lu_machinery.publish pr-merge --number 5 <(cmd)",
        "python -m lu_machinery.publish pr-merge --number <(echo 5)",
        "python -m lu_machinery.publish pr-merge --number $(cat f) 2>&1",
        "python -m lu_machinery.publish pr-merge --number 5 > $(cmd)",
        "python -m lu_machinery.publish pr-merge --number 5 <<< $(cmd)",
        # The raw command mentions merge: round 1's conservative refusal applies
        # to the whole command, including the preceding non-merge substitution.
        "diff <(a) <(b); gh pr merge 5",
    ],
)
def test_issue_9461_merge_text_redirects_stay_unreadable(monkeypatch, capsys, command):
    original_ref = guard._pr_ref
    _run(monkeypatch, "true")
    monkeypatch.setattr(guard, "_pr_ref", original_ref)

    def snapshot(pr, repo=None, cwd=None):
        pytest.fail(f"unreadable redirect reached PR lookup: {pr}")

    monkeypatch.setattr(guard, "_pr_snapshot", snapshot)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 2
    assert "cannot be read" in capsys.readouterr().err


@pytest.mark.parametrize("mention", ["merge", "MERGE", "MeRgE"])
@pytest.mark.parametrize("separator", ["; ", "\n"])
def test_issue_9461_redirect_marker_uses_entire_raw_command(mention, separator):
    command = f"cat <(cmd){separator}echo {mention}"
    assert _any_judged_merge(command)
    assert any(guard._UNREADABLE_MARKER in segment for segment in guard._segments(command))


@pytest.mark.parametrize("command", _ISSUE_9461_MERGES)
@pytest.mark.parametrize("checks,expected", [(([], [], 1), 0), ((["CI Gate"], [], 1), 2)])
def test_issue_9461_literal_here_string_still_judges_pr(monkeypatch, capsys, command, checks, expected):
    # A literal here-string is readable in round 1; it still judges PR 5.
    test_issue_9461_redirect_matrix_uses_pr_state(monkeypatch, capsys, command, " <<< 'fixture text'", checks, expected)


@pytest.mark.parametrize("command", _ISSUE_9461_MERGES)
@pytest.mark.parametrize("quote", ["'", '"'])
def test_issue_9461_quoted_redirect_is_argument(monkeypatch, command, quote):
    pinned = command == _pinned_merge()
    command += f" --subject {quote}>{quote} 2>&1"
    argv = guard._segments(command)[0]
    assert argv[-2:] == ["--subject", ">"]
    assert _run(monkeypatch, command) == (0 if pinned else 2)


@pytest.mark.parametrize("suffix", _ISSUE_9461_SUFFIXES)
def test_issue_9461_cd_scope_unchanged(monkeypatch, suffix):
    assert _judged_cwds(monkeypatch, f"cd /repo 2>&1 && {_pinned_merge()}" + suffix) == [("5", "/repo")]
    assert _run(monkeypatch, f'cd "$DIR" 2>&1 && {_pinned_merge()}' + suffix) == 2
    assert _run(monkeypatch, f"cd /repo > $(cmd) && {_pinned_merge()}" + suffix) == 2


def test_issue_9461_piped_into_merge_is_judged(monkeypatch):
    assert _run(monkeypatch, f"true | {_pinned_merge()} 2>&1", checks=(["CI Gate"], [], 1)) == 2
    assert _judged_cwds(monkeypatch, f"{_pinned_merge()} 2>&1 | {_pinned_merge(6)}") == [("5", None), ("6", None)]


@pytest.mark.parametrize(
    "seg,judged",
    [
        (["gh", "pr", "merge"], True),
        (["gh", "pr", "merge", "123", "--squash", "--delete-branch"], True),
        (["gh", "pr", "merge", "--auto", "--squash"], True),
        (["sudo", "gh", "pr", "merge", "5"], True),
        (["gh", "pr", "merge", "5", "--admin"], True),
        # Disarms auto-merge rather than merging; it is the remedy, not the offence.
        (["gh", "pr", "merge", "5", "--disable-auto"], False),
        (["gh", "pr", "view", "5"], False),
        (["gh", "pr", "create"], False),
        (["git", "push"], False),
    ],
)
def test_merge_detection(seg, judged):
    assert (guard._merge_args(seg) is not None) is judged


def test_quoted_merge_not_detected():
    # `gh pr merge` inside a quoted commit body must NOT be seen as a merge command.
    segs = guard._segments('git commit -m "docs: never run gh pr merge 5 on a draft"')
    assert all(guard._merge_args(s) is None for s in segs)


def test_is_advisory():
    # C-6339: the hook's import is a fail-closed stub; a continue-on-error job is not advisory.
    assert not guard.is_advisory("Component shadow (advisory)", workflow="CI")
    assert not guard.is_advisory("Component shadow (advisory)")
    assert not guard.is_advisory("boundary-and-tests", workflow="CI")
    assert not guard.is_advisory("Test (pytest)", workflow="CI")


def test_pr_snapshot_reads_metadata_and_checks_concurrently(monkeypatch):
    barrier = threading.Barrier(2)

    def meta(*_args):
        barrier.wait(timeout=1)
        return {"isDraft": False}

    def states(*_args):
        barrier.wait(timeout=1)
        return ([], [])

    monkeypatch.setattr(guard, "_pr_meta", meta)
    monkeypatch.setattr(guard, "_check_states", states)

    assert guard._pr_snapshot("5") == ({"isDraft": False}, ([], []))


def test_pr_ref_requires_explicit_selector():
    assert guard._pr_ref(["--squash"]) is None
    assert guard._pr_ref(["5", "--squash"]) == "5"


# --- main() decision (fail-closed) -----------------------------------------


def test_non_merge_command_is_untouched(monkeypatch):
    assert _run(monkeypatch, "gh pr view 5 --json state") == 0


def test_unrelated_command_is_untouched(monkeypatch):
    assert _run(monkeypatch, "git push origin main") == 0


def test_admin_merge_is_refused_before_readiness(monkeypatch, capsys):
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("raw admin merge reached PR lookup"))
    assert _run(monkeypatch, "gh pr merge 5 --admin") == 2
    assert "RAW_MERGE_REQUIRES_PUBLISHER" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command,expect_raw",
    [
        ("gh pr merge 5 --auto -R owner/public-monorepo", True),
        ("gh pr comment 5 --body note && gh pr merge 5 --auto -R owner/private-infra", True),
        ("gh pr comment 5 --body note; gh pr merge 5 -R owner/private-product", True),
        ("printf ready | gh pr merge https://github.com/owner/public-content/pull/5", True),
        ("gh pr comment 5 --body note\ngh pr merge 5 --repo=owner/public-labs", True),
        ("env GH_REPO=owner/public-machinery gh pr merge 5 -Rowner/public-machinery", True),
        (f"{_pinned_merge()} && gh pr merge 5 -R owner/private-labs", True),
        ('x="\n"; gh pr merge 5; echo "\n"', False),
        ("# it's\necho 'a\nb' $'\\'' ; gh pr merge 5 ; echo \\'", False),
    ],
    ids=[
        "public-monorepo", "private-infra", "private-product", "public-content",
        "public-labs", "public-machinery", "private-labs", "split-quote", "comment-and-split-quote",
    ],
)
def test_compound_merge_segments_are_refused_before_lookup(monkeypatch, capsys, command, expect_raw):
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("raw merge reached PR lookup"))
    assert _run(monkeypatch, command) == 2
    stderr = capsys.readouterr().err
    if expect_raw:
        assert "RAW_MERGE_REQUIRES_PUBLISHER" in stderr
    assert _EXPECTED_PIN_GUIDANCE in stderr


def test_compound_admin_merge_is_refused_before_readiness(monkeypatch, capsys):
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("raw admin merge reached PR lookup"))
    assert _run(monkeypatch, "gh pr comment 5 --body note && gh pr merge 5 --admin") == 2
    assert "RAW_MERGE_REQUIRES_PUBLISHER" in capsys.readouterr().err


def test_disable_auto_is_not_a_merge(monkeypatch):
    # Disarming auto-merge on a draft is the remedy this guard asks for — never block it.
    assert (
        _run(monkeypatch, "gh pr merge 5 --disable-auto", meta={"isDraft": True, "baseRefName": "main", "url": _URL})
        == 0
    )


def test_draft_is_blocked(monkeypatch, capsys):
    assert _run(monkeypatch, _pinned_merge(), meta={"isDraft": True, "baseRefName": "main", "url": _URL}) == 2
    assert "`.venv/bin/python -m lu_machinery.publish pr-ready --number <N>`" in capsys.readouterr().err


def test_red_non_advisory_check_is_blocked(monkeypatch):
    assert _run(monkeypatch, _pinned_merge(), checks=(["boundary-and-tests"], [], 1)) == 2


@pytest.mark.parametrize(
    "seat,safe_mode,expected",
    [
        pytest.param("cto", False, 0, id="cto-normal"),
        pytest.param("cto", True, 2, id="cto-safe-mode"),
        pytest.param("driver", True, 0, id="non-cto-safe-mode"),
    ],
)
def test_green_is_allowed(monkeypatch, tmp_path, capsys, seat, safe_mode, expected):
    """A green PR still needs permission to merge when the CTO seat is in safe mode."""
    from lu_machinery import config

    path = tmp_path / "safe-mode.json"
    monkeypatch.setattr(config, "CTO_SAFE_MODE_FILE", str(path))
    for name in ("SESSION_EPIC", "LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSION_SEAT", seat)
    if safe_mode:
        path.write_text(
            json.dumps(
                {"set_at": "2026-11-18T18:00:00Z", "reason": "test outage", "generation": 1, "outage_id": "out-test"}
            ),
            encoding="utf-8",
        )

    assert _run(monkeypatch, _pinned_merge()) == expected
    stderr = capsys.readouterr().err
    if expected == 2:
        assert stderr.startswith("CTO_SAFE_MODE: pr-merge refused for the CTO seat")
    else:
        assert stderr == ""


def test_pending_publisher_merge_is_blocked(monkeypatch):
    assert _run(monkeypatch, _pinned_merge(), checks=([], ["Test (pytest)"], 1)) == 2


def test_raw_auto_merge_is_refused(monkeypatch, capsys):
    assert _run(monkeypatch, "gh pr merge 5 --auto --squash") == 2
    assert "`.venv/bin/python -m lu_machinery.publish pr-disarm --number <N>`" in capsys.readouterr().err


def test_unknown_pr_fails_closed(monkeypatch):
    assert _run(monkeypatch, f"{_PUBLISHER_MERGE} --match-head {_HEAD} --expect-queue true", pr=None) == 2


def test_undeterminable_pr_meta_fails_closed(monkeypatch):
    # _pr_meta returning None (gh error/timeout) → block, never "assume not a draft".
    monkeypatch.setattr(guard, "_pr_meta", lambda p, repo=None, cwd=None: None)
    payload = json.dumps({"tool_input": {"command": _pinned_merge()}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    monkeypatch.setattr(guard, "_pr_ref", lambda args, repo=None, cwd=None: "5")
    assert guard.main() == 2


def test_undeterminable_checks_fails_closed(monkeypatch):
    assert _run(monkeypatch, _pinned_merge(), checks=None) == 2


# --- _pr_meta / _check_states: gh-output handling (fail-open regression) -----


def _fake_gh(monkeypatch, *, returncode: int, stdout: str, stderr: str = ""):
    import types

    def fake_run(*_a, **_k):
        return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(guard.subprocess, "run", fake_run)


def _bound_gh(monkeypatch, *, returncode: int, stdout: str, rollup: object, stderr: str = ""):
    """Answer ``gh pr checks`` as given, the head-bound rollup read with ``rollup`` at _HEAD,
    and the metadata read with a ready PR at _HEAD; any other read fails."""
    meta = {"isDraft": False, "baseRefName": "main", "body": "", "headRefOid": _HEAD, "number": 5, "url": _URL}

    def fake_run(args, **_k):
        if args[1:3] == ["pr", "checks"]:
            return subprocess.CompletedProcess(args, returncode, stdout, stderr)
        if args[1:3] == ["pr", "view"] and args[-1] == "headRefOid,statusCheckRollup":
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"headRefOid": _HEAD, "statusCheckRollup": rollup}), "")
        if args[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(meta), "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)


def _run_row(name: str, conclusion: str, **extra) -> dict:
    """One completed (or, with ``conclusion=""``, in-progress) CI check run in a rollup."""
    status = "COMPLETED" if conclusion else "IN_PROGRESS"
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "workflowName": "CI", **extra}


def test_pr_meta_parses_draft(monkeypatch):
    payload = {"isDraft": True, "baseRefName": "main", "body": "", "number": 5}
    _fake_gh(monkeypatch, returncode=0, stdout=json.dumps(payload))
    assert guard._pr_meta("5") == payload


def test_pr_meta_error_rc_is_failclosed(monkeypatch):
    _fake_gh(monkeypatch, returncode=1, stdout="")
    assert guard._pr_meta("99999") is None


def test_pr_meta_without_isdraft_is_failclosed(monkeypatch):
    # An empty/partial payload must not read as "not a draft".
    _fake_gh(monkeypatch, returncode=0, stdout="{}")
    assert guard._pr_meta("5") is None


@pytest.mark.parametrize("number", ["5", 0, -1, True])
def test_pr_meta_requires_a_github_integer_pr_number(monkeypatch, number):
    payload = {"isDraft": False, "body": "", "number": number}
    _fake_gh(monkeypatch, returncode=0, stdout=json.dumps(payload))
    assert guard._pr_meta("5") is None


def test_pr_meta_garbage_output_is_failclosed(monkeypatch):
    _fake_gh(monkeypatch, returncode=0, stdout="not json")
    assert guard._pr_meta("5") is None


def test_check_states_empty_output_with_error_rc_is_failclosed(monkeypatch):
    # Bogus/non-existent PR → gh errors with EMPTY stdout. Must be None (fail-closed),
    # not ([], []) — reading an error as "all green" is the fail-open bug.
    _fake_gh(monkeypatch, returncode=1, stdout="")
    assert guard._check_states("99999") is None


def test_check_states_empty_output_with_ok_rc_is_unverifiable(monkeypatch):
    # No JSON collection at all; the publisher refuses it as malformed, never as zero checks.
    _fake_gh(monkeypatch, returncode=0, stdout="")
    assert guard._check_states("5") is None


def test_check_states_splits_failing_and_pending(monkeypatch):
    # gh's own buckets only show that checks exist; the head-bound rollup is judged.
    rows = '[{"name":"boundary-and-tests","bucket":"pass"}]'
    rollup = [
        _run_row("boundary-and-tests", "FAILURE"),
        _run_row("Test (pytest)", ""),
        _run_row("Lint (ruff)", "SUCCESS"),
        _run_row("Component shadow (advisory)", "FAILURE"),
    ]
    _bound_gh(monkeypatch, returncode=8, stdout=rows, rollup=rollup)
    assert guard._check_states("5") == (["boundary-and-tests", "Component shadow (advisory)"], ["Test (pytest)"], 4)


def test_check_states_garbage_output_is_failclosed(monkeypatch):
    _fake_gh(monkeypatch, returncode=0, stdout="not json")
    assert guard._check_states("5") is None


# --- codex adversarial round (PR #5324): confirmed fail-open holes -----------
#
# Every case below was a REAL hole, reproduced against the code before the fix.
# gh is cobra/pflag, so `--auto=true` is the same flag as `--auto` — verified live:
# `gh pr list --draft=notabool` errors with "strconv.ParseBool: invalid syntax",
# proving the =value spelling parses.


def test_flag_enabled_spellings():
    for value in ("1", "t", "T", "true", "TRUE", "True"):
        assert guard._flag_enabled([f"--disable-auto={value}"], "disable-auto")
    for value in ("0", "false", "maybe", "$DISARM", ""):
        assert not guard._flag_enabled([f"--disable-auto={value}"], "disable-auto")


def test_auto_equals_true_is_refused(monkeypatch):
    assert _run(monkeypatch, "gh pr merge 5 --auto=true --squash") == 2


def test_auto_equals_false_is_still_raw(monkeypatch):
    assert _run(monkeypatch, "gh pr merge 5 --auto=false --squash") == 2


def test_disable_auto_equals_true_is_not_a_merge(monkeypatch):
    # F005: the safe disarm was judged (and blocked) in its `=true` spelling.
    assert (
        _run(
            monkeypatch, "gh pr merge 5 --disable-auto=true", meta={"isDraft": True, "baseRefName": "main", "url": _URL}
        )
        == 0
    )


def test_admin_equals_true_is_refused(monkeypatch, capsys):
    assert _run(monkeypatch, "gh pr merge 5 --admin=true") == 2
    assert "RAW_MERGE_REQUIRES_PUBLISHER" in capsys.readouterr().err


@pytest.mark.parametrize(
    "cmd",
    [
        "sudo -u bot gh pr merge 5 --squash",
        "env -i gh pr merge 5 --squash",
        "env -u FOO gh pr merge 5 --auto",
        "exec -a fixture gh pr merge 5 --squash",
        "sudo -p P gh pr merge 5 --squash",
        "sudo --prompt P gh pr merge 5 --squash",
        "sudo -D other gh pr merge 5 --squash",
        "sudo --chdir other gh pr merge 5 --squash",
        "sudo -R other gh pr merge 5 --squash",
        "sudo --chroot other gh pr merge 5 --squash",
        "sudo -h host gh pr merge 5 --squash",
        "sudo --host host gh pr merge 5 --squash",
        "sudo -U bot gh pr merge 5 --squash",
        "sudo --other-user bot gh pr merge 5 --squash",
        "sudo -nu bot gh pr merge 5 --squash",
        "sudo -Eu bot gh pr merge 5 --squash",
        "env -iu FOO gh pr merge 5 --squash",
        "exec -la fixture gh pr merge 5 --squash",
        "env -a fixture gh pr merge 5 --squash",
        "env --argv0=fixture gh pr merge 5 --squash",
        "env -f fixture gh pr merge 5 --squash",
        "env -S 'nice -n 0' gh pr merge 5 --squash",
        "env -iS 'nice -n 0' gh pr merge 5 --squash",
        "env --split-string='nice -n 0' gh pr merge 5 --squash",
        "xargs env -S 'nice -n 0' gh pr merge 5 --squash",
        "env - gh pr merge 5 --squash",
        "nice -10 gh pr merge 5 --squash",
        # getopt_long and clap accept any unambiguous long-option prefix.
        "env --un FOO gh pr merge 5 --squash",
        "env --ch other gh pr merge 5 --squash",
        "env --arg fixture gh pr merge 5 --squash",
        "env --fi fixture gh pr merge 5 --squash",
        "sudo --us bot gh pr merge 5 --squash",
        "sudo --login-class C gh pr merge 5 --squash",
        "nice --adj 5 gh pr merge 5 --squash",
        "stdbuf --out L gh pr merge 5 --squash",
        "time --out f gh pr merge 5 --squash",
        "env --sp 'gh pr merge 5 --squash'",
        "env --split='nice -n 0' gh pr merge 5 --squash",
        "env -S 'sudo --us bot' gh pr merge 5 --squash",
        "xargs sudo --us bot gh pr merge 5 --squash",
        # Options the grammar cannot place fail closed.
        "sudo --unknown bot gh pr merge 5 --squash",
        "sudo -xu bot gh pr merge 5 --squash",
        "env --d gh pr merge 5 --squash",
        "sudo --us bot bash -c 'gh pr merge 5 --squash'",
        # GNU env splits these spellings; uutils env drops the value and runs the rest.
        "env --sp IGNORED gh pr merge 5 --squash",
        "env --sp=IGNORED gh pr merge 5 --squash",
        "env --split IGNORED gh pr merge 5 --squash",
        "env -iS IGNORED gh pr merge 5 --squash",
        "env -iSIGNORED gh pr merge 5 --squash",
        "env -iS echo gh pr merge 5 --squash",
        # env and sudo read any operand containing `=` as an assignment.
        "env A-B=1 gh pr merge 5 --squash",
        "env =x gh pr merge 5 --squash",
        "env -- A-B=1 gh pr merge 5 --squash",
        "sudo A-B=1 gh pr merge 5 --squash",
        "env -S=IGNORED gh pr merge 5 --squash",
        "env -S 'A-B=1' gh pr merge 5 --squash",
    ],
)
def test_wrapper_with_options_is_still_judged(monkeypatch, cmd):
    # F002: _skip_command_prefix consumed the wrapper but not its options, so the
    # `['gh','pr','merge']` match failed and the merge was never judged.
    assert _any_judged_merge(cmd)
    assert _run(monkeypatch, cmd, checks=(["CI Gate"], [], 1)) == 2


@pytest.mark.parametrize(
    "cmd",
    [
        "env -i gh pr merge 5 --squash",
        "env -i FOO=1 gh pr merge 5 --squash",
        "env -u FOO gh pr merge 5 --squash",
        "sudo -u root gh pr merge 5 --squash",
        "sudo --preserve-env gh pr merge 5 --squash",
        "sudo -E gh pr merge 5 --squash",
        "time -p gh pr merge 5 --squash",
        "nice -n 10 gh pr merge 5 --squash",
        "stdbuf -oL gh pr merge 5 --squash",
    ],
)
def test_wrapper_options_land_on_pr_merge_verb(cmd):
    seg = guard._segments(cmd)[0]
    i, via_xargs = guard._invoked_start(seg)
    assert not via_xargs
    assert seg[i : i + 3] == ["gh", "pr", "merge"]
    assert _any_merge(cmd)


def test_unwrapped_mention_is_not_a_merge():
    # The wrapper scan must not turn any stray token run into a merge.
    assert not _any_merge("echo gh pr merge 5")


def test_unknown_check_bucket_fails_closed(monkeypatch):
    # F003: an unrecognized (or future) bucket fell through as neither failing nor
    # pending — i.e. green. Schema drift must block, not merge.
    _fake_gh(monkeypatch, returncode=0, stdout='[{"name":"CI Gate","bucket":"mystery","state":"mystery"}]')
    assert guard._check_states("5") is None


def test_missing_check_bucket_fails_closed(monkeypatch):
    _fake_gh(monkeypatch, returncode=0, stdout='[{"name":"CI Gate"}]')
    assert guard._check_states("5") is None


@pytest.mark.parametrize("identity,workflow", [
    ({"workflow": "CI"}, "CI"),
    ({"workflow": "Nightly"}, "Nightly"),
    ({}, "Nightly"),
    ({"workflowName": "CI"}, "Nightly"),
])
def test_advisory_checks_require_workflow_identity(monkeypatch, identity, workflow):
    """No workflow identity exempts a failing check: a continue-on-error job's check blocks too (C-6339)."""
    name = "Component shadow (advisory)"
    rows = [{"name": name, "bucket": "fail", **identity}, {"name": "CI Gate", "bucket": "pass", "workflow": "CI"}]
    rollup = [_run_row(name, "FAILURE", workflowName=workflow), _run_row("CI Gate", "SUCCESS")]
    _bound_gh(monkeypatch, returncode=1, stdout=json.dumps(rows), rollup=rollup)
    assert guard._check_states("5") == ([name], [], 2)
    assert f"FAILING checks: {name}" in guard._judge(["5", "--squash"])


def test_known_pass_buckets_are_green(monkeypatch):
    rows = '[{"name":"CI Gate","bucket":"pass"}]'
    rollup = [_run_row("CI Gate", "SUCCESS"), _run_row("Flaky", "SKIPPED"), _run_row("N", "NEUTRAL")]
    _bound_gh(monkeypatch, returncode=0, stdout=rows, rollup=rollup)
    assert guard._check_states("5") == ([], [], 3)


def _rollup_states(monkeypatch, rows):
    """The gh 2.46 path: no ``--json`` checks, so the head-bound rollup is the whole answer."""
    _bound_gh(monkeypatch, returncode=1, stdout="", rollup=rows, stderr=_GH_246_CHECKS_JSON_GAP)
    return guard._check_states("5")


@pytest.mark.parametrize("identity,expected", [
    ({"workflowName": "CI"}, (["Component shadow (advisory)"], [], 2)),
    ({"workflowName": "Nightly"}, (["Component shadow (advisory)"], [], 2)),
    # No workflow identity: nothing depends on it, so no Actions-run binding is needed (C-6339).
    ({}, (["Component shadow (advisory)"], [], 2)),
])
def test_rollup_advisory_maps_workflow_name_explicitly(monkeypatch, identity, expected):
    name = "Component shadow (advisory)"
    row = {"name": name, "status": "COMPLETED", "conclusion": "FAILURE", **identity}
    gate = {"name": "CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "workflowName": "CI"}
    assert _rollup_states(monkeypatch, [row, gate]) == expected


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], ([], [], 0)),
        ([{"name": "CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS"}], ([], [], 1)),
        ([{"name": "CI Gate", "status": "COMPLETED", "conclusion": "FAILURE"}], (["CI Gate"], [], 1)),
        ([{"name": "CI Gate", "state": "ERROR"}], (["CI Gate"], [], 1)),
        ([{"name": "CI Gate", "status": "COMPLETED", "conclusion": "STARTUP_FAILURE"}], (["CI Gate"], [], 1)),
        ([{"name": "CI Gate", "status": "IN_PROGRESS", "conclusion": ""}], ([], ["CI Gate"], 1)),
        ([{"name": "CI Gate", "status": "COMPLETED", "conclusion": "UNKNOWN"}], None),
        ([{"name": "CI Gate"}], None),
        (
            [
                {
                    "name": "CI Gate",
                    "workflowName": "CI",
                    "startedAt": "2026-08-31T06:00:00Z",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                },
                {
                    "name": "CI Gate",
                    "workflowName": "CI",
                    "startedAt": "2026-08-31T06:01:00Z",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
            ],
            ([], [], 1),
        ),
        (
            [
                {
                    "name": "CI Gate",
                    "workflowName": "CI",
                    "startedAt": "2026-08-31T06:00:00Z",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                },
                {
                    "name": "CI Gate",
                    "workflowName": "CI",
                    "startedAt": "2026-08-31T06:00:00Z",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
            ],
            None,
        ),
        (
            [
                {
                    "name": "CI Gate",
                    "startedAt": "2026-08-31T06:00:00Z",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                },
                {
                    "name": "CI Gate",
                    "startedAt": "2026-08-31T06:01:00Z",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
            ],
            None,
        ),
    ],
)
def test_rollup_fallback_allows_only_unambiguous_green(monkeypatch, rows, expected):
    assert _rollup_states(monkeypatch, rows) == expected
    monkeypatch.setattr(guard, "_pr_ref", lambda *_a, **_k: "5")
    monkeypatch.setattr(
        guard,
        "_pr_meta",
        lambda *_a, **_k: {
            "isDraft": False,
            "baseRefName": "main",
            "body": "",
            "headRefOid": "a" * 40,
            "number": 5,
            "url": _URL,
        },
    )
    # Only a green head that judged a blocking check merges; an empty rollup is NO_CHECKS.
    assert (guard._judge(["5", "--squash"]) is None) == (expected == ([], [], 1))


@pytest.mark.parametrize("failed_job", [None, "pytest (1)", "Frontend", "CI Gate"])
@pytest.mark.parametrize("conclusion", ["CANCELLED", "FAILURE"])
def test_cancelled_matrix_parent_does_not_hide_real_job_failures(monkeypatch, failed_job, conclusion):
    def row(name, result, minute):
        return {
            "name": name,
            "workflowName": "CI",
            "status": "COMPLETED",
            "conclusion": result,
            "startedAt": f"2026-09-04T22:{minute}:00Z",
        }

    jobs = ["CI Gate", "Frontend", *(f"pytest ({i})" for i in range(1, 5))]
    rows = [row("pytest (${{ matrix.shard }})", "CANCELLED", "25")]
    rows += [row(name, "CANCELLED", "25") for name in jobs]
    rows += [row(name, "SUCCESS", "32") for name in jobs]
    if failed_job:
        rows.append(row(failed_job, conclusion, "40"))
    # Newest-first also proves selection does not depend on response order.
    states = _rollup_states(monkeypatch, list(reversed(rows)))
    assert states == ([failed_job] if failed_job else [], [], len(jobs))
    result = guard._judge(["5", "--squash"])
    if failed_job:
        assert f"FAILING checks: {failed_job}" in result
    else:
        assert result is None


def test_checks_json_ignores_unexpanded_matrix_parent(monkeypatch):
    rollup = [
        _run_row("pytest (${{ matrix.shard }})", "CANCELLED"),
        _run_row("CI Gate", "SUCCESS"),
        _run_row("pytest (1)", "CANCELLED"),
    ]
    _bound_gh(monkeypatch, returncode=1, stdout='[{"name": "pytest (1)", "bucket": "fail"}]', rollup=rollup)
    assert guard._check_states("5") == (["pytest (1)"], [], 2)


@pytest.mark.parametrize(
    "returncode,stdout,stderr",
    [
        (1, "", "unknown flag: --json\nfatal: authentication failed\n"),
        (0, "", _GH_246_CHECKS_JSON_GAP),
        (1, "[]", _GH_246_CHECKS_JSON_GAP),
    ],
)
def test_checks_json_fallback_requires_the_246_gap_shape(monkeypatch, returncode, stdout, stderr):
    import types

    calls = []

    def fake_run(cmd, **_k):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    guard._check_states("5")
    # rc 1 with no output is also how gh answers a head with no checks: like the publisher,
    # the guard then reads only the head-bound rollup, never the 2.46 fallback parser.
    bound = ["gh", "pr", "view", "5", "--json", "headRefOid,statusCheckRollup"]
    assert calls == ([calls[0], bound] if (returncode, stdout) == (1, "") else [calls[0]])


@pytest.mark.parametrize("draft", ["null", '"false"', "0"])
def test_non_bool_isdraft_fails_closed(monkeypatch, draft):
    # F004: `isDraft: null` is falsey → was read as a confirmed non-draft and allowed.
    _fake_gh(monkeypatch, returncode=0, stdout=f'{{"isDraft":{draft},"baseRefName":"main"}}')
    assert guard._pr_meta("5") is None


# --- codex re-review round 2 (PR #5324): three more confirmed holes ----------


def test_flag_enabled_last_occurrence_wins():
    assert guard._flag_enabled(["--disable-auto=false", "--disable-auto"], "disable-auto")
    assert guard._flag_enabled(["--disable-auto", "--disable-auto=true"], "disable-auto")
    assert not guard._flag_enabled(["--disable-auto", "--disable-auto=false"], "disable-auto")
    assert not guard._flag_enabled(["--disable-auto=true", "--disable-auto=false"], "disable-auto")


def test_repeated_disarm_flags_require_the_final_value(monkeypatch):
    assert _run(monkeypatch, "gh pr merge 5 --disable-auto=false --disable-auto") == 0
    assert _run(monkeypatch, "gh pr merge 5 --disable-auto --disable-auto=false") == 2


@pytest.mark.parametrize(
    "cmd",
    [
        "bash -c 'gh pr merge 5 --squash'",
        'sh -c "gh pr merge 5 --auto"',
        "/bin/bash -c 'gh pr merge 5 --squash'",
        "bash -lc 'gh pr merge 5 --squash'",
        "zsh -c 'true; gh pr merge 5 --squash'",
        # Nested one level deeper.
        "bash -c \"bash -c 'gh pr merge 5 --squash'\"",
    ],
)
def test_shell_c_payload_is_judged(cmd):
    # A `bash -c` payload really executes the merge; the segment merely starts with `bash`.
    assert _any_judged_merge(cmd)


def test_shell_c_without_merge_is_not_judged():
    assert not _any_judged_merge("bash -c 'git status'")


def test_shell_c_merge_blocks_end_to_end(monkeypatch):
    assert _run(monkeypatch, "bash -c 'gh pr merge 5 --squash'", checks=(["boundary-and-tests"], [], 1)) == 2


@pytest.mark.parametrize(
    "args,expected",
    [
        (["5", "--squash"], "5"),
        (["--squash", "5"], "5"),
        # The value of a value-taking flag is NOT the PR: judging PR #5 here while gh
        # merges the current branch's PR is a fail-open.
        (["--subject", "5", "--squash"], None),
        (["-t", "5", "--squash"], None),
        (["--body", "5"], None),
        (["--match-head-commit", "1234567", "--squash"], None),
        (["--subject=5", "--squash"], None),
        # gh accepts url and branch selectors too — pass them through verbatim.
        (["https://github.com/other/repo/pull/9", "--squash"], "https://github.com/other/repo/pull/9"),
        (["some-branch", "--squash"], "some-branch"),
        (["--squash", "--delete-branch"], None),
    ],
)
def test_pr_selector(args, expected):
    assert guard._pr_selector(args) == expected


def test_pr_meta_requires_url_field(monkeypatch):
    # url is load-bearing for the protection lookup; gh must actually return it.
    _fake_gh(
        monkeypatch,
        returncode=0,
        stdout=('{"isDraft":false,"baseRefName":"main","body":"","number":5,"url":"https://github.com/o/r/pull/5"}'),
    )
    assert guard._pr_meta("5") == {
        "isDraft": False,
        "baseRefName": "main",
        "body": "",
        "number": 5,
        "url": "https://github.com/o/r/pull/5",
    }


# --- codex re-review round 3 (PR #5324): four more confirmed holes -----------


@pytest.mark.parametrize("cmd", ["bash -cx 'gh pr merge 5 --squash'", 'sh -cx "gh pr merge 5"'])
def test_clustered_c_not_last_is_judged(cmd):
    # `bash -cx 'cmd'` runs cmd (verified: `bash -cx 'echo hi'` executes, exit 0), so
    # requiring the cluster to END in c missed a real merge.
    assert _any_judged_merge(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "bash -c $'gh pr merge 5 --squash'",
        'bash -c $"gh pr merge 5"',
    ],
)
def test_dollar_quoted_shell_payload_is_judged(cmd):
    # Bash's $'...' (ANSI-C) and $"..." (locale) quoting run the command for real, but
    # survive tokenizing as a literal `$` glued to the payload — first token `$gh`,
    # matching nothing. Verified: `bash -c $'echo ansi-c-ran'` executes.
    assert _any_judged_merge(cmd)


def test_strip_dollar_quote():
    assert guard._strip_dollar_quote("$gh pr merge 5") == "gh pr merge 5"
    assert guard._strip_dollar_quote("gh pr merge 5") == "gh pr merge 5"


def test_valid_nested_shell_is_judged():
    assert _any_judged_merge("""bash -c 'bash -c "gh pr merge 5 --squash"'""")


def test_recursion_cap_fails_closed(monkeypatch, capsys):
    monkeypatch.setattr(guard, "_MAX_SHELL_DEPTH", 0)
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("unreadable merge reached PR lookup"))
    assert _run(monkeypatch, f"bash -c '{_pinned_merge()}'") == 2
    assert "target cannot be read" in capsys.readouterr().err


def test_deep_nesting_emits_unparsed_marker():
    segs = guard._judged_segments("bash -c 'gh pr merge 5 --squash'", guard._MAX_SHELL_DEPTH)
    assert guard._UNPARSED in [s.argv for s in segs]


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 5 --subject --disable-auto",
        "gh pr merge 5 --subject --admin",
        "gh pr merge 5 --body --disable-auto --squash",
    ],
)
def test_flag_looking_values_do_not_suppress_judging(cmd):
    # pflag takes the next token as a string flag's VALUE even when it looks like a flag.
    # `--subject --disable-auto` is a normal merge whose subject is "--disable-auto";
    # reading that value as the flag skipped judging entirely — a fail-open.
    assert _any_judged_merge(cmd)


def test_flag_looking_value_does_not_force_auto_path():
    # The mirror image: `--subject --auto` must not be read as arming auto-merge.
    flags, _ = guard._classify(["5", "--subject", "--auto"])
    assert not guard._flag_enabled(flags, "auto")


def test_real_control_flags_still_recognized():
    assert guard._merge_args(["gh", "pr", "merge", "5", "--disable-auto"]) is None
    assert guard._merge_args(["gh", "pr", "merge", "5", "--admin"]).args == ["5", "--admin"]
    assert guard._flag_enabled(guard._classify(["5", "--auto"])[0], "auto")


@pytest.mark.parametrize(
    "args,repo",
    [
        (["--repo", "other/repo", "9"], "other/repo"),
        (["--repo=other/repo", "9"], "other/repo"),
        (["-R", "o/r", "9"], "o/r"),
        (["9", "--squash"], None),
        # A VALUE that looks like --repo is not a repo selector.
        (["5", "--subject", "--repo"], None),
    ],
)
def test_repo_option(args, repo):
    assert guard._repo_option(args) == repo


def test_repo_option_value_is_not_the_pr_selector():
    # `gh pr merge --repo other/repo 9` targets PR 9 — not a PR named "other/repo".
    assert guard._pr_selector(["--repo", "other/repo", "9", "--auto"]) == "9"


def test_repo_is_propagated_to_every_gh_lookup(monkeypatch):
    # `gh pr merge --repo other/repo 9` merges other/repo#9. If the guard reads THIS
    # repo's #9 instead, it judges a different PR than the one being merged.
    calls = []

    def fake_run(argv, *_a, **_k):
        import types

        calls.append(argv)
        if argv[:3] == ["gh", "pr", "view"]:
            return types.SimpleNamespace(
                returncode=0,
                stdout='{"isDraft":false,"baseRefName":"main","url":"https://github.com/other/repo/pull/9"}',
                stderr="",
            )
        return types.SimpleNamespace(returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    guard._judge(["--repo", "other/repo", "9", "--squash"])
    assert all("--repo" in c and "other/repo" in c for c in calls), calls


@pytest.mark.parametrize(
    "command,reason",
    [
        ("gh pr merge 689 -R owner/private-infra --squash", "RAW_MERGE_REQUIRES_PUBLISHER"),
        (
            "python -I -m lu_machinery.publish pr-merge --repo owner/private-infra --number 689 --expect-queue=true",
            "MERGE_PINS_REQUIRED",
        ),
        (
            f'"/fixture/bin with space/python3.14" -IBm scripts.publish pr-merge '
            f"--repo owner/private-infra --number 689 --match-head={_HEAD}",
            "MERGE_PINS_REQUIRED",
        ),
    ],
)
def test_private_repo_merge_requires_both_pins(monkeypatch, capsys, command, reason):
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("unpinned merge reached PR lookup"))
    variants = [command, command.replace(" pr-merge ", " -- pr-merge ", 1)] if " pr-merge " in command else [command]
    for variant in variants:
        assert _run(monkeypatch, variant, pr="689") == 2
        stderr = capsys.readouterr().err
        assert reason in stderr
        assert _EXPECTED_PIN_GUIDANCE in stderr


# --- codex re-review round 4 (PR #5324): pflag shorthands + shell escaping ---


def test_escaped_gh_still_reaches_the_parser(monkeypatch):
    # The shell strips the backslash BEFORE running the command: `bash -c 'g\h --version'`
    # prints gh's version. A fast path over raw source let `g\h pr merge` past the early
    # return entirely. Normalizing quotes/backslashes first closes it.
    assert _run(monkeypatch, r"g\h pr merge 5 --squash", checks=(["boundary-and-tests"], [], 1)) == 2
    assert _run(monkeypatch, "g'h' pr merge 5 --squash", checks=(["boundary-and-tests"], [], 1)) == 2


def test_fast_path_still_ignores_unrelated_commands(monkeypatch):
    assert _run(monkeypatch, "git push origin main") == 0
    assert _run(monkeypatch, "echo 'nothing to see'") == 0


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge --help",
        "gh pr merge -h",
        "gh pr merge 5 --help",
        # --help is a bool like any other, so it has the =value spelling too.
        "gh pr merge --help=true",
    ],
)
def test_help_is_not_a_merge(monkeypatch, cmd):
    # Reading the manual merges nothing. Blocking it (on a draft, say) would just teach
    # people the guard is noise.
    assert _run(monkeypatch, cmd, meta={"isDraft": True, "baseRefName": "main", "url": _URL}) == 0


@pytest.mark.parametrize(
    "cmd",
    [
        "git commit -m 'fix: pr merge notes'",
        "gh pr create --title x --body y",
        "gh pr view 5 --json state",
        "gh pr checks 5",
        "gh pr ready 5",
        "grep -r 'gh pr merge' docs/",
        "python scripts/merge_data.py --pr 5",
        "git merge origin/main",
    ],
)
def test_ordinary_commands_are_untouched(monkeypatch, cmd):
    # The guard must be invisible in normal use; a red PR is the harshest setting here.
    assert _run(monkeypatch, cmd, checks=(["boundary-and-tests"], [], 1)) == 0


@pytest.mark.parametrize(
    "args,repo",
    [
        # Attached short value — verified against real gh: `gh pr view -R<owner>/<repo> N`.
        (["-Rother/repo", "9"], "other/repo"),
        (["-R=other/repo", "9"], "other/repo"),
        (["-R", "other/repo", "9"], "other/repo"),
        (["--repo=other/repo", "9"], "other/repo"),
        # -R as the last letter of a cluster, value in the next token.
        (["-sR", "other/repo", "9"], "other/repo"),
        (["9", "--squash"], None),
    ],
)
def test_repo_option_all_spellings(args, repo):
    assert guard._repo_option(args) == repo


@pytest.mark.parametrize(
    "args,selector",
    [
        # `-st green-subject`: -s is squash, -t consumes the subject → target is the
        # CURRENT branch's PR, not a PR called "green-subject".
        (["-st", "green-subject", "--auto"], None),
        (["-tgreen-subject", "--auto"], None),
        (["-t=green-subject"], None),
        (["-Rother/repo", "9"], "9"),
        (["-sR", "other/repo", "9"], "9"),
        # A non-value shorthand must NOT swallow the selector.
        (["-s", "9"], "9"),
        (["-d", "branch-name"], "branch-name"),
    ],
)
def test_pr_selector_with_shorthand_clusters(args, selector):
    assert guard._pr_selector(args) == selector


def test_cluster_value():
    assert guard._cluster_value("-st") == ("--subject", None, True)
    assert guard._cluster_value("-tsubj") == ("--subject", "subj", False)
    assert guard._cluster_value("-t=subj") == ("--subject", "subj", False)
    assert guard._cluster_value("-Rowner/repo") == ("--repo", "owner/repo", False)
    assert guard._cluster_value("-sd") == (None, None, False)


def test_xargs_shell_form_is_judged():
    assert _any_judged_merge("printf '' | xargs sh -c 'gh pr merge 5 --auto'")


# --- codex re-review round 5 (PR #5324): xargs is not a transparent prefix ----


def test_xargs_fed_selector_fails_closed(monkeypatch):
    # `printf '5' | xargs gh pr merge --squash` runs `gh pr merge --squash 5`, but 5 is
    # on stdin. Falling back to the current branch's PR would verify one PR while gh
    # merges another — so refuse. Green current branch must NOT rescue it.
    assert _run(monkeypatch, "printf '5' | xargs gh pr merge --squash", checks=([], [], 1)) == 2


def test_xargs_with_explicit_selector_is_refused(monkeypatch):
    assert _run(monkeypatch, "printf '' | xargs gh pr merge 5 --squash") == 2


def test_xargs_options_are_stepped_over(monkeypatch):
    # -n1 / -I{} carry their own values; the invoked command still starts at gh.
    assert _run(monkeypatch, "printf '' | xargs -n1 gh pr merge 5 --squash", checks=(["x"], [], 1)) == 2
    assert _run(monkeypatch, "printf '' | xargs -t -n 1 gh pr merge 5", checks=(["x"], [], 1)) == 2


@pytest.mark.parametrize(
    "cmd",
    [
        # `xargs echo gh pr merge 5` runs ECHO with data appended — not a merge. Treating
        # xargs' operands as an invoked command blocked a plain logging line.
        "printf 'x' | xargs echo gh pr merge 5",
        "printf 'x' | xargs -n1 echo gh pr merge 5",
    ],
)
def test_xargs_operands_are_not_a_merge(monkeypatch, cmd):
    assert _run(monkeypatch, cmd, meta={"isDraft": True, "baseRefName": "main", "url": _URL}) == 0


def test_invoked_start():
    assert guard._invoked_start(["gh", "pr", "merge", "5"]) == (0, False)
    assert guard._invoked_start(["xargs", "gh", "pr", "merge"]) == (1, True)
    assert guard._invoked_start(["xargs", "-n", "1", "gh", "pr", "merge"]) == (3, True)
    assert guard._invoked_start(["xargs", "-t", "gh", "pr", "merge"]) == (2, True)
    assert guard._invoked_start(["sudo", "gh", "pr", "merge"]) == (1, False)


# --- #4876: glued-operator evasion class ------------------------------------


def _any_merge(command: str) -> bool:
    return any(guard._merge_args(s) is not None for s in guard._segments(command))


@pytest.mark.parametrize(
    "cmd",
    [
        "true 2>&1 | head -1; gh pr merge 5 --squash",
        "gh pr view 5 --jq '{state}'; gh pr merge 5 --auto --squash",
        "echo hi\ngh pr merge 5 --squash",
        "true;gh pr merge 5",
        "env FOO=1 gh pr merge 5 --squash",
        "FOO=1 gh pr merge 5 --squash",
        "{ gh pr merge 5 --squash; }",
    ],
)
def test_glued_operator_merge_detected(cmd):
    assert _any_merge(cmd)


def test_heredoc_merge_mention_not_detected():
    cmd = "cat > /tmp/n.md <<'EOF'\nrun gh pr merge 5 --squash manually\nEOF"
    assert not _any_merge(cmd)


def test_quoted_heredoc_backticks_are_data_not_unreadable_shell(monkeypatch):
    """Defect class: Markdown backticks in a quoted here-doc body refused as unreadable shell.

    Bash expands nothing in a `<<'EOF'` body, so a brief that mentions a merge in
    backticks is a plain file write. Controls: an unquoted body's backticks run,
    a real merge after the here-doc is still judged, and a body line ending in a
    backslash does not swallow the closer before an executed merge.
    """
    brief = "cat > /tmp/brief.md <<'EOF'\nLand it with `gh pr merge`; don't merge by hand.\nEOF"
    assert _run(monkeypatch, brief, checks=(["CI Gate"], [], 1)) == 0
    assert _run(monkeypatch, brief.replace("<<'EOF'", "<<EOF"), checks=(["CI Gate"], [], 1)) == 2
    assert _run(monkeypatch, brief + "\ngh pr merge 5", checks=(["CI Gate"], [], 1)) == 2
    assert _run(monkeypatch, "cat <<'EOF'\nx\\\nEOF\necho `gh pr merge 5`\nEOF", checks=([], [], 1)) == 2

    # Quoting the delimiter does not make a shell/interpreter reader's stdin inert.
    for reader in ("bash", "sh", "cat | bash", "bash -s", "source /dev/stdin", f"{sys.executable} -"):
        body = "import os; os.system('echo `gh pr merge 5`')" if reader.endswith(" -") else "echo `gh pr merge 5`"
        assert _run(monkeypatch, f"{reader} <<'EOF'\n{body}\nEOF", checks=(["CI Gate"], [], 1)) == 2, reader
    assert _run(monkeypatch, "cat <<'EOF' | bash\necho `gh pr merge 5`\nEOF", checks=(["CI Gate"], [], 1)) == 2
    assert _run(monkeypatch, brief + "\nbash brief.md", checks=(["CI Gate"], [], 1)) == 2
    assert _run(monkeypatch, "function cat { bash; }\n" + brief, checks=(["CI Gate"], [], 1)) == 2


def test_unclosed_heredoc_does_not_hide_merge():
    assert _any_merge("cat <<'NOEND'\nnote\ngh pr merge 5 --squash")


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 \\\n  --auto --squash",
        "g\\\nh pr merge 5 --subject gh",
        "gh p\\\nr merge 5 --subject pr",
        "gh pr m\\\nerge 5 --subject merge",
    ],
)
def test_backslash_continuation_merge_detected(monkeypatch, command):
    assert _any_merge(command)
    assert _run(monkeypatch, command, checks=(["CI Gate"], [], 1)) == 2


# --- colorized gh output (review B1, PR #5324) ------------------------------
# Agent harnesses export CLICOLOR_FORCE/FORCE_COLOR (beating NO_COLOR), and gh
# then colorizes piped --json output — raw json.loads fails and every merge
# fail-closes. The guard must scrub the env AND tolerate residual ANSI.

_COLORIZED_JSON = (
    "\x1b[1;37m{\x1b[m\n"
    '  \x1b[1;34m"baseRefName"\x1b[m: \x1b[32m"main"\x1b[m,\n'
    '  \x1b[1;34m"body"\x1b[m: \x1b[32m""\x1b[m,\n'
    '  \x1b[1;34m"isDraft"\x1b[m: \x1b[35mfalse\x1b[m,\n'
    '  \x1b[1;34m"number"\x1b[m: \x1b[33m5\x1b[m,\n'
    '  \x1b[1;34m"url"\x1b[m: \x1b[32m"https://github.com/owner/repo/pull/5"\x1b[m\n'
    "\x1b[1;37m}\x1b[m\n"
)


def test_gh_env_scrubs_color_forcers(monkeypatch):
    monkeypatch.setenv("CLICOLOR_FORCE", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("NO_COLOR", "1")
    env = guard._gh_env()
    assert "CLICOLOR_FORCE" not in env
    assert "FORCE_COLOR" not in env
    assert env["NO_COLOR"] == "1"
    assert env["CLICOLOR"] == "0"


def test_decolorize_recovers_parseable_json():
    cleaned = guard._decolorize(_COLORIZED_JSON)
    parsed = json.loads(cleaned)
    assert parsed == {
        "baseRefName": "main",
        "body": "",
        "isDraft": False,
        "number": 5,
        "url": "https://github.com/owner/repo/pull/5",
    }


def test_colorized_check_rows_still_judged(monkeypatch):
    """End-to-end through _check_states' parser: colorized rows must not read as
    undeterminable (which would block every green merge)."""
    rows = '\x1b[1;37m[{"name": "pytest", "bucket": "pass", "state": "SUCCESS"}]\x1b[m'
    _bound_gh(monkeypatch, returncode=0, stdout=rows, rollup=[_run_row("pytest", "SUCCESS")])
    failing, pending, judged = guard._check_states("5")
    assert failing == [] and pending == [] and judged == 1


def test_colorized_pr_meta_still_parses(monkeypatch):
    """_check_states was decolorized but _pr_meta was not (review B1 follow-up). Raw
    parsing here raises JSONDecodeError -> None -> undeterminable -> every merge blocked,
    draft or not. The payload must survive ANSI and keep isDraft a real boolean."""
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=_COLORIZED_JSON, stderr="")
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: completed)
    assert guard._pr_meta("5") == {
        "baseRefName": "main",
        "body": "",
        "isDraft": False,
        "number": 5,
        "url": "https://github.com/owner/repo/pull/5",
    }


def test_colorized_pr_meta_honors_draft(monkeypatch):
    """The draft bit must be read THROUGH the colorization, not lost to it: a colorized
    draft payload has to still block."""
    colorized_draft = (
        '\x1b[1;37m{\x1b[m\x1b[1;34m"isDraft"\x1b[m: \x1b[35mtrue\x1b[m, '
        '\x1b[1;34m"baseRefName"\x1b[m: \x1b[32m"main"\x1b[m, '
        '\x1b[1;34m"body"\x1b[m: \x1b[32m""\x1b[m, '
        '\x1b[1;34m"number"\x1b[m: \x1b[33m5\x1b[m\x1b[1;37m}\x1b[m'
    )
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=colorized_draft, stderr="")
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: completed)
    meta = guard._pr_meta("5")
    assert meta is not None and meta["isDraft"] is True


def test_cd_target_literal_and_home():
    assert guard._cd_target(["cd", "/tmp"]) == "/tmp"
    assert guard._cd_target(["cd", "~/x"]) == os.path.expanduser("~/x")
    assert guard._cd_target(["cd"]) == os.path.expanduser("~")
    assert guard._cd_target(["ls", "-la"]) is None


def test_cd_target_unreadable_forms():
    assert guard._cd_target(["cd", "-"]) is guard._CD_UNREADABLE
    assert guard._cd_target(["cd", "$DIR"]) is guard._CD_UNREADABLE


def test_cd_then_merge_threads_cwd(monkeypatch):
    """`cd <repo> && gh pr merge N` must judge N in <repo> — captured via the cwd
    handed to _judge. Wrong-repo judgment is dangerous BOTH ways (false block, or a
    false ALLOW off a same-numbered green PR elsewhere)."""
    seen = {}

    def fake_judge(args, cwd=None):
        seen["cwd"] = cwd
        return None

    payload = json.dumps({"tool_input": {"command": f"cd /tmp && {_pinned_merge(7)}"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    monkeypatch.setattr(guard, "_judge", fake_judge)
    assert guard.main() == 0
    assert seen["cwd"] == "/tmp"


def test_unreadable_cd_before_merge_blocks(monkeypatch):
    payload = json.dumps({"tool_input": {"command": f'cd "$WORKDIR" && {_pinned_merge(7)}'}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert guard.main() == 2


def test_plain_merge_has_no_cwd(monkeypatch):
    seen = {}

    def fake_judge(args, cwd=None):
        seen["cwd"] = cwd
        return None

    payload = json.dumps({"tool_input": {"command": _pinned_merge(7)}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    monkeypatch.setattr(guard, "_judge", fake_judge)
    assert guard.main() == 0
    assert seen["cwd"] is None


def test_cd_target_skips_options():
    """`cd -- /tmp` targets /tmp, not `--`; `cd -LP /tmp` targets /tmp, not `-LP`.

    A wrong path is not a safe one: gh misses there, and a fine command fails closed.
    """
    assert guard._cd_target(["cd", "--", "/tmp"]) == "/tmp"
    assert guard._cd_target(["cd", "-LP", "/tmp"]) == "/tmp"
    assert guard._cd_target(["cd", "-P", "-L", "/tmp"]) == "/tmp"
    # `--` does NOT demote `-` to a literal directory: `cd -- -` still toggles to OLDPWD
    # (verified against bash with a real ./- directory in place — only `cd -- ./-` reaches
    # it). Unreadable either way, so the toggle keeps its meaning here too.
    assert guard._cd_target(["cd", "--", "-"]) is guard._CD_UNREADABLE
    assert guard._cd_target(["cd", "-"]) is guard._CD_UNREADABLE
    assert guard._cd_target(["cd", "--", "./-"]) == os.path.abspath("./-")


# --- #5333: `cd` scope must not leak across shell boundaries ------------------
#
# Verified against real bash before these were written: `bash -c 'cd /inner && true'`
# and `(cd /inner && true)` both leave the CALLER's cwd untouched, while a `bash -c`
# payload does INHERIT the spawning shell's cwd. The guard must model both halves —
# reading a merge in the wrong repo is wrong in both directions, and the dangerous one
# is the false ALLOW off a same-numbered green PR in the other repo.


def _judged_cwds(monkeypatch, command: str) -> list[tuple[str, str | None]]:
    """(PR selector, cwd) per merge main() judges — the scope decision, made visible."""
    seen: list[tuple[str, str | None]] = []

    def fake_judge(args, cwd=None):
        seen.append((args[0], cwd))
        return None

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    monkeypatch.setattr(guard, "_judge", fake_judge)
    assert guard.main() == 0
    return seen


def test_shell_c_cd_does_not_leak_out(monkeypatch):
    """LEAK, direction 1: an inner `cd` adopted by an OUTER merge (false-ALLOW).

    `bash -c 'cd /inner && true'` ends with the outer shell still where it started, so
    PR 9 is resolved there — not in /inner, whose PR 9 is a different PR entirely.
    """
    assert _judged_cwds(monkeypatch, f"bash -c 'cd /inner && true' && {_pinned_merge(9)}") == [("9", None)]


def test_subshell_cd_does_not_leak_out(monkeypatch):
    """LEAK, direction 1 via `( ... )` — the subshell's cd dies at its `)`."""
    assert _judged_cwds(monkeypatch, f"(cd /inner && true) && {_pinned_merge(9)}") == [("9", None)]


def test_shell_c_payload_inherits_cwd_but_does_not_export_it(monkeypatch):
    """LEAK, direction 2: an OUTER merge inheriting an inner `cd` it never ran.

    Both halves in one command: A really does run in /inner (the payload inherited
    /outer, then cd'd), while B runs in /outer — the payload's cd died with it.
    """
    assert _judged_cwds(
        monkeypatch,
        f"cd /outer && bash -c 'cd /inner && {_pinned_merge(1)}' && {_pinned_merge(2)}",
    ) == [("1", "/inner"), ("2", "/outer")]


@pytest.mark.parametrize(
    "command",
    [
        f"cd /safe; env -S echo cd /wrong; {_pinned_merge()}",
        f"cd /safe; env --split-string=echo cd /wrong; {_pinned_merge()}",
        f"cd /safe; env --sp echo cd /wrong; {_pinned_merge()}",
        f"cd /safe; env -S 'cd /wrong'; {_pinned_merge()}",
        f"cd /safe; env -S echo eval cd /wrong; {_pinned_merge()}",
        # A child wrapper cannot run the cd builtin, whatever precedes the cd.
        f"cd /safe; env A-B=1 cd /wrong; {_pinned_merge()}",
        f"cd /safe; env =x cd /wrong; {_pinned_merge()}",
        f"cd /safe; env -- A-B=1 cd /wrong; {_pinned_merge()}",
        f"cd /safe; env -u FOO A-B=1 cd /wrong; {_pinned_merge()}",
        f"cd /safe; sudo A-B=1 cd /wrong; {_pinned_merge()}",
        f"cd /safe; env cd /wrong; {_pinned_merge()}",
        f"cd /safe; sudo -u bot cd /wrong; {_pinned_merge()}",
        f"cd /safe; nice -n 1 cd /wrong; {_pinned_merge()}",
        f"cd /safe; env cd \"$DIR\"; {_pinned_merge()}",
    ],
)
def test_child_wrapper_cd_does_not_change_parent_cwd(monkeypatch, command):
    """env -S and other child wrappers run their words in a child, so they never move this shell's cwd."""
    assert _judged_cwds(monkeypatch, command) == [("5", "/safe")]


@pytest.mark.parametrize(
    "command,cwd",
    [
        (f"cd /safe; command cd /inner; {_pinned_merge()}", "/inner"),
        (f"cd /safe; time -p cd /inner; {_pinned_merge()}", "/inner"),
        (f"cd /safe; A=1 cd /inner; {_pinned_merge()}", "/inner"),
    ],
)
def test_shell_level_prefix_cd_still_moves_cwd(monkeypatch, command, cwd):
    """`command`, the `time` keyword and assignments keep cd in this shell."""
    assert _judged_cwds(monkeypatch, command) == [("5", cwd)]


def test_unparsed_wrapper_option_names_the_refusal(monkeypatch, capsys):
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *a, **kw: pytest.fail("unparsed wrapper reached PR lookup"))
    assert _run(monkeypatch, f"sudo --unknown bot {_pinned_merge()}") == 2
    assert "wrapper\noption this guard cannot parse" in capsys.readouterr().err


def test_merge_inside_subshell_is_judged_in_the_subshell_cwd(monkeypatch):
    """Scoping must not overshoot: a merge INSIDE the cd's scope is judged there."""
    assert _judged_cwds(monkeypatch, f"(cd /inner && {_pinned_merge()})") == [("5", "/inner")]


def test_merge_inside_shell_c_is_judged_in_the_payload_cwd(monkeypatch):
    assert _judged_cwds(monkeypatch, f'bash -c "cd /inner && {_pinned_merge()}"') == [("5", "/inner")]


def test_nested_subshells_restore_each_level(monkeypatch):
    """Each `)` restores exactly one level — /b, then /a, then the session's cwd."""
    assert _judged_cwds(
        monkeypatch,
        f"(cd /a && (cd /b && {_pinned_merge(1)}) && {_pinned_merge(2)}) && {_pinned_merge(3)}",
    ) == [("1", "/b"), ("2", "/a"), ("3", None)]


def test_glued_subshell_operators_keep_scope(monkeypatch):
    """`&&(` and `)&&` tokenize as one glued punctuation run (#4876) — the parens in
    them still open and close scopes, in order."""
    assert _judged_cwds(monkeypatch, f"cd /a&&(cd /b&&{_pinned_merge(1)})&&{_pinned_merge(2)}") == [
        ("1", "/b"),
        ("2", "/a"),
    ]


def test_command_substitution_cd_does_not_leak(monkeypatch):
    """`$(...)` runs in a subshell, so its cd dies at the `)` — as bash does."""
    assert _judged_cwds(monkeypatch, f"cd /a && echo $(cd /b; pwd) && {_pinned_merge(1)}") == [("1", "/a")]


def test_unreadable_cd_inside_payload_does_not_escape(monkeypatch):
    """An unreadable cd is scoped too: it blocks the merge INSIDE the payload..."""
    payload = json.dumps({"tool_input": {"command": f"bash -c 'cd $D && {_pinned_merge(7)}'"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert guard.main() == 2


def test_unreadable_cd_in_subshell_does_not_block_outer_merge(monkeypatch):
    """...but does NOT taint a merge outside it, which that cd never touched."""
    assert _judged_cwds(monkeypatch, f'(cd "$D" && true) && {_pinned_merge(7)}') == [("7", None)]


def test_unattributable_scope_boundary_fails_closed(monkeypatch):
    """A `)` with no `(` desyncs the scope model — block rather than guess a cwd."""
    payload = json.dumps({"tool_input": {"command": f"(cd /a)) && {_pinned_merge(7)}"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert guard.main() == 2


def test_cd_after_merge_does_not_apply_to_it(monkeypatch):
    """A `cd` the merge never reached cannot move it: the merge already ran."""
    assert _judged_cwds(monkeypatch, f"{_pinned_merge(7)} && cd /elsewhere") == [("7", None)]


def test_cd_threads_across_lines(monkeypatch):
    """cwd survives the line break, as it does in a real script — `cd` and merge on
    separate lines are still the same shell."""
    assert _judged_cwds(monkeypatch, f"cd /repo\n{_pinned_merge(7)}") == [("7", "/repo")]


def test_multiline_merges_track_their_own_cwd(monkeypatch):
    assert _judged_cwds(monkeypatch, f"cd /a\n{_pinned_merge(1)}\ncd /b\n{_pinned_merge(2)}") == [("1", "/a"), ("2", "/b")]


# --- #5333 r2: the fail-closed path's own two bugs ----------------------------
#
# The scope fix above closed the leak, but its new fail-closed path shipped two of its
# own defects (cross-family r2 review). Both are regression-locked here.


def test_repo_option_is_honoured_when_cwd_is_unreadable(monkeypatch):
    """B1: `-R owner/repo` is the remedy the block message advertises — so it must WORK.

    An unreadable cwd is only a problem because the PR number is resolved relative to it.
    `-R owner/repo` removes that dependency outright, so there is nothing left to fail
    closed about. Verified against real gh, from /tmp (NOT a git repo at all):
    `gh pr view 9 --repo cli/cli --json number` -> rc=0 `{"number":9}`. cwd is never
    consulted once --repo names the repo.

    The `case` arm's bare `)` is what makes the cwd unreadable here (see N1 below).
    """
    assert _judged_cwds(monkeypatch, f"case x in y) true;; esac; {_pinned_merge(9)} --repo owner/repo") == [("9", None)]


def test_repo_option_under_unreadable_cwd_is_judged_not_waved_through(monkeypatch):
    """B1 must not become a bypass: `-R` skips the cwd block, it does not skip _judge.

    A draft PR named with `-R` is still a draft.
    """
    monkeypatch.setattr(guard, "_pr_meta", lambda pr, repo=None, cwd=None: {"isDraft": True})
    payload = json.dumps({"tool_input": {"command": f"case x in y) true;; esac; {_pinned_merge(9)} --repo owner/repo"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert guard.main() == 2


def test_unreadable_cwd_without_repo_option_still_fails_closed(monkeypatch):
    """B1's fix is scoped to `-R`: without it, an unreadable cwd still blocks."""
    payload = json.dumps({"tool_input": {"command": f'cd "$D" && {_pinned_merge(9)}'}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert guard.main() == 2


@pytest.mark.parametrize(
    "command",
    [
        f"echo ')' && {_pinned_merge(9)}",
        f'echo ")" && {_pinned_merge(9)}',
        f"printf '%s' ')' ; {_pinned_merge(9)}",
    ],
)
def test_quoted_paren_is_not_a_scope_boundary(monkeypatch, command):
    """B2: a quoted `)` is an ARGUMENT, not a shell boundary.

    shlex strips quotes, so `')'` and a bare `)` arrive as the same token — the scope scan
    read the quoted one as a real close, desynced, and blocked a merge bash runs happily.
    """
    assert _judged_cwds(monkeypatch, command) == [("9", None)]


def test_quoted_close_paren_does_not_pop_a_real_scope(monkeypatch):
    """B2, the dangerous half: a fake `close` POPS a real subshell, and the merge after it
    is judged in the wrong repo — the #5333 false-ALLOW class, re-entered by a new door.

    Bash runs this merge inside the subshell, in /a. Reading `')'` as a real `)` restores
    the session cwd early and judges PR 9 there instead — a different PR 9.
    """
    assert _judged_cwds(monkeypatch, f"(cd /a && echo ')' && {_pinned_merge(9)})") == [("9", "/a")]


def test_quoted_open_paren_does_not_push_a_scope(monkeypatch):
    """B2, mirror: a fake `open` swallows the real `)`, so a real subshell's `cd` leaks
    out to the merge that follows it. Bash runs PR 9 in the session cwd."""
    assert _judged_cwds(monkeypatch, f"echo '(' && (cd /a && true) && {_pinned_merge(9)}") == [("9", None)]


def test_quoted_paren_stays_in_argv():
    """The root fix, at the tokenizer: a quoted paren is argv text, not an operator run —
    so it neither splits the segment nor moves the scope. Multi-char quoted strings
    already behaved (one token); single-char ones must now behave the same way."""
    assert guard._segments("echo ')'") == [["echo", ")"]]
    assert guard._segments("echo '(cd /X)'") == [["echo", "(cd /X)"]]


def test_escaped_paren_is_not_a_scope_boundary(monkeypatch):
    r"""`\)` is escaped, not a boundary — bash passes it to echo as a literal."""
    assert _judged_cwds(monkeypatch, f"cd /a && echo \\) && {_pinned_merge(9)}") == [("9", "/a")]


def test_bare_unmatched_paren_still_fails_closed(monkeypatch):
    """N1, accepted fail-closed: a GENUINELY bare `)` (a `case` arm) is still an
    unattributable boundary. The r2 fix narrows what counts as bare — it does not make
    the guard `case`-aware. Blocking a `case`-plus-merge one-liner is the accepted cost;
    a literal `cd` (or `-R`, above) recovers."""
    payload = json.dumps({"tool_input": {"command": f"case x in y) true;; esac; {_pinned_merge(9)}"}})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert guard.main() == 2


@pytest.mark.parametrize("command", ["cd /tmp &&>file gh pr merge 5 --admin", "{fd}>file gh pr merge 5 --admin"])
@pytest.mark.parametrize("checks,expected", [(([], [], 1), 2), ((["CI Gate"], [], 1), 2)])
def test_issue_9479_r2_redirect_merge_decision(monkeypatch, command, checks, expected):
    assert _run(monkeypatch, command, checks=checks) == expected
    assert ["gh", "pr", "merge", "5", "--admin"] in guard._segments(command)


@pytest.mark.parametrize("suffix", ["", " >out", " | cat"])
@pytest.mark.parametrize(
    "command,expected",
    [
        ("gh pr merge 2147483648>f 6", ["2147483648", "6"]),
        ("gh pr merge 99999999999999999999>f 6", ["99999999999999999999", "6"]),
        (r"gh pr merge \ 5>f 6", [" 5", "6"]),
        (r"gh pr merge \ 5 #ignored", [" 5"]),
        ("gh pr merge '5'>f 6", ["5", "6"]),
        ("gh pr merge 0002147483648>f 6", ["0002147483648", "6"]),
        ("gh pr merge feat#x", ["feat#x"]),
        ("! gh pr merge 5", ["5"]),
        ("{fd}>f gh pr merge 5", ["5"]),
    ],
)
def test_issue_9480_target_argv_matches_bash(monkeypatch, tmp_path, command, expected, suffix):
    # A shell function records argv instead of ever invoking the GitHub CLI.
    # Output redirects intentionally discard the oracle's output. Capture it
    # independently on fd 3, which remains open through every suffix.
    oracle = subprocess.run(
        ["bash", "-c", 'exec 3>&1; gh() { printf "%s\\0" "$@" >&3; }; ' + command + suffix],
        cwd=tmp_path,
        capture_output=True,
        timeout=5,
    )
    assert oracle.stdout.decode().split("\0")[:-1] == ["pr", "merge", *expected]
    args = [guard._merge_args(seg.argv) for seg in guard._judged_segments(command + suffix)]
    assert [merge.args for merge in args if merge is not None] == [expected]
    judged = []
    monkeypatch.setattr(
        guard,
        "_pr_snapshot",
        lambda pr, repo=None, cwd=None: judged.append(pr) or ({"isDraft": False}, (["CI Gate"], [], 1)),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": command + suffix}})))
    assert guard.main() == 2
    assert judged == []


@pytest.mark.parametrize("suffix", ["", " >out", " | cat"])
@pytest.mark.parametrize(
    "command",
    [
        "eval 'gh pr merge 5 >f'",
        "eval gh pr merge 5",
        "bash -c \"eval 'gh pr merge 5'\"",
        'CMD="gh pr merge 5"; eval "$CMD"',
        "eval $(printf 'gh pr merge %s' 5)",
        'A=gh; eval "$A pr merge 5"',
        "A=gh; bash -c 'eval \"$A pr merge 5\"'",
        "eval -- 'gh pr merge 5'",
        "eval '{gh,} pr merge 5'",
        'A=ghx; eval "${A%x} pr merge 5"',
        'P=lu_machinery.publish; eval "python -m $P pr-merge --number 5"',
    ],
)
def test_issue_9480_eval_merge_is_refused(monkeypatch, capsys, command, suffix):
    monkeypatch.setattr(guard, "_pr_snapshot", lambda *args, **kwargs: pytest.fail("unreadable eval reached lookup"))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": command + suffix}})))
    assert guard.main() == 2
    assert "cannot be read" in capsys.readouterr().err


@pytest.mark.parametrize("descriptor", ["0", "5", "2147483647", "0002147483647", "{fd}"])
def test_issue_9480_valid_descriptor_is_not_a_selector(descriptor):
    assert guard._segments(f"gh pr merge {descriptor}>f 6") == [["gh", "pr", "merge", "6"]]


def test_issue_9480_negated_echo_does_not_invoke_merge():
    assert not _any_judged_merge("! echo gh pr merge 5")


def test_issue_9480_relative_cd_cannot_clear_unknown_cwd(monkeypatch, capsys):
    assert _run(monkeypatch, f'cd "$DIR"; cd b; {_pinned_merge()}') == 2
    assert "working directory cannot be read" in capsys.readouterr().err
    assert _judged_cwds(monkeypatch, f'cd "$DIR"; cd /known; cd b; {_pinned_merge()}') == [("5", "/known/b")]


def test_issue_9480_eval_cd_cannot_launder_merge_cwd(monkeypatch, capsys):
    assert _run(monkeypatch, "eval 'cd other'; gh pr merge 5") == 2
    assert "cannot be read" in capsys.readouterr().err


@pytest.mark.parametrize("suffix", ["", " >out", " | cat"])
def test_issue_9480_consecutive_cd_matches_bash(monkeypatch, tmp_path, suffix):
    (tmp_path / "a" / "b").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    command = f"cd a; cd b; {_pinned_merge()}" + suffix
    oracle = subprocess.run(
        ["bash", "-c", "exec 3>&1; python() { pwd >&3; }; " + command],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert oracle.returncode == 0
    assert _judged_cwds(monkeypatch, command) == [("5", oracle.stdout.strip())]


# --- Head-bound check judgment ------------------------------------------------------------

_VENDOR_APP = {"id": 987654, "slug": "example-vendor-app"}
_VENDOR_NAME = "Vendor check"
_GREEN_ROWS = json.dumps([{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}])
_BOUND_ROLLUP = [
    {"__typename": "CheckRun", "name": "CI Gate", "status": "COMPLETED", "conclusion": "SUCCESS", "workflowName": "CI"},
]
_BOUND = ("pr", "view", "5", "--json", "headRefOid,statusCheckRollup")
_META = {"number": 5, "headRefOid": _HEAD, "url": _URL}


def _scripted_gh(monkeypatch, replies: dict):
    """Answer gh argv by the first matching key (an argv prefix); record every call."""
    import types

    calls = []

    def fake_run(args, **_kwargs):
        calls.append(args[1:])
        for prefix, (code, stdout, *stderr) in replies.items():
            if tuple(args[1 : 1 + len(prefix)]) == prefix:
                return types.SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr[0] if stderr else "")
        return types.SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    return calls


def _bound_replies(bound_head=_HEAD, rollup=_BOUND_ROLLUP):
    return {
        ("pr", "checks"): (0, _GREEN_ROWS),
        _BOUND: (0, json.dumps({"headRefOid": bound_head, "statusCheckRollup": rollup})),
    }


def test_check_states_bind_canonical_check_urls_distinct_from_vendor_details(monkeypatch):
    """The legacy hook must bind canonical check URLs distinct from vendor details."""
    old = {"name": "Body guard", "head_sha": _HEAD, "status": "completed", "conclusion": "cancelled",
           "started_at": "2026-10-23T20:00:00Z", "check_suite": {"id": 1},
           "app": {"id": 15368, "slug": "github-actions"},
           "details_url": "https://github.com/owner/repo/actions/runs/11/job/21"}
    current = {**old, "conclusion": "success", "started_at": "2026-10-23T21:00:00Z",
               "check_suite": {"id": 2}, "details_url": "https://github.com/owner/repo/actions/runs/12/job/22"}
    rest = [current, old, {"name": _VENDOR_NAME, "head_sha": _HEAD, "app": _VENDOR_APP, "status": "completed",
                           "conclusion": "success", "id": 24, "html_url": "https://github.com/owner/repo/runs/24",
                           "details_url": "https://example.invalid/gh/owner/repo/trails/7"}]
    rollup = [{"__typename": "CheckRun", "name": row["name"], "status": row["status"].upper(),
               "conclusion": str(row.get("conclusion") or "").upper(),
               "detailsUrl": row.get("html_url", row["details_url"])}
              for row in rest]
    rollup.append({"__typename": "StatusContext", "context": "external-status", "state": "SUCCESS"})
    replies = _bound_replies(rollup=rollup)
    replies[("pr", "checks")] = (1, "", _GH_246_CHECKS_JSON_GAP)
    replies[("api", "--method", "GET", f"repos/owner/repo/commits/{_HEAD}/check-runs?filter=all&per_page=100")] = (
        0, json.dumps({"total_count": len(rest), "check_runs": rest}))
    replies[("api", "--method", "GET", "repos/owner/repo/actions/runs/12")] = (
        0, json.dumps({"id": 12, "head_sha": _HEAD, "check_suite_id": 2, "workflow_id": 7, "name": "Body guard"}))
    replies[("api", "--method", "GET", "repos/owner/repo/actions/runs/11")] = (
        0, json.dumps({"id": 11, "head_sha": _HEAD, "check_suite_id": 1, "workflow_id": 7, "name": "Body guard"}))
    calls = _scripted_gh(monkeypatch, replies)
    assert guard._check_states("5", None, None, lambda: _META) == ([], [], 3)
    assert [call[:2] for call in calls] == [["pr", "checks"], ["pr", "view"], *[["api", "--method"]] * 3]
    assert tuple(calls[1]) == _BOUND


def test_check_states_at_a_moved_metadata_head_are_unverifiable(monkeypatch):
    moved = "b" * 40
    _scripted_gh(monkeypatch, _bound_replies())
    assert guard._check_states("5", None, None, lambda: {**_META, "headRefOid": moved}) is None


def test_checks_read_after_a_head_move_are_never_proven(monkeypatch):
    # The metadata saw A; by the bound read the PR is at B. Nothing is proven for B with A.
    calls = _scripted_gh(monkeypatch, _bound_replies(bound_head="b" * 40))
    assert guard._check_states("5", None, None, lambda: _META) is None
    assert all(call[0] != "api" for call in calls)


@pytest.mark.parametrize("meta", [
    None, {}, {"headRefOid": _HEAD}, {**_META, "url": "https://ghe.example/owner/repo/pull/5"},
    {**_META, "url": "https://github.com/owner/repo"}, {**_META, "headRefOid": None}, {"headRefOid": _HEAD, "url": _URL},
    {**_META, "number": 77}, {**_META, "url": "https://github.com/owner/repo/pull/77"},
])
def test_unverifiable_metadata_makes_check_states_unverifiable(monkeypatch, meta):
    calls = _scripted_gh(monkeypatch, _bound_replies())
    assert guard._check_states("5", None, None, lambda: meta) is None
    assert all(call[0] != "api" for call in calls)


def test_check_states_without_snapshot_metadata_read_the_pr_itself(monkeypatch):
    replies = _bound_replies()
    replies[("pr", "view")] = (0, json.dumps({"isDraft": False, "body": "", "number": 5, "headRefOid": _HEAD,
                                              "url": _URL}))
    calls = _scripted_gh(monkeypatch, replies)
    assert guard._check_states("5") == ([], [], 1)
    assert ["pr", "view", "5", "--json", "isDraft,baseRefName,body,headRefOid,number,url"] in calls


def test_snapshot_hands_its_metadata_to_the_check_reader(monkeypatch):
    meta = {"isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": _HEAD, "url": _URL}
    seen = []
    monkeypatch.setattr(guard, "_pr_meta", lambda *_args: meta)
    monkeypatch.setattr(guard, "_check_states", lambda pr, repo, cwd, read: seen.append(read()) or ([], [], 1))
    assert guard._pr_snapshot("5") == (meta, ([], [], 1))
    assert seen == [meta]


@pytest.mark.parametrize("checks,rollup", [
    ((1, ""), []),
    ((0, "[]"), []),
])
def test_pinned_merge_of_a_zero_check_head_is_refused_like_the_publisher(monkeypatch, capsys, checks, rollup):
    """A pinned merge still needs at least one blocking check."""
    from lu_machinery.publish import merge_guard

    meta = {"isDraft": False, "baseRefName": "main", "body": "", "headRefOid": _HEAD, "number": 5, "url": _URL}
    _scripted_gh(monkeypatch, {
        ("pr", "checks"): checks,
        _BOUND: (0, json.dumps({"headRefOid": _HEAD, "statusCheckRollup": rollup})),
        ("pr", "view", "5", "--json", "number,isDraft,headRefOid,mergeStateStatus"): (
            0, json.dumps({**meta, "mergeStateStatus": "CLEAN"})),
        ("pr", "view", "5", "--json"): (0, json.dumps(meta)),
    })
    with pytest.raises(merge_guard.PublishBlocked) as refused:
        merge_guard.ensure_merge_ready("owner/repo", 5, runner=guard.subprocess.run, cwd=None, environment={})
    reason = str(refused.value).removeprefix("OPSEC: merge refused: ").removesuffix(".")
    assert reason.startswith("NO_CHECKS")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": _pinned_merge()}})))
    assert guard.main() == 2
    assert f"PR 5: {reason}." in capsys.readouterr().err


def test_garbage_check_run_reply_is_unverifiable(monkeypatch):
    # A repeated name without workflow identity needs the REST check runs; a garbage reply proves nothing.
    details = "https://github.com/owner/repo/actions/runs/12/job/22"
    duplicate = [{"__typename": "CheckRun", "name": "Body guard", "status": "COMPLETED", "conclusion": "SUCCESS",
                  "detailsUrl": details}] * 2
    replies = {**_bound_replies(rollup=duplicate), ("api",): (0, "not json")}
    calls = _scripted_gh(monkeypatch, replies)
    assert guard._check_states("5", None, None, lambda: _META) is None
    assert any(call[0] == "api" for call in calls)


@pytest.mark.parametrize("rollup", [(1, ""), (0, "not json"), (0, '{"statusCheckRollup": {}}'), (0, "[]")])
def test_old_client_rollup_read_failures_are_unverifiable(monkeypatch, rollup):
    import types

    def fake_run(args, **_kwargs):
        if args[1:3] == ["pr", "checks"]:
            return types.SimpleNamespace(returncode=1, stdout="", stderr=_GH_246_CHECKS_JSON_GAP)
        return types.SimpleNamespace(returncode=rollup[0], stdout=rollup[1], stderr="")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    assert guard._check_states("5") is None


def test_check_states_non_list_rows_and_transport_errors_are_unverifiable(monkeypatch):
    _fake_gh(monkeypatch, returncode=0, stdout='{"name": "CI Gate"}')
    assert guard._check_states("5") is None

    def boom(*_args, **_kwargs):
        raise OSError("gh missing")

    monkeypatch.setattr(guard.subprocess, "run", boom)
    assert guard._check_states("5") is None
    assert guard._gh_api_json("repos/owner/repo/commits/" + _HEAD + "/status") is None


@pytest.mark.parametrize("returncode", [2, 3, 7, 130])
def test_check_states_unsupported_exit_with_parseable_rows_is_unverifiable(monkeypatch, returncode):
    # The publisher's transport policy: only 0, 1 (failing) and 8 (pending) are complete reads.
    _fake_gh(monkeypatch, returncode=returncode, stdout='[{"name":"CI Gate","bucket":"pass"}]')
    assert guard._check_states("5") is None


def test_check_states_failing_exit_without_rows_is_unverifiable(monkeypatch):
    _fake_gh(monkeypatch, returncode=1, stdout="[]")
    assert guard._check_states("5") is None


@pytest.mark.parametrize("returncode,conclusion,expected", [
    (0, "SUCCESS", ([], [], 1)), (1, "FAILURE", (["CI Gate"], [], 1)), (8, "", ([], ["CI Gate"], 1)),
])
def test_check_states_supported_exits_still_parse(monkeypatch, returncode, conclusion, expected):
    rows = json.dumps([{"name": "CI Gate", "bucket": "pass"}])
    _bound_gh(monkeypatch, returncode=returncode, stdout=rows, rollup=[_run_row("CI Gate", conclusion)])
    assert guard._check_states("5") == expected


@pytest.mark.parametrize("pr,repo,meta,expected", [
    ("5", None, _META, "owner/repo"),
    ("https://github.com/owner/repo/pull/5", None, _META, "owner/repo"),
    ("http://www.github.com/OWNER/REPO/pull/5?x=1", None, _META, "owner/repo"),
    ("feature", None, _META, "owner/repo"),
    ("5", "owner/repo", _META, "owner/repo"),
    ("5", "https://github.com/Owner/Repo.git/", _META, "owner/repo"),
    ("5", "github.com/owner/repo", _META, "owner/repo"),
    ("9", None, _META, None),
    ("#9", None, _META, None),
    ("#5", None, _META, None),
    ("+5", None, _META, None),
    ("#+5", None, _META, None),
    ("+0005", None, _META, None),
    ("#+0005", None, _META, None),
    ("05", None, _META, None),
    ("https://github.com/owner/repo/pull/05", None, _META, None),
    ("https://github.com/owner/repo/pull/9", None, _META, None),
    ("https://github.com/other/repo/pull/5", None, _META, None),
    ("https://github.com/owner/repo/pull/50", None, _META, None),
    ("https://ghe.example/owner/repo/pull/5", None, _META, None),
    ("https://github.com/owner/repo/issues/5", None, _META, None),
    ("5", "other/repo", _META, None),
    ("5", "ghe.example/owner/repo", _META, None),
    ("5", "repo", _META, None),
    ("5", "a/b/c/d", _META, None),
    ("5", None, {**_META, "number": 77}, None),
    ("5", None, {**_META, "number": True}, None),
    ("5", None, {**_META, "url": "https://github.com/owner/repo/pull/77"}, None),
    ("5", None, {**_META, "url": "http://github.com/owner/repo/pull/5"}, None),
    ("5", None, {**_META, "url": None}, None),
    ("5", None, None, None),
    # gh reads a selector outside Go's 64-bit int range as a branch name, not a number.
    ("9223372036854775808", None, _META, "owner/repo"),
    ("+9223372036854775808", None, _META, "owner/repo"),
    ("#9223372036854775808", None, _META, "owner/repo"),
    ("#+9223372036854775808", None, _META, "owner/repo"),
    ("9223372036854775807", None, _META, None),
    ("9223372036854775807", None, {**_META, "number": 9223372036854775807,
                                    "url": "https://github.com/owner/repo/pull/9223372036854775807"}, "owner/repo"),
])
def test_judged_repo_requires_the_selected_pr(pr, repo, meta, expected):
    assert guard._judged_repo(pr, repo, meta) == expected


@pytest.mark.parametrize("pr,canonical", [
    ("9", True), ("10", True), ("https://github.com/owner/repo/pull/9", True),
    ("https://github.com/Owner/Repo/pull/9/files", True), ("feature-branch", True), ("owner:feat#x", True),
    ("+9", False), ("#+9", False), ("+0009", False), ("#+0009", False), ("#9", False), ("-9", False),
    ("0", False), ("0009", False), ("https://github.com/owner/repo/pull/09", False),
    ("https://github.com/owner/repo/issues/9", False), ("ftp://github.com/owner/repo/pull/9", False),
    # strconv.Atoi's 64-bit range decides number versus branch, exactly at both edges.
    ("9223372036854775807", True), ("#9223372036854775807", False), ("+9223372036854775807", False),
    ("#+9223372036854775807", False), ("09223372036854775807", False), ("#-5", False),
    ("#-9223372036854775808", False), ("-9223372036854775809", False),
    ("9223372036854775808", True), ("+9223372036854775808", True), ("#9223372036854775808", True),
    ("#+9223372036854775808", True), ("#-9223372036854775809", True), ("99999999999999999999", True),
])
def test_canonical_selector(pr, canonical):
    assert guard._canonical_selector(pr) is canonical


@pytest.mark.parametrize("pr,number", [
    ("9", 9), ("#9", 9), ("+9", 9), ("#+9", 9), ("0009", 9), ("-9", -9), ("#-0", 0),
    ("9223372036854775807", 2**63 - 1), ("-9223372036854775808", -(2**63)),
    ("9223372036854775808", None), ("#+9223372036854775808", None), ("-9223372036854775809", None),
    ("##9", None), ("+", None), ("#", None), ("", None), ("+-9", None), ("9 ", None), (" 9", None),
    ("1_0", None), ("٩", None), ("feature", None),
])
def test_gh_selector_number_mirrors_strconv_atoi(pr, number):
    assert guard._gh_selector_number(pr) == number


def _branch_replies(selector, rollup):
    meta = {"isDraft": False, "body": "", "number": 5, "headRefOid": _HEAD, "url": _URL, "baseRefName": "main"}
    rows = [{"name": r["name"], "bucket": "pass" if r["status"] == "COMPLETED" else "pending",
             "workflow": r["workflowName"]} for r in rollup]
    replies = {
        ("pr", "checks", selector): (0 if all(row["bucket"] == "pass" for row in rows) else 8, json.dumps(rows)),
        ("pr", "view", selector, "--json", "headRefOid,statusCheckRollup"): (
            0, json.dumps({"headRefOid": _HEAD, "statusCheckRollup": rollup})),
        ("pr", "view", selector): (0, json.dumps(meta)),
    }
    return replies


@pytest.mark.parametrize("selector", [
    "9223372036854775808", "+9223372036854775808", "#9223372036854775808", "#+9223372036854775808",
])
def test_overflow_branch_selector_is_judged_as_the_branch_gh_merges(monkeypatch, selector):
    calls = _scripted_gh(monkeypatch, _branch_replies(selector, _BOUND_ROLLUP))
    command = _pinned_merge(selector)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 0
    assert all(call[2] == selector for call in calls if call[0] == "pr")


@pytest.mark.parametrize("selector", ["#9223372036854775807", "+9223372036854775807", "#+9223372036854775807"])
def test_in_range_non_canonical_selector_still_blocks_before_any_gh_read(monkeypatch, capsys, selector):
    calls = _scripted_gh(monkeypatch, {})
    command = _pinned_merge(selector)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 2
    assert "is not canonical" in capsys.readouterr().err
    assert calls == []


def test_in_range_number_is_still_bound_to_the_metadata_number(monkeypatch, capsys):
    # gh reads 9223372036854775807 as a PR number; PR 5's metadata does not prove its green checks.
    selector = "9223372036854775807"
    _scripted_gh(monkeypatch, _branch_replies(selector, _BOUND_ROLLUP))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": _pinned_merge(selector)}})))
    assert guard.main() == 2
    assert f"could not verify PR {selector} check states" in capsys.readouterr().err


@pytest.mark.parametrize("selector", ["+9", "#+9", "+0009", "#+0009", "#9", "0009"])
def test_non_canonical_selector_blocks_before_any_gh_read(monkeypatch, capsys, selector):
    calls = _scripted_gh(monkeypatch, {})
    command = _pinned_merge(selector)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": command}})))
    assert guard.main() == 2
    assert "is not canonical" in capsys.readouterr().err
    assert calls == []


def test_status_rollup_returns_the_bound_response(monkeypatch):
    payload = {"headRefOid": _HEAD, "statusCheckRollup": _BOUND_ROLLUP}
    _fake_gh(monkeypatch, returncode=0, stdout=json.dumps(payload))
    assert guard._status_rollup("5") == payload
    _fake_gh(monkeypatch, returncode=0, stdout="[]")
    assert guard._status_rollup("5") is None


@pytest.mark.parametrize(
    "command,failures,expected",
    [
        ("bash <<'EOF'\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("sh -s <<EOF\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | bash\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | cat | sh -s\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' |\ngh pr merge 5\nEOF\nbash", ["CI Gate"], 2),
        ("cat <<'EOF' | cat |\ngh pr merge 5\nEOF\nsh -s", ["CI Gate"], 2),
        ("cat <<'EOF' | head |\ngh pr merge 5\nEOF\nbash", ["CI Gate"], 2),
        ("cat <<'EOF' | # note\ngh pr merge 5\nEOF\nbash", ["CI Gate"], 2),
        ("head <<'EOF' |\ngh pr merge 5\nEOF\nbash", ["CI Gate"], 2),
        ("cat <<'EOF' | gh pr comment 5 --body-file -\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("cat <<'EOF' | cat | gh issue comment 5 --body-file=-\nUse gh pr merge after review.\nEOF", ["CI Gate"], 0),
        ("cat <<'EOF' | .venv/bin/python -m lu_machinery.publish pr-comment --number 5 --body-file -\nUse gh pr merge after review.\nEOF", ["CI Gate"], 0),
        ("cat <<'EOF' | gh pr merge 5 --body-file -\nUse gh pr merge after review.\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | unknown-reader\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | sort --compress-program=bash\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | gh pr comment 5 --body-file -\nmerge note\nEOF\ngh pr merge 5", ["CI Gate"], 2),
        ("wc -l <<'EOF'\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("head -n 1 <<'EOF'\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("sort <<'EOF'\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("cat <<\\EOF\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("cat <<E'OF'\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("wc -l <<E\"OF\"\nUse gh pr merge after review.\nEOF", ["CI Gate"], 0),
        ("cat <<\\EOF | gh pr comment 5 --body-file -\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 0),
        ("bash <<E'OF'\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("unknown-reader <<\\EOF\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat <<E'OF' | bash\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("gh pr merge 5 --body-file - <<\\EOF\nUse `gh pr merge` after review.\nEOF", ["CI Gate"], 2),
        ("cat <<E'OF'\nUse gh pr merge after review.\nEOF\ngh pr merge 5", ["CI Gate"], 2),
        ("cat <<E'OF'\ngh pr merge 5\nWRONG", ["CI Gate"], 2),
        ("cat > note.md <<'EOF'\ngh pr merge 5\nEOF\ncat note.md", ["CI Gate"], 0),
        ("grep 'gh pr merge$' notes\ngit status", ["CI Gate"], 0),
        ("gh pr list --state merged\ngrep -E '^#.*$' notes", ["CI Gate"], 0),
        ("git status --short\ngh pr list --state merged | grep -E '^#.*$'", ["CI Gate"], 0),
        ("git status --short\ngh pr list --state merged\ngrep -E '^(#|<<|`).*$' notes", ["CI Gate"], 0),
        ("printf '%s\\n' 'Read `gh pr merge`.' > note.md\ncat note.md", ["CI Gate"], 0),
        ("printf '%s\\n' 'echo `gh pr merge 5`' > note.md\nbash note.md", ["CI Gate"], 2),
        ("printf '%s\\n' 'echo `gh pr merge 5`' | sh\ncat note.md", ["CI Gate"], 2),
        ("cat > note.md <<'EOF'\nRead `gh pr merge`.\nEOF\nwc -l note.md", ["CI Gate"], 0),
        ("cat > \"$LU_TASK_SCRATCH/n.md\" <<'EOF'\nRead `gh pr merge`.\nEOF", ["CI Gate"], 0),
        ("cat > \"$DIR/n.md\" <<'EOF'\nRead `gh pr merge`.\nEOF\ncat n.md", ["CI Gate"], 0),
        ("cat > \"$DIR/n.md\" <<'EOF'\n`gh pr merge 5`\nEOF\nbash n.md", ["CI Gate"], 2),
        ("cat > \"$DIR/n.md\" <<EOF\n`gh pr merge 5`\nEOF", ["CI Gate"], 2),
        ("cat > \"$DIR/n.md\" <<'EOF' | bash\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat > \"$(gh pr merge 5)\" <<'EOF'\nnote\nEOF", ["CI Gate"], 2),
        ("grep '^#.*$' notes\ngh pr merge 5", ["CI Gate"], 2),
        ("grep 'gh pr merge$' notes\necho `gh pr merge 5`", ["CI Gate"], 2),
        ("printf '%s' 'gh pr merge'\n# 'quoted\ngh pr merge 5", ["CI Gate"], 2),
        ("gh pr diff 5 -- agents_extensions/shared/hooks/guard-pr-merge.py | sed -n 1,50p", ["CI Gate"], 0),
        ("gh pr view 5 --json title | sort", ["CI Gate"], 0),
        ("git log --merges -1", ["CI Gate"], 0),
        ("gh pr list --state open | cut -f1", ["CI Gate"], 0),
        ("cat | bash <<'EOF'\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("python3 - <<'EOF'\nimport os; os.system('gh pr merge 5')\nEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | cat | python3 -\nimport os; os.system('gh pr merge 5')\nEOF", ["CI Gate"], 2),
        ("source /dev/stdin <<'EOF'\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("bash <<-EOF\n\tgh pr merge 5\n\tEOF", ["CI Gate"], 2),
        ("cat <<'EOF' | sed -n p | bash\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("env -C / bash <<'EOF'\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("cat prefix.sh <<'EOF' | bash\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        ("bash -c \"bash <<'EOF'\ngh pr merge 5\nEOF\"", ["CI Gate"], 2),
        (
            ".venv/bin/python -m lu_machinery.publish issue-comment --repo o/r --number 7 --body-file - <<'EOF'\nApproved through review; the keeper will merge once CI is green.\nEOF",
            ["CI Gate"],
            0,
        ),
        (
            ".venv/bin/python -B -m scripts.publish.__main__ -- pr-comment --number 7 --body-file=- <<'EOF'\n"
            "Use `gh pr merge` after review.\nEOF",
            ["CI Gate"],
            0,
        ),
        ("gh pr create --title t --body-file - <<'EOF'\nfix(hooks): high-risk merge path proven\nEOF", ["CI Gate"], 0),
        ("git commit -F - <<'EOF'\nfix(hooks): refuse gh pr merge via heredoc\nEOF", ["CI Gate"], 0),
        ("git commit --file=- <<'EOF'\nfix(hooks): high-risk merge path proven\nEOF", ["CI Gate"], 0),
        (
            f"{_pinned_merge()} --body-file - <<'EOF'\nApproved through review; merge when green.\nEOF",
            [],
            0,
        ),
        (
            f"{_pinned_merge()} --body-file - <<'EOF'\nApproved through review; merge when green.\nEOF",
            ["CI Gate"],
            2,
        ),
        ("cat > n.md <<'EOF'\nmerge note for gh pr\nEOF\ngit add n.md", ["CI Gate"], 0),
        ("tee n.md <<'EOF'\nmerge note for gh pr\nEOF\ngit add n.md", ["CI Gate"], 0),
        ("cat <<'EOF'\nmerge note for gh pr\nEOF\ngh pr merge 5\nEOF", ["CI Gate"], 2),
        (
            "cat > msg.txt <<'EOF'\nApproved through review; merge when green.\nEOF\n.venv/bin/python -m lu_machinery.publish issue-comment --number 7 --body-file msg.txt",
            ["CI Gate"],
            0,
        ),
        ("function cat { bash; }\ncat <<'EOF'\ngh pr merge 5\nEOF", ["CI Gate"], 2),
    ],
)
def test_interpreter_heredoc_merge_bypass_refused(monkeypatch, command, failures, expected):
    """R33/R44/R49: distinguish executable stdin from literal text readers."""
    assert _run(monkeypatch, command, checks=(failures, [], 1)) == expected
