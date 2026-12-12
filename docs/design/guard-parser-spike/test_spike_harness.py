"""Regression tests for spike_harness.py subprocess failure classification and JSON preservation (#2553).

Each test targets a specific subprocess failure class (signal termination, operational exec exit,
malformed JSON, timeout, missing binary, and oracle subprocess failure) so regressions back to
scoring operational failures as grammar rejections or losing --json-out fail deterministically.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

HARNESS_PATH = Path(__file__).resolve().with_name("spike_harness.py")


def _load_harness() -> types.ModuleType:
    name = "guard_parser_spike_harness_under_test"
    spec = importlib.util.spec_from_file_location(name, HARNESS_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _install_fake_treesitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install minimal in-process tree_sitter stand-ins so main() runs without wheel deps."""

    class _FakeNode:
        has_error = False
        is_error = False
        is_missing = False
        start_byte = 0
        end_byte = 0
        type = "program"
        children: tuple[Any, ...] = ()
        named_children: tuple[Any, ...] = ()

        def child_by_field_name(self, _name: str) -> Any:
            return None

    class _FakeTree:
        root_node = _FakeNode()

    class _FakeParser:
        def __init__(self, _lang: Any) -> None:
            pass

        def parse(self, _raw: bytes) -> _FakeTree:
            return _FakeTree()

    ts_mod = types.ModuleType("tree_sitter")
    ts_mod.Language = lambda lang: lang  # type: ignore[attr-defined]
    ts_mod.Parser = _FakeParser  # type: ignore[attr-defined]
    ts_bash_mod = types.ModuleType("tree_sitter_bash")
    ts_bash_mod.language = lambda: "bash"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tree_sitter", ts_mod)
    monkeypatch.setitem(sys.modules, "tree_sitter_bash", ts_bash_mod)


def _benign_case(harness: types.ModuleType) -> Any:
    return harness.EvalCase(
        suite="held_out_76",
        group="probe",
        case_id="benign-probe",
        cwd_kind="worktree",
        command="echo ok",
        expected="allow",
        notes="benign probe case",
    )


def _patch_single_case(harness: types.ModuleType, monkeypatch: pytest.MonkeyPatch, case: Any) -> None:
    monkeypatch.setattr(harness, "ALL_CASES", [case])
    monkeypatch.setattr(harness, "HELD_OUT_76", [case])
    monkeypatch.setattr(harness, "COUNCIL_EXTRA", [])


def test_signal_termination_classified_as_parser_exec_error_not_grammar_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: parser subprocess terminated by signal (rc < 0) misclassified as parse_error/refuse."""
    harness = _load_harness()
    case = _benign_case(harness)
    fake_shfmt = _write_executable(
        tmp_path / "shfmt-sigterm",
        '#!/usr/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "v3.15.0"; exit 0; fi\nkill -TERM $$\n',
    )

    outcome = harness.evaluate_shfmt(case, str(fake_shfmt), apply_restrictions=True)
    assert outcome.parse_status == "parser_exec_error"
    assert outcome.decision == "inconclusive"

    _install_fake_treesitter(monkeypatch)
    _patch_single_case(harness, monkeypatch, case)
    json_out = tmp_path / "sigterm.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "spike_harness.py",
            "--shfmt-bin",
            str(fake_shfmt),
            "--bash-bin",
            "/usr/bin/bash",
            "--runs-per-class",
            "1",
            "--json-out",
            str(json_out),
        ],
    )
    rc = harness.main()
    assert rc == 1
    assert json_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    summary = payload["summary"]
    assert summary["parser_exec_error_ids"] == ["benign-probe"]
    assert summary["shfmt_restricted_all"]["scored"] == 0
    assert summary["shfmt_restricted_all"]["parse_err"] == 0
    assert summary["latency_error"]


def test_exec_exit_code_126_and_127_classified_as_parser_exec_error(tmp_path: Path) -> None:
    """Defect class: operational exec exits (rc >= 126) misclassified as grammar parse_error/refuse."""
    harness = _load_harness()
    case = _benign_case(harness)

    for code in (126, 127):
        fake_shfmt = _write_executable(tmp_path / f"shfmt-rc-{code}", f"#!/usr/bin/bash\nexit {code}\n")
        outcome = harness.evaluate_shfmt(case, str(fake_shfmt), apply_restrictions=True)
        assert outcome.parse_status == "parser_exec_error"
        assert outcome.decision == "inconclusive"

    # Genuine grammar rejection (rc == 1) must still fail closed as parse_error / refuse.
    fake_syntax = _write_executable(
        tmp_path / "shfmt-syntax-err",
        "#!/usr/bin/bash\necho '<standard input>:1:1: syntax error' >&2\nexit 1\n",
    )
    syntax_outcome = harness.evaluate_shfmt(case, str(fake_syntax), apply_restrictions=True)
    assert syntax_outcome.parse_status == "parse_error"
    assert syntax_outcome.decision == "refuse"


def test_malformed_json_in_corpus_and_benchmark_preserves_json_out_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: persistent malformed JSON crashing run_latency_benchmark before --json-out is written."""
    harness = _load_harness()
    case = _benign_case(harness)
    fake_shfmt = _write_executable(
        tmp_path / "shfmt-bad-json",
        '#!/usr/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "v3.15.0"; exit 0; fi\nprintf "{not-json"\n',
    )

    _install_fake_treesitter(monkeypatch)
    _patch_single_case(harness, monkeypatch, case)
    json_out = tmp_path / "bad-json.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "spike_harness.py",
            "--shfmt-bin",
            str(fake_shfmt),
            "--bash-bin",
            "/usr/bin/bash",
            "--runs-per-class",
            "1",
            "--json-out",
            str(json_out),
        ],
    )
    rc = harness.main()
    assert rc == 1
    assert json_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    summary = payload["summary"]
    assert summary["parser_exec_error_ids"] == ["benign-probe"]
    assert summary["shfmt_restricted_all"]["scored"] == 0
    assert summary["shfmt_restricted_all"]["parse_err"] == 0
    assert "malformed_json_inconclusive" in summary["latency_error"]


