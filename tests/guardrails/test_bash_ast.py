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
    "append and array": "A=1; A+=2; p a $A; B=(x y); p b $B; B[0]=z; p c $B; C=1; export C+=2; p d $C",
    "here-document": "A=1; cat <<X\n$(p a $A)\nX\n",
    "home": "p a ~/x \"~/x\" ~",
    "redirections": "A=1; p a >/dev/null; p b $A 2>&1 </dev/null z",
    # A builtin that names its variable in another way, or not at all.
    "read without a name": "REPLY=1; read <<< 2; p a $REPLY; MAPFILE=1; mapfile -t <<< 2; p b $MAPFILE",
    "attached option value": "A=1; printf -vA 2; p a $A; B=1; read -aB <<< 2; p b $B",
    "option value is no name": 'A=1; read -t "$((1+1))" -r B <<< 2; p a $A $B',
    "quoted builtin and name": "A=1; for i in 1 2; do p a $A; 'read' \"A\" <<< 2; done; B=1; \\unset B; p b z $B",
    "computed name in a loop": "A=1; N=A; for i in 1 2; do p a $A; read $N <<< 2; done",
    "computed name in a function": "N=A; f() { read $N <<< 2; }; A=1; f; p a $A",
    "name with a computed value": 'A=1; B=1; X=2; export "A=$X"; p a $A $B',
    "getopts": "set -- -x 5; OPTARG=1; O=1; getopts x: O; p a $OPTARG $O $OPTIND",
    # Bash itself sets the variable.
    "set by the shell": "_=1; true 2; p a $_; PWD=/a; cd /; p b $PWD; [[ ab =~ b ]]; p c $BASH_REMATCH; RANDOM=x; p d $RANDOM",
    "descriptor variable": "A=1; exec {A}>/dev/null; p a $A; B=1; { :; } {B}>/dev/null; p b $B",
    "coprocess": "N_PID=1; coproc N { :; }; p a $N_PID",
    "select": "PS3=; select A in x y; do p a z $A; break; done <<< 9; p b $REPLY",
    # Review of the second version.
    "computed option": 'A=1; printf "${MODE:--v}" A 2; p a $A',
    "closed descriptor": "A=1; exec 2>&-; { A=2; } >&2 || :; p a $A",
    "sourced field separator": ". /dev/stdin <<< 'IFS=:'; A=x:y; p a $A",
    "sourced attribute": '. /dev/stdin <<< "declare -i A"; A=2+3; p a "$A"',
    "indirect default": "N=A; : ${!N:=2}; p a $A",
    # Text that runs later, or under another rule.
    "eval by another spelling": "A=1; for i in 1 2; do p a $A; \\eval A=2; done; B=1; E=eval; f() { $E B=2; }; f; p b $B",
    "eval in a function": "f() { 'eval' \"$1\"; }; A=1; f A=2; p a $A",
    "trap before a command": "trap 'A=2' DEBUG; A=1; p a $A",
    "trap on a signal": "trap 'A=2' USR1; A=1; kill -USR1 $$; p a $A",
    "eval of known text": "A=1; eval 'B=2; A=$B'; p a $A $B; C='D=3'; eval $C; p b $D; X='eval $X'; eval \"$X\" 2>/dev/null; p c $X",
    "sourced text": ". /dev/stdin <<< 'A=2'; p a $A; B=1; p b $B; f() { p c $C; }; C=1; . /dev/stdin <<< 'C=2'; f",
    "nameref set later": "declare -n R=A; A=1; R=2; p a $A",
    "nameref in a function": "f() { local -n R=$1; R=2; }; A=1; f A; p a $A",
    "readonly": "readonly A=1\nA=2\np a $A\ndeclare -r B=1\nB=2\np b $B\nC=1\nreadonly C\nC=2\np c $C",
    "last pipeline step": "shopt -s lastpipe; A=1; echo 2 | read A; p a $A",
    "posix mode": "set -o posix; A=1; A=2 :; p a $A",
    "alias": "shopt -s expand_aliases\nalias q='A=2'\nA=1\nq\np a $A",
    # Order and scope.
    "values that change places": "A=1; B=2; for i in 1 2 3; do C=$A; A=$B; B=$C; p a $A $B; done",
    "steps that fail": "A=1; true && { A=2; false; } || A=3; p a $A; ! { A=4; false; }; p b $A",
    "test that falls through": "case a in a) A=1;;& *) p a z $A;; esac; p b $A",
    "local variable": "A=1; f() { local A; p a z $A; A=2; }; f; p b $A",
    "assignment for a function": "f() { p a z $A; }; A=1 f; A=2; f; F=f; $F",
    "field separator in a function": "f() { IFS=b; }; A=1b2; f; p a $A; g() { p b $A; }; IFS=1 g",
    # What a word becomes.
    "tilde after equals": "p a of=~/x --o=~/y; A=/b:~/x; p b \"$A\"; B=/x; p c ~/$B ~$B ~/\"$B\" ~\"/x\"",
    "other white space": "A='x\u00a0y'; p a $A",
    # Review of the first version: forms that gave an old value or another word.
    "prefix assignment without a program": "A=1; E=; A=2 $E; p a $A; B=1; B=2 $UNSET; p b $B",
    "prefix assignment for eval": "A=1; A=2 eval 'B=$A'; p a $B",
    "attached option values": "A=1; read -pprompt A <<< 2; p a $A; B=1; read -dn B <<< 2n3; p b $B; C=1; mapfile -dn C <<< 2n3; p c $C",
    "option that takes a name": "A=1; N=A; read -a \"$N\" <<< 2; p a $A",
    "mapfile callback": "A=1; mapfile -c 1 -C 'unset A #' <<< x; p a z $A",
    "eval after two dashes": "A=1; eval -- A=2; p a $A",
    "quoted declaration": "A=1; builtin declare -n R=A; R=2; p a $A; B=1; 'export' x=$(echo '1 B=2'); p b $B; C=1; export \"y\"=$(echo '1 C=2'); p c $C",
    "sourced text before a fallthrough": "A=1; case a in a) . /dev/stdin <<< 'A=2' ;& b) p a $A;; esac",
    "several programs after command": "A=1; if [ $$ -gt 0 ]; then C=read; else C=echo; fi; command $C \"$(echo A)\" <<< 2; p a $A; for C in 1 2 3 4 5 6 7 8 read; do $C \"$(echo B)\" <<< 2; B=1; done 2>/dev/null; p b $B",
    "decrement at the start of a word": "A=1; [[ 0 -eq --A ]]; p a $A; B=1; builtin let '--B'; p b $B",
    "home of the account": "unset HOME; p a ~/x; HOME=/tmp",
    "patterns": "B='a]'; cd /tmp && cd \"$(mktemp -d)\" && touch ax a ]; p a [$B\"x\"; p b []a]; p c {a{x},b} {a,\"b\"}; rm ax a ]; rmdir \"$PWD\"",
    "names the shell sets": "PIPESTATUS=5; true; p a $PIPESTATUS; BASH_SUBSHELL=9; (p b $BASH_SUBSHELL); UID=7; p c $UID; A=1; exec {A[0]}>/dev/null; p d $A",
    "declaration with several names": "A=1; export A=2 B=$A; p a $A \"$B\"; export C={a,b}; p b $C; D=1; local D=2; p c $D",
    "redirection that fails": "A=1; { A=2; } < /missing/x; p a $A; A=3 > /missing/x; p b $A",
    # Review of the third version.
    "printf that counts": "A=1; printf 'hey%n' A; p a $A",
    "printf that counts into a computed name": "A=1; printf -v OUT 'hey%n' \"${N:-A}\"; p a $A",
    "posix mode by a variable": "POSIXLY_CORRECT=1; A=1; A=2 :; p a $A of=$A",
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
            assert any(word.pattern or None in value for word in words for value in word.values), (argv, words)
            continue
        for actual, word in zip(argv, words, strict=True):
            assert (actual,) in word.values or word.pattern or any(None in value for value in word.values), (argv, words)


