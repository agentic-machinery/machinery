"""The primary-checkout write guard and command words it cannot resolve (#2506).

Two defect classes, one in each direction:

* allowed write: a command whose executable word is an unknown expansion (``$UNSET f``,
  a variable made unknown earlier, ``$(cmd) f``) writes a primary-checkout path and the
  guard allows it, because the word names no known writer;
* over-refusal: the guard refuses a command that cannot write the primary checkout: a
  documented interpreter variable (``"$LU_PYTHON" -m x``), an unresolved command whose
  arguments all stay outside the primary checkout, or shell data that only starts with a
  variable (a ``case`` selector, ``[[ ]]``, arithmetic, an array literal).

Every case drives the hook's real ``main`` with a Bash payload against a primary checkout on
``main`` with one registered dispatch worktree.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.common.repo_root import machinery_path

HOOK_PATH = machinery_path("agents_extensions/shared/hooks/guard-primary-checkout-write.py")
REFUSAL = "[unresolved_executable_word]"


def _load_hook():
    spec = importlib.util.spec_from_file_location("guard_unresolved_command_word", HOOK_PATH)
    assert spec and spec.loader, f"could not load hook at {HOOK_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = _load_hook()


def _clean_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and key not in {"BASH_ENV", "CDPATH", "LU_PYTHON", "LEARN_UKRAINIAN_PYTHON"}
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_clean_env(), timeout=30
    )


@pytest.fixture(scope="module")
def places(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Working directories by name: the primary checkout, its dispatch worktree, and outside.

    No case writes anything: the hook only classifies the command it is given.
    """
    base = tmp_path_factory.mktemp("unresolved-command-word").resolve()
    primary = base / "main"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main", "--template=")
    _git(primary, "config", "user.email", "test@example.com")
    _git(primary, "config", "user.name", "Test")
    (primary / "tracked.md").write_text("original\n", encoding="utf-8")
    (primary / ".gitignore").write_text("local_state/\n", encoding="utf-8")
    _git(primary, "add", "tracked.md", ".gitignore")
    _git(primary, "commit", "-q", "-m", "init")
    _git(primary, "worktree", "add", "-q", ".worktrees/dispatch/claude/task-1", "-b", "claude/task-1")
    outside = base / "outside"
    outside.mkdir()
    return {"primary": primary, "worktree": primary / ".worktrees/dispatch/claude/task-1", "outside": outside}


