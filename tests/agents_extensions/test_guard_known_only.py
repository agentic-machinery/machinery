"""`guard-secret-print.py --known-only`: the rule for the hook of a whole server (machinery-infra#2784).

Every key here is invented. PASS holds the shapes of real commands that the strict
rule refused in a replay of three days; STOP holds what prints a key.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.agents_extensions.test_guard_secret_print import HOOK_PATH, REPO_ROOT

KEY = "invented-value-0001"
STOP = [
    "cat .env",
    'echo "$DEMO_API_KEY"',
    "env",
    "printenv",
    "env | sort",
    "printenv GH_TOKEN",
    "env | grep -i key",
    "env | grep -E 'TOKEN|KEY'",
    "env | grep -i anthropic",
    "env | grep -v PATH",
    "cat ~/.secrets/*",
    "set",
    "export -p",
    "echo $GITHUB_TOKEN | cut -c1-9",
    "cat /proc/self/environ",
    "tr '\\0' '\\n' < /proc/1/environ",
    "tr '\\0' '\\n' < /proc/1/environ | grep TOKEN",
    "grep -a KEY /proc/1/environ",
    "bash -c 'cat .env'",
    "ssh h 'cat .env'",
    "bash <<'E'\ncat .env\nE",
    "bash $N/x.sh; cat .env",
    "M=/a; bash $M/x.sh && env",
    "python3 -c 'import os; print(os.environ)'",
    "python3 -c 'import os; print(dict(os.environ))'",
    "python3 -c 'import os,json; print(json.dumps(dict(os.environ)))'",
    "python3 - <<'E'\nimport os\nfor k, v in os.environ.items(): print(k, v)\nE",
    "python3 -c 'import os; print(os.environ[\"GH_TOKEN\"])'",
    "node -e 'console.log(process.env)'",
    "python3 -c 'import subprocess; subprocess.run([\"env\"])'",
    "head -5 .env",
    "grep = .env",
    "base64 .env",
    "echo `cat .env`",
    "cat .env | grep DEMO",
    "cp .env x; cat .env",
    "cat <(env)",
    "grep A <(cat .env)",
    "sed -n 1,5p .env",
    "grep DEMO .env",
    "cut -c1-80 .env",
    "cat .env | grep -v PORT",
    "grep -o '.*KEY.*' .env",
    "cat a/seat.env",
    "env | grep -o '[A-Z_]*=.*'",
]
PASS = [
    "git status",
    "bash $N/win.sh s2 < $M/x",
    "sh ~/x.sh",
    "env | grep -E '^LU_|TASK' | cut -c1-160",
    "env | grep -i fleet_comms",
    "compgen -e | grep '^GIT_'",
    "env | grep LU_ | sed 's/=.*//' | tr '\\n' ' '",
    "printenv | grep -i 'LU_\\|KUBE\\|TMPDIR'",
    "env | grep -i -E 'TMP|LU_|TOKEN' | grep -vi token",
    "python3 - <<'E'\nimport os\np = os.environ.get(NAME)\nE",
    "python3 -c 'import os; print([k for k in os.environ if k.startswith(\"LU_\")])'",
    "with-key.py google-vertex.key GEMINI_API_KEY -- x",
    "tr '\\0' '\\n' < /proc/$p/environ | grep -E '^CLAUDE_CONFIG_DIR'",
    "pkill -f foo",
    "ls -l .env",
    "cat .env.example",
    "env -i PATH=/bin ls",
    "grep -c A <(tr x y < /proc/$(id)/environ)",
    "env | grep -oE '^(LU|CLAUDE|ANTHROPIC)[A-Z_]*' | sort",
    "grep -c export $L/unit.env",
    "sed -i 's/a/b/' seat.env",
    "sed -n 's/^LU_PYTHON=//p' seat.env",
    "sed 's/=.*/=…/' runtime.env",
    "sed -E 's/((TOKEN|KEY)[A-Z_]*=).*/x/' $D/seat.env",
    "cat session-lease.env | grep -vE 'TOKEN|SECRET|FENCE|KEY'",
    "grep -rlE 'a|b' --include=*.env private",
    "grep -n 'claude\\|CLAUDE' seat.env up.sh",
    "python3 - <<'E'\nb = yaml.safe_load(x)[\"env\"]\nsubprocess.run(cmd, env=dict(os.environ, A=1))\nE",
]


@pytest.fixture
def box(tmp_path: Path) -> Path:
    (tmp_path / "a").mkdir()
    for name in (".env", "a/seat.env"):
        (tmp_path / name).write_text(f"PORT=1\nDEMO_API_KEY={KEY}\n")
    (tmp_path / "seat.env").write_text("LU_PYTHON=/x\nCLAUDE_CONFIG_DIR=/y\n")
    return tmp_path


def hook(box: Path, command: object, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """One real start of the hook, without the secrets of the test's own environment."""
    payload = {"cwd": str(box), "transcript_path": "/x/sessions/1.jsonl", "tool_input": {"command": command}}
    clean = {"PATH": os.environ["PATH"], "HOME": str(box.parent), "PYTHONPATH": str(REPO_ROOT), **env}
    return subprocess.run(
        # The test setup hands a variable with a token to every child; the hook would rightly look for it.
        ["env", "-u", "LU_TEST_CURSOR_SESSION_TOKEN", sys.executable, str(HOOK_PATH), *args],
        input=json.dumps(payload),
        env=clean,
        capture_output=True,
        text=True,
        umask=0o022,
        timeout=20,
        check=False,
    )


