"""Machinery roots come from one configuration (#12681, machinery move step 3).

AC-01: on learn-ukrainian and on kube-dojo, dispatch, the closeout control plane, the
hooks' interpreter, the systemd reporter's ExecStart and ``/api/rules`` honour a
non-default root. AC-02: with the configuration unset, every root is today's value.
The configuration is ``lu_machinery/common/repo_root.py``; these tests never touch host state.

Ported from the product repository's suite (C-4843 step 1). AC-02's location-derived
defaults belong to the in-tree source copy only, so those tests run with the resolver in
that mode; the installed package's refusals are in ``tests/test_repo_root.py``. The
product suite's ``/api/rules`` cases are not ported: they need a product API entry module
(``build_api``) that only a product checkout supplies.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.common import repo_root as rr
from lu_machinery.dispatcher import primary as dispatcher_primary
from lu_machinery.lib import rules_core
from lu_machinery.orchestration import worktree_claims, worktree_git

REPO = Path(__file__).resolve().parents[2]
UNIT = REPO / "packaging" / "systemd" / "learn-ukrainian-project-state-reporter.service"
DEFAULT_SLUG = "learn-ukrainian/learn-ukrainian.github.io"
# Fleet catalog keys and their GitHub slugs (lu_machinery/config/fleet_repos.yaml).
REPOS = {"public": DEFAULT_SLUG, "kube-dojo": "kube-dojo/kube-dojo.github.io"}
# A configured slug for the default repository that no catalog entry carries.
CONFIGURED_SLUG = "example-org/moved-primary"


class _Execed(Exception):
    """Raised by the ``os.execv`` stand-in so a re-exec is observed, not performed."""


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*rr.MACHINERY_ENV_VARS, rr.PRODUCT_ROOT_ENV, "LU_TASKS_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def git_commands_name_their_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the repository-selection names ``configured_primary_root`` and ``git init`` read.

    ``GIT_OBJECT_DIRECTORY`` changes which directory counts as a Git object store.
    ``GIT_DIR`` makes ``git init`` record ``core.worktree`` in another repository. The one case
    that means to use an external object directory passes that name in its own environment.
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


def _subprocess_env(**configured: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in (*rr.MACHINERY_ENV_VARS, rr.PRODUCT_ROOT_ENV, "LU_TASKS_DIR")
    }
    return {**env, **configured}


def _import_time_roots(env: dict[str, str]) -> dict[str, str]:
    """Resolve dispatch consumers lazily in a fresh interpreter."""
    code = (
        "import json, sys\n"
        "from lu_machinery.ai_agent_bridge import _dispatch_wrappers as bridge\n"
        "from lu_machinery.common.task_store_paths import tasks_dir\n"
        "from lu_machinery.common.repo_root import MachineryConfigError\n"
        "from lu_machinery.dispatcher import git\n"
        "from lu_machinery.orchestration.task_identity import DEFAULT_REPOSITORY\n"
        "roots, errors, github = {}, {}, {}\n"
        "for key in ('public', 'kube-dojo'):\n"
        "    try:\n"
        "        path, item = git.resolve_repo(key)\n"
        "        roots[key], github[key] = str(path), item['github']\n"
        "    except MachineryConfigError as exc:\n"
        "        roots[key], errors[key] = None, type(exc).__name__\n"
        "for key, resolve in [('tasks_dir', tasks_dir), ('bridge_state', lambda: bridge._task_state_path('probe'))]:\n"
        "    try:\n"
        "        roots[key] = str(resolve())\n"
        "    except MachineryConfigError as exc:\n"
        "        roots[key], errors[key] = None, type(exc).__name__\n"
        "print(json.dumps({**roots, 'errors': errors, 'github': github, 'slug': DEFAULT_REPOSITORY,\n"
        "                  'bridge_dispatcher': bridge.build_ask_review_wait_command('probe', timeout=1)}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    """A configured primary with a kube-dojo sibling, a rules directory and an interpreter, all outside REPO."""
    primary = tmp_path / "estate" / "lu-primary"
    kube = tmp_path / "estate" / "kube-dojo"
    for checkout in (primary, kube):
        # A real Git directory: Git needs HEAD, objects/ and refs/ before it treats .git as one.
        for entry in ("objects", "refs"):
            (checkout / ".git" / entry).mkdir(parents=True)
        (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    rules = tmp_path / "policy" / "rules"
    rules.mkdir(parents=True)
    (rules / "core.md").write_text("# Configured core\n", encoding="utf-8")
    (rules / "core-curriculum.md").write_text("# Machinery decoy addendum\n", encoding="utf-8")
    product = tmp_path / "product"
    marker = product / rr.PRODUCT_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text("product: fixture\n", encoding="utf-8")
    addendum = product / rules_core.CONTENT_ADDENDUM_REL
    addendum.parent.mkdir(parents=True)
    addendum.write_text("# Configured curriculum addendum\n", encoding="utf-8")
    python = _executable(tmp_path / "interp" / "bin" / "python", "#!/bin/sh\nexit 0\n")
    return {
        "primary": primary,
        "kube-dojo": kube,
        "public": primary,
        "rules": rules,
        "python": python,
        "product": product,
    }


def _configured(layout: dict[str, Path], repo: str) -> dict[str, str]:
    return {
        rr.PRIMARY_ROOT_ENV: str(layout["primary"]),
        rr.GITHUB_SLUG_ENV: CONFIGURED_SLUG,
        rr.LU_STATE_ROOT_ENV: str(layout["primary"]),
        rr.INTERPRETER_ENV: str(layout["python"]),
        rr.PRODUCT_ROOT_ENV: str(layout["product"]),
    }


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A primary with a dispatcher entry and one linked worktree of it."""
    primary = tmp_path / "runtime-primary"
    admin = primary / ".git" / "worktrees" / "wt"
    admin.mkdir(parents=True)
    _executable(primary / "lu_machinery" / "dispatch.py", "")
    tree = tmp_path / "runtime-wt"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    return primary, tree


