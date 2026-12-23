"""What ``bash_ast`` reports about a command, compared with what Bash passes to its programs."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.guardrails import bash_ast

# ``p ID WORD...`` prints its arguments. Every ID is used once in a script.
SCRIPTS = {
    "order": "A=1; p a $A; A=2; p b $A; unset A; p c $A",
    "quotes": r"""A='x y'; p a "$A" $A 'q$A' "a\?b" "a\$b" c\ d "e\"f" """,
    "assignment keeps spaces": 'A="x y"; B=$A; p a "$B"; export C=$A; p b "$C"',
    "empty": 'E=; p a $E z; p b "$E" z; $E p c z',
    "program in a variable": 'P="p a"; $P z; Q=p; "$Q" b $P',
    "default": 'L=1; p a ${L:-2} "${L-3}"; L=; p b "${L:-4}"; p c "${L-4}"',
    "and or": "true && A=1; false && B=1; p a $A $B; C=1 || C=2; p b $C; false || D=3 && p c $D",
    "branches": "if false; then A=1; else A=2; fi; p a $A; case x in y) B=1;; *) B=2;; esac; p b $B",
    "case falls through": "S=0; case a in a) S=1;& b) p a $S;; esac",
    "subshell": "A=1; (A=2; p a $A); p b $A; A=3 | p c $A; p d $A; echo $(A=4; p e $A); p f $A",
    "background": "A=1; { A=2; p a $A; } & wait; p b $A",
    "for": "for f in x 'y z' w; do p a \"$f\"; done; p b $f",
    "for repeats": "A=1; for i in 1 2; do p a $A; A=2; done; p b $A",
    "break": "A=1; while :; do A=2; break; A=1; done; p a $A",
    "eval in a loop": "A=1; for i in 1 2; do p a $A; eval A=2; done",
    "function": "A=1; B=1; f() { p a $A $B $1; B=3; }; B=2; f 9; p b $B",
    "function moves": "f() { cd /; }; f; p a $A",
    "arithmetic": "A=1; ((A++)); p a $A; B=1; p b $((B=5)); p c $B; let C=7; p d $C; D=${X[E=2]}; p e $E",
    "integer attribute": "declare -i N; N=1+1; p a $N; declare -u U; U=x; p b $U; declare V=ok; p c $V",
    "arithmetic in a test": "A=1; [[ 1 -eq A++ ]]; p a $A; B=1; [[ -v X[B=2] ]]; p b $B; C=1; [ -v 'X[C=2]' ]; p c $C",
    "arithmetic in a word": "A=1; let 'A=5'; p a $A; B=1; C='B=5'; ((C)); p b $B; D=1; read 'X[D=2]' <<< 1; p c $D",
    "computed name": "A=1; K=A; export \"$K=2\"; p a $A; O=-i; declare $O N; N=1+1; p b $N",
    "nameref": "A=1; B=1; declare -n R=A; R=2; p a $A $B",
    "read and printf": "A=1; read A <<< 2; p a $A; printf -v A 3; p b $A; printf '%s' A >/dev/null; p c $A",
    "assigning expansion": ": ${A:=1}; p a $A; A=; B=${A:=2}; p b $A",
    "prefix assignment": "A=1; A=2 true; p a $A; A=3 p b $A",
    "field separator": "A=abc; IFS=b; p a $A; p b \"$A\"",
    "field separator for read": "A=ab; while IFS=b read -r x; do p a $A; done <<< 1",
    "append and array": "A=1; A+=2; p a $A; B=(x y); p b $B; B[0]=z; p c $B",
    "here-document": "A=1; cat <<X\n$(p a $A)\nX\n",
    "home": "p a ~/x \"~/x\" ~",
    "redirections": "A=1; p a >/dev/null; p b $A 2>&1 </dev/null z",
}


@pytest.mark.parametrize("script", SCRIPTS.values(), ids=SCRIPTS.keys())
def test_reported_words_are_the_words_bash_passes(script: str, tmp_path: Path):
    """Defect class: a value is reported as known although Bash passes the program another one."""
    stub = tmp_path / "p"
    stub.write_text("#!/bin/sh\nprintf '%s\\037' \"$@\" >> \"$LOG\"; printf '\\n' >> \"$LOG\"\n", encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "log"
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": "/h", "LOG": str(log)}
    subprocess.run([shutil.which("bash") or "bash", "-c", script], env=env, check=False, timeout=20, capture_output=True)
    passed = [line.split("\037")[:-1] for line in log.read_text(encoding="utf-8").splitlines()]
    assert passed

    reported = {}
    for command in bash_ast.commands(script, cwd="/", inherited={"HOME": "/h"}):
        words = command.words[1:]
        if words and command.words[0].text == "p":
            reported[words[0].text] = words
    for argv in passed:
        words = reported[argv[0]]
        if len(words) != len(argv):  # only an unquoted unknown word may split or vanish
            assert any(None in value for word in words for value in word.values), (argv, words)
            continue
        for actual, word in zip(argv, words, strict=True):
            assert (actual,) in word.values or any(None in value for value in word.values), (argv, words)


def _texts(script: str, **inherited: str) -> list[list[str | None]]:
    return [[word.text for word in found.words] for found in bash_ast.commands(script, cwd="/w", inherited=inherited)]


def test_values_the_shell_must_hold_are_reported():
    """Defect class: a value every path sets is reported as unknown, so a safe command looks unsafe."""
    script = 'A=1; B="$A"/x; p "$B" ${P:-q}; if c; then C=2; else C=2; fi; p $C; f() { p $A; }; for i in 3; do p $i; done'
    assert _texts(script, P="/v/python") == [["p", "1/x", "/v/python"], ["c"], ["p", "2"], ["p", "1"], ["p", "3"]]


def test_words_after_a_substitution_belong_to_the_command_around_it():
    """Defect class: a word after ``$(...)`` is read as the start of a new command."""
    assert _texts('$X "$(date)" time [[ y') == [["date"], [None, None, "time", "[[", "y"]]


def test_directory_follows_cd_and_is_unknown_when_it_may_change(tmp_path: Path):
    """Defect class: a relative path is judged from a directory the command has left."""
    a = tmp_path.resolve() / "a"
    (a / "b").mkdir(parents=True)
    script = "cd a; p; (cd b; p); p; cd $X; p; cd ./b; p; cd /; for i in 1 2; do p; cd usr; done; p"
    found = bash_ast.commands(script, cwd=str(a.parent), inherited={})
    assert [command.cwd for command in found if command.words[0].text == "p"] == [str(a), str(a / "b"), str(a), *[None] * 4]
    # ``cd`` into a missing directory fails, and the next command runs where it was.
    assert bash_ast.commands("cd missing; p", cwd=str(a), inherited={})[-1].cwd is None


def test_broken_parser_and_broken_text_are_told_apart(tmp_path: Path):
    """Defect class: a missing parser looks like a syntax error, so the caller blames the command."""
    with pytest.raises(bash_ast.BashParseError, match="reached EOF"):
        bash_ast.parse('echo "$(date"')
    for text in ("echo \0", "echo \ud800"):
        with pytest.raises(bash_ast.BashParseError):
            bash_ast.parse(text)
    with patch("machinery_shfmt.shfmt_path", return_value=tmp_path / "missing"), pytest.raises(bash_ast.ParserUnavailable):
        bash_ast.parse("echo")


def test_parser_comes_from_the_installed_package_not_from_path(tmp_path: Path):
    """Defect class: a ``shfmt`` that a worker puts first on PATH decides what the guard sees."""
    (tmp_path / "shfmt").write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
    (tmp_path / "shfmt").chmod(0o755)
    with patch.dict(os.environ, {"PATH": str(tmp_path)}):
        assert _texts("echo a") == [["echo", "a"]]


def test_long_command_chains_are_read():
    """Defect class: a long but flat command exhausts the recursion limit and is refused."""
    assert len(_texts(" && ".join(["true"] * 150) + "; " + "; ".join(["true"] * 3000))) == 3150