def _run(places: dict[str, Path], where: str, command: str, *, env: dict[str, str] | None = None, agy: bool = False):
    """Run the hook entry point on ``command`` from ``places[where]``; ``{name}`` expands to a place."""
    primary = places["primary"]
    for name, path in places.items():
        command = command.replace("{" + name + "}", str(path))
    if agy:
        payload = {"cwd": str(places[where]), "toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
    else:
        payload = {"tool_name": "Bash", "cwd": str(places[where]), "tool_input": {"command": command}}
    interpreters = {"LU_PYTHON": sys.executable, "LEARN_UKRAINIAN_PYTHON": sys.executable} if env is None else env
    environment = {
        **_clean_env(),
        "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(primary),
        "LU_PRODUCT_ROOT": str(primary),
        **interpreters,
    }
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        chdir(primary),
        patch.object(hook, "_protected_repo_anchor", return_value=primary),
        patch.dict(os.environ, environment, clear=True),
        patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        returncode = hook.main()
    return subprocess.CompletedProcess([str(HOOK_PATH)], returncode, stdout.getvalue(), stderr.getvalue())


@pytest.mark.parametrize(
    ("where", "command", "named"),
    [
        # The two commands of the issue, from the primary checkout.
        ("primary", "$UNSET AGENTS.md", "$UNSET"),
        ("primary", "T=tee; X=foo; $X; $T AGENTS.md", "$T"),
        # Other spellings of an unknown command word.
        ("primary", "${UNSET:-tee} AGENTS.md", "${UNSET:-tee}"),
        ("primary", "$1 AGENTS.md", "$1"),
        ("primary", '"$BIN/$TOOL" AGENTS.md', "$BIN/$TOOL"),
        ("primary", "${UNSET:-/usr/bin/tee} AGENTS.md", "${UNSET:-/usr/bin/tee}"),
        ("primary", '/usr/bin/"$TOOL" AGENTS.md', "/usr/bin/$TOOL"),
        ("primary", "FOO=1 $UNSET AGENTS.md", "$UNSET"),
        ("primary", "$UNSET -- tracked.md", "$UNSET"),
        ("primary", '"$@" AGENTS.md', "$@"),
        # Wherever a command can stand.
        ("primary", "if true; then $UNSET AGENTS.md; fi", "$UNSET"),
        ("primary", "for f in a b; do $UNSET AGENTS.md; done", "$UNSET"),
        ("primary", "case x in x) $UNSET AGENTS.md ;; esac", "$UNSET"),
        ("primary", "echo hi | $UNSET AGENTS.md", "$UNSET"),
        ("primary", "( $UNSET AGENTS.md )", "$UNSET"),
        ("primary", "sh -c '$UNSET AGENTS.md'", "$UNSET"),
        ("primary", "eval '$UNSET AGENTS.md'", "$UNSET"),
        ("primary", "echo x | xargs $UNSET AGENTS.md", "$UNSET"),
        # A command substitution as the command word, alone or inside it or its operands.
        ("primary", "$(echo tee) AGENTS.md", "$(...)"),
        ("primary", "`echo tee` AGENTS.md", "$(...)"),
        ("primary", '"$(command -v tee)" AGENTS.md', "$(...)"),
        ("primary", "$(cd {outside}; echo tee) AGENTS.md", "$(...)"),
        ("primary", "$T $(echo -a) AGENTS.md", "$T"),
        ("primary", "$T <(echo x) AGENTS.md", "$T"),
        ("primary", "LOG=$(date +%s) $T AGENTS.md", "$T"),
        # After a substitution the words are operands, a keyword's spelling included.
        ("primary", "$(command -v stat) case tracked.md", "$(...)"),
        ("primary", "$(command -v stat) time", "$(...)"),
        ("primary", "echo $(date) [[ && $T AGENTS.md", "$T"),
        # An argument of unknown value and a relative one after an unknown cd may name the primary.
        ("primary", '"$TOOL" "$ARG"', "$TOOL"),
        ("primary", 'cd "$SOMEWHERE" && $UNSET AGENTS.md', "$UNSET"),
        # From a dispatch worktree or outside, an argument that still names the primary checkout.
        ("worktree", "$UNSET {primary}/AGENTS.md", "$UNSET"),
        ("worktree", "$UNSET ../../../../AGENTS.md", "$UNSET"),
        ("worktree", "$UNSET --output={primary}/AGENTS.md", "$UNSET"),
        ("worktree", "$UNSET -o{primary}/AGENTS.md", "$UNSET"),
        ("worktree", "$UNSET -o../../../../AGENTS.md", "$UNSET"),
        ("worktree", "$UNSET of={primary}/AGENTS.md", "$UNSET"),
        ("worktree", "$UNSET --output=sub/../../../../../AGENTS.md", "$UNSET"),
        ("worktree", '$UNSET "copy notes.txt to {primary}/AGENTS.md"', "$UNSET"),
        ("primary", '$UNSET "{outside}/notes.txt" "my notes.txt"', "$UNSET"),
        ("worktree", "$UNSET -c 'echo x > {primary}/AGENTS.md'", "$UNSET"),
        ("worktree", "$UNSET -c 'cd ../../../.. && touch AGENTS.md'", "$UNSET"),
        ("worktree", '"$TOOL" {primary}/"$NAME"', "$TOOL"),
        ("worktree", "$UNSET ../../../../*.md", "$UNSET"),
        ("worktree", "find . -name x -exec $UNSET {primary}/AGENTS.md \\;", "$UNSET"),
        ("worktree", "$GIT -C {primary} add -A", "$GIT"),
        ("outside", "$UNSET {primary}/tracked.md", "$UNSET"),
    ],
)
def test_unresolved_command_word_naming_a_primary_path_is_refused(places, where: str, command: str, named: str):
    """Defect class: an unresolved executable that may write a primary-checkout path is allowed."""
    result = _run(places, where, command)
    assert result.returncode == 2, command
    assert REFUSAL in result.stderr
    assert f"cannot resolve the command word '{named}'" in result.stderr


def test_unresolved_command_word_denial_reaches_agy_with_the_variable_name(places):
    """Defect class: the AGY deny reason drops the unresolved variable, so the agent cannot fix the command."""
    result = _run(places, "primary", "$UNSET AGENTS.md", agy=True)
    assert result.returncode == 0
    answer = json.loads(result.stdout)
    assert answer["decision"] == "deny"
    assert REFUSAL in answer["reason"] and "'$UNSET'" in answer["reason"]


@pytest.mark.parametrize(
    "command",
    [
        '"$LU_PYTHON" -I -m lu_machinery.dispatch status',
        '"$LEARN_UKRAINIAN_PYTHON" -m pytest tests/hooks',
        "$LU_PYTHON -m lu_machinery.fleet_comms plane-status",
        '"${LU_PYTHON}" -m lu_machinery.dispatch wait task-1 --timeout 300',
        # A resolved interpreter path cannot rebind the variable for the next command.
        '"$LU_PYTHON" -m a status && "$LU_PYTHON" -m b status; "$LU_PYTHON" -m c status',
        'timeout 60 "$LU_PYTHON" -m a status; "$LU_PYTHON" -m b status',
        'PY="$LU_PYTHON"; "$PY" -m lu_machinery.publish read queue-status --number 5',
        'for task in a b; do "$LU_PYTHON" -m lu_machinery.dispatch status "$task"; done',
        # Shell data before it runs nothing, so the session's value still holds.
        '[[ "$MODE" == read && "$MODE" != dry ]] && "$LU_PYTHON" -I -m lu_machinery.dispatch list',
        'case "$MODE" in read) "$LU_PYTHON" -I -m lu_machinery.dispatch list ;; esac',
        'NAMES=( $FIRST second ); "$LU_PYTHON" -I -m lu_machinery.dispatch list',
        # The interpreter guard the delivery skill documents, then the bound interpreter.
        'if [[ "${LU_PYTHON:-}" != /* || ! -f "$LU_PYTHON" || ! -x "$LU_PYTHON" ]]; then\n'
        "  printf '%s\\n' 'Error: missing_interpreter_binding' >&2\n  exit 1\nfi\n"
        'PY="$LU_PYTHON"\n"$PY" -m lu_machinery.publish pr-view --number 5',
    ],
)
def test_documented_interpreter_variable_keeps_working_from_the_primary_checkout(places, command: str):
    """Defect class: a documented interpreter variable is refused as an unresolved executable."""
    result = _run(places, "primary", command)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("command", "env"),
    [
        # Not in the session environment, or not an absolute path there.
        ('"$LU_PYTHON" AGENTS.md', {}),
        ('"$LU_PYTHON" AGENTS.md', {"LU_PYTHON": "bin/python"}),
        # Rebound by the command to a value the guard cannot read.
        ('LU_PYTHON=$(command -v tee); "$LU_PYTHON" AGENTS.md', None),
        ('read -r LU_PYTHON; "$LU_PYTHON" AGENTS.md', None),
        # A nested shell may run under another value.
        ("LU_PYTHON=/usr/bin/tee sh -c '\"$LU_PYTHON\" AGENTS.md'", None),
        # Arithmetic can assign through a name held in a variable.
        ('(( $NAME = 1 )); "$LU_PYTHON" AGENTS.md', None),
    ],
)
def test_interpreter_variable_without_a_known_value_is_an_unresolved_command_word(places, command: str, env):
    """Defect class: an interpreter variable name is trusted although its value is unknown."""
    result = _run(places, "primary", command, env=env)
    assert result.returncode == 2, command
    assert REFUSAL in result.stderr and "$LU_PYTHON" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        "n=0; case ${a[n++]} in *) : ;; esac; tee {outside}/log$n",
        "n=0; case ${s:n++:1} in *) : ;; esac; tee {outside}/log$n",
        "n=0; case $((n++)) in *) : ;; esac; tee {outside}/log$n",
        "n=0; [[ -n x && ${a[n++]} ]]; tee {outside}/log$n",
        "n=0; names=( ${a[n++]} b ); tee {outside}/log$n",
        "n=0; [[ -n x && $A -eq n++ ]]; tee {outside}/log$n",
        "n=0; [[ -n x && $A == y && -v a[n++] ]]; tee {outside}/log$n",
        "n=0; names=( $A [n++]=b ); tee {outside}/log$n",
        "n=0; [[ 1 -eq n++ && $A == y ]]; tee {outside}/log$n",
        "n=0; (( n++ )); case $A in *) : ;; esac; tee {outside}/log$n",
        "n=0; [[ $A == y && $B != z ]] && [[ $A == y && 1 -ne n++ ]]; tee {outside}/log$n",
        "n=0; [[ $A == y && $B != z ]]; names[n++]=x; tee {outside}/log$n",
    ],
)
def test_data_whose_expansion_evaluates_arithmetic_leaves_no_stale_binding(places, command: str):
    """Defect class: data that assigns as it expands keeps an old value, and a later write is checked against it."""
    result = _run(places, "primary", command)
    assert result.returncode == 2, command
    assert "log$n" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        '"$LU_PYTHON" -I -m lu_machinery.dispatch list',
        '"$LU_PYTHON" -m a status && "${LU_PYTHON}" -m b status',
        # The alias the delivery skill sets: an assignment never splits its value.
        'PY="$LU_PYTHON"; "$PY" --version',
        'PY="$LU_PYTHON"\n"$PY" -m lu_machinery.publish pr-view --number 5',
    ],
)
def test_interpreter_path_holding_a_space_is_one_command_word(places, command: str):
    """Defect class: a quoted interpreter path is split at a space and read as another command."""
    result = _run(places, "primary", command, env={"LU_PYTHON": "/opt/install tools/bin/python"})
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("command", "refused"),
    [
        # A literal rebinding is the command it names.
        ('export LU_PYTHON=/usr/bin/tee; "$LU_PYTHON" AGENTS.md', True),
        # A known value that splits, or drops out, is read as the words the shell runs.
        ('C="tee AGENTS.md"; $C', True),
        ('C="tee AGENTS.md"; D=$C; $D', True),
        ("E=; $E tee AGENTS.md", True),
        ('CMD="git status"; $CMD', False),
        ('CMD="git status --short"; $CMD tracked.md', False),
        # A literal program name under an unknown directory is read by that name, as before.
        ('"$BIN/tee" AGENTS.md', True),
        ('"$ROOT/.venv/bin/python" -m pytest tests/hooks -q', False),
        ('"${ROOT}/scripts/check.sh" --all tracked.md', False),
    ],
)
def test_command_word_with_a_known_value_is_read_as_that_command(places, command: str, refused: bool):
    """Defect class: a command word whose value the command fixes is read as unknown, or not read at all."""
    result = _run(places, "primary", command)
    assert result.returncode == (2 if refused else 0), result.stderr
    if refused:
        # Refused as the writer the value names, not as an unknown command.
        assert "AGENTS.md' inside a protected primary checkout" in result.stderr
        assert REFUSAL not in result.stderr