def _reexec(monkeypatch: pytest.MonkeyPatch, runtime: Path) -> list[str]:
    calls: list[list[str]] = []

    def fake_execv(path: str, argv: list[str]) -> None:
        calls.append([path, *argv])
        raise _Execed

    monkeypatch.setattr(dispatcher_primary, "in_tree_source", lambda: True)
    monkeypatch.setattr(dispatcher_primary, "machinery_path", lambda relative: runtime / "lu_machinery" / relative)
    monkeypatch.setattr(dispatcher_primary.os, "execv", fake_execv)
    with pytest.raises(_Execed):
        dispatcher_primary.exec_primary(["list"])
    return calls[0]


def _unit_lines() -> dict[str, list[str]]:
    lines: dict[str, list[str]] = {}
    for line in UNIT.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            lines.setdefault(key, []).append(value)
    return lines


def _reporter_code_root() -> str:
    """Directory that holds the lu_machinery package a fresh interpreter imports.

    A normal import, from the interpreter's own directory, with no ``PYTHONPATH``.
    The path stays unresolved, including a symlink prefix: ``project_interpreter.sh``
    builds ``PROJECT_CODE_ROOT`` from the script's unresolved location. The unit
    finds its script with ``importlib.resources``, so this expectation does not
    repeat that lookup.
    """
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import lu_machinery, pathlib; "
            "print(pathlib.Path(lu_machinery.__file__).parents[1])",
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=Path(sys.executable).parent,
        env={"PATH": "/usr/bin:/bin"},
    )
    return probe.stdout.strip()


def _parse_systemd_env_file(raw: bytes) -> dict[str, str]:
    """Parse an EnvironmentFile following systemd.exec(5) rules for test simulation."""
    text = raw.decode("utf-8")
    if any(
        ord(ch) in (0, 0xFEFF) or 0xFDD0 <= ord(ch) <= 0xFDEF or (ord(ch) & 0xFFFE) == 0xFFFE
        for ch in text
    ):
        raise ValueError("invalid character in systemd EnvironmentFile")
    parsed: dict[str, str] = {}
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if text[i] in "#;":
            while i < n and text[i] != "\n":
                i += 1
            continue
        # Read key up to '=' or newline.
        key_start = i
        while i < n and text[i] not in "=\n":
            i += 1
        if i >= n or text[i] != "=":
            continue
        key = text[key_start:i].strip()
        i += 1  # consume '='
        while i < n and text[i] in " \t\r":
            i += 1
        if i < n and text[i] == "'":
            i += 1
            val_chars: list[str] = []
            while i < n and text[i] != "'":
                val_chars.append(text[i])
                i += 1
            if i < n and text[i] == "'":
                i += 1
            while i < n and text[i] != "\n":
                i += 1
            value = "".join(val_chars)
        elif i < n and text[i] == '"':
            i += 1
            val_chars = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt in '"\\`$':
                        val_chars.append(nxt)
                        i += 2
                        continue
                    val_chars.append("\\")
                    val_chars.append(nxt)
                    i += 2
                    continue
                val_chars.append(text[i])
                i += 1
            if i < n and text[i] == '"':
                i += 1
            while i < n and text[i] != "\n":
                i += 1
            value = "".join(val_chars)
        else:
            val_chars = []
            while i < n and text[i] != "\n":
                if text[i] == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    val_chars.append(nxt)
                    i += 2
                    continue
                val_chars.append(text[i])
                i += 1
            value = "".join(val_chars).rstrip(" \t\r")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            parsed[key] = value
    return parsed