def _texts(script: str, **inherited: str) -> list[list[str | None]]:
    return [[word.text for word in found.words] for found in bash_ast.commands(script, cwd="/w", inherited=inherited)]


def test_values_the_shell_must_hold_are_reported():
    """Defect class: a value every path sets is reported as unknown, so a safe command looks unsafe."""
    script = 'A=1; B="$A"/x; p "$B" ${P:-q}; if c; then C=2; else C=2; fi; p $C; f() { p $A; }; for i in 3; do p $i; done'
    assert _texts(script, P="/v/python") == [["p", "1/x", "/v/python"], ["c"], ["p", "2"], ["p", "1"], ["p", "3"]]


def test_common_script_headers_leave_later_values_known():
    """Defect class: a cleanup trap, a ``read`` loop or a ``.`` operand makes every program of a script unknown."""
    loop = "while IFS= read -r -d '' x; do :; done < f"
    for header in ("trap 'rm -rf \"$D\"; exit $?' EXIT INT TERM", "set -euo pipefail", loop, '"$(git x)/tool" --repo .', "printf '%s' \"$X\"", "printf -v Y '%-5.1f%% %(%F)T n\\n' 1", "wait $!", "cd / && cd usr", "unset B"):
        assert _texts(f"{header}; A=1; export A; p $A")[-1] == ["p", "1"], header