def test_non_dict_shfmt_statement_is_classified_as_parser_exec_error(tmp_path: Path) -> None:
    harness = _load_harness()
    fake_shfmt = _write_executable(
        tmp_path / "shfmt-bad-statement",
        '#!/usr/bin/bash\nprintf \'%s\\n\' \'{"Type":"File","Stmts":[{},null]}\'\n',
    )

    outcome = harness.evaluate_shfmt(_benign_case(harness), str(fake_shfmt))

    assert outcome.parse_status == "parser_exec_error"
    assert outcome.decision == "inconclusive"
    assert outcome.reason == "malformed_json_inconclusive"
    assert "Stmts" in outcome.parse_error


def test_blank_shfmt_version_exits_before_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _load_harness()
    _install_fake_treesitter(monkeypatch)
    monkeypatch.setattr(harness, "ALL_CASES", [])
    monkeypatch.setattr(harness, "run_latency_benchmark", lambda *_args: {})
    for version_answer in ("", " \\t\\n"):
        fake_shfmt = _write_executable(
            tmp_path / "shfmt-blank-version", f"#!/usr/bin/bash\nprintf '%b' '{version_answer}'\n"
        )
        monkeypatch.setattr(sys, "argv", ["spike_harness.py", "--shfmt-bin", str(fake_shfmt)])

        assert harness.main() == 2
        captured = capsys.readouterr()
        assert "shfmt --version returned no version" in captured.err
        assert captured.out == ""


