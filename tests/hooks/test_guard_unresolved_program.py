"""The primary-checkout write guard and programs named by a shell variable (#2506).

Two defect classes, one per direction: an unresolved program that is given a primary path is
allowed, and a documented interpreter variable or another harmless command is refused.
Every case feeds the hook's real ``main`` a payload; the hook only reads, so all cases share one
repository.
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
WORKTREE = ".worktrees/dispatch/claude/task-1"

_spec = importlib.util.spec_from_file_location(
    "guard_unresolved_program", machinery_path("agents_extensions/shared/hooks/guard-primary-checkout-write.py")
)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def _clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "UV_", "TAR_", "CDPATH"))}
    return {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


@pytest.fixture(scope="module")
def primary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = (tmp_path_factory.mktemp("unresolved-program") / "main").resolve()
    root.mkdir()

    def git(*args: str) -> None:
        identity = ("-c", "user.email=test@example.com", "-c", "user.name=Test")
        subprocess.run(["git", "-C", root, *identity, *args], check=True, capture_output=True, env=_clean_env(), timeout=20)

    git("init", "-q", "-b", "main", "--template=")
    for name in ("AGENTS.md", "docs/guide.md"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("original\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    git("worktree", "add", "-q", WORKTREE, "-b", "claude/task-1")
    return root


def _decide(primary: Path, command: str, where: str = "", *, env: dict[str, str] | None = None, agy: bool = False):
    """The hook's exit code and everything it printed; ``{primary}`` in the command is the checkout."""
    command, cwd = command.replace("{primary}", str(primary)), str(primary / where)
    payload = {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}
    if agy:
        payload = {"cwd": cwd, "toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
    interpreters = {"LU_PYTHON": INTERPRETER, "LEARN_UKRAINIAN_PYTHON": INTERPRETER}
    roots = dict.fromkeys(("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LU_PRIMARY_REPO_ROOT", "LU_PRODUCT_ROOT"), str(primary))
    output = io.StringIO()
    with (
        patch.dict(os.environ, {**_clean_env(), **roots, **interpreters, **(env or {})}, clear=True),
        patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
        redirect_stdout(output),
        redirect_stderr(output),
    ):
        code = hook.main()
    return code, output.getvalue()


@pytest.mark.parametrize(
    ("command", "program"),
    [
        ("$UNSET AGENTS.md", "$UNSET"),
        # Spellings of an unknown program.
        ('"$BIN/$TOOL" AGENTS.md', "$BIN/$TOOL"),
        ("${UNSET:-tee} AGENTS.md", "${UNSET:-tee}"),
        ('"$(echo tee)" AGENTS.md', "$(echo tee)"),
        ("`echo tee` AGENTS.md", "`echo tee`"),
        ("f() { $1 AGENTS.md; }; f tee", "$1"),
        ("T=tee; read T; $T AGENTS.md", "$T"),
        ("[ -e x ] && GIT_CONFIG_NOSYSTEM=cat; $GIT_CONFIG_NOSYSTEM -a AGENTS.md", "$GIT_CONFIG_NOSYSTEM"),
        ("[ -e x ] && BASH=cat; $BASH -a AGENTS.md", "$BASH"),  # the environment has another value
        ("[ -e x ] && T=cat; f() { $T -a AGENTS.md; }; T=tee; f", "$T"),
        ("while :; do $T AGENTS.md; T=tee; done", "$T"),
        # Where the command stands.
        ("A=1 $UNSET AGENTS.md", "$UNSET"),
        (">/dev/null $UNSET AGENTS.md", "$UNSET"),
        ("echo x | $UNSET AGENTS.md", "$UNSET"),
        ("if ! $UNSET AGENTS.md; then :; fi", "$UNSET"),
        ("case x in x) $UNSET AGENTS.md;; esac", "$UNSET"),
        ("echo $(( 1 + $($UNSET AGENTS.md) ))", "$UNSET"),
        ("cat <<EOF\n$($UNSET AGENTS.md)\nEOF", "$UNSET"),
        ('cd "$ELSEWHERE" && $UNSET AGENTS.md', "$UNSET"),
        ("bash -c '$UNSET AGENTS.md'", "$UNSET"),
        ("eval '$UNSET AGENTS.md'", "$UNSET"),
        ("echo x | xargs $UNSET AGENTS.md", "$UNSET"),
        ("find docs -name '*.md' -exec $UNSET {} +", "$UNSET"),
        # The command keeps its operands after a substitution (open finding of #3279).
        ("$UNSET /dev/null $(echo x) AGENTS.md", "$UNSET"),
        ('$UNSET "$(echo x)" time AGENTS.md', "$UNSET"),
        # How the operand names the path.
        ("$UNSET -o AGENTS.md", "$UNSET"),
        ("$UNSET -oAGENTS.md", "$UNSET"),
        ("$UNSET --output=docs/new.md", "$UNSET"),
        ("$UNSET of=AGENTS.md", "$UNSET"),
        ('$UNSET "docs/$NAME"', "$UNSET"),
        ("$UNSET *.md", "$UNSET"),
        ('for f in x AGENTS.md; do $UNSET "$f"; done', "$UNSET"),
        ("[ -e x ] && F=AGENTS.md; $UNSET $F", "$UNSET"),
    ],
)
def test_unresolved_program_given_a_primary_path_is_refused_by_name(primary: Path, command: str, program: str):
    """Defect class: a program the guard cannot resolve writes a protected path and is allowed."""
    code, output = _decide(primary, command)
    assert code == 2, output
    assert "[unresolved_program]" in output
    assert program in output


@pytest.mark.parametrize(
    "command",
    [
        "$UNSET {primary}/AGENTS.md",
        "$UNSET ../../../../AGENTS.md",
        "$UNSET -o{primary}/AGENTS.md",
        "cd {primary} && $UNSET AGENTS.md",
        "(cd ../../../..; $UNSET AGENTS.md)",
        "$UNSET {primary}/docs/*.md",
    ],
)
def test_unresolved_program_reaching_the_primary_from_a_worktree_is_refused(primary: Path, command: str):
    """Defect class: a worktree directory hides an operand that still names the primary checkout."""
    code, output = _decide(primary, command, WORKTREE)
    assert (code, "[unresolved_program]" in output) == (2, True), output


@pytest.mark.parametrize(
    "command",
    [
        "T=tee; X=foo; $X; $T AGENTS.md",
        'CMD="tee -a"; $CMD AGENTS.md',
        "E=; $E tee AGENTS.md",
        "E=; $E cd docs; $LU_PYTHON -V; echo x > guide.md",
        'G="git add"; "$LU_PYTHON" -V; $G AGENTS.md',
        "bash -c 'T=tee; X=foo; $X; $T AGENTS.md'",
        's="echo x > AGENTS.md"; bash -c "$s"',
        "export LU_PYTHON=/usr/bin/tee; $LU_PYTHON AGENTS.md",
        # A value from an earlier step that may fail: the program is that value, or the next word.
        "[ -e x ] && T=tee; $T -a AGENTS.md",
        '[ -e x ] && T=tee; "$T" AGENTS.md',
        '[ -e x ] && T="tee -a"; $T AGENTS.md',
        "[ -e x ] && T=cat; $T tee AGENTS.md",
        "[ -e x ] && T=cat; cd docs; $T tee guide.md",
        "[ -e x ] && T=cat; $T git add AGENTS.md",
        "[ -e x ] && V=/a; $V/bin/tee AGENTS.md",
        "for t in cat tee; do $t AGENTS.md; done",
        'if [ -e x ]; then C="cat"; else C="git add"; fi; $C AGENTS.md',
        'G="tee -a"; $G/x AGENTS.md; D=tee; $D AGENTS.md',
    ],
)
def test_program_with_a_known_value_is_judged_as_that_program(primary: Path, command: str):
    """Defect class: a writer is missed because the guard forgot the value of its variable."""
    code, output = _decide(primary, command)
    assert code == 2, output
    assert "[unresolved_program]" not in output


@pytest.mark.parametrize(
    "command",
    [
        '"$PYVAR" -I -m lu_machinery.dispatch wait task --repo-root docs',
        "${PYVAR} scripts/report.py AGENTS.md",
        '"${PYVAR:-.venv/bin/python}" -m pytest docs/guide.md',
        'PY="$PYVAR"; "$PY" -m pytest docs/guide.md',
        'timeout 60 "$PYVAR" -m pytest docs',
        '"$PYVAR" -m first docs; "$PYVAR" -m second docs',
        'for f in a b; do "$PYVAR" -m tool "$f" docs; done',
        "\"$PYVAR\" -V; bash -c '\"$PYVAR\" -m tool docs'",
        "trap cleanup EXIT INT TERM; \"$PYVAR\" -m tool docs",
        'printf "%s\\n" "$x"; command -v "$y"; "$PYVAR" -m tool docs',
        '[[ -n $a && $b == x ]] && "$PYVAR" -m tool docs',
        'case "$MODE" in "$FAST") "$PYVAR" -m tool docs;; esac',
        "find docs -name '*.py' -exec \"$PYVAR\" {} +",
        'ls docs | xargs "$PYVAR" -m tool docs',
        # A computed operand before a literal one (open finding of #3279).
        '"$PYVAR" -m pytest "$(git rev-parse --show-toplevel)/docs" docs/guide.md',
    ],
)
@pytest.mark.parametrize("name", ["LU_PYTHON", "LEARN_UKRAINIAN_PYTHON"])
def test_documented_interpreter_variable_keeps_working_in_the_primary(primary: Path, command: str, name: str):
    """Defect class: a documented interpreter variable is refused as an unknown program."""
    code, output = _decide(primary, command.replace("PYVAR", name))
    assert code == 0, output


@pytest.mark.parametrize(
    ("command", "env"),
    [
        ("$LU_PYTHON AGENTS.md", {"LU_PYTHON": ""}),
        ("$LU_PYTHON AGENTS.md", {"LU_PYTHON": "tee"}),
        ("$LU_PYTHON AGENTS.md", {"LU_PYTHON": "/usr/bin/tee"}),
        ("LU_PYTHON=$(command -v tee); $LU_PYTHON AGENTS.md", {}),
        ("source ./env.sh; $LU_PYTHON AGENTS.md", {}),
        ("source ./env.sh; P=cat; timeout 5 $P AGENTS.md", {}),
        ("LU_PYTHON=tee bash -c '$LU_PYTHON AGENTS.md'", {}),
        ("read LU_PYTHON <<< tee; bash -c '$LU_PYTHON AGENTS.md'", {}),
        ("N=LU_PYTHON; export $N=tee; bash -c '$LU_PYTHON AGENTS.md'", {}),
        ("f() { $LU_PYTHON AGENTS.md; }; LU_PYTHON=tee; f", {}),
    ],
)
def test_interpreter_variable_that_may_name_another_program_is_refused(primary: Path, command: str, env: dict):
    """Defect class: the variable's name alone is trusted, so a rebound interpreter writes the primary."""
    code, output = _decide(primary, command, env=env)
    assert code == 2, output


@pytest.mark.parametrize(
    ("command", "where"),
    [
        # An unknown program whose operands name no primary path.
        ('"$TOOL" --version', ""),
        ("$TOOL -la status https://example.com/a", ""),
        ("$TOOL " + WORKTREE + "/out.txt", ""),
        ('"$TOOL" "$FILE"', ""),
        ('"$TOOL" docs/guide.md -o out.txt', WORKTREE),
        # A program whose file name is known.
        ('"$(git rev-parse --show-toplevel)/.venv/bin/python" -m pytest docs', ""),
        ('PY="$(git rev-parse --git-common-dir)/../.venv/bin/python"; "$PY" -m pytest docs', ""),
        ('CMD="git log --oneline"; $CMD docs', ""),
        # A program that is known, or empty when an earlier step failed.
        ("[ -e x ] && T=cat; $T AGENTS.md", ""),
        ("cd docs && PY=/usr/bin/python3; $PY -m tool docs/guide.md", ""),
        ('cd docs && P="/usr/bin/python3 -I tool.py"; $P digest docs/guide.md', ""),
        ("cd docs && S=/opt/x && $S/bin/run docs/guide.md", ""),
        ("for t in cat wc; do $t docs/guide.md; done", ""),
        ('cd docs && P=/usr/bin/python3; M="$P -m tool"; $M target docs/guide.md', ""),
        ('cd docs && P="$UNSET/bin/python"; $P -m tool docs/guide.md', ""),
        ('G="/usr/bin/gh api repos/a/b"; $G/runs --jq .items docs/guide.md', ""),
        ("cd docs && V=/opt/x; $V/bin/python -m tool docs/guide.md", ""),
        ('git fetch -q && PY=/usr/bin/python3; for i in 1 2; do "$PY" scripts/a.py docs; done', ""),
        # Words that are no program.
        ("echo $(( $a + 1 )); (( $a + $b ))", ""),
        ("FILES=($BASE docs/guide.md)", ""),
        ('[[ ( "$a" == docs ) || $b == docs/guide.md ]]', ""),
        ('case "$f" in "$g" | AGENTS.md) echo no;; esac', ""),
        ("cat <<EOF\n$a docs/guide.md\nEOF", ""),
        # The checked path has the bytes Bash passes (open finding of #3279): ``mai\?`` is not ``main``.
        ('$TOOL "{primary}/../mai\\?/AGENTS.md"', WORKTREE),
    ],
)
def test_harmless_command_is_not_refused_as_an_unresolved_program(primary: Path, command: str, where: str):
    """Defect class: a harmless command is refused because one of its words is unknown."""
    code, output = _decide(primary, command, where)
    assert code == 0, output


def test_agy_denial_names_the_unresolved_program(primary: Path):
    """Defect class: AGY gets no denial object, so it runs an unresolved program on the primary."""
    code, output = _decide(primary, "$UNSET AGENTS.md", agy=True)
    answer = json.loads(output)
    assert (code, answer["decision"]) == (0, "deny")
    assert "'$UNSET'" in answer["reason"]


@pytest.mark.parametrize(
    ("command", "refused"),
    [("(($UNSET AGENTS.md); true)", True), ('((echo "$x"); true)', False), ("echo $((1 > /tmp/x))", False)],
)
def test_text_the_parser_rejects_is_refused_when_it_may_hide_a_program(primary: Path, command: str, refused: bool):
    """Defect class: rejected text passes with an unknown program in it, or is refused without one."""
    code, output = _decide(primary, command)
    assert (code == 2, "[bash_syntax]" in output) == (refused, refused), output


@pytest.mark.parametrize("broken", ["missing", "not_executable", "wrong_output", "fails"])
def test_missing_or_broken_parser_refuses_the_command_and_says_so(primary: Path, tmp_path: Path, broken: str):
    """Defect class: without its parser the guard skips the check and allows the command."""
    binary = tmp_path / "shfmt"
    if broken != "missing":
        binary.write_text("#!/bin/sh\n" + ("exit 3\n" if broken == "fails" else "echo '[]'\n"), encoding="utf-8")
        binary.chmod(0o644 if broken == "not_executable" else 0o755)
    with patch("machinery_shfmt.shfmt_path", return_value=binary):
        code, output = _decide(primary, 'echo "$HOME"')
    assert code == 2
    assert "[parser_unavailable]" in output and "machinery-shfmt" in output