def test_a_builtin_in_any_other_form_makes_every_variable_unknown():
    """Defect class: a form nobody thought of is trusted, so an old value or directory is reported as known."""
    for form in (
        "source .venv/bin/activate", 'eval "$(ssh-agent)"', 'printf "${M:--v}" B x', 'printf -v "$N" x', "printf 'x%n' B", "printf -v B '%-3ln' C", 'printf "x$X" B', 'N=B; read "$N"', "read -Z B", "set -k", "set $X", "shopt -s nullglob",
        "wait -p B 1", "mapfile -C f B", "command -h cd /", "command -p cd /", "builtin export B=1", "enable -n cd", "alias b=c", "compgen -V B -W x", "N=B; : ${!N:=2}", 'export "B$N=1"', 'trap "$X"',
    ):
        found = bash_ast.commands(f"A=1; {form}; A=1; p $A", cwd="/", inherited={}, environment=())[-1]
        assert (found.words[1].text, found.cwd) == (None, None), form


def test_a_command_in_a_declaration_is_reported_once():
    """Defect class: the caller judges or rewrites one command twice."""
    assert _texts("export A=$(a) B=x") == [["a"]]


def test_words_after_a_substitution_belong_to_the_command_around_it():
    """Defect class: a word after ``$(...)`` is read as the start of a new command."""
    assert _texts('$X "$(date)" time [[ y') == [["date"], [None, None, "time", "[[", "y"]]
    # Each command is reported once, also inside a home directory, an index or a default.
    assert _texts("~/$(a) ${X[$(b)]} ${Y:-$(c)}", HOME="/h") == [["a"], ["b"], ["c"], [None, None, None]]


def test_directory_follows_cd_and_is_unknown_when_it_may_change(tmp_path: Path):
    """Defect class: a relative path is judged from a directory the command has left."""
    a = tmp_path.resolve() / "a"
    (a / "b").mkdir(parents=True)
    script = "cd a; p; (cd b; p); p; cd $X; p; cd ./b; p; cd /; for i in 1 2; do p; cd usr; done; p"
    found = bash_ast.commands(script, cwd=str(a.parent), inherited={}, environment=())
    assert [command.cwd for command in found if command.words[0].text == "p"] == [str(a), str(a / "b"), str(a), *[None] * 4]
    # ``cd`` into a missing directory fails, and the next command runs where it was.
    assert bash_ast.commands("cd missing; p", cwd=str(a), inherited={})[-1].cwd is None