@pytest.mark.parametrize("command", STOP)
def test_known_only_stops_what_prints_a_key(box: Path, command: str) -> None:
    """Defect class: `--known-only` failing to block a recognised secret-printing command or leaking values."""
    done = hook(box, command, "--known-only")
    assert done.returncode == 2 and "BLOCKED by guard-secret-print" in done.stderr
    assert KEY not in done.stderr + done.stdout


@pytest.mark.parametrize("command", PASS)
def test_known_only_lets_ordinary_commands_run(box: Path, command: str) -> None:
    """Defect class: `--known-only` falsely refusing ordinary non-secret commands from server traffic."""
    done = hook(box, command, "--known-only")
    assert (done.returncode, done.stderr) == (0, "")


def test_a_filter_is_tried_on_the_names_that_are_set(box: Path) -> None:
    """Defect class: `env | grep` ignoring secret variable names currently set in the hook environment."""
    command = "env | grep '^LU_'"
    assert hook(box, command, "--known-only", LU_PLACE="/x").returncode == 0
    assert hook(box, command, "--known-only", LU_DEMO_TOKEN=KEY).returncode == 2


@pytest.mark.parametrize("command", ["bash $N/win.sh s2", "env | grep -E '^LU_'", "pkill -f foo"])
def test_without_the_switch_the_strict_rule_stays(box: Path, command: str) -> None:
    """Defect class: adding `--known-only` relaxing the default strict rule when the switch is omitted."""
    assert hook(box, command).returncode == 2


def test_the_log_counts_without_the_command(box: Path) -> None:
    """Defect class: `--log` missing unread counts, leaking directory/command text, or using loose file permissions."""
    log = box / "unread.jsonl"
    hook(box, "git status", "--known-only", "--log", str(log))
    assert not log.exists()
    # An ordinary non-repo directory must map to `other` rather than leaking its name into the log.
    hook(box, "bash $SECRET_PLACE/x.sh", "--known-only", "--log", str(log))
    [row] = [json.loads(line) for line in log.read_text().splitlines()]
    assert row.pop("time") > 0
    assert row == {"program": "codex", "repository": "other", "reason": "shell command not readable"}
    assert box.name not in log.read_text()
    assert log.stat().st_mode & 0o777 == 0o600
    # A trusted fleet repository checkout is attributed by its fleet_repos.yaml local_name; unknown remotes stay `other`.
    (box / ".git").mkdir()
    (box / ".git" / "config").write_text('[remote "origin"]\n\turl = https://github.com/agentic-machinery/machinery.git\n')
    hook(box, "bash $SECRET_PLACE/x.sh", "--known-only", "--log", str(log))
    (box / ".git" / "config").write_text('[remote "origin"]\n\turl = https://github.com/other-org/private-name.git\n')
    hook(box, "bash $SECRET_PLACE/x.sh", "--known-only", "--log", str(log))
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["repository"] for r in rows] == ["other", "machinery", "other"]
    assert "private-name" not in log.read_text()


