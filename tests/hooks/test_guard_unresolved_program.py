"""The primary-checkout write guard and commands whose program it cannot resolve (#2506).

Two defect classes, one per direction:

* an unresolved program (``$T AGENTS.md``) may be any writer, yet its primary path is allowed;
* a safe form is refused: a documented interpreter variable, a known command line held in a
  variable, or words that only look like a command (arithmetic, arrays, ``[[``, ``case``).

Every case feeds the hook's real ``main`` a payload and reads its decision. The hook only
reads, so the cases share one immutable repository.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.common.repo_root import machinery_path

INTERPRETER = "/opt/runtime/bin/python3"
DISPATCH = ".worktrees/dispatch/claude/task-1"


def _load_hook():
    path = machinery_path("agents_extensions/shared/hooks/guard-primary-checkout-write.py")
    spec = importlib.util.spec_from_file_location("guard_unresolved_program", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = _load_hook()


def _clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "UV_", "TAR_"))}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


@pytest.fixture(scope="module")
def primary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = (tmp_path_factory.mktemp("unresolved-program") / "main").resolve()
    root.mkdir()

    def git(*args: str) -> None:
        identity = ("-c", "user.email=test@example.com", "-c", "user.name=Test")
        subprocess.run(
            ["git", "-C", str(root), *identity, *args], check=True, capture_output=True, env=_clean_env(), timeout=20
        )

    git("init", "-q", "-b", "main", "--template=")
    for name in ("AGENTS.md", "LICENSE", "docs/guide.md", "-draft"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("original\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    git("worktree", "add", "-q", DISPATCH, "-b", "claude/task-1")
    return root


def _decide(primary: Path, command: str, cwd: Path, *, env: dict[str, str] | None = None, agy: bool = False):
    """The hook's exit code and everything it printed."""
    if agy:
        payload = {"cwd": str(cwd), "toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
    else:
        payload = {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}
    environment = {
        **_clean_env(),
        "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(primary),
        "LU_PRODUCT_ROOT": str(primary),
        "LU_PYTHON": INTERPRETER,
        "LEARN_UKRAINIAN_PYTHON": INTERPRETER,
        **(env or {}),
    }
    output = io.StringIO()
    with (
        patch.dict(os.environ, environment, clear=True),
        patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
        redirect_stdout(output),
        redirect_stderr(output),
    ):
        code = hook.main()
    return code, output.getvalue()


# (command run from the primary checkout, the program the refusal must name)
REFUSED_IN_PRIMARY = [
    # The two commands of the issue.
    ("$UNSET AGENTS.md", "$UNSET"),
    ("T=tee; X=foo; $X; $T AGENTS.md", "$T"),
    # Spellings of an unknown program word.
    ('"$UNSET" new-file', "$UNSET"),
    ("${UNSET:-tee} AGENTS.md", "${UNSET:-tee}"),
    ('"$UNSET/bin/tool" AGENTS.md', "$UNSET/bin/tool"),
    ("T=tee; read T; $T AGENTS.md", "$T"),
    ("for t in tee; do $t AGENTS.md; done", "$t"),
    ("f() { $1 AGENTS.md; }; f tee", "$1"),
    ("EMPTY=; $EMPTY tee AGENTS.md", "$EMPTY"),
    ("/usr/bin/te? AGENTS.md", "/usr/bin/te?"),
    ("{tee,-a} AGENTS.md", "{tee,-a}"),
    ("$(echo tee) AGENTS.md", "$(...)"),
    ('"$(echo tee)" AGENTS.md', "$(...)"),
    ("`echo tee` AGENTS.md", "$(...)"),
    # Where the command or its operand stands.
    ("A=1 $UNSET AGENTS.md", "$UNSET"),
    (">/dev/null $UNSET AGENTS.md", "$UNSET"),
    ("echo x | $UNSET AGENTS.md", "$UNSET"),
    ("if ! $UNSET AGENTS.md; then :; fi", "$UNSET"),
    ("case x in x) $UNSET AGENTS.md;; esac", "$UNSET"),
    ("for case in a; do $UNSET AGENTS.md; done", "$UNSET"),
    ("case x in esac; $UNSET AGENTS.md", "$UNSET"),
    ("case x in\nesac\n$UNSET AGENTS.md", "$UNSET"),
    ("case x in a) :;; esac; $UNSET AGENTS.md", "$UNSET"),
    ('case x in "esac") :;; esac; $UNSET AGENTS.md', "$UNSET"),
    ("[[ -n x ]] && $UNSET AGENTS.md", "$UNSET"),
    ("[[ a && $($UNSET AGENTS.md) ]]", "$UNSET"),
    ("echo $(( 1 + $($UNSET AGENTS.md) ))", "$UNSET"),
    ("A=($($UNSET AGENTS.md))", "$UNSET"),
    ("(($UNSET AGENTS.md); true)", "$UNSET"),
    ("( ($UNSET AGENTS.md) )", "$UNSET"),
    ("bash -c '$UNSET AGENTS.md'", "$UNSET"),
    ("echo AGENTS.md | xargs $UNSET", "$UNSET"),
    ("find docs -name '*.md' -exec $UNSET {} +", "$UNSET"),
    ("$UNSET <(echo x) AGENTS.md", "$UNSET"),
    ("$UNSET /dev/null $(echo x) AGENTS.md", "$UNSET"),
    # How the operand names the path.
    ("$UNSET -o AGENTS.md", "$UNSET"),
    ("$UNSET -oLICENSE", "$UNSET"),
    ("$UNSET --output=docs/new.md", "$UNSET"),
    ("$UNSET of=AGENTS.md", "$UNSET"),
    ("$UNSET -c 'echo x > AGENTS.md'", "$UNSET"),
    ('$UNSET "$FILE"', "$UNSET"),
    # Words after ``--`` are operands; an option word may be an existing file.
    ("$UNSET -- -x", "$UNSET"),
    ("$UNSET -draft", "$UNSET"),
    ("$UNSET -abdocs/new.md", "$UNSET"),
    # A program may create the directories of the path it writes.
    ("$UNSET -onewdir/out.txt", "$UNSET"),
    ("$UNSET -ab/tmp/out.txt", "$UNSET"),
]


@pytest.mark.parametrize(("command", "program"), REFUSED_IN_PRIMARY)
def test_unresolved_program_given_a_primary_path_is_refused_by_name(primary: Path, command: str, program: str):
    """Defect class: a program the guard cannot resolve writes a protected path and is allowed."""
    code, output = _decide(primary, command, primary)
    assert code == 2, output
    assert "[unresolved_executable_word]" in output
    assert f"'{program}'" in output


@pytest.mark.parametrize(
    "command",
    [
        "$UNSET {primary}/AGENTS.md",
        "$UNSET ../../../../AGENTS.md",
        "$UNSET --output={primary}/AGENTS.md",
        "$UNSET -o{primary}/AGENTS.md",
        "$UNSET of={primary}/AGENTS.md",
        "$UNSET -c 'echo x > {primary}/AGENTS.md'",
        "$UNSET -c 'cd ../../../.. && echo x > AGENTS.md'",
        "cd {primary} && $UNSET AGENTS.md",
        'cd "$ELSEWHERE" && $UNSET AGENTS.md',
        '$UNSET "$ROOT/AGENTS.md"',
        "echo {primary}/AGENTS.md | xargs $UNSET",
        "$UNSET -o{primary}/run=blue/AGENTS.md",
    ],
)
def test_unresolved_program_reaching_the_primary_from_a_worktree_is_refused(primary: Path, command: str):
    """Defect class: a worktree cwd hides an operand that still reaches, or may reach, the primary."""
    code, output = _decide(primary, command.replace("{primary}", str(primary)), primary / DISPATCH)
    assert code == 2, output
    assert "[unresolved_executable_word]" in output and "'$UNSET'" in output


@pytest.mark.parametrize("name", ["LU_PYTHON", "LEARN_UKRAINIAN_PYTHON"])
@pytest.mark.parametrize(
    "command",
    [
        '"$PYVAR" -I -m lu_machinery.dispatch wait task --repo-root docs',
        "$PYVAR scripts/report.py AGENTS.md",
        "${PYVAR} scripts/report.py AGENTS.md",
        'PY="$PYVAR"; "$PY" -m pytest docs/guide.md',
        'env -u CLAUDE_CONFIG_DIR "$PYVAR" -I -m lu_machinery.dispatch docs',
        'timeout 60 "$PYVAR" -m pytest docs',
        '"$PYVAR" -m first docs; "$PYVAR" -m second docs',
        'for f in a b; do "$PYVAR" -m tool "$f" docs; done',
        'n=$(($n+1)); "$PYVAR" -m tool docs',
        '[[ -n $a && $b == x ]] && "$PYVAR" -m tool docs',
        'case "$MODE" in "$FAST") "$PYVAR" -m tool docs;; esac',
        'case "$MODE" in\n  "$FAST" | slow)\n    "$PYVAR" -m tool docs;;\nesac',
        'case $m in (a|"$B") "$PYVAR" -m tool docs;; esac',
        'case $m in (done|"$B") "$PYVAR" -m tool docs;; esac',
        'case $m in fi | "$B" | esac) "$PYVAR" -m tool docs;; esac',
        'case x in "esac") :;; esac; P="$PYVAR"; "$P" -m tool docs',
        'case x in \\esac) :;; esac; "$PYVAR" -m tool docs',
        'case $m in a) :;& "$B"|c) :;;& "$C") "$PYVAR" -m tool docs;; esac',
        "find docs -name '*.py' -exec \"$PYVAR\" {} +",
        'ls docs | xargs "$PYVAR" -m tool',
    ],
)
def test_documented_interpreter_variable_keeps_working_in_the_primary(primary: Path, command: str, name: str):
    """Defect class: a documented interpreter variable is refused as an unknown program."""
    code, output = _decide(primary, command.replace("PYVAR", name), primary)
    assert code == 0, output


@pytest.mark.parametrize(
    ("command", "env"),
    [
        ("$LU_PYTHON tee AGENTS.md", {"LU_PYTHON": ""}),
        ("$LU_PYTHON AGENTS.md", {"LU_PYTHON": "tee"}),
        ("$LU_PYTHON AGENTS.md", {"LU_PYTHON": "/usr/bin/tee"}),
        ("LU_PYTHON=tee; $LU_PYTHON AGENTS.md", {}),
        ("export LU_PYTHON=$(command -v tee); $LU_PYTHON AGENTS.md", {}),
        ("E=export; $E LU_PYTHON=tee; $LU_PYTHON AGENTS.md", {}),
        ("source ./env.sh; $LU_PYTHON AGENTS.md", {}),
        ('"source" ./env.sh; $LU_PYTHON AGENTS.md', {}),
        ("LU_PYTHON=tee bash -c '$LU_PYTHON AGENTS.md'", {}),
    ],
)
def test_interpreter_variable_that_may_name_another_program_is_refused(primary: Path, command: str, env: dict):
    """Defect class: the variable's name alone is trusted, so a rebound interpreter writes the primary."""
    code, output = _decide(primary, command, primary, env=env)
    assert code == 2, output


@pytest.mark.parametrize(
    "command",
    [
        # An unresolved program that names no primary path.
        '"$TOOL" --version',
        "$TOOL -la --format=json",
        "$TOOL /dev/null https://example.com/a",
        "$TOOL " + DISPATCH + "/out.txt",
        '"$@"',
        # A variable holding a known command line.
        'CMD="git status"; $CMD',
        'CMD="git log --oneline"; $CMD docs',
        # Words that are not a command.
        "echo $(( $a + 1 ))",
        "(( $a + $b ))",
        "FILES=($BASE docs/guide.md)",
        '[[ -n "$a" && "$b" == docs/guide.md ]]',
        "[[ ( $a == docs ) || $b == docs ]]",
        'case "$f" in AGENTS.md) echo yes;; "$g") echo no;; esac',
        'case "$f" in "$g" | AGENTS.md) echo no;; esac',
        'for f in "$a" docs/guide.md; do echo "$f"; done',
        "cat <<EOF\n$a docs/guide.md\n$(date) AGENTS.md\nEOF",
    ],
)
def test_safe_command_is_not_refused_as_an_unresolved_program(primary: Path, command: str):
    """Defect class: a harmless command in the primary is refused because a word is unknown."""
    code, output = _decide(primary, command, primary)
    assert code == 0, output


@pytest.mark.parametrize(
    "command",
    [
        '"$TOOL" docs/guide.md -o out.txt',
        'for f in *.py; do "$TOOL" "$f"; done',
        '"$(git rev-parse --show-toplevel)/bin/tool" docs/guide.md',
        "$TOOL -c 'echo x > out.txt'",
        "ls | xargs $TOOL",
        '"$TOOL" -ab"{parent}/dir?1/archive AGENTS.md"',
        "$TOOL -c 'printf x {parent}/main\\ archive/report.txt'",
    ],
)
def test_unresolved_program_working_inside_its_worktree_is_allowed(primary: Path, command: str):
    """Defect class: a worker's unknown program is refused although its operands stay in the worktree."""
    code, output = _decide(primary, command.replace("{parent}", str(primary.parent)), primary / DISPATCH)
    assert code == 0, output


@pytest.mark.parametrize(
    "command",
    [
        'CMD="tee -a"; $CMD AGENTS.md',
        'CMD="tee AGENTS.md"; echo x | $CMD',
        'G="git add"; $G AGENTS.md',
        'T="/a b/tee"; "$T" AGENTS.md',
    ],
)
def test_known_command_line_in_a_variable_is_judged_as_that_command(primary: Path, command: str):
    """Defect class: a writer is missed because its variable holds a command line or a path with a space."""
    code, output = _decide(primary, command, primary)
    assert code == 2, output


def test_agy_denial_names_the_unresolved_program(primary: Path):
    """Defect class: AGY gets no denial object, so it runs an unresolved program on the primary."""
    code, output = _decide(primary, "$UNSET AGENTS.md", primary, agy=True)
    answer = json.loads(output)
    assert (code, answer["decision"]) == (0, "deny")
    assert "'$UNSET'" in answer["reason"]


@pytest.mark.parametrize(
    "command",
    [
        '"$EDITOR" "../dir?1/archive report.txt"',
        '"$EDITOR" "../outside/draft > report.txt"',
        "$EDITOR ../'dir*'/notes.md",
        'tee "../dir?1/archive.txt"',
        r"tee ../dir\?1/archive.txt",
        "P='?'; $EDITOR \"../mai$P/AGENTS.md\"",
        '"$EDITOR" "../dir{a,b}/archive report.txt"',
        'tee "../dir{a,b}/x"',
    ],
)
def test_quoted_pattern_outside_the_primary_is_one_literal_path(primary: Path, command: str):
    """Defect class: a quoted ``?``/``*`` is read as a glob, so a literal path outside the primary is refused."""
    code, output = _decide(primary, command, primary)
    assert code == 0, output


@pytest.mark.parametrize(
    "command",
    [
        "$EDITOR ../mai?/AGENTS.md",
        '$EDITOR "../mai"?/AGENTS.md',
        'tee "../mai"?/AGENTS.md',
        "P='?'; tee ../mai$P/AGENTS.md",
        "P='?'; $EDITOR ../mai$P/AGENTS.md",
        "$EDITOR ../{main,x}/AGENTS.md",
    ],
)
def test_unquoted_pattern_that_may_match_the_primary_stays_refused(primary: Path, command: str):
    """Defect class: a partly quoted or expanded pattern is taken as literal and reaches the primary."""
    code, output = _decide(primary, command, primary)
    assert code == 2, output


@pytest.mark.parametrize(
    "command",
    [
        "$UNSET -c 'rm {parent}/mai?/AGENTS.md'",
        '"$UNSET" -c "rm {parent}/mai?/AGENTS.md"',
        "$UNSET -c 'rm {parent}/[m]ain/AGENTS.md'",
        "$UNSET -c 'rm {parent}/@(main)/AGENTS.md'",
        "$UNSET -c 'rm {parent}/\"main\"/AGENTS.md'",
        "$UNSET -c 'rm {parent}/ma\\in/AGENTS.md'",
        "$UNSET -c 'rm {parent}/\"mai\"?/AGENTS.md$X'",
    ],
)
def test_script_operand_reaching_the_primary_from_a_worktree_is_refused(primary: Path, command: str):
    """Defect class: a script's own pattern, quoting or escape is read as literal text and reaches the primary."""
    code, output = _decide(primary, command.replace("{parent}", str(primary.parent)), primary / DISPATCH)
    assert code == 2, output
    assert "[unresolved_executable_word]" in output


@pytest.mark.parametrize(
    "command",
    [
        "$UNSET -c 'echo x > {parent}/dir?1/new.txt'",
        "$UNSET -c 'rm \"{parent}/mai?/AGENTS.md\"'",
        "$UNSET -c 'open(\"{parent}/mai?/AGENTS.md\")'",
    ],
)
def test_script_operand_that_cannot_reach_the_primary_is_allowed(primary: Path, command: str):
    """Defect class: a script path that matches nothing, or that the script quotes, is refused as a pattern."""
    code, output = _decide(primary, command.replace("{parent}", str(primary.parent)), primary / DISPATCH)
    assert code == 0, output


@pytest.mark.parametrize(
    ("command", "allowed"),
    [
        # A double-quoted known value is one word, even with spaces.
        ('F="{parent}/archive AGENTS.md"; "$EDITOR" "$F"', True),
        ('D="{parent}/archive"; "$EDITOR" "$D AGENTS.md"', True),
        ('ARGS="{parent}/archive AGENTS.md"; "$EDITOR" $ARGS', False),
        ('F="{primary}/dir x/AGENTS.md"; "$EDITOR" "$F"', False),
        ('D="{parent}/archive"; "$EDITOR" "$D $UNSET"', False),
        # Quoted braces and patterns in option values, after bundled short flags.
        ('"$EDITOR" -o"{parent}/dir{a,b}/archive AGENTS.md"', True),
        # ``-a b/...`` is one reading of the bundle, and it lands in the primary.
        ('"$EDITOR" -ab"{parent}/dir?1/archive AGENTS.md"', False),
        ('"$EDITOR" -o="{parent}/dir?1/archive AGENTS.md"', True),
        ('"$EDITOR" -ab"{primary}/AGENTS.md"', False),
        ('"$EDITOR" -o{parent}/mai?/archive', False),
        ('"$EDITOR" -o"{parent}/dir?1/archive {primary}/AGENTS.md"', False),
    ],
)
def test_quoted_operand_of_an_unresolved_program_is_one_word(primary: Path, command: str, allowed: bool):
    """Defect class: a quoted operand is split or globbed into a fabricated primary path, or a real one is missed."""
    text = command.replace("{parent}", str(primary.parent)).replace("{primary}", str(primary))
    code, output = _decide(primary, text, primary)
    assert code == (0 if allowed else 2), output


@pytest.mark.parametrize(("command", "allowed"), [('"$LU_PYTHON" -m tool docs', True), ("$LU_PYTHON AGENTS.md", False)])
def test_interpreter_path_with_pattern_characters(primary: Path, command: str, allowed: bool):
    """Defect class: a quoted interpreter path with brackets is read as a pattern, or an unquoted one as literal."""
    code, output = _decide(primary, command, primary, env={"LU_PYTHON": "/opt/run[1]/bin/python3"})
    assert code == (0 if allowed else 2), output


MARKERS = [chr(code) for code in range(0xE000, 0xE00E)]


@pytest.mark.parametrize("marker", MARKERS, ids=[f"U+{ord(marker):04X}" for marker in MARKERS])
def test_literal_marker_character_cannot_change_the_checked_path(primary: Path, marker: str):
    """Defect class: a character the guard uses as a marker is dropped or rewritten, so it checks another path."""
    beside_worktree = f"{DISPATCH}{marker}/notes.md"
    for command, env in (
        (f"tee {beside_worktree}", {}),
        (f'tee "{beside_worktree}"', {}),
        (f"D='{DISPATCH}{marker}'; tee \"$D/notes.md\"", {}),
        ("tee ~/notes.md", {"HOME": f"{primary}/{DISPATCH}{marker}"}),
        (f'case esac{marker} in "esac") tee {beside_worktree};; esac', {}),
    ):
        code, output = _decide(primary, command, primary, env=env)
        assert code == 2, (command, output)


def test_marker_character_in_document_text_is_allowed(primary: Path):
    """Defect class: text that names no path is refused because it holds a marker character."""
    code, output = _decide(primary, "cat <<'EOF'\nicon \ue00d\nEOF", primary)
    assert code == 0, output


@pytest.mark.parametrize("command", ["$(command -v stat) time", "$(command -v stat) if", "echo $(date) [[ && $T AGENTS.md"])
def test_word_after_a_substitution_is_an_operand_not_a_reserved_word(primary: Path, command: str):
    """Defect class: ``time`` or ``[[`` after ``$(...)`` is read as shell syntax and hides an unresolved program."""
    code, output = _decide(primary, command, primary)
    assert code == 2, output
    assert "unresolved_executable_word" in output


@pytest.mark.parametrize("command", [
    'case $(uname) in Linux) "$LU_PYTHON" -m tool docs;; esac',
    'if [[ $(uname) == Linux ]]; then "$LU_PYTHON" -m tool docs; fi',
    'echo $(date); time "$LU_PYTHON" -m tool docs',
    'echo $(date) && [[ -n x ]] && "$LU_PYTHON" -m tool docs',
    'for f in $(ls docs); do "$LU_PYTHON" -m tool "$f"; done',
])
def test_reserved_words_still_work_around_a_substitution(primary: Path, command: str):
    """Defect class: a compound command that contains ``$(...)`` is refused because its syntax is read as operands."""
    code, output = _decide(primary, command, primary)
    assert code == 0, output
