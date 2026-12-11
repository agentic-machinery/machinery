"""Shell-variable write targets in the primary-checkout write guard (#2497).

Two defect classes, both driven through the hook's real entry point against a fresh
primary checkout on ``main`` with a registered dispatch worktree:

* a provably safe variable target is refused: a literal assignment earlier in the same
  ``&&`` chain, or a variable left known after a command word that expands to a known
  program path, must resolve and be allowed;
* an unresolvable target is allowed: a chain-scoped value used after the chain can stop
  short of it, a command word that may rebind variables, a loop variable or ``$(...)``
  output must stay unknown and be refused.

Every remaining refusal names the unresolved expansion and one accepted way to write the
same file.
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
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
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


def _bash(repo: Path, outside: Path, command: str) -> subprocess.CompletedProcess[str]:
    """Run the hook's real ``main`` on a Bash payload from the dispatch worktree."""
    command = command.replace("<out>", str(outside)).replace("<primary>", str(repo))
    payload = {"tool_name": "Bash", "cwd": str(repo / WORKTREE), "tool_input": {"command": command}}
    stdout, stderr = io.StringIO(), io.StringIO()
    env = {**_clean_env(), "LU_TASK_SCRATCH": str(outside), "TMPDIR": str(outside)}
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
        # An assignment inside an ``&&`` chain is known for the rest of that chain,
        # compound commands and pipelines inside it included.
        'd=curriculum && a=<out> && o="$a/build" && mkdir -p "$o" && '
        'for f in "$d"/x.{a,b}; do if test -f "$f"; then cp "$f" "$o/"; fi; done && sha256sum "$o"/* > "$o/SUMS"',
        'nl -ba x | sed -n 1p && a=<out> && gh run view 1 --json status > "$a/ci-1.json"',
        'date -u &&\nart=<out> &&\ncurl -fsS http://localhost/x > "$art/monitor.json"',
        "true && export S=<out> && echo x > $S/f",
        "true && S=<out> && (true || echo x > $S/f)",
        "true && S=<out> && cmd | tee $S/f && next",
        # A command word that expands to a known program path cannot rebind variables.
        'pp=/usr/bin/python3\n"$pp" "$LU_TASK_SCRATCH/r.py" a &&\n'
        'PYTHONPATH="$LU_TASK_SCRATCH:$PWD" "$pp" "$LU_TASK_SCRATCH/v.py" > "$LU_TASK_SCRATCH/verify.log"',
        'set -euo pipefail\nproj=/usr/bin/python3\na=<out>/L2\n"$proj" v.py "$a/fixtures" | tee "$a/e.json" | jq .',
        # A known wrapper is walked like its literal spelling: a child launcher, or a
        # builtin wrapper around a command that binds nothing.
        "E=/usr/bin/env; S=<out>; $E true; echo x > $S/f",
        "C=command; S=<out>; $C true; echo x > $S/f",
        # A readonly literal keeps its value.
        "readonly S=<out>; echo x > $S/f",
    ],
)
def test_provably_safe_variable_target_is_not_refused(repo: Path, outside: Path, command: str):
    """Defect class: a provably safe shell-variable write target is refused (#2497)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "command",
    [
        # The chain can stop before the assignment, then the later statement still runs.
        "true && S=<out> && cmd; echo x > $S/curriculum/tracked.md",
        "false && S=<out> && cmd || echo x > $S/curriculum/tracked.md",
        "true && S=<out> && cmd & echo x > $S/curriculum/tracked.md",
        "true && S=<out>\necho x > $S/curriculum/tracked.md",
        "S=<primary>; true && S=<out> && cmd; echo x > $S/curriculum/tracked.md",
        # Not a chain element whose success later elements depend on.
        "false || S=<out> && echo x > $S/curriculum/tracked.md",
        "true && S=<out> | echo x > $S/curriculum/tracked.md",
        "if true && S=<out> && cmd; then echo x > $S/curriculum/tracked.md; fi",
        "true && S=<out> && for f in x y; do echo x > $S/curriculum/tracked.md; S=<primary>; done",
        "true && local S=<out> && echo x > $S/curriculum/tracked.md",
        # A negated element lets the chain go on when its assignment failed (readonly S).
        "readonly S=<primary>; true && ! export S=<out> && echo x > $S/curriculum/tracked.md",
        "readonly S=<primary>; true && ! S=<out> && echo x > $S/curriculum/tracked.md",
        "readonly S=<primary>; ! export S=<out>; echo x > $S/curriculum/tracked.md",
        # A failed declaration on a readonly name does not stop the shell and keeps the old value.
        "readonly S=<primary>; export S=<out>; echo x > $S/curriculum/tracked.md",
        "declare -r S=<primary>; declare S=<out>; echo x > $S/curriculum/tracked.md",
        # A command word that may rebind variables, including a known wrapper around a builtin.
        "C=builtin; S=<out>; $C read S < f; echo x > $S/curriculum/tracked.md",
        "E=eval; S=<out>; $E 'S=<primary>'; echo x > $S/curriculum/tracked.md",
        "E=read; S=<out>; $E S; echo x > $S/curriculum/tracked.md",
        "E=; S=<out>; $E export S=<primary>; echo x > $S/curriculum/tracked.md",
        "P=/usr/bin/py*; S=<out>; $P; echo x > $S/curriculum/tracked.md",
        'echo "$UNKNOWN_PROGRAM" && "$UNKNOWN_PROGRAM" x; echo x > "$LU_TASK_SCRATCH/f"',
        # Loop variables and command output are never provable.
        'for slug in a b; do echo x > "$LU_TASK_SCRATCH/v-$slug.json"; done',
        'head=$(git rev-parse HEAD) && echo x > "<out>/pytest-$head.txt"',
    ],
)
def test_unresolvable_variable_target_is_refused(repo: Path, outside: Path, command: str):
    """Defect class: a write target whose value the guard cannot prove is allowed (#2497)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "[unresolved_shell_variable]" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        "E=export; $E S=<primary>; echo x > $S/curriculum/tracked.md",
        "C=command; S=<out>; $C export S=<primary>; echo x > $S/curriculum/tracked.md",
    ],
)
def test_known_command_word_is_classified_like_its_literal(repo: Path, outside: Path, command: str):
    """Defect class: a known ``$E`` naming ``export`` or a wrapper is skipped, hiding the binding it makes."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "inside a protected primary checkout" in result.stderr


@pytest.mark.parametrize(
    ("command", "named", "example"),
    [
        (
            'for slug in a b; do echo x > "$LU_TASK_SCRATCH/v-$slug.json"; done',
            "$slug",
            "<out>/v-<value of $slug>.json",
        ),
        ('h=$(git rev-parse HEAD) && echo x > "<out>/p-${h:0:12}.txt"', "${h:0:12}", "<out>/p-<value of $h>.txt"),
        ('echo x > "$(pwd)/f"', "command substitution", None),
        ('date -u &&\nart=<out>\ncp a "$art/rp/"', "$art", "<value of $art>/rp/"),
    ],
)
def test_refusal_names_the_unresolved_variable_and_an_accepted_form(
    repo: Path, outside: Path, command: str, named: str, example: str | None
):
    """Defect class: a refusal that names neither the unresolved variable nor an accepted form (#2497)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert named in _explanation(result)
    if example is not None:
        assert example.replace("<out>", str(outside)) in _explanation(result)


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ('d=$(pwd); cd "$d" && echo x > release.log', "release.log"),
        ('pushd "$d"; cp a release.txt', "release.txt"),
        ('for d in a; do git -C "$d" archive -o release.tar HEAD; done', "release.tar"),
        # The unresolved directory stays the cause through a relative cd and the pushd stack.
        ('cd "$d"; cd sub; echo x > release.log', "release.log"),
        ('pushd "$d"; pushd <out>; popd; echo x > release.log', "release.log"),
        # ... and into a nested shell, which inherits the unknown directory.
        ("cd \"$d\"; sh -c 'echo x > release.log'", "release.log"),
        ("cd \"$d\"; eval 'cp a release.txt'", "release.txt"),
        ('cd "$d"; coproc cp a release.txt', "release.txt"),
    ],
)
def test_unknown_working_directory_refusal_names_its_variable(repo: Path, outside: Path, command: str, target: str):
    """Defect class: a relative write after ``cd``/``pushd``/``git -C`` to an unresolved directory is
    refused without naming the directory variable or an accepted form (#2497 AC-02)."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "$d" in _explanation(result)
    assert f"<absolute task directory>/{target}" in _explanation(result)


@pytest.mark.parametrize("command", ['cd "$d"; git add f', "cd \"$d\"; bash -c 'git add f'"])
def test_git_refusal_after_unresolved_cd_names_its_variable(repo: Path, outside: Path, command: str):
    """Defect class: a Git write after ``cd`` to an unresolved directory hides the directory variable."""
    result = _bash(repo, outside, command)
    assert result.returncode == 2, result.stderr
    assert "[undecidable_git_cwd_after_cd]" in result.stderr
    assert "$d" in _explanation(result)
    assert "git -C <absolute task worktree>" in _explanation(result)


def test_git_refusal_names_the_unresolved_variable(repo: Path, outside: Path):
    """Defect class: a Git-mediated refusal hides which variable the guard could not resolve."""
    result = _bash(repo, outside, "for d in a; do git -C $d add f; done")
    assert result.returncode == 2, result.stderr
    assert "cannot resolve the Git write target" in result.stderr
    assert "$d" in _explanation(result)


def test_unparsable_command_refusal_says_so(repo: Path, outside: Path):
    """Defect class: a tokenizer failure is reported as an unknown variable named by the guard itself."""
    result = _bash(repo, outside, "echo x > \"$LU_TASK_SCRATCH/a.yaml'")
    assert result.returncode == 2, result.stderr
    assert "could not parse" in _explanation(result)
    assert "__UNDECIDABLE_SHELL_PARSE__" not in _explanation(result)