def test_directory_is_the_one_bash_changes_to(tmp_path: Path):
    """Defect class: a link, an option or a function moves the shell to another directory than the reported one."""
    root = tmp_path.resolve()
    (root / "a/b").mkdir(parents=True)
    (root / "link").symlink_to("a/b")
    steps = ("cd link", "cd link; cd ..", "cd -P link; cd ..", "pushd -n a", "pushd a", "cd a; cd -", "C=cd; f() { $C a; }; f", "eval cd a", "trap 'cd a' USR1; kill -USR1 $$; :", "cd a | :", "cd -- a", "read CDPATH <<< $PWD/a; cd b",
        "mkdir -p b; CDPATH=$PWD/a cd b", "case x in x) cd a;& y) :;; esac", "shopt -s lastpipe; : | cd a", "cd a -- || :", "E=; C=echo; [ -d a ] && C=cd; $E $C a",
        "command $(echo) cd a", "cd() { :; }; cd a", "command -h cd a || :", "cd a/missing/.. || :", "exec 2>&-; cd a >&2 || :", "exec 3>&2-; cd a >&2 || :", "exec 3<&1-; cd a >&1 || :", "mkdir -m 0 closed; cd closed || :; rmdir $OLDPWD/closed closed", "cd a >/missing/x || :", "eval -- cd a", "command -pv cd a", "mapfile -c 1 -C 'cd a #' <<< x")
    known = 0
    for step in steps:
        done = subprocess.run(["bash", "-c", f"{{ {step}; }} >/dev/null; pwd -P"], cwd=root, check=True, capture_output=True, text=True, timeout=20)
        reported = bash_ast.commands(f"{step}; p", cwd=str(root), inherited={}, environment=())[-1].cwd
        assert reported is None or os.path.realpath(reported) == done.stdout.strip(), step
        known += reported is not None
    assert known == 6  # ``cd link``, ``pushd a``, ``eval cd a``, ``cd a | :``, ``cd -- a`` and ``eval -- cd a``
    # ``CDPATH`` may be set when the caller does not say which variables exist.
    assert bash_ast.commands("cd a; p", cwd=str(root), inherited={})[-1].cwd is None
    # A function runs in the directory of its call.
    assert bash_ast.commands("f() { p; }; cd a; f", cwd=str(root), inherited={})[0].cwd is None


def test_broken_parser_and_broken_text_are_told_apart(tmp_path: Path):
    """Defect class: a missing parser looks like a syntax error, so the caller blames the command."""
    with pytest.raises(bash_ast.BashParseError, match="reached EOF"):
        bash_ast.parse('echo "$(date"')
    for text in ("echo \0", "echo \ud800", "echo 'x\r\ny'", "echo x\ry"):  # the parser would drop the ``\r`` that Bash keeps
        with pytest.raises(bash_ast.BashParseError):
            bash_ast.parse(text)
    odd = tmp_path / "odd"
    odd.write_text("#!/bin/sh\necho '{\"Type\":\"File\",\"Stmts\":[1]}'\n", encoding="utf-8")
    odd.chmod(0o755)
    with patch("machinery_shfmt.shfmt_path", return_value=odd), pytest.raises(bash_ast.ParserUnavailable):
        bash_ast.commands("echo", cwd="/", inherited={})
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


def test_a_program_with_several_values_is_reported_once_for_each():
    """Defect class: ``$T`` is reported as one program although an earlier step may have failed."""
    script = "c && T='tee -a'; $T x; for i in p q; do $i; done"
    first, tee, loop = bash_ast.commands(script, cwd="/", inherited={}, environment=())
    assert [[word.text for word in words] for words in (tee.words, *tee.others)] == [["tee", "-a", "x"], ["x"]]
    assert [words[0].text for words in (first.words, loop.words, *loop.others)] == ["c", "p", "q"]
    # Without the names of the environment the variable may hold anything at the start.
    assert bash_ast.commands(script, cwd="/", inherited={})[1].words[0].text is None