def _expand_systemd_specifiers(text: str, *, home: Path, runtime_dir: Path) -> str:
    """Expand the systemd.unit(5) specifiers used by the reporter unit (%%, %h, %t)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "%" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "%":
                out.append("%")
                i += 2
                continue
            if nxt == "h":
                out.append(str(home))
                i += 2
                continue
            if nxt == "t":
                out.append(str(runtime_dir))
                i += 2
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _systemd_exec_start(home: Path) -> subprocess.CompletedProcess[str]:
    """Run the unit's ExecStartPre, EnvironmentFile=, and ExecStart the way systemd does.

    Per systemd.exec(5), ``RuntimeDirectory=`` is created before ``ExecStartPre=``, and
    ``EnvironmentFile=`` is re-read between unit states (after ``ExecStartPre=`` finishes and before
    ``ExecStart=`` starts). Any ``EnvironmentFile=`` open uses ``O_NONBLOCK`` and asserts ``S_ISREG``
    so a unit regression letting a FIFO reach ``EnvironmentFile=`` fails immediately instead of stalling.
    """
    unit = _unit_lines()
    runtime_root = home.parent / "xdg-runtime"
    runtime_root.mkdir(mode=0o700, exist_ok=True)
    for rel in unit.get("RuntimeDirectory", []):
        (runtime_root / rel).mkdir(mode=0o700, parents=True, exist_ok=True)

    def load_env() -> dict[str, str]:
        env: dict[str, str] = {}
        for assignment in unit["Environment"]:
            key, value = assignment.split("=", 1)
            env[key] = value
        for path in unit["EnvironmentFile"]:
            optional = path.startswith("-")
            env_file = Path(_expand_systemd_specifiers(path.removeprefix("-"), home=home, runtime_dir=runtime_root))
            try:
                fd = os.open(env_file, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            except FileNotFoundError:
                assert optional, f"required EnvironmentFile missing: {env_file}"
                continue
            except OSError:
                assert optional, f"required EnvironmentFile unreadable: {env_file}"
                continue
            try:
                assert stat.S_ISREG(os.fstat(fd).st_mode), f"EnvironmentFile reached non-regular path: {env_file}"
                raw = b"".join(iter(lambda: os.read(fd, 65536), b""))
            finally:
                os.close(fd)
            try:
                env.update(_parse_systemd_env_file(raw))
            except ValueError:  # systemd drops a whole optional file it cannot decode
                assert optional, f"required EnvironmentFile invalid: {env_file}"
                continue
        return env

    (cwd,) = unit.get("WorkingDirectory", ["%h"])
    expanded_cwd = _expand_systemd_specifiers(cwd, home=home, runtime_dir=runtime_root)

    def run(command: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        expanded = _expand_systemd_specifiers(command, home=home, runtime_dir=runtime_root)
        argv = [
            env.get(match.group(1), "") if (match := re.fullmatch(r"\$\{(\w+)\}", word)) else word.replace("$$", "$")
            for word in shlex.split(expanded)
        ]
        return subprocess.run(
            argv,
            cwd=expanded_cwd,
            env={"HOME": str(home), **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    for command in unit.get("ExecStartPre", []):
        pre_env = load_env()
        if (pre := run(command, pre_env)).returncode != 0:
            return pre
    start_env = load_env()
    (command,) = unit["ExecStart"]
    return run(command, start_env)


# Programs the unit hands the configured interpreter that a stand-in interpreter runs for real: the settings
# check and wrapper bootstrap (ExecStart). Anything else it records.
_REAL_PROGRAMS = ("run_project_state_reporter.sh",)


def _systemd_home(tmp_path: Path) -> Path:
    """A home with no product checkout in it. The unit must load its script from the package."""
    home = tmp_path / "home"
    home.mkdir()
    return home


# --------------------------------------------------------------------------- AC-01: a non-default root is honoured


@pytest.mark.parametrize("repo", sorted(REPOS))
def test_dispatch_targets_state_and_slug_follow_the_configuration(monkeypatch, layout, repo: str) -> None:
    roots = _import_time_roots(_subprocess_env(**_configured(layout, repo)))
    assert Path(roots[repo]) == (layout["product"] if repo == "public" else layout[repo]).resolve()
    assert Path(roots["tasks_dir"]) == layout["primary"] / "batch_state" / "tasks"
    assert Path(roots["bridge_state"]) == layout["primary"] / "batch_state" / "tasks" / "probe.json"
    # One slug per process: dispatch identity and task identity both carry the configured one,
    # and a sibling keeps its own catalog slug.
    assert roots["slug"] == roots["github"]["public"] == CONFIGURED_SLUG
    assert roots["github"]["kube-dojo"] == REPOS["kube-dojo"]
    assert roots["bridge_dispatcher"] == [sys.executable, "-I", "-m", "lu_machinery.dispatch", "wait", "probe", "--timeout", "1"]

    from lu_machinery.ai_agent_bridge import _acp_compat, _cli
    from lu_machinery.review import target_resolution

    for key, value in _configured(layout, repo).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(_cli, "require_core_or_exit", Mock())
    monkeypatch.setattr(_acp_compat, "require_compat_target", Mock(return_value="claude"))
    resolve = Mock(side_effect=_Execed)
    monkeypatch.setattr(target_resolution, "resolve_review_repository", resolve)
    args = SimpleNamespace(content="review", task_id="root-probe", review=True, repo=repo, branch="feature")
    with pytest.raises(_Execed):
        _cli._handle_acp_compat(args, "claude")
    # The default key resolves from the product checkout, as dispatch does; siblings from the state root.
    assert resolve.call_args.args[0] == (layout["product"] if repo == "public" else layout["primary"])

    from lu_machinery.ai_agent_bridge import _dispatch_wrappers as bridge

    launch = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(bridge.github_client, "run", launch)
    command = [sys.executable, "-m", "lu_machinery.dispatch", "dispatch", "--task-id", "root-probe"]
    assert bridge._run_dispatch(command, False, Path("unused-prompt")) == 0
    assert launch.call_args.kwargs["cwd"] == layout["primary"]
    assert launch.call_args.kwargs["cwd"] != layout["product"]

    monkeypatch.delenv(rr.PRODUCT_ROOT_ENV)
    ask = Mock(return_value=SimpleNamespace(ok=True))
    monkeypatch.setattr(_acp_compat, "run_compat_ask", ask)
    monkeypatch.setattr(_cli, "_resolve_from_llm", Mock(return_value="root-probe"))
    args.repo, args.branch, args.review = None, None, False
    _cli._handle_acp_compat(args, "claude")
    ask.assert_called_once()


@pytest.mark.parametrize("repo", sorted(REPOS))
def test_dispatch_reexec_keeps_the_running_interpreter(monkeypatch, tmp_path: Path, layout, repo: str) -> None:
    for key, value in _configured(layout, repo).items():
        monkeypatch.setenv(key, value)
    runtime_primary, tree = _linked_worktree(tmp_path)
    call = _reexec(monkeypatch, tree)
    assert call == [
        sys.executable,
        sys.executable,
        "-I",
        str(runtime_primary / "lu_machinery/dispatch.py"),
        "list",
    ]


@pytest.mark.parametrize("repo", sorted(REPOS))
def test_closeout_control_plane_is_the_configured_state_root(monkeypatch, layout, repo: str) -> None:
    for key, value in _configured(layout, repo).items():
        monkeypatch.setenv(key, value)
    target = layout[repo]
    assert worktree_claims.public_primary_root() == layout["primary"]
    assert worktree_claims.control_plane_root(target) == layout["primary"].resolve()
    assert worktree_git.control_plane_root(target) == layout["primary"].resolve()


@pytest.mark.parametrize("repo", sorted(REPOS))
def test_hook_interpreter_is_the_configured_interpreter(monkeypatch, layout, repo: str) -> None:
    """``heal-core-bare.py`` and the other agent hooks spawn ``project_interpreter()``."""
    for key, value in _configured(layout, repo).items():
        monkeypatch.setenv(key, value)
    assert rr.project_interpreter() == layout["python"]
    assert rr.project_interpreter(layout[repo]) == layout["python"]


@pytest.mark.parametrize("repo", sorted(REPOS))
def test_systemd_exec_start_runs_with_the_configured_roots(tmp_path: Path, layout, repo: str) -> None:
    home = _systemd_home(tmp_path)
    record = tmp_path / "stand-in.json"
    # The configured interpreter starts both the unit's resource lookup and the reporter. The
    # stand-in hands the lookup to a real interpreter and records the reporter's start.
    stand_in = _executable(
        tmp_path / "stand-in" / "python",
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"if any(mark in ''.join(sys.argv[3:4]) for mark in {_REAL_PROGRAMS!r}):\n"
        "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
        f"json.dump({{'argv': sys.argv[1:], 'primary': os.environ.get({rr.PRIMARY_ROOT_ENV!r}),"
        f" 'slug': os.environ.get({rr.GITHUB_SLUG_ENV!r})}},"
        f" open({str(record)!r}, 'w'))\n",
    )
    configured = {**_configured(layout, repo), rr.INTERPRETER_ENV: str(stand_in)}
    env_file = home / ".config" / "machinery" / "machinery.env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(
        "".join(f"{key}={value}\n" for key, value in configured.items()),
        encoding="utf-8",
    )
    result = _systemd_exec_start(home)
    assert result.returncode == 0, result.stderr
    ran = json.loads(record.read_text(encoding="utf-8"))
    # The unit loads the packaged script. Its bootstrap names that package's
    # parent as the code root. The product comes from the configured environment.
    argv = ran.pop("argv")
    assert argv[:2] == ["-I", "-c"]
    assert argv[3] == _reporter_code_root()
    assert argv[4:] == ["lu_machinery", "-m", "lu_machinery.api.project_state_local", "report"]
    assert ran == {
        "primary": str(layout["primary"]),
        "slug": CONFIGURED_SLUG,
    }


def test_reporter_unit_starts_a_configured_interpreter_whose_path_holds_an_equals_sign(tmp_path: Path, layout) -> None:
    """Defect class: the unit hands the configured interpreter path to a program that reparses it (PR1479-F2).

    ``env`` takes any argument holding ``=`` for an assignment, so such an interpreter never started.
    """
    home = _systemd_home(tmp_path)
    record = tmp_path / "started.json"
    stand_in = _executable(
        tmp_path / "venv=review" / "python",
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"if any(mark in ''.join(sys.argv[3:4]) for mark in {_REAL_PROGRAMS!r}):\n"
        "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
        f"json.dump(sys.argv[1:], open({str(record)!r}, 'w'))\n",
    )
    env_file = home / ".config" / "machinery" / "machinery.env"
    env_file.parent.mkdir(parents=True)
    configured = {**_configured(layout, "public"), rr.INTERPRETER_ENV: str(stand_in)}
    env_file.write_text("".join(f"{key}={value}\n" for key, value in configured.items()), encoding="utf-8")
    result = _systemd_exec_start(home)
    assert result.returncode == 0, result.stderr
    assert json.loads(record.read_text(encoding="utf-8"))[-3:] == ["-m", "lu_machinery.api.project_state_local", "report"]


@pytest.mark.parametrize(
    "present",
    [
        "learn-ukrainian",
        "both",
        "empty-legacy-valid-primary",
        "empty-primary-valid-legacy",
        "legacy-native-syntax",
        "fifo-machinery",
        "fifo-learn-ukrainian",
        "unreadable-machinery",
        "machinery-parent-unsearchable",
        "dangling-link-machinery",
        "invalid-utf8-machinery",
        "bom-machinery",
        "nul-machinery",
        "nonchar-machinery",
    ],
)
def test_reporter_unit_preserves_native_environment_file_syntax_and_fails_closed_on_invalid_new_settings(
    tmp_path: Path, layout, present: str
) -> None:
    """Defect class (#2405, F4/R2-reporter-empty-legacy): the reporter unit either drops a legacy EnvironmentFile
    using native systemd quoting, escaped dollars, or line continuations, rejects an empty regular fallback or
    primary settings file that systemd accepts, stalls on a non-regular FIFO before validation, or lets an
    optional EnvironmentFile silently ignore an unreadable, unsearchable, dangling, invalid-UTF-8, BOM, NUL, or
    noncharacter new machinery.env."""
    home = _systemd_home(tmp_path)
    record = tmp_path / "started.json"
    stand_in = _executable(
        tmp_path / "stand-in" / "python",
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"if any(mark in ''.join(sys.argv[3:4]) for mark in {_REAL_PROGRAMS!r}):\n"
        "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
        f"json.dump({{'argv': sys.argv[1:], 'note': os.environ.get('REPORTER_NOTE'), "
        f"'price': os.environ.get('REPORTER_PRICE'), 'multi': os.environ.get('REPORTER_MULTI')}}, "
        f"open({str(record)!r}, 'w'))\n",
    )
    configured = {**_configured(layout, "public"), rr.INTERPRETER_ENV: str(stand_in)}
    stale = {**configured, rr.INTERPRETER_ENV: str(tmp_path / "stale" / "python")}

    def _assert_reporter_ran() -> dict[str, object]:
        ran = json.loads(record.read_text(encoding="utf-8"))
        assert isinstance(ran, dict)
        argv = ran.get("argv")
        assert isinstance(argv, list) and all(isinstance(item, str) for item in argv)
        assert argv[-3:] == ["-m", "lu_machinery.api.project_state_local", "report"]
        return ran

    if present == "legacy-native-syntax":
        env_file = home / ".config" / "learn-ukrainian" / "machinery.env"
        env_file.parent.mkdir(parents=True)
        # Double-quoted value, single-quoted value, escaped dollar (\$), and backslash line continuation.
        lines = [f'{key}="{value}"\n' for key, value in configured.items()]
        lines.append("REPORTER_NOTE='single quoted literal'\n")
        lines.append('REPORTER_PRICE="cost \\$5"\n')
        lines.append("REPORTER_MULTI=part1 \\\npart2\n")
        env_file.write_text("".join(lines), encoding="utf-8")
        result = _systemd_exec_start(home)
        assert result.returncode == 0, result.stderr
        ran = _assert_reporter_ran()
        assert ran["note"] == "single quoted literal"
        assert ran["price"] == "cost $5"
        assert ran["multi"] == "part1 part2"
        return

    if present in ("empty-legacy-valid-primary", "empty-primary-valid-legacy"):
        empty_dir = "learn-ukrainian" if present == "empty-legacy-valid-primary" else "machinery"
        valid_dir = "machinery" if present == "empty-legacy-valid-primary" else "learn-ukrainian"
        empty_file = home / ".config" / empty_dir / "machinery.env"
        empty_file.parent.mkdir(parents=True)
        empty_file.write_text("", encoding="utf-8")
        valid_file = home / ".config" / valid_dir / "machinery.env"
        valid_file.parent.mkdir(parents=True)
        valid_file.write_text("".join(f"{key}={value}\n" for key, value in configured.items()), encoding="utf-8")
        result = _systemd_exec_start(home)
        assert result.returncode == 0, result.stderr
        _assert_reporter_ran()
        return

    if present in ("fifo-machinery", "fifo-learn-ukrainian"):
        # A FIFO without a writer must fail closed in ExecStartPre without blocking or invoking the reporter.
        valid_dir = "learn-ukrainian" if present == "fifo-machinery" else "machinery"
        fifo_dir = "machinery" if present == "fifo-machinery" else "learn-ukrainian"
        valid_file = home / ".config" / valid_dir / "machinery.env"
        valid_file.parent.mkdir(parents=True)
        valid_file.write_text("".join(f"{key}={value}\n" for key, value in configured.items()), encoding="utf-8")
        fifo_path = home / ".config" / fifo_dir / "machinery.env"
        fifo_path.parent.mkdir(parents=True)
        os.mkfifo(fifo_path)
        result = _systemd_exec_start(home)
        assert result.returncode != 0
        assert not record.exists()
        return

    files = {
        "learn-ukrainian": {"learn-ukrainian": configured},
        "both": {"learn-ukrainian": stale, "machinery": configured},
        "unreadable-machinery": {"learn-ukrainian": configured, "machinery": stale},
        "machinery-parent-unsearchable": {"learn-ukrainian": configured, "machinery": stale},
        "dangling-link-machinery": {"learn-ukrainian": configured},
        "invalid-utf8-machinery": {"learn-ukrainian": configured, "machinery": stale},
        "bom-machinery": {"learn-ukrainian": stale, "machinery": configured},
        "nul-machinery": {"learn-ukrainian": stale, "machinery": configured},
        "nonchar-machinery": {"learn-ukrainian": stale, "machinery": configured},
    }[present]
    for directory, values in files.items():
        env_file = home / ".config" / directory / "machinery.env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")

    if present == "dangling-link-machinery":
        machinery_dir = home / ".config" / "machinery"
        machinery_dir.mkdir(parents=True)
        (machinery_dir / "machinery.env").symlink_to(tmp_path / "gone.env")
        result = _systemd_exec_start(home)
        assert result.returncode != 0
        assert not record.exists()
        return

    if present == "invalid-utf8-machinery":
        (home / ".config" / "machinery" / "machinery.env").write_bytes(b"LU_PRODUCT_ROOT=/\xff\n")
        result = _systemd_exec_start(home)
        assert result.returncode != 0
        assert not record.exists()
        return

    if present in ("bom-machinery", "nul-machinery", "nonchar-machinery"):
        _executable(Path(stale[rr.INTERPRETER_ENV]), stand_in.read_text(encoding="utf-8"))
        settings = "".join(f"{key}={value}\n" for key, value in {rr.INTERPRETER_ENV: str(stand_in), **configured}.items())
        payload = {
            "bom-machinery": b"\xef\xbb\xbf" + settings.encode(),
            "nul-machinery": b"# \0\n" + settings.encode(),
            "nonchar-machinery": ("\ufdd0\n" + settings).encode("utf-8"),
        }[present]
        (home / ".config" / "machinery" / "machinery.env").write_bytes(payload)
        result = _systemd_exec_start(home)
        assert result.returncode != 0
        assert not record.exists()
        return

    if present in ("unreadable-machinery", "machinery-parent-unsearchable"):
        if os.geteuid() == 0:
            pytest.skip("root reads any file")
        locked = home / ".config" / "machinery"
        (locked if present == "machinery-parent-unsearchable" else locked / "machinery.env").chmod(0)
        try:
            result = _systemd_exec_start(home)
        finally:
            locked.chmod(0o700)
            if (locked / "machinery.env").exists():
                (locked / "machinery.env").chmod(0o600)
        assert result.returncode != 0
        assert not record.exists()
        return

    result = _systemd_exec_start(home)
    assert result.returncode == 0, result.stderr
    _assert_reporter_ran()


@pytest.mark.parametrize("repo", sorted(REPOS))
def test_runtime_target_interpreter_policy_and_state_roots_are_distinct(monkeypatch, layout, repo: str) -> None:
    for key, value in _configured(layout, repo).items():
        monkeypatch.setenv(key, value)
    roots = rr.machinery_roots()
    assert (roots.runtime, roots.primary, roots.state) == (
        rr.RUNTIME_ROOT,
        layout["primary"],
        layout["primary"],
    )
    assert (roots.rules_dir, roots.interpreter, roots.github_slug) == (
        rr.machinery_path(rr.RULES_DIR_REL),
        layout["python"],
        CONFIGURED_SLUG,
    )
    target = layout[repo]
    distinct = {roots.runtime, roots.rules_dir, roots.interpreter, roots.state}
    assert len(distinct) == 4
    if repo == "kube-dojo":
        assert target not in distinct
        assert worktree_claims.control_plane_root(target) == roots.state.resolve() != target.resolve()


# --------------------------------------------------------------------------- AC-02: defaults are today's values


def test_in_tree_layout_requires_an_explicit_state_root(clean_env, monkeypatch) -> None:
    assert rr.RUNTIME_ROOT == Path(rr.__file__).resolve().parents[2]
    # This case deliberately models the legacy in-tree copy, independently
    # of where pytest imported the installed resolver.
    monkeypatch.setattr(rr, "_IN_TREE_SOURCE", True)
    monkeypatch.setattr(rr, "RUNTIME_ROOT", REPO)
    # Interpreter selection is not under test here and depends on the host (a linked worktree whose
    # primary has no .venv, run by another checkout's venv, is refused by design), so pin it.
    stand_in = Path(sys.executable)
    monkeypatch.setattr(rr, "project_interpreter", lambda *args, **kwargs: stand_in)
    runtime = REPO
    primary = rr.main_checkout_root(runtime)
    with pytest.raises(rr.StateRootError, match=rr.LU_STATE_ROOT_ENV):
        rr.machinery_roots()
    monkeypatch.setenv(rr.LU_STATE_ROOT_ENV, str(primary))
    roots = rr.machinery_roots()
    assert roots.interpreter == stand_in
    assert roots.runtime == runtime == REPO
    assert (roots.primary, roots.state, roots.github_slug) == (
        primary,
        primary,
        DEFAULT_SLUG,
    )
    assert roots.rules_dir == Path(rr.__file__).resolve().parents[2] / "agents_extensions/shared/rules"
    assert rr.resolve_repo_root(REPO / "scripts/common/repo_root.py", 2) == primary
    assert worktree_claims.public_primary_root() == primary
    assert rr.rules_dir() == rules_core.ROOT / "agents_extensions/shared/rules"
    with pytest.raises(TypeError):
        rr.rules_dir(Path("/elsewhere"))
    assert rules_core.source_path("docs/x.md", REPO) == REPO / "docs/x.md"
    with pytest.raises(rules_core.RulesCoreMissing, match="LU_PRODUCT_ROOT"):
        rules_core.source_path("docs/x.md")


def test_unset_configuration_refuses_unanchored_dispatch_roots() -> None:
    """Installed dispatch consumers refuse state and product access without anchors."""
    roots = _import_time_roots(_subprocess_env())
    assert roots["public"] is None
    assert roots["kube-dojo"] is None
    assert roots["tasks_dir"] is None
    assert roots["bridge_state"] is None
    assert roots["errors"] == {
        "public": "ProductRootError", "kube-dojo": "StateRootError",
        "tasks_dir": "StateRootError", "bridge_state": "StateRootError",
    }
    assert roots["slug"] == DEFAULT_SLUG
    assert roots["bridge_dispatcher"] == [sys.executable, "-I", "-m", "lu_machinery.dispatch", "wait", "probe", "--timeout", "1"]


@pytest.mark.parametrize("git_metadata", ["gitfile", "symlink-to-admin-dir", "copied-admin-dir", "absent"])
def test_a_linked_worktree_is_never_the_configured_primary_or_state_root(
    monkeypatch, tmp_path: Path, git_metadata: str
) -> None:
    """State stays on a primary checkout: a configured worktree would split records from closeout's locks."""
    primary, tree = _linked_worktree(tmp_path)
    admin = primary / ".git" / "worktrees" / "wt"
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    if git_metadata != "gitfile":
        (tree / ".git").unlink()
    if git_metadata == "symlink-to-admin-dir":
        (tree / ".git").symlink_to(admin, target_is_directory=True)
    elif git_metadata == "copied-admin-dir":
        (tree / ".git").mkdir()
        (tree / ".git" / "commondir").write_text(f"{primary / '.git'}\n", encoding="utf-8")
    monkeypatch.setenv(rr.PRIMARY_ROOT_ENV, str(tree))
    monkeypatch.setenv(rr.LU_STATE_ROOT_ENV, str(tree))
    with pytest.raises(rr.MachineryConfigError, match="not a linked worktree"):
        rr.machinery_roots()
    if git_metadata != "absent":
        for resolve in (rr.state_root, lambda: rr.resolve_repo_root(Path(rr.__file__), 2)):
            with pytest.raises(rr.MachineryConfigError, match="not a linked worktree"):
                resolve()
        with pytest.raises(worktree_claims.ControlPlaneError):
            worktree_claims.public_primary_root()


def test_an_empty_git_directory_is_never_the_configured_primary(clean_env, monkeypatch, tmp_path: Path) -> None:
    """A stray empty .git is not a repository, so it never anchors state; every primary Git accepts still does.

    Git's own test also accepts an unborn symlinked HEAD and an object directory named by
    GIT_OBJECT_DIRECTORY instead of .git/objects.
    """
    stray = tmp_path / "stray"
    (stray / ".git").mkdir(parents=True)
    monkeypatch.setenv(rr.PRIMARY_ROOT_ENV, str(stray))
    monkeypatch.setenv(rr.LU_STATE_ROOT_ENV, str(stray))
    for resolve in (rr.configured_primary_root, rr.state_root, rr.machinery_roots):
        with pytest.raises(rr.MachineryConfigError, match="not a real Git directory"):
            resolve()
    real = tmp_path / "real"
    real.mkdir()
    # Each repository is named explicitly, so no inherited setting can make Git initialize another.
    subprocess.run(["git", f"--git-dir={real / '.git'}", f"--work-tree={real}", "init", "-q"],
                   check=True, capture_output=True, timeout=30)
    monkeypatch.setenv(rr.PRIMARY_ROOT_ENV, str(real))
    monkeypatch.setenv(rr.LU_STATE_ROOT_ENV, str(real))
    assert rr.configured_primary_root() == real
    assert rr.state_root() == real
    (real / ".git" / "HEAD").unlink()
    (real / ".git" / "HEAD").symlink_to("refs/heads/unborn")
    assert rr.configured_primary_root() == real
    odb = tmp_path / "odb"
    odb.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    subprocess.run(["git", f"--git-dir={external / '.git'}", f"--work-tree={external}", "init", "-q"],
                   check=True, capture_output=True, timeout=30, env={**os.environ, "GIT_OBJECT_DIRECTORY": str(odb)})
    assert not (external / ".git" / "objects").exists()
    configured = {rr.PRIMARY_ROOT_ENV: str(external), "GIT_OBJECT_DIRECTORY": str(odb)}
    assert rr.configured_primary_root(configured) == external
    with pytest.raises(rr.MachineryConfigError, match="not a real Git directory"):
        rr.configured_primary_root({rr.PRIMARY_ROOT_ENV: str(external)})


def test_unset_configuration_keeps_todays_interpreter_order(clean_env, tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    own = _executable(checkout / ".venv" / "bin" / "python", "#!/bin/sh\n")
    assert rr.project_interpreter(checkout) == own


def test_unset_configuration_reexecs_with_this_interpreter(clean_env, monkeypatch, tmp_path: Path) -> None:
    runtime_primary, tree = _linked_worktree(tmp_path)
    call = _reexec(monkeypatch, tree)
    assert call == [sys.executable, sys.executable, "-I", str(runtime_primary / "lu_machinery/dispatch.py"), "list"]


@pytest.mark.parametrize("metadata", [b"gitdir: /nonexistent/metadata\n", b"gitdir: \xff\n", b"gitdir: /a\0b\n"])
def test_linked_worktree_entry_refuses_an_unresolvable_primary(
    clean_env, monkeypatch, tmp_path: Path, capsys, metadata: bytes
) -> None:
    """A linked worktree whose Git metadata names no primary refuses instead of running its own dispatcher.

    Restored from learn-ukrainian ``tests/dispatcher/test_core_worktree_entry.py`` at 5aba2adb (machinery #904).
    Defect class: an unresolvable, undecodable or NUL-bearing gitdir lets a stale worktree supervise tasks (FR-43).
    """
    _, tree = _linked_worktree(tmp_path)
    (tree / ".git").write_bytes(metadata)
    calls: list[tuple] = []
    monkeypatch.setattr(dispatcher_primary, "in_tree_source", lambda: True)
    monkeypatch.setattr(dispatcher_primary, "machinery_path", lambda relative: tree / "lu_machinery" / relative)
    monkeypatch.setattr(dispatcher_primary.os, "execv", lambda *args: calls.append(args))
    with pytest.raises(SystemExit) as refused:
        dispatcher_primary.exec_primary(["list"])
    assert refused.value.code == 2
    assert "cannot resolve the primary checkout of linked worktree" in capsys.readouterr().err
    assert calls == []


def test_reporter_unit_takes_every_root_from_the_required_settings_file(tmp_path: Path) -> None:
    """Defect class: a packaged unit that hardcodes where the product checkout or its interpreter lives,
    or starts when no settings file exists."""
    unit = _unit_lines()
    assert "WorkingDirectory" not in unit
    assert unit["Environment"] == ["PATH=/usr/local/bin:/usr/bin:/bin"]
    assert unit["RuntimeDirectory"] == ["learn-ukrainian-project-state-reporter"]
    assert unit["EnvironmentFile"] == [
        "-%t/learn-ukrainian-project-state-reporter/legacy.env",
        "-%t/learn-ukrainian-project-state-reporter/machinery.env",
    ]
    # Missing settings files refuse to start the reporter.
    result = _systemd_exec_start(_systemd_home(tmp_path))
    assert result.returncode != 0


def test_machinery_path_refuses_absolute_traversal_and_escaping_symlink_inputs(monkeypatch, tmp_path: Path) -> None:
    """Defect class: a package-relative machinery lookup that names a file outside the package."""
    assert rr.machinery_root() == Path(rr.__file__).resolve().parents[1]
    package = (tmp_path / "package").resolve()
    (package / "config").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (package / "escape").symlink_to(outside)
    (package / "inside").symlink_to(package / "config")
    (package / "loop").symlink_to(package / "loop")
    monkeypatch.setattr(rr, "_MACHINERY_ROOT", package)
    assert rr.machinery_path("config/model_catalog.yaml") == package / "config" / "model_catalog.yaml"
    assert rr.machinery_path("inside/model_catalog.yaml") == package / "inside" / "model_catalog.yaml"
    for value in (
        "/etc/passwd",
        str(package / "config" / "model_catalog.yaml"),
        "../outside/x",
        "config/../../outside/x",
        "config/..",
        "./config",
        "config//x",
        "",
        "config/\x00",
        "escape",
        "escape/x",
        "loop/x",
    ):
        with pytest.raises(ValueError):
            rr.machinery_path(value)


def test_non_git_state_root_uses_lu_repos_root_for_siblings_and_worktree_locks(
    clean_env, monkeypatch, tmp_path: Path
) -> None:
    """Defect class: detached non-Git state root breaking sibling resolution or worktree lock paths."""
    from lu_machinery.dispatcher import git as dispatch_git
    from lu_machinery.orchestration import fleet_repos, merge_queue_keeper

    state = tmp_path / "var-lib-machinery"
    state.mkdir()
    repos = tmp_path / "repos"
    repos.mkdir()
    machinery_checkout = repos / "machinery"
    public_checkout = repos / "learn-ukrainian"
    custom_primary = repos / "custom-primary"
    for checkout in (machinery_checkout, public_checkout, custom_primary):
        subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)

    monkeypatch.setenv(rr.LU_STATE_ROOT_ENV, str(state))
    monkeypatch.setenv(rr.REPOS_ROOT_ENV, str(repos))

    assert dispatch_git.resolve_repo("machinery")[0] == machinery_checkout.resolve()
    assert fleet_repos.resolve_fleet_repo("machinery", primary_root=rr.state_root())[1] == machinery_checkout.resolve()
    assert fleet_repos.resolve_fleet_repo("public", primary_root=rr.state_root())[1] == public_checkout.resolve()
    assert worktree_claims.control_plane_root(machinery_checkout) == state.resolve()
    assert worktree_claims.control_plane_root(public_checkout) == state.resolve()
    expected_locks = state.resolve() / "batch_state" / "locks" / worktree_claims.LOCK_DIR_NAME
    assert worktree_claims.repository_lock_dir(worktree_claims.control_plane_root(machinery_checkout)) == expected_locks
    assert worktree_claims.repository_lock_dir(rr.state_root()) == expected_locks

    # Non-default keeper repos get distinct per-repo state/lock files under non-Git LU_STATE_ROOT,
    # including when LU_STATE_ROOT is a primary Git checkout.
    default_state, default_lock = merge_queue_keeper.default_keeper_paths(public_checkout)
    mach_state, mach_lock = merge_queue_keeper.default_keeper_paths(machinery_checkout, "learn-ukrainian/machinery")
    assert default_state == state.resolve() / "batch_state/merge_queue_keeper.json"
    assert mach_state == state.resolve() / "batch_state/merge_queue_keeper/learn-ukrainian__machinery.json"
    assert mach_lock == state.resolve() / "batch_state/locks/merge_queue_keeper.learn-ukrainian__machinery.lock"
    assert default_state != mach_state and default_lock != mach_lock

    # With LU_PRIMARY_REPO_ROOT set (custom basename) and LU_REPOS_ROOT unset, every resolver
    # still converges on primary.parent for siblings and primary itself for default repo.
    monkeypatch.delenv(rr.REPOS_ROOT_ENV)
    monkeypatch.setenv(rr.LU_PRIMARY_ROOT_ENV, str(custom_primary))
    assert fleet_repos.resolve_fleet_repo("public", primary_root=rr.state_root())[1] == custom_primary.resolve()
    assert dispatch_git.resolve_repo("machinery")[0] == machinery_checkout.resolve()
    assert fleet_repos.resolve_fleet_repo("machinery", primary_root=rr.state_root())[1] == machinery_checkout.resolve()
    assert worktree_claims.control_plane_root(custom_primary) == state.resolve()
    assert worktree_claims.control_plane_root(machinery_checkout) == state.resolve()
    with monkeypatch.context() as mp:
        mp.setenv(rr.PRODUCT_ROOT_ENV, str(custom_primary))
        assert dispatch_git.resolve_repo("public")[0] == custom_primary.resolve()
        assert fleet_repos.resolve_fleet_repo("public", primary_root=rr.state_root())[1] == custom_primary.resolve()

    # With LU_REPOS_ROOT also set, default repo still honors configured LU_PRIMARY_REPO_ROOT.
    monkeypatch.setenv(rr.REPOS_ROOT_ENV, str(repos))
    assert fleet_repos.resolve_fleet_repo("public", primary_root=rr.state_root())[1] == custom_primary.resolve()

    # With non-Git LU_STATE_ROOT and neither LU_REPOS_ROOT nor LU_PRIMARY_REPO_ROOT, sibling
    # resolution fails closed instead of falling back to state_root().parent.
    monkeypatch.delenv(rr.REPOS_ROOT_ENV)
    monkeypatch.delenv(rr.LU_PRIMARY_ROOT_ENV)
    with pytest.raises(fleet_repos.FleetRepoError):
        fleet_repos.resolve_fleet_repo("public", primary_root=rr.state_root())
    with pytest.raises(fleet_repos.FleetRepoError):
        fleet_repos.resolve_fleet_repo("machinery", primary_root=rr.state_root())
    with pytest.raises(worktree_claims.ControlPlaneError):
        worktree_claims.control_plane_root(machinery_checkout)

    # An explicit legacy Git state root also holds repository-specific state and locks.
    monkeypatch.setenv(rr.LU_STATE_ROOT_ENV, str(public_checkout))
    today_mach_state, today_mach_lock = merge_queue_keeper.default_keeper_paths(
        machinery_checkout, "learn-ukrainian/machinery"
    )
    assert today_mach_state == public_checkout.resolve() / "batch_state/merge_queue_keeper/learn-ukrainian__machinery.json"
    assert today_mach_lock == public_checkout.resolve() / "batch_state/locks/merge_queue_keeper.learn-ukrainian__machinery.lock"