def test_known_empty_command_word_after_time_keeps_the_wrapper_refusal(places):
    """Defect class: dropping a known empty word hides that ``time`` and ``"time"`` read it differently."""
    result = _run(places, "primary", "X=; time $X tee AGENTS.md")
    assert result.returncode == 2
    assert "undecidable_wrapper_option" in result.stderr


@pytest.mark.parametrize(
    ("where", "command"),
    [
        # Every path the arguments name stays in the dispatch worktree or outside the repository.
        ("worktree", "$UNSET AGENTS.md"),
        ("worktree", "$UNSET --output=build/out.txt -v"),
        ("worktree", '"$TOOL" "$ARG"'),
        ("worktree", "$(git rev-parse --show-toplevel)/.venv/bin/python -m pytest tests/hooks"),
        ("worktree", 'for script in a.sh b.sh; do "./$script" --check; done'),
        # A flag spelled like a test operator, outside shell data, assigns nothing.
        (
            "worktree",
            'cd "$PWD" && [[ -n "$TASK_ID" && "$TASK_ID" != "-" ]] && "$LU_PYTHON" -m lu_machinery.dispatch status'
            ' "$TASK_ID"; rg -v "^#" pyproject.toml',
        ),
        ("primary", '[[ -n "$A" && "$A" != x ]] && "$LU_PYTHON" -m lu_machinery.dispatch list; sort -v'),
        ("primary", 'if [[ -z "$A" || "$A" == x ]]; then "$LU_PYTHON" -V; fi; sort -eq; echo [0]=x'),
        ("outside", "$UNSET {outside}/notes.txt"),
        ("outside", "$UNSET notes.txt"),
        ("primary", 'cd "$SOMEWHERE" && $UNSET {outside}/notes.txt'),
        # One quoted pathname outside is one name, whatever characters it holds.
        ("primary", '$EDITOR "{outside}/my notes.txt"'),
        ("primary", '$EDITOR "{outside}/draft > report.txt"'),
        ("primary", "$TOOL {outside}/a:b,c=d"),
        # No argument names a path, or only local state the primary checkout ignores.
        ("primary", "$UNSET"),
        ("primary", "$(command -v true)"),
        ("primary", "$UNSET local_state/run.log"),
    ],
)
def test_unresolved_command_word_that_names_no_primary_path_is_allowed(places, where: str, command: str):
    """Defect class: every unresolved command word is refused, wherever its arguments point."""
    result = _run(places, where, command)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "command",
    [
        "echo $(date) $(hostname) AGENTS.md",
        'echo "$(date) and $(hostname) AGENTS.md"',
        '"$LU_PYTHON" -m lu_machinery.publish pr-view --number "$(gh pr view --json number -q .number)" --json state',
        'git log --format="$(printf %s x)" -1 -- AGENTS.md',
        "cat <<EOF\nbuilt $(date) on $(hostname) for AGENTS.md\nEOF",
        "case x in a) echo $(date) ;; (b) echo AGENTS.md ;; esac",
    ],
)
def test_words_after_a_substitution_stay_operands_of_a_resolved_command(places, command: str):
    """Defect class: the words after ``$(...)`` in a known command's arguments are read as a new, unresolved command."""
    result = _run(places, "primary", command)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "command",
    [
        'case "$KIND" in fix) echo a ;; feat|docs) echo b ;; *) echo c ;; esac',
        "case $KIND in\n  fix) echo a ;;\nesac",
        '[[ -n "$A" && "$B" == main ]] && echo ok',
        'if [[ "$A" == x || "$B" == y ]]; then echo ok; fi',
        '[[ -d docs && ( "$A" == x || "$B" == y ) ]] && echo ok',
        '[[ "$A" == x\n   && "$B" == y ]] && echo ok',
        'while read -r line; do [[ -n $line && $line == x* ]] && echo "$line"; done < /dev/null',
        "echo $(( $count + 1 ))",
        'total=$(( $a * $b )); echo "$total"',
        "(( $count == 0 )) && echo none",
        'for (( i = 0; i != $limit; i++ )); do echo "$i"; done',
        'args=("$A" --flag "$B"); echo "${args[@]}"',
        'args=(\n  "$A" --flag\n  "$B" other\n)\necho "${#args[@]}"',
        'args+=("$EXTRA" more); echo ok',
    ],
)
def test_shell_data_starting_with_a_variable_is_not_a_command_word(places, command: str):
    """Defect class: a case selector, ``[[ ]]`` test, arithmetic or array word is read as an unresolved command."""
    result = _run(places, "primary", command)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "command",
    [
        'case "$KIND" in fix) $T AGENTS.md ;; esac',
        '[[ -n "$A" ]] && $T AGENTS.md',
        '[[ -n "$A" && -n "$B" ]]; $T AGENTS.md',
        # ``[[`` from an expansion is a command name, so ``||`` runs what follows it.
        "B='[['; $B -n x || $T AGENTS.md ]]",
        '[[ -n "$A" && $($T AGENTS.md) == x ]]',
        "echo $(( $($T AGENTS.md) + 1 ))",
        "args=($($T AGENTS.md))",
        # Two subshells, not arithmetic: Bash needs ``((`` and ``))`` both written without a gap.
        "( ($T AGENTS.md) )",
        "(($T AGENTS.md); true)",
    ],
)
def test_command_beside_or_inside_shell_data_is_still_a_command_word(places, command: str):
    """Defect class: the data-word exemption hides a real command with an unresolved executable."""
    result = _run(places, "primary", command)
    assert result.returncode == 2, command
    assert REFUSAL in result.stderr and "'$T'" in result.stderr
