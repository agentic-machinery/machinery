"""Shell-variable write targets in the primary-checkout write guard (#2497).

Drives the hook's real entry point against a fresh primary checkout on ``main``
with a registered dispatch worktree, covering three defect classes:

* provably safe variable target refused (AC-01): a single literal assignment
  earlier in the same ``&&`` chain, or a variable kept known across a command
  word that expands to a known plain executable path containing ``/``;
* unresolvable or attack-class target allowed (AC-01 / AC-03): chain-boundary
  escapes, command wrappers (literal or variable-named, with or without
  interleaved redirects), ``readonly``/``declare``/``typeset``/``local``,
  variable re-assignment, dynamic/quoted clobberers, and backgrounded lists;
* refusal hides the unresolved expansion or an accepted way to write the same
  file (AC-02).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from agents_extensions.shared.hooks.shell_shlex import split_operator_run
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.scratch import ensure_scratch_root

HOOK_PATH = machinery_path("agents_extensions/shared/hooks/guard-primary-checkout-write.py")
WORKTREE = ".worktrees/dispatch/claude/task-1"


def _load_hook():
    spec = importlib.util.spec_from_file_location("guard_primary_checkout_write_2497", HOOK_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = _load_hook()


def _clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "LU_", "LEARN_"))}
    env.pop("BASH_ENV", None)
    env.pop("CDPATH", None)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=_clean_env(), timeout=10)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main", "--template=")
    (main / "curriculum").mkdir()
    (main / "curriculum" / "tracked.md").write_text("original\n", encoding="utf-8")
    _git(main, "add", "curriculum/tracked.md")
    _git(main, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "-m", "init")
    _git(main, "worktree", "add", "-q", WORKTREE, "-b", "claude/task-1")
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(main))
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(main))
    return main


@pytest.fixture
def outside() -> Iterator[Path]:
    """A task-scratch stand-in outside every Git checkout (pytest's basetemp may sit in one)."""
    with tempfile.TemporaryDirectory(prefix="guard-2497-", dir=ensure_scratch_root()) as path:
        yield Path(path).resolve()


def _bash(
    repo: Path, outside: Path, command: str, *, from_primary: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run the hook's real ``main`` on a Bash payload from the dispatch worktree or primary checkout."""
    command = command.replace("<out>", str(outside)).replace("<primary>", str(repo))
    cwd = repo if from_primary else repo / WORKTREE
    payload = {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}
    stdout, stderr = io.StringIO(), io.StringIO()
    env = {
        **_clean_env(),
        "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": str(repo),
        "LU_PRODUCT_ROOT": str(repo),
        "LU_TASK_SCRATCH": str(outside),
        "TMPDIR": str(outside),
    }
    with (
        chdir(repo),
        patch.object(hook, "_protected_repo_anchor", return_value=repo),
        patch.dict(os.environ, env, clear=True),
        patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        returncode = hook.main()
    return subprocess.CompletedProcess(
        [sys.executable, str(HOOK_PATH)], returncode, stdout.getvalue(), stderr.getvalue()
    )


def _explanation(result: subprocess.CompletedProcess[str]) -> str:
    """The refusal after its first line, which only quotes the raw target back."""
    return result.stderr.partition("\n")[2]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            'd=curriculum && a=<out> && o="$a/build" && mkdir -p "$o" && '
            'for f in "$d"/x.{a,b}; do if test -f "$f"; then cp "$f" "$o/"; fi; done && sha256sum "$o"/* > "$o/SUMS"',
            id="and-chain-compound-loop",
        ),
        pytest.param(
            'nl -ba x | sed -n 1p && a=<out> && gh run view 1 --json status > "$a/ci-1.json"',
            id="and-chain-after-pipeline",
        ),
        pytest.param(
            'date -u &&\nart=<out> &&\ncurl -fsS http://localhost/x > "$art/monitor.json"',
            id="and-chain-multiline",
        ),
        pytest.param("true && export S=<out> && echo x > $S/f", id="and-chain-plain-export"),
        pytest.param("true && S=<out> && (true || echo x > $S/f)", id="and-chain-subshell"),
        pytest.param("true && S=<out> && cmd | tee $S/f && next", id="and-chain-pipeline-stage"),
        pytest.param(
            'pp=/usr/bin/python3\n"$pp" "$LU_TASK_SCRATCH/r.py" a &&\n'
            'PYTHONPATH="$LU_TASK_SCRATCH:$PWD" "$pp" "$LU_TASK_SCRATCH/v.py" > "$LU_TASK_SCRATCH/verify.log"',
            id="known-absolute-exec-path",
        ),
        pytest.param(
            'set -euo pipefail\nproj=.venv/bin/python\na=<out>/L2\n"$proj" v.py "$a/fixtures" | tee "$a/e.json" | jq .',
            id="known-relative-exec-path",
        ),
        pytest.param('S=<out>; printf \'%s\\n\' "$S" > "$S/out.txt"', id="printf-without-v-flag"),
        pytest.param(
            'mode=dev; case "$mode" in dev) echo ok;; esac && echo x > "$LU_TASK_SCRATCH/out.txt"',
            id="case-selector-variable",
        ),
        pytest.param(
            'S=<out>; case x in\n  a) echo ok;;\n  *.py|*.sh) echo py;;\nesac\necho x > "$S/out.txt"',
            id="case-glob-pattern-multiarm",
        ),
        pytest.param(
            'S=<out>; case x in (*.py) echo py;; esac; echo x > "$S/out.txt"',
            id="case-optional-paren-pattern",
        ),
        pytest.param(
            'S=<out>; (( (${#mode} + 1) > 0 )); echo x > "$S/out.txt"',
            id="arith-readonly-length",
        ),
        pytest.param(
            'for env in dev prod; do echo ok; done && echo x > "$LU_TASK_SCRATCH/out.txt"',
            id="for-wrapper-named-loop-var",
        ),
    ],
)
def test_provably_safe_variable_target_is_not_refused(repo: Path, outside: Path, command: str):
    """Defect class: a provably safe shell-variable write target is refused (#2497 AC-01)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "command",
    [
        # Chain-end boundaries: a later command can run even if the assignment never ran.
        pytest.param("true && S=<out> && cmd; echo x > $S/curriculum/tracked.md", id="chain-ended-by-semicolon"),
        pytest.param("false && S=<out> && cmd || echo x > $S/curriculum/tracked.md", id="chain-ended-by-or"),
        pytest.param("true && S=<out> && cmd & echo x > $S/curriculum/tracked.md", id="chain-ended-by-background"),
        pytest.param("true && S=<out>\necho x > $S/curriculum/tracked.md", id="chain-ended-by-newline"),
        pytest.param("S=<out> && true & echo x > $S/curriculum/tracked.md", id="backgrounded-and-or-list"),
        # Assignments not guaranteed to precede the later command.
        pytest.param("false || S=<out> && echo x > $S/curriculum/tracked.md", id="or-preceded-assignment"),
        pytest.param("true && S=<out> | echo x > $S/curriculum/tracked.md", id="pipeline-bound-assignment"),
        pytest.param(
            "if true && S=<out> && cmd; then echo x > $S/curriculum/tracked.md; fi",
            id="compound-condition-assignment",
        ),
        pytest.param(
            "true && S=<out> && for f in x y; do echo x > $S/curriculum/tracked.md; S=<primary>; done",
            id="loop-rebinds-chain-var",
        ),
        pytest.param("true && ! S=<out> && echo x > $S/curriculum/tracked.md", id="negated-assignment"),
        pytest.param("true && ! export S=<out> && echo x > $S/curriculum/tracked.md", id="negated-export"),
        # Unprovable expansion kinds.
        pytest.param('for slug in a b; do echo x > "$LU_TASK_SCRATCH/v-$slug.json"; done', id="loop-variable"),
        pytest.param('head=$(git rev-parse HEAD) && echo x > "<out>/pytest-$head.txt"', id="command-substitution"),
    ],
)
def test_chain_boundary_and_unprovable_expansions_stay_refused(repo: Path, outside: Path, command: str):
    """Defect class: a chain-scoped, backgrounded or unprovable variable leaks into a write target (#2497 AC-01)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "[unresolved_shell_variable]" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        # Round-3 F1 attack class: command wrappers (literal and variable-named, with and without
        # redirects before options) and non-plain dynamic command words must invalidate bindings.
        pytest.param(
            "C=command; S=<out>; $C > /dev/null -p export S=<primary>; echo x > $S/curriculum/tracked.md",
            id="dynamic-command-redirect-before-p",
        ),
        pytest.param(
            "S=<out>; command > /dev/null -p export S=<primary>; echo x > $S/curriculum/tracked.md",
            id="literal-command-redirect-before-p",
        ),
        pytest.param(
            "S=<out>; builtin export S=<primary>; echo x > $S/curriculum/tracked.md",
            id="literal-builtin-wrapper",
        ),
        pytest.param("S=<out>; exec 3>/dev/null; echo x > $S/curriculum/tracked.md", id="literal-exec-wrapper"),
        pytest.param("S=<out>; env true; echo x > $S/curriculum/tracked.md", id="literal-env-wrapper"),
        pytest.param("E=/usr/bin/env; S=<out>; $E true; echo x > $S/curriculum/tracked.md", id="dynamic-env-path"),
        pytest.param("S=<out>; sudo true; echo x > $S/curriculum/tracked.md", id="literal-sudo-wrapper"),
        pytest.param("S=<out>; nice true; echo x > $S/curriculum/tracked.md", id="literal-nice-wrapper"),
        pytest.param("S=<out>; timeout 5 true; echo x > $S/curriculum/tracked.md", id="literal-timeout-wrapper"),
        pytest.param("S=<out>; xargs echo < /dev/null; echo x > $S/curriculum/tracked.md", id="literal-xargs-wrapper"),
        pytest.param("E=export; S=<out>; $E S=<primary>; echo x > $S/curriculum/tracked.md", id="bare-dynamic-export"),
        pytest.param("E=eval; S=<out>; $E 'S=<primary>'; echo x > $S/curriculum/tracked.md", id="bare-dynamic-eval"),
        pytest.param("E=; S=<out>; $E export S=<primary>; echo x > $S/curriculum/tracked.md", id="empty-dynamic-cmd"),
        pytest.param("P=/usr/bin/py*; S=<out>; $P; echo x > $S/curriculum/tracked.md", id="glob-dynamic-cmd"),
        pytest.param(
            'echo "$UNKNOWN_PROGRAM" && "$UNKNOWN_PROGRAM" x; echo x > "$LU_TASK_SCRATCH/f"',
            id="unknown-dynamic-cmd",
        ),
        pytest.param(
            "HOME=/usr/bin/env; S=<out>; ~; echo x > $S/curriculum/tracked.md",
            id="tilde-expands-to-wrapper",
        ),
        pytest.param(
            "HOME=export; S=<out>; ~ S=<primary>; echo x > $S/curriculum/tracked.md",
            id="tilde-expands-to-export",
        ),
        pytest.param(
            "S=<out>; > /dev/null S=<primary>; echo x > $S/curriculum/tracked.md",
            id="redirect-before-pure-assignment",
        ),
    ],
)
def test_wrapper_and_dynamic_command_attack_class_stays_refused(repo: Path, outside: Path, command: str):
    """Defect class: command wrapper, redirect-before-option or dynamic command word bypasses variable guard."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "[unresolved_shell_variable]" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        # Round-3 F2 attack class: readonly/declare/typeset/local, re-assignment, export options/
        # quoted forms, opaque builtins, implicit builtin destinations, stateful tildes, and
        # dynamic/quoted/arithmetic clobberers must fail closed.
        pytest.param("readonly S=<out>; echo x > $S/f", id="readonly-single"),
        pytest.param(
            "readonly S=<primary>; export S=<out>; echo x > $S/curriculum/tracked.md",
            id="readonly-then-export",
        ),
        pytest.param("declare -l S; S=/TMP/OUT; echo x > $S/f", id="declare-lowercase-transform"),
        pytest.param("typeset -r S=<primary>; S=<out>; echo x > $S/curriculum/tracked.md", id="typeset-readonly"),
        pytest.param("local S=<out>; echo x > $S/f", id="local-declaration"),
        pytest.param(
            "eval 'readonly S=<primary>'; export S=<out>; echo x > $S/curriculum/tracked.md",
            id="opaque-eval-before-export",
        ),
        pytest.param(
            "source env.sh; S=<out>; echo x > $S/curriculum/tracked.md",
            id="opaque-source-before-assign",
        ),
        pytest.param("S=<primary>; S=<out>; echo x > $S/curriculum/tracked.md", id="plain-reassignment"),
        pytest.param("export S=<primary> S=<out>; echo x > $S/curriculum/tracked.md", id="export-same-cmd-reassign"),
        pytest.param("export -f S=<out>; echo x > $S/f", id="export-function-flag"),
        pytest.param('export "S=<primary>"; S=<out>; echo x > $S/curriculum/tracked.md', id="export-quoted-operand"),
        pytest.param("S=<primary>; unset S; S=<out>; echo x > $S/curriculum/tracked.md", id="unset-then-reassign"),
        pytest.param('S=<out>; N=S; unset "$N"; echo x > $S/curriculum/tracked.md', id="dynamic-unset"),
        pytest.param('S=<out>; N=S; read "$N" <<< <primary>; echo x > $S/curriculum/tracked.md', id="dynamic-read"),
        pytest.param(
            "REPLY=<out>; read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md",
            id="read-implicit-reply",
        ),
        pytest.param(
            "REPLY=<out>; ( ( read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md ) )",
            id="nested-subshell-command-side-effect",
        ),
        pytest.param(
            "REPLY=<out>; ((read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md); true)",
            id="adjacent-dparen-backtrack-subshell",
        ),
        pytest.param(
            "REPLY=<out>; ((read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md) && true)",
            id="adjacent-dparen-and-backtrack-subshell",
        ),
        pytest.param(
            "REPLY=<out>; echo $((read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md); true)",
            id="dollar-dparen-backtrack-subshell",
        ),
        pytest.param(
            "REPLY=<out>; (((read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md); true); true)",
            id="triple-paren-outer-backtrack-subshell",
        ),
        pytest.param(
            'REPLY=<out>; (( read -r <<< <primary> && echo "))" && echo x > $REPLY/curriculum/tracked.md ); true)',
            id="adjacent-dparen-quoted-close-subshell",
        ),
        pytest.param(
            "REPLY=<out>; (( $(read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md) > 0 ))",
            id="arith-cmdsubst-side-effect",
        ),
        pytest.param(
            "S=<out>; case a in a) unset S; echo x > $S/curriculum/tracked.md;; esac",
            id="case-arm-body-side-effect",
        ),
        pytest.param(
            "S=<out>; case a in (a|b) unset S; echo x > $S/curriculum/tracked.md;; esac",
            id="case-arm-body-optparen-side-effect",
        ),
        pytest.param(
            'S=<out>; case a in "a") "unset" S; echo x > $S/curriculum/tracked.md;; esac',
            id="case-arm-body-quoted-builtin-side-effect",
        ),
        pytest.param(
            "S=<out>; case a in a) echo A;& b) unset S; echo x > $S/curriculum/tracked.md;; esac",
            id="case-fallthrough-arm-body-side-effect",
        ),
        pytest.param(
            "S=<out>; case a in a) echo A;;& a) unset S; echo x > $S/curriculum/tracked.md;; esac",
            id="case-resume-arm-body-side-effect",
        ),
        pytest.param(
            "REPLY=<out>; case x in $(read -r <<< <primary>; echo x > $REPLY/curriculum/tracked.md)) echo ok;; esac",
            id="case-pattern-cmdsubst-side-effect",
        ),
        pytest.param(
            'S=<out>; for name in "${S:=<primary>}"; do echo ok; done; echo x > $S/curriculum/tracked.md',
            id="for-list-param-assign-side-effect",
        ),
        pytest.param(
            "REPLY=<out>; select name in a b; do echo x > $REPLY/curriculum/tracked.md; done",
            id="select-implicit-reply",
        ),
        pytest.param(
            "MAPFILE=<out>; mapfile -t <<< <primary>; echo x > $MAPFILE/curriculum/tracked.md",
            id="mapfile-implicit-dest",
        ),
        pytest.param(
            "OPTARG=<out>; getopts 'a:' opt -a <primary>; echo x > $OPTARG/curriculum/tracked.md",
            id="getopts-implicit-optarg",
        ),
        pytest.param(
            "OPTIND=<out>; getopts 'a' opt -a; echo x > $OPTIND/curriculum/tracked.md",
            id="getopts-implicit-optind",
        ),
        pytest.param(
            "PWD=<out>; cd <primary>; echo x > $PWD/curriculum/tracked.md",
            id="cd-implicit-pwd",
        ),
        pytest.param(
            "_=<out>; true <primary>; echo x > $_/curriculum/tracked.md",
            id="underscore-self-mutating-var",
        ),
        pytest.param("S=~+; echo x > $S/curriculum/tracked.md", id="stateful-tilde-plus-assign"),
        pytest.param("S=~-; echo x > $S/curriculum/tracked.md", id="stateful-tilde-minus-assign"),
        pytest.param("true && S=~0 && echo x > $S/curriculum/tracked.md", id="stateful-tilde-dirstack-chain"),
        pytest.param("echo x > ~+/curriculum/tracked.md", id="stateful-tilde-plus-direct"),
        pytest.param(
            'S=<out>; N=S; printf -v "$N" %s <primary>; echo x > $S/curriculum/tracked.md',
            id="dynamic-printf-v",
        ),
        pytest.param(
            'S=<out>; OPT=-v; printf "$OPT" S %s <primary>; echo x > $S/curriculum/tracked.md',
            id="dynamic-printf-option",
        ),
        pytest.param('S=<out>; let "S=1"; echo x > $S/curriculum/tracked.md', id="quoted-let"),
        pytest.param('S=<out>; echo "$((S=1))"; echo x > $S/curriculum/tracked.md', id="quoted-arith-assign"),
        pytest.param('S=<out>; echo "${S=1}"; echo x > $S/curriculum/tracked.md', id="quoted-param-assign"),
        pytest.param("S=<out>; echo $((++S)); echo x > $S/curriculum/tracked.md", id="arith-preinc"),
        pytest.param("S=<out>; (( 0 < ++S )); echo x > $S/curriculum/tracked.md", id="arith-cmd-redirect-like-preinc"),
        pytest.param("S=<out>; (( a=++S )); echo x > $S/curriculum/tracked.md", id="arith-assign-rhs-preinc"),
        pytest.param("S=<out>; (( a=1,S=2 )); echo x > $S/curriculum/tracked.md", id="arith-comma-assign"),
        pytest.param("S=<out>; (( a[S|=1]=0 )); echo x > $S/curriculum/tracked.md", id="arith-bitor-assign-subscript"),
        pytest.param("S=<out>; (( S <<= 1 )); echo x > $S/curriculum/tracked.md", id="arith-lshift-assign"),
        pytest.param("S=<out>; (( 1 + $(( S = 1 )) )); echo x > $S/curriculum/tracked.md", id="nested-dollar-arith-assign"),
        pytest.param('S=<out>; a="S=0"; (( a > 0 )); echo x > $S/curriculum/tracked.md', id="arith-indirect-var-eval"),
        pytest.param("S=<out>; (( UNKNOWN_ARITH > 0 )); echo x > $S/curriculum/tracked.md", id="arith-unknown-var-eval"),
        pytest.param('S=<out>; a="S=0"; echo $(( a )); echo x > $S/curriculum/tracked.md', id="dollar-arith-indirect-var-eval"),
        pytest.param(
            'S=<out>; a="S=0"; echo "$(( a ))"; echo x > $S/curriculum/tracked.md',
            id="quoted-dollar-arith-indirect-var-eval",
        ),
        pytest.param('S=<out>; a="S=0"; echo "$[ a ]"; echo x > $S/curriculum/tracked.md', id="bracket-arith-indirect-var-eval"),
        pytest.param('S=<out>; a="S=0"; let a; echo x > $S/curriculum/tracked.md', id="let-indirect-var-eval"),
        pytest.param('S=<out>; a="S=0"; [[ a -eq 0 ]]; echo x > $S/curriculum/tracked.md', id="cond-expr-indirect-var-eval"),
        pytest.param(
            'S=<out>; a="S=0"; echo "${x:a:1}"; echo x > $S/curriculum/tracked.md',
            id="param-slice-indirect-var-eval",
        ),
        pytest.param(
            'S=<out>; a="S=0"; echo "${arr[a]}"; echo x > $S/curriculum/tracked.md',
            id="param-subscript-indirect-var-eval",
        ),
        pytest.param(
            'S=<out>; echo "${UNSET:-${a[S=1]}}"; echo x > $S/curriculum/tracked.md',
            id="nested-default-array-subscript",
        ),
        pytest.param(
            'S=<out>; a="S=1"; echo "${x:-${y:-${z:a:1}}}"; echo x > $S/curriculum/tracked.md',
            id="depth3-nested-parameter-slice",
        ),
        pytest.param(
            'S=<out>; echo "${a[b[S=1]]}"; echo x > $S/curriculum/tracked.md',
            id="nested-bracket-array-subscript",
        ),
        pytest.param(
            'S=<out>; echo "${S[$[0]]:=<primary>}"; echo x > $S/curriculum/tracked.md',
            id="nested-bracket-assign-expansion",
        ),
        pytest.param(
            'S=<out>; ref="a[S=1]"; echo "${!ref}"; echo x > $S/curriculum/tracked.md',
            id="indirect-dereference-subscript",
        ),
        pytest.param(
            'S=<out>; p="\\$((S=1))"; echo "${p@P}"; echo x > $S/curriculum/tracked.md',
            id="prompt-transform-arith",
        ),
        pytest.param(
            'S=<out>; echo "${@:S=1:1}"; echo x > $S/curriculum/tracked.md',
            id="positional-param-slice",
        ),
        pytest.param(
            'S=<out>; n=1; n0="S=1"; echo "$(( n$((0)) ))"; echo x > $S/curriculum/tracked.md',
            id="arith-token-paste-expansion",
        ),
        pytest.param(
            'S=<out>; let -- "1 + 1" "S=1"; echo x > $S/curriculum/tracked.md',
            id="let-second-operand-mutates",
        ),
        pytest.param(
            'S=<out>; let "1 + $(( S = 1 ))"; echo x > $S/curriculum/tracked.md',
            id="let-nested-arith-mutates",
        ),
        pytest.param("S=<out>; echo ${a[S=1]}; echo x > $S/curriculum/tracked.md", id="array-subscript-arith-assign"),
        pytest.param("S=<out>; [[ ++S -ge 0 ]]; echo x > $S/curriculum/tracked.md", id="cond-expr-arith-preinc"),
        pytest.param(
            "HOME=-v; S=<out>; printf ~ S %s <primary>; echo x > $S/curriculum/tracked.md",
            id="tilde-printf-v",
        ),
        pytest.param(
            "HOME=S; S=<out>; unset ~; echo x > $S/curriculum/tracked.md",
            id="tilde-unset",
        ),
        pytest.param(
            "export FOO=<out> B=$FOO; echo x > $B/curriculum/tracked.md",
            id="export-multi-operand-order",
        ),
        pytest.param(
            "S=<out>:~; echo x > $S/curriculum/tracked.md",
            id="colon-tilde-assignment",
        ),
        pytest.param(
            "f() { S=<primary>; }; S=<out>; f; echo x > $S/curriculum/tracked.md",
            id="function-defined-before-assign",
        ),
        pytest.param(
            "shopt -s expand_aliases; alias x='export S=<primary>'; S=<out>; x; echo x > $S/curriculum/tracked.md",
            id="shopt-alias-rebind",
        ),
    ],
)
def test_readonly_declaration_reassignment_and_clobberer_attack_class_stays_refused(
    repo: Path, outside: Path, command: str
):
    """Defect class: readonly/declare/re-assignment/clobberer allows a spoofed safe variable target."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "[unresolved_shell_variable]" in result.stderr