def test_a_log_that_cannot_be_written_stops_nothing(box: Path) -> None:
    """Defect class: an unwritable or FIFO `--log` target breaking hook exit status or hanging."""
    os.mkfifo(box / "pipe")
    for log in (box / "none" / "x", box / "pipe", box):
        assert hook(box, "bash $N/x.sh", "--known-only", "--log", str(log)).returncode == 0
        assert hook(box, "cat .env", "--known-only", "--log", str(log)).returncode == 2


def test_a_settings_file_that_is_a_pipe_does_not_hang(box: Path) -> None:
    """Defect class: `_secret_settings` blocking indefinitely on a FIFO `.env` file."""
    os.mkfifo(box / "pipe.env")
    clean = {"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO_ROOT)}
    payload = json.dumps({"cwd": str(box), "tool_input": {"command": "cat pipe.env"}})
    done = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--known-only"],
        input=payload,
        env=clean,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert done.returncode == 2


@pytest.mark.parametrize("command", [None, 5, ["env"]])
def test_an_unreadable_payload_passes_and_is_counted(box: Path, command: object) -> None:
    """Defect class: malformed hook payloads blocking commands instead of passing and logging in `--known-only`."""
    log = box / "unread.jsonl"
    assert hook(box, command, "--known-only", "--log", str(log)).returncode == 0
    assert "hook payload not readable" in log.read_text()


def test_the_override_still_works(box: Path) -> None:
    """Defect class: `LEARN_UK_SECRETS_OK=1` failing to override `--known-only`."""
    assert hook(box, "cat .env", "--known-only", LEARN_UK_SECRETS_OK="1").returncode == 0


def test_self_test_names_the_switch(box: Path) -> None:
    """Defect class: `--known-only --self-test` failing to distinguish a release that supports the switch."""
    done = hook(box, "", "--known-only", "--self-test")
    assert (done.returncode, done.stdout) == (0, "known-only\n")


def test_secret_settings_never_leaks_value_and_catches_pat(box: Path) -> None:
    """Defect class: `_secret_settings` leaking file values to stderr/log or missing `_PAT` settings."""
    pat_val = "invented-pat-value-9999"
    (box / "pat.env").write_text(f"PORT=1\nGITHUB_PAT={pat_val}\n")
    (box / "big.env").write_text("A=1\n" * 300_000)
    log = box / "unread.jsonl"

    blocked = hook(box, "cat pat.env", "--known-only", "--log", str(log))
    assert blocked.returncode == 2
    assert pat_val not in blocked.stderr + blocked.stdout
    assert not log.exists() or pat_val not in log.read_text()

    oversized = hook(box, "cat big.env", "--known-only", "--log", str(log))
    assert oversized.returncode == 2

    filtered = hook(box, "cat pat.env | grep '^PORT='", "--known-only", "--log", str(log))
    assert filtered.returncode == 0
    assert pat_val not in filtered.stderr + filtered.stdout
    assert not log.exists() or pat_val not in log.read_text()


@pytest.mark.parametrize(
    "command",
    [
        "env | grep -E '([A-Z_]+)+=!'",
        "env | grep -E '((A|A_))+!'",
        "env | grep -E '(a+)+b'",
        "env | grep -E '(.*a){25}Z'",
        "env | grep -E '([A-Z]|[A-Z_])+!'",
        "env | grep -E '.*.*.*.*Z'",
        "env | grep -E 'a{10000}'",
        "env | grep -E '(a)\\1'",
        "env | grep -E '(a+){,25}Z'",
        "env | grep -E '(a|a){,25}Z'",
        "env | grep -E '(a+){,}Z'",
        "env | grep -E 'a{,10000}'",
    ],
)
def test_grep_redos_pattern_fails_closed_quickly(box: Path, command: str) -> None:
    """Defect class: ReDoS grep pattern exhausting hook time or bypassing env filtering."""
    clean = {"PATH": os.environ["PATH"], "HOME": str(box.parent), "PYTHONPATH": str(REPO_ROOT)}
    payload = json.dumps({"cwd": str(box), "tool_input": {"command": command}})
    done = subprocess.run(
        ["env", "-u", "LU_TEST_CURSOR_SESSION_TOKEN", sys.executable, str(HOOK_PATH), "--known-only"],
        input=payload,
        env=clean,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert done.returncode == 2 and "BLOCKED by guard-secret-print" in done.stderr


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("env | grep -A 1 PATH", 2),
        ("env | grep --after-context=1 PATH", 2),
        ("env | grep --ignore-case key", 2),
        ("env | grep --invert-match PATH", 2),
        ("env | grep -eKEY", 2),
        ("env | grep -eCLOUD_TOKEN", 2),
        ("grep -e'L\\|KEY' .env", 2),
        ("grep -eCLAUDE <(env)", 2),
        ("env | grep --regexp=TOKEN", 2),
        ("env | grep -m 5 KEY", 2),
        ("env | grep -E '^GH_TOKEN=ghp_'", 2),
        ("env | grep -E '^GH_TOKEN.*ghp_'", 2),
        ("env | grep -v '^GH_TOKEN=x'", 2),
        ("env | grep -oE 'ghp_[A-Za-z0-9]+'", 2),
        ("env | grep -oE '^.{20}'", 2),
        ("env | grep -oE '^GH_TOKEN=ghp_[A-Za-z0-9]+'", 2),
        ("env | grep -oE '^GH_TOKEN.ghp_'", 2),
        ("env | grep -oE '^GH_TOKEN\\S+'", 2),
        ("env | grep -oE '^GH_TOKEN[!-~]+'", 2),
        ("env | grep -oE '^[^=]+'", 0),
        ("grep -ieKEY .env", 2),
        ("grep -ie 'KEY' .env", 2),
        ("grep -ie'L\\|KEY' .env", 2),
        ("grep -ieI_KEY .env", 2),
        ("env | grep -e ''", 2),
        ("env | grep --regexp=", 2),
        ("env | grep ''", 2),
        ("grep -e '' .env", 2),
        ("env | grep -A 0 PATH", 0),
        ("env | grep --count KEY", 0),
    ],
)
def test_grep_long_flags_context_and_glued_e_handled(box: Path, command: str, expected: int) -> None:
    """Defect class: grep long flags, context lines, value-testing patterns, or glued `-e` bypassing env filtering."""
    assert hook(box, command, "--known-only").returncode == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("env | sed -n 's/=/: /p'", 2),
        ("env | sed -n '/TOKEN/p'", 2),
        ("env | sed -n '/^GH_TOKEN=ghp_/p'", 2),
        ("env | sed -n 's/^GH_TOKEN=ghp_//p'", 2),
        ("env | sed 's/TOKEN/REDACTED/'", 2),
        ("env | sed 's/=.*/=&/'", 2),
        ("env | sed -E 's/(.*)=(.*)/\\1=\\2/'", 2),
        ("env | sed 'p; s/=.*//'", 2),
        ("env | sed -e 's/=/:/' -e 's/=.*//'", 2),
        ("env | sed -e 's/TOKEN/T/' -e '/TOKEN/d'", 2),
        ("env | sed -n 's/^GH_TOKEN=//p'", 2),
        ("cat .env | sed -n 's/=/: /p'", 2),
        ("env | awk -F= '{print $1, $2}'", 2),
        ("env | awk -F= '{print $0}'", 2),
        ("env | awk -F= '{print}'", 2),
        ("env | awk -F= 'BEGIN{FS=\":\"}{print $1}'", 2),
        ("env | awk -F= '{FS=\":\"; print $1}'", 2),
        ("env | awk -F= -v FS=: '{print $1}'", 2),
        ("env | awk -F= --assign=FS=: '{print $1}'", 2),
        ("env | awk -F= '{print $1}' FS=:", 2),
        ("env | awk 'BEGIN{FS=\"=\"}{print $1}' FS=:", 2),
        ("env | awk '/TOKEN/'", 2),
        ("env | awk '/^GH_TOKEN=ghp_/'", 2),
        ("env | awk '{print $1}'", 2),
        ("env | sed 's/=.*//'", 0),
        ("env | sed -E 's/^([^=]+)=.*/\\1=<redacted>/'", 0),
        ("env | sed -n 's/^LU_PYTHON=//p'", 0),
        ("env | sed -n 's/^LU_PYTHON=//p; s/^CLAUDE_CONFIG_DIR=//p'", 0),
        ("env | awk -F= '{print $1}'", 0),
        ("env | awk 'BEGIN{FS=\"=\"}{print $1}'", 0),
        ("env | awk 'END{print NR}'", 0),
    ],
)
def test_sed_and_awk_value_exposure_closed(box: Path, command: str, expected: int) -> None:
    """Defect class: sed or awk over env/`.env` passing when it still prints secret values."""
    assert hook(box, command, "--known-only").returncode == expected