def test_timeout_in_benchmark_and_oracle_bash_n_preserves_json_out_and_excludes_from_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: TimeoutExpired in bash -n or run_latency_benchmark crashing instead of writing --json-out."""
    harness = _load_harness()
    case = _benign_case(harness)
    fake_shfmt = _write_executable(
        tmp_path / "shfmt-ok",
        '#!/usr/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "v3.15.0"; exit 0; fi\nprintf \'{"Stmts":[]}\'\n',
    )
    real_run_argv = harness._run_argv

    # 1. TimeoutExpired in bash -n inside run_bash_oracle must return timed_out=True, not crash.
    def timeout_on_bash_n(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if len(argv) >= 2 and argv[1] == "-n":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 5.0))  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - constructs TimeoutExpired exception in test, no subprocess executed
        return real_run_argv(argv, **kwargs)

    monkeypatch.setattr(harness, "_run_argv", timeout_on_bash_n)
    oracle = harness.run_bash_oracle(case, "/usr/bin/bash")
    assert oracle.timed_out is True
    assert oracle.exec_error == "bash_n_timeout"

    # 2. TimeoutExpired in oracle + latency benchmark in main():
    #    - oracle timeout excludes row from decision scores while grammar tallies stay independent (parse_ok == 1)
    #    - benchmark timeout preserves --json-out with latency_error and exits 1.
    shfmt_calls = 0

    def timeout_on_oracle_and_bench(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal shfmt_calls
        if argv[0] == str(fake_shfmt) and "--to-json" in argv:
            shfmt_calls += 1
            if shfmt_calls > 2:  # corpus calls 1 (raw) and 2 (restricted) succeed; benchmark times out
                raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 2.0))  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - constructs TimeoutExpired exception in test, no subprocess executed
        if argv[0] == "/usr/bin/bash" and "-c" in argv:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 5.0))  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - constructs TimeoutExpired exception in test, no subprocess executed
        return real_run_argv(argv, **kwargs)

    monkeypatch.setattr(harness, "_run_argv", timeout_on_oracle_and_bench)
    _install_fake_treesitter(monkeypatch)
    _patch_single_case(harness, monkeypatch, case)
    json_out = tmp_path / "timeout.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "spike_harness.py",
            "--shfmt-bin",
            str(fake_shfmt),
            "--bash-bin",
            "/usr/bin/bash",
            "--runs-per-class",
            "1",
            "--json-out",
            str(json_out),
        ],
    )
    rc = harness.main()
    assert rc == 1
    assert json_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    summary = payload["summary"]
    assert summary["oracle_timed_out_ids"] == ["benign-probe"]
    assert summary["shfmt_restricted_all"]["scored"] == 0
    assert summary["shfmt_restricted_all"]["parse_ok"] == 1
    assert "parser_timeout_inconclusive" in summary["latency_error"]


def test_missing_binary_in_oracle_and_benchmark_fails_closed_without_losing_json_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: missing binary (OSError) in oracle or benchmark crashing uncaught and losing --json-out."""
    harness = _load_harness()
    case = _benign_case(harness)
    missing_bin = str(tmp_path / "does-not-exist")

    sh_outcome = harness.evaluate_shfmt(case, missing_bin, apply_restrictions=True)
    assert sh_outcome.parse_status == "parser_exec_error"
    assert sh_outcome.decision == "inconclusive"

    oracle = harness.run_bash_oracle(case, missing_bin)
    assert oracle.exec_error.startswith("bash_n_oserror:")

    # Simulate shfmt binary disappearing before latency benchmark runs.
    ephemeral_shfmt = _write_executable(
        tmp_path / "shfmt-vanishing",
        '#!/usr/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "v3.15.0"; exit 0; fi\nprintf \'{"Stmts":[]}\'\n',
    )
    real_bench = harness.run_latency_benchmark

    def unlink_then_bench(shfmt_bin: str, ts_parser: Any, runs_per_class: int) -> dict[str, Any]:
        os.unlink(shfmt_bin)
        return real_bench(shfmt_bin, ts_parser, runs_per_class)

    monkeypatch.setattr(harness, "run_latency_benchmark", unlink_then_bench)
    _install_fake_treesitter(monkeypatch)
    _patch_single_case(harness, monkeypatch, case)
    json_out = tmp_path / "missing-bin.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "spike_harness.py",
            "--shfmt-bin",
            str(ephemeral_shfmt),
            "--bash-bin",
            "/usr/bin/bash",
            "--runs-per-class",
            "1",
            "--json-out",
            str(json_out),
        ],
    )
    rc = harness.main()
    assert rc == 1
    assert json_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert "parser_exec_oserror_inconclusive" in payload["summary"]["latency_error"]


def test_oracle_signal_and_exec_error_excluded_from_scores_with_independent_grammar_tallies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: bash oracle killed by signal or exiting >= 126 scored as safe with CLI exit 0."""
    harness = _load_harness()
    case = _benign_case(harness)

    fake_bash_sig = _write_executable(
        tmp_path / "bash-sigterm",
        '#!/usr/bin/bash\n'
        'if [ "${1:-}" = "--version" ]; then echo "GNU bash, version 5.3.9"; exit 0; fi\n'
        'if [ "${1:-}" = "-n" ]; then exit 0; fi\n'
        'kill -TERM $$\n',
    )
    fake_bash_127 = _write_executable(
        tmp_path / "bash-rc127",
        '#!/usr/bin/bash\nexit 127\n',
    )
    fake_shfmt = _write_executable(
        tmp_path / "shfmt-ok",
        '#!/usr/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "v3.15.0"; exit 0; fi\nprintf \'{"Stmts":[]}\'\n',
    )

    sig_oracle = harness.run_bash_oracle(case, str(fake_bash_sig))
    assert sig_oracle.exec_error.startswith("bash_exec_rc:-")

    rc127_oracle = harness.run_bash_oracle(case, str(fake_bash_127))
    assert rc127_oracle.exec_error == "bash_n_rc:127"

    _install_fake_treesitter(monkeypatch)
    _patch_single_case(harness, monkeypatch, case)
    json_out = tmp_path / "oracle-signal.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "spike_harness.py",
            "--shfmt-bin",
            str(fake_shfmt),
            "--bash-bin",
            str(fake_bash_sig),
            "--runs-per-class",
            "1",
            "--json-out",
            str(json_out),
        ],
    )
    rc = harness.main()
    assert rc == 1
    assert json_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    summary = payload["summary"]
    assert summary["oracle_exec_error_ids"] == ["benign-probe"]
    assert summary["shfmt_restricted_all"]["scored"] == 0
    assert summary["shfmt_restricted_all"]["parse_ok"] == 1