@pytest.mark.parametrize(
    ("command", "named", "example"),
    [
        pytest.param(
            'for slug in a b; do echo x > "$LU_TASK_SCRATCH/v-$slug.json"; done',
            "$slug",
            "<out>/v-<value of $slug>.json",
            id="loop-variable-with-resolved-prefix",
        ),
        pytest.param(
            'h=$(git rev-parse HEAD) && echo x > "<out>/p-${h:0:12}.txt"',
            "${h:0:12}",
            "<out>/p-<value of ${h:0:12}>.txt",
            id="parameter-slice",
        ),
        pytest.param('echo x > "$(pwd)/f"', "command substitution", None, id="command-substitution"),
        pytest.param('date -u &&\nart=<out>\ncp a "$art/rp/"', "$art", "<value of $art>/rp/", id="broken-chain"),
        pytest.param("readonly S=<out>; echo x > $S/out.txt", "$S", "<value of $S>/out.txt", id="readonly-refusal"),
        pytest.param(
            "S=<out>; env true; echo x > $S/out.txt",
            "$S",
            "<value of $S>/out.txt",
            id="post-wrapper-refusal",
        ),
    ],
)
def test_refusal_names_the_unresolved_expansion_and_an_accepted_form(
    repo: Path, outside: Path, command: str, named: str, example: str | None
):
    """Defect class: a refusal hides the unresolved expansion or omits an accepted literal form (#2497 AC-02)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    body = _explanation(result)
    assert named in body
    assert "Accepted:" in body
    if example is not None:
        assert example.replace("<out>", str(outside)) in body


@pytest.mark.parametrize(
    ("command", "target"),
    [
        pytest.param('d=$(pwd); cd "$d" && echo x > release.log', "release.log", id="cd-unresolved"),
        pytest.param('pushd "$d"; cp a release.txt', "release.txt", id="pushd-unresolved"),
        pytest.param(
            'for d in a; do git -C "$d" archive -o release.tar HEAD; done',
            "release.tar",
            id="git-dash-c-archive",
        ),
        pytest.param('cd "$d"; cd sub; echo x > release.log', "release.log", id="cd-unresolved-then-relative"),
        pytest.param(
            'pushd "$d"; pushd <out>; popd; echo x > release.log',
            "release.log",
            id="pushd-popd-stack",
        ),
        pytest.param("cd \"$d\"; sh -c 'echo x > release.log'", "release.log", id="nested-sh"),
        pytest.param("cd \"$d\"; eval 'cp a release.txt'", "release.txt", id="nested-eval"),
        pytest.param('cd "$d"; coproc cp a release.txt', "release.txt", id="nested-coproc"),
        pytest.param('UV_WORKING_DIR="$d" uv run tee report.log', "report.log", id="uv-working-dir-inline"),
        pytest.param('export UV_WORKING_DIR="$d"; uv run tee report.log', "report.log", id="uv-working-dir-export"),
        pytest.param('export UV_WORKING_DIR+="$d"; uv run tee report.log', "report.log", id="uv-working-dir-export-append"),
        pytest.param(
            'export UV_WORKING_DIR="$d"; export UV_WORKING_DIR+="/sub"; uv run tee report.log',
            "report.log",
            id="uv-working-dir-set-then-literal-append",
        ),
        pytest.param('UV_WORKING_DIR+="$d" uv run tee report.log', "report.log", id="uv-working-dir-inline-append"),
        pytest.param('UV_WORKING_DIR="$d" uv run bash -c "tee report.log"', "report.log", id="uv-working-dir-nested-sh"),
    ],
)
def test_unknown_working_directory_refusal_names_its_variable(repo: Path, outside: Path, command: str, target: str):
    """Defect class: a relative write after unresolved cd/pushd/git -C hides the directory variable (#2497 AC-02)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    body = _explanation(result)
    assert "$d" in body
    assert f"<absolute task directory>/{target}" in body


@pytest.mark.parametrize(
    ("command", "reason", "named", "accepted"),
    [
        pytest.param(
            'cd "$d"; git add f',
            "[undecidable_git_cwd_after_cd]",
            "$d",
            "git -C <absolute task worktree>",
            id="git-after-cd",
        ),
        pytest.param(
            "cd \"$d\"; bash -c 'git add f'",
            "[undecidable_git_cwd_after_cd]",
            "$d",
            "git -C <absolute task worktree>",
            id="nested-bash-git-after-cd",
        ),
        pytest.param(
            "for d in a; do git -C $d add f; done",
            "[unresolved_shell_variable]",
            "$d",
            "Accepted:",
            id="git-dash-c-unresolved",
        ),
        pytest.param(
            'eval "$CMD"',
            "[undecidable_eval_primary_target]",
            "$CMD",
            "Accepted:",
            id="eval-unresolved-script",
        ),
        pytest.param(
            'bash -c "$CMD"',
            "[undecidable_shell_script_target]",
            "$CMD",
            "Accepted:",
            id="bash-c-unresolved-script",
        ),
        pytest.param(
            'export UV_WORKING_DIR+="$d"; uv run git add f',
            "[undecidable_git_cwd_after_cd]",
            "$d",
            "git -C <absolute task worktree>",
            id="uv-working-dir-append-git",
        ),
    ],
)
def test_git_and_nested_script_refusals_name_the_unresolved_variable(
    repo: Path, outside: Path, command: str, reason: str, named: str, accepted: str
):
    """Defect class: a Git-mediated or dynamic eval/sh -c refusal hides its unresolved variable (#2497 AC-02)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert reason in result.stderr
    body = _explanation(result)
    assert named in body
    assert accepted in body


def test_unparsable_command_refusal_says_so(repo: Path, outside: Path):
    """Defect class: a tokenizer failure leaks an internal sentinel name instead of reporting parse failure."""
    result = _bash(repo, outside, "echo x > \"$LU_TASK_SCRATCH/a.yaml'")
    assert result.returncode == 2, result.stderr
    body = _explanation(result)
    assert "could not parse" in body
    assert "__UNDECIDABLE_SHELL_PARSE__" not in body


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("S=/out; $'export' S=/primary; echo x > $S/f", id="ansi-c-export"),
        pytest.param("S=/out; printf $'-v' S %s /primary; echo x > $S/f", id="ansi-c-printf-v"),
        pytest.param("S=/out; unset $'S'; echo x > $S/f", id="ansi-c-unset"),
    ],
)
def test_ansi_c_words_fail_closed_in_expander(command: str):
    """Defect class: ANSI-C quoted command or clobberer words bypass _Expander dynamic-word detection."""
    segments = hook._expanded_segments(command, inherit=False)
    target = segments[-1][-1]
    assert target.unresolved_at == 0, str(target)


def test_split_operator_run_keeps_all_bash_case_terminators_intact():
    """Defect class: shared operator splitter breaks Bash case fall-through terminators ;& and ;;& (#2497 F13)."""
    assert split_operator_run(";;") == [";;"]
    assert split_operator_run(";&") == [";&"]
    assert split_operator_run(";;&") == [";;&"]
    assert split_operator_run(");;&(") == [")", ";;&", "("]
    assert split_operator_run(");&(") == [")", ";&", "("]


@pytest.mark.parametrize(
    "command",
    [
        # F11/F19: pure arithmetic comparisons, shifts, and quoted/unquoted $((...)) from protected primary cwd.
        pytest.param(
            'n=5; S=<out>; (( n > 0 && n >> 1 && n << 1 && (n + 1) > 0 && (n & 1) )); '
            '(( ${#S} >= 1 && ${#S} <= 999 && ${#S} == 10 && ${#S} != 0 )); (((n+1) > 0)); '
            '[[ ${#TMPDIR} -gt 0 ]]; echo x > "$S/out.txt"',
            id="primary-cwd-arith-comparisons-and-shifts",
        ),
        pytest.param(
            'n=5; S=<out>; echo $(( n > 0 )) $(( ${#S} >= 1 )) "$(( ${#TMPDIR} > 0 ))"; '
            'echo x > "$S/out.txt" && echo y > "$TMPDIR/arith.log"',
            id="primary-cwd-dollar-arith-comparisons",
        ),
        pytest.param(
            'S=<out>; echo "$(( 1 + $(( 2 )) ))" "$[ 1 + $[ 2 ] ]" $(( 1 + $(( 2 )) )); '
            '(( 1 + $(( 2 )) > 0 )); echo "${UNSET:-${a[1 + 2]}}"; echo x > "$S/out.txt"',
            id="primary-cwd-nested-readonly-arith",
        ),
        pytest.param(
            'n=5; S=<out>; let "1 + 1"; let 1+1; let -- "n + ${#TMPDIR} > 0"; '
            'let "1 + $(( 2 ))"; echo $(echo a) env foo; < $(echo /dev/null) wc -l; '
            'echo x > "$S/out.txt"',
            id="primary-cwd-readonly-let-and-subst-tails",
        ),
        pytest.param(
            'for (( i=2; i>0; i-- )); do echo ok; done; '
            'for (( i=0; i <= ${#LU_TASK_SCRATCH}; i++ )) do echo ok; done; echo x > "<out>/for-arith.txt"',
            id="primary-cwd-for-arith-no-spurious-redirect",
        ),
        pytest.param(
            'for ((;;)); do break; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
            id="primary-cwd-for-arith-empty-clauses",
        ),
        # F11/F14: case selectors, writer-named/assignment-like/keyword/quoted-esac patterns, empty inline case.
        pytest.param(
            'S=<out>; case tee in tee|rm|cp|git|cd) echo ok; esac; '
            'case tee in esac; case in\nin\n  in) echo ok;;\nesac\n'
            'case "$arg" in\n  S=*|LU_TASK_SCRATCH=*) echo ok;;\nesac\n'
            'case "$w" in\n  "esac"|\'esac\'|\\esac) echo q;;\n  (esac) echo p;;\n  a|esac) echo alt;;\n'
            '  if|for|while|case|do|done|fi|then|else|time|!|{|}) echo kw;;\nesac\n'
            'echo x > "$S/out.txt"',
            id="primary-cwd-case-writer-assign-and-keyword-forms",
        ),
        # F12: quoted and backslash-escaped operator characters inside case patterns.
        pytest.param(
            'case "$x" in "||"|";"|"&&"|"&"|"<"|">"|"("|")"|\n'
            "  '|'|';;'|';&'|';;&'|\\||\\;|\\(|\\)) echo ok;;\n"
            '  (";;"|";&"|";;&"|"||"|"&&"|"&"|";"|"|"|"<"|">"|"("|")") echo ok2;;\n'
            '  "\n") echo nl;;\n'
            'esac; S=<out>; echo x > "$S/out.txt"',
            id="primary-cwd-case-quoted-and-escaped-operators",
        ),
        # F13: all three Bash case terminators (;;, ;&, ;;&), including optional-(pat), no-space, empty arm.
        pytest.param(
            'case a in a) echo A;& (b) echo B;;& (a|c) echo A2;; esac; '
            'case a in a)echo A;&(b);;a);;&c)echo C;;esac; '
            'S=<out>; echo x > "$S/out.txt"',
            id="primary-cwd-case-all-terminators",
        ),
        # F14: for/select headers preserve literal list values (inherited/bound vars, writer names, literal 'do').
        pytest.param(
            'S=<out>; for name in LU_TASK_SCRATCH TMPDIR HOME S tee rm git; do echo "$name"; done; '
            'select tee in LU_TASK_SCRATCH TMPDIR HOME rm; do echo "$tee"; break; done; '
            'for name\nin LU_TASK_SCRATCH TMPDIR; do echo "$name"; done; '
            'for name; do echo "$name"; done; '
            'for x in $(echo a) do tee preview.log $(echo b); do echo "$x"; done; '
            'for in in LU_TASK_SCRATCH; do echo "$in"; done; '
            'echo x > "$S/out.txt" && echo y > "$LU_TASK_SCRATCH/out2.txt"',
            id="primary-cwd-for-and-select-header-forms",
        ),
        # Real safe redirects on compound closers remain allowed from primary cwd.
        pytest.param(
            'n=5; (( n > 0 )) > "$LU_TASK_SCRATCH/a.txt"; '
            'case a in a) echo ok;; esac > "$LU_TASK_SCRATCH/b.txt"; '
            'case a in esac > "$LU_TASK_SCRATCH/c.txt"; '
            'for x in a; do echo ok; done > "$LU_TASK_SCRATCH/d.txt"',
            id="primary-cwd-safe-compound-closer-redirects",
        ),
    ],
)
def test_non_command_syntax_from_primary_cwd_is_not_refused(repo: Path, outside: Path, command: str):
    """Defect class: non-command Bash syntax leaks into write/cwd scanners or poisons bindings (#2497 F11-F14)."""
    result = _bash(repo, outside, command, from_primary=True)
    assert result.returncode == 0, result.stderr


def test_literal_private_use_characters_round_trip_verbatim(repo: Path, outside: Path):
    """Defect class: internal quote sentinels collide with literal PUA characters in filenames (#2497 F17)."""
    for codepoint in sorted(hook._ALL_SENTINELS):
        filename = f"file-{codepoint}-end.txt"
        for quoted in (f'"{filename}"', f"'{filename}'", filename, f"file-\\{codepoint}-end.txt"):
            targets = hook.bash_write_targets(f"echo x > {quoted}", cwd=str(outside))
            assert len(targets) == 1, (hex(ord(codepoint)), quoted, targets)
            assert str(targets[0]) == filename, (hex(ord(codepoint)), quoted, repr(str(targets[0])))
            assert targets[0].unresolved_at is None, (hex(ord(codepoint)), quoted)
    # End-to-end containment: a PUA filename in scratch is allowed; one in primary checkout is refused.
    sample = "f-\ue00a\ue00b\ue00c\ue00d\ue00e\ue00f.txt"
    assert _bash(repo, outside, f'echo x > "$LU_TASK_SCRATCH/{sample}"', from_primary=True).returncode == 0
    assert _bash(repo, outside, f'echo x > "{sample}"', from_primary=True).returncode == 2


def test_resolved_variable_values_with_private_use_characters_bypass_sentinel_decoder(repo: Path, outside: Path):
    """Defect class: resolved variable or inherited path values enter _unmask and corrupt PUA paths (#2497 F17)."""
    for codepoint in sorted(hook._ALL_SENTINELS):
        pua_dir = f"{outside}/dir-{codepoint}-v"
        # Same-command variable binding.
        t_var = hook.bash_write_targets(f'S="{pua_dir}"; echo x > "$S/out.txt"', cwd=str(outside))
        assert len(t_var) == 1 and str(t_var[0]) == f"{pua_dir}/out.txt" and t_var[0].unresolved_at is None
        # Chained variable binding.
        t_chain = hook.bash_write_targets(f'S="{pua_dir}"; T="$S/sub"; echo x > "$T/out.txt"', cwd=str(outside))
        assert len(t_chain) == 1 and str(t_chain[0]) == f"{pua_dir}/sub/out.txt" and t_chain[0].unresolved_at is None
        # Inherited $LU_TASK_SCRATCH and tilde ($HOME) bindings.
        with patch.dict(os.environ, {"LU_TASK_SCRATCH": pua_dir, "HOME": pua_dir}):
            t_env = hook.bash_write_targets('echo x > "$LU_TASK_SCRATCH/out.txt"', cwd=str(outside))
            t_tilde = hook.bash_write_targets("echo x > ~/out.txt", cwd=str(outside))
        assert len(t_env) == 1 and str(t_env[0]) == f"{pua_dir}/out.txt" and t_env[0].unresolved_at is None
        assert len(t_tilde) == 1 and str(t_tilde[0]) == f"{pua_dir}/out.txt" and t_tilde[0].unresolved_at is None
        # Unresolved suffix offset matches decoded prefix length verbatim.
        t_unres = hook.bash_write_targets(f'S="{pua_dir}"; echo x > "$S/$UNRES"', cwd=str(outside))
        assert len(t_unres) == 1 and str(t_unres[0]) == f"{pua_dir}/$UNRES"
        assert t_unres[0].unresolved_at == len(pua_dir) + 1
    # End-to-end hook containment with PUA characters inside a same-command bound path.
    pua_seg = "pua-\ue00a\ue00c\ue00d\ue00e\ue00f"
    assert _bash(repo, outside, f'S="<out>/{pua_seg}"; echo x > "$S/out.txt"', from_primary=True).returncode == 0
    assert _bash(repo, outside, f'S="<primary>/{pua_seg}"; echo x > "$S/out.txt"', from_primary=True).returncode == 2


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("< $(echo /dev/null) tee curriculum/tracked.md", id="leading-in-redir-subst-tee"),
        pytest.param('< "$(echo /dev/null)/sub" tee curriculum/tracked.md', id="leading-quoted-redir-suffix-tee"),
        pytest.param("< $((1)) tee curriculum/tracked.md", id="leading-arith-redir-tee"),
        pytest.param("X=a$(echo 1)b tee curriculum/tracked.md", id="leading-assign-subst-suffix-tee"),
        pytest.param(
            'S=<out>; < "$(echo /dev/null)" unset S; echo x > "$S/curriculum/tracked.md"',
            id="leading-redir-subst-unset",
        ),
        pytest.param("< $(echo /dev/null) cd <primary>; echo x > curriculum/tracked.md", id="leading-redir-subst-cd"),
        pytest.param("< $(echo /dev/null) git add curriculum/tracked.md", id="leading-redir-subst-git"),
        pytest.param("xargs $(echo -n1) tee curriculum/tracked.md", id="wrapper-subst-preserves-wrapped-tee"),
    ],
)
def test_command_after_leading_redirect_or_assignment_substitution_stays_refused(
    repo: Path, outside: Path, command: str
):
    """Defect class: post-substitution tail suppression drops a real command after a leading redirect/assignment (#2497 F21)."""
    result = _bash(repo, outside, command, from_primary=True)
    assert result.returncode == 2, result.stderr