def test_sed_partial_redaction_refuses_unmatched_secret(box: Path) -> None:
    """Defect class: partial key-name redaction in sed allowing other secret settings (`DB_PASSWORD`) to pass."""
    (box / "db.env").write_text(f"DEMO_API_KEY={KEY}\nDB_PASSWORD={KEY}\n")
    assert hook(box, "sed -E 's/((TOKEN|KEY)[A-Z_]*=).*/x/' db.env", "--known-only").returncode == 2


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('python3 -c \'from pathlib import Path; Path("t.py").write_text("import os; print(os.environ)\\n")\'', 0),
        ("python3 - <<'E'\nfrom pathlib import Path\nPath('t.py').write_text('x = os.environ[\"GH_TOKEN\"]\\n')\nE", 0),
        ("python3 -c '# example: print(os.environ)\nprint(\"ok\")'", 0),
        ('python3 -c \'s = "subprocess.run([\\"env\\"])"; print(len(s))\'', 0),
        ("python3 -m pytest -k 'print(os.environ)'", 0),
        ('node -e \'const s = "console.log(process.env)"; console.log(s.length)\'', 0),
        ('node -e \'const s = "process.env.GH_TOKEN"; console.log(s.length)\'', 0),
        ('node -p \'"process.env"\'', 0),
        ("node -p 'process.env.PATH'", 0),
        ("node -p 'process.env'", 2),
        ("node -pe 'process.env'", 2),
        ("node -ep 'process.env'", 2),
        ("node -p -e 'process.env'", 2),
        ("node -e 'process.env' -p", 2),
        ("node --print 'JSON.stringify(process.env)'", 2),
        ("node -p 'process.env.GH_TOKEN'", 2),
        ('node -pe \'"process.env"\'', 0),
        ("node -pe 'process.env.PATH'", 0),
        ("node -e 'if (!process.env.GH_TOKEN) process.exit(1)'", 0),
        ("node -e 'console.log(process.env.GH_TOKEN)'", 2),
        ("python3 -c 'import os, sys; sys.exit(0 if os.environ.get(\"GH_TOKEN\") else 1)'", 0),
        ('python3 -c \'import os; print("SET" if os.getenv("GH_TOKEN") else "UNSET")\'', 0),
        ('python3 -c \'import os; v = os.getenv("GH_TOKEN"); print(v)\'', 2),
        ('python3 -c \'import os; v = os.getenv("GH_TOKEN"); print(v[:4])\'', 2),
        ('python3 -c \'import os; print(os.getenv("GH_TOKEN") or "x")\'', 2),
        ("python3 -c 'import os; print(f\"{os.environ}\")'", 2),
        ("python3 -c 'import os; d = dict(os.environ); print(d)'", 2),
        ("python3 -c 'import os; print(*os.environ.items())'", 2),
        ("python3 -c 'import os; print([os.environ[k] for k in os.environ])'", 2),
        ('python3 -c \'import os; print(os.getenv("GH_TOKEN"))\'', 2),
        ('python3 -c \'import os; os.system("env")\'', 2),
    ],
)
def test_program_literal_text_passes_while_real_env_print_stops(box: Path, command: str, expected: int) -> None:
    """Defect class: inline program check confusing string literals/comments with real env printing or missing Node `-p`."""
    done = hook(box, command, "--known-only")
    assert done.returncode == expected
    if expected == 0:
        assert done.stderr == ""


def test_python_invalid_escape_literal_emits_no_stderr_warning(box: Path) -> None:
    """Defect class: `ast.parse` emitting `SyntaxWarning` to stderr when allowing a Python command."""
    done = hook(box, r"""python3 -c 's = "\?"'""", "--known-only")
    assert (done.returncode, done.stderr) == (0, "")


def test_standalone_hook_syntax_compatible_with_python_312() -> None:
    """Defect class: Python 3.14-only syntax (such as unparenthesized `except A, B:`) breaking standalone hook startup on Python 3.12."""
    import ast

    ast.parse(HOOK_PATH.read_text(encoding="utf-8"), filename=str(HOOK_PATH), feature_version=(3, 12))


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("ssh h env", 2),
        ("ssh h -t env", 2),
        ("ssh h -o BatchMode=yes env", 2),
        ("ssh -P mytag h env", 2),
        ("ssh h cat .env", 2),
        ("ssh -o StrictHostKeyChecking=no h 'cat .env'", 2),
        ('ssh -o "BatchMode yes" h echo ok', 0),
        ("ssh h -o BatchMode=yes echo ok", 0),
        ("env | cat 1>&2", 2),
        ("env | cat 1>&2 | wc -l", 2),
        ("env | grep KEY 1>&2 | cut -d= -f1", 2),
        ("env | tee /dev/stderr | wc -l", 2),
        ("env | grep '^LU_' 1>&2 | wc -l", 0),
        ("env 1>&2 | grep '^LU_'", 2),
        ("env > /dev/tty | wc -l", 2),
        ("cat .env 1>&2 | grep '^PORT='", 2),
        ("env | cat > /dev/tty", 2),
        ("env | cat > /dev/null", 0),
    ],
)
def test_ssh_unquoted_remote_and_visible_redirect_handled(box: Path, command: str, expected: int) -> None:
    """Defect class: `ssh` options/remote boundaries or visible `1>&2`/`/dev/tty` redirects bypassing `--known-only`."""
    assert hook(box, command, "--known-only").returncode == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("printenv GH_TOKEN | cut -d= -f1", 2),
        ("printenv GH_TOKEN | cat | cut -d= -f1", 2),
        ("printenv GH_TOKEN | sed 's/=.*//'", 2),
        ("printenv GH_TOKEN | awk -F= '{print $1}'", 2),
        ("printenv GH_TOKEN | grep '^LU_'", 2),
        ("printenv GH_TOKEN | wc -l", 0),
        ("printenv GH_TOKEN | grep -c x", 0),
    ],
)
def test_named_printenv_bare_value_not_credited_with_kv_transforms(box: Path, command: str, expected: int) -> None:
    """Defect class: named `printenv VAR` (bare values) credited with `NAME=value` redactors or key filters."""
    assert hook(box, command, "--known-only").returncode == expected