def test_leading_redirect_substitution_preserves_readonly_command_segment():
    """Defect class: leading redirected substitution drops the following read-only command segment (#2497 F21)."""
    segments = [[str(w) for w in seg] for seg in hook._expanded_segments("< $(echo /dev/null) wc -l", inherit=False)]
    assert ["wc", "-l"] in segments


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("(( a > 0 )) > curriculum/tracked.md", id="arith-closer-redirect-blocked"),
        pytest.param("(( $(echo x > curriculum/tracked.md) > 0 ))", id="arith-cmdsubst-write-blocked"),
        pytest.param("case a in a) echo ok;; esac > curriculum/tracked.md", id="case-esac-redirect-blocked"),
        pytest.param("case a in esac > curriculum/tracked.md", id="case-empty-esac-redirect-blocked"),
        pytest.param(
            'case "$(echo x > curriculum/tracked.md)" in *) echo ok;; esac',
            id="case-selector-cmdsubst-write-blocked",
        ),
        pytest.param(
            "case a in $(echo x > curriculum/tracked.md)) echo ok;; esac",
            id="case-pattern-cmdsubst-write-blocked",
        ),
        pytest.param("for x in a; do echo ok; done > curriculum/tracked.md", id="for-done-redirect-blocked"),
        pytest.param(
            "for x in $(echo x > curriculum/tracked.md); do echo ok; done",
            id="for-list-cmdsubst-write-blocked",
        ),
    ],
)
def test_real_writes_on_non_command_constructs_stay_refused_from_primary_cwd(
    repo: Path, outside: Path, command: str
):
    """Defect class: suppressing non-command syntax hides real compound-closer redirects or $(...) writes (#2497 F11)."""
    result = _bash(repo, outside, command, from_primary=True)
    assert result.returncode == 2, result.stderr