def test_effective_directory_tracked_for_relative_dotenv_reads(box: Path) -> None:
    """Defect class: relative `.env` check reading starting-directory file after `cd` or `env -C` changes directory."""
    sub = box / "sub"
    sub.mkdir()
    (sub / "seat.env").write_text(f"PORT=1\nDEMO_API_KEY={KEY}\n")
    (sub / "clean.env").write_text("LU_PYTHON=/x\n")
    # box/seat.env is clean (no secrets), while box/sub/seat.env holds DEMO_API_KEY.
    assert hook(box, "cat seat.env", "--known-only").returncode == 0
    assert hook(box, "cd sub && cat seat.env", "--known-only").returncode == 2
    assert hook(box, "cd sub; cat seat.env", "--known-only").returncode == 2
    assert hook(box, 'cd "$D" && cat seat.env', "--known-only").returncode == 2
    assert hook(box, "cd - && cat seat.env", "--known-only").returncode == 2
    assert hook(box, "env -C sub cat seat.env", "--known-only").returncode == 2
    assert hook(box, "cd sub && cat clean.env", "--known-only").returncode == 0
    assert hook(box, "(cd sub && cat clean.env); cat seat.env", "--known-only").returncode == 0
    assert hook(box, "false && cd sub; cat seat.env", "--known-only").returncode == 2


def test_known_only_resets_global_state_between_in_process_calls(monkeypatch: pytest.MonkeyPatch, box: Path) -> None:
    """Defect class: `--known-only` global flag leaking into subsequent in-process strict `main()` calls."""
    import io

    from tests.agents_extensions.test_guard_secret_print import guard

    payload = json.dumps({"cwd": str(box), "tool_input": {"command": "env | grep -E '^SAFE_PREFIX_'"}})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert guard.main(["--known-only"]) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert guard.main([]) == 2
