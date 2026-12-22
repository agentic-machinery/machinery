"""Deployment and policy parameters live in configuration, not in code.

Defect class: a model, account, address, path, limit or interval is written into code, so the
configuration changes and the code keeps the old value. The scanner and its definitions are
docs/refactor/hardcoded_parameters.py and docs/refactor/hardcoded-parameters.md.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.repo_wide

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hardcoded_parameters", ROOT / "docs/refactor/hardcoded_parameters.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


scanner = _load()
BASELINE = scanner.load_baseline((ROOT / scanner.BASELINE).read_text(encoding="utf-8"))
REMAINING = sum(count for kinds in BASELINE.values() for count in kinds.values())
VOCABULARY = scanner.Vocabulary(
    accounts=frozenset({"a", "b-sub"}), providers=frozenset({"codex"}), lanes=frozenset({"atlas"}),
    recipients=frozenset({"claude-cto"}), owners=frozenset({"agentic-machinery"}),
    values={"claude-opus-5-5": ["agent_defaults.yaml:agents.claude.default_model"]},
)
MODEL = "claude-opus-5-5"


@pytest.fixture(scope="module")
def findings() -> list:
    return scanner.inventory(ROOT)


def _scan(path: str, text: str) -> set[tuple[int, str, str]]:
    return {(item.line, item.kind, item.value) for item in scanner.scan_text(path, text, VOCABULARY)}


def test_no_new_hardcoded_parameter_outside_config(findings: list) -> None:
    """Fails when a file gains a literal of an inventoried kind."""
    new, _ = scanner.compare(findings, BASELINE)
    assert not new, (
        "A deployment or policy value was added to code. Put it in lu_machinery/config/ and read it through "
        "lu_machinery.config_layer (docs/refactor/config-design.md). If it is no parameter, end the line with "
        "'# not-a-parameter: <reason>'.\n" + "\n".join(new)
    )


@pytest.mark.xfail(strict=True, reason=f"{REMAINING} hardcoded parameters remain; docs/refactor/slices.md removes them")
def test_no_hardcoded_parameter_remains(findings: list) -> None:
    """The end state. Strict, so the slice that removes the last literal must delete this mark."""
    assert not findings, f"{len(findings)} hardcoded parameters remain"


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        ("a.py", f'if requested != "{MODEL}":\n    pass\n', (1, "model_id", MODEL)),
        ("a.sh", f'LAUNCHER_MODEL="${{LAUNCHER_MODEL:-{MODEL}}}"\n', (1, "model_id", MODEL)),
        ("a.json", f'{{"release": {{\n "cto_model": "{MODEL}"}}}}', (2, "model_id", MODEL)),
        ("rates.yaml", f"{MODEL}:\n  input: 5\n", (1, "model_id", MODEL)),
        ("a.yaml", "script: |\n  echo hi\n  sleep 30\n", (3, "interval_timeout", "30")),
        ("a.html", f"<script>\nconst seat = '{MODEL}';\n</script>", (2, "model_id", MODEL)),
        ("a.py", 'def run(effort="high"): ...\n', (1, "effort", "high")),
        ("a.py", 'codex_account == "b-sub"\n', (1, "provider_account", "b-sub")),
        ("a.py", 'POOLS = {"x": "codex:b-sub"}\n', (1, "provider_account", "codex:b-sub")),
        ("a.py", 'send(recipient="claude-cto")\n', (1, "recipient_channel", "claude-cto")),
        ("a.sh", "send --recipient claude-cto\n", (1, "recipient_channel", "claude-cto")),
        ("a.py", 'REPO = "agentic-machinery/machinery"\n', (1, "repository", "agentic-machinery/machinery")),
        ("a.py", 'BASE = "http://127.0.0.1:8765/api"\n', (1, "host_port", "127.0.0.1:8765")),
        ("a.py", "PORT = 8765\n", (1, "host_port", "8765")),
        ("a.py", 'ROOT = Path("/var/lib/machinery")\n', (1, "path", "/var/lib/machinery")),
        ("a.sh", 'STATE="${LU_STATE_ROOT:-/var/lib/machinery}"\n', (1, "path", "/var/lib/machinery")),
        ("a.py", "run(argv, timeout=30)\n", (1, "interval_timeout", "30")),
        ("a.py", '_CLAUDE_CODE_PROBE_TIMEOUT_S = 10\n', (1, "interval_timeout", "10")),
        ("a.py", 'os.environ.get("X_TIMEOUT_S", "45")\n', (1, "interval_timeout", "45")),
        ("a.py", 'parser.add_argument("--max-age-days", default=7)\n', (1, "interval_timeout", "7")),
        ("a.py", "RETENTION = timedelta(days=7)\n", (1, "interval_timeout", "days=7")),
        ("a.timer", "[Timer]\nOnCalendar=hourly\n", (2, "interval_timeout", "hourly")),
        ("a.py", "MAX_BYTES = 256 * 1024\n", (1, "limit", "256 * 1024")),
        ("a.py", "MAX_LIVE_ORCHESTRATORS = 1\n", (1, "limit", "1")),
        ("a.py", "if burn_pct >= 75: pass\n", (1, "threshold", "75")),
    ],
)
def test_scanner_finds_each_kind(path: str, text: str, expected: tuple[int, str, str]) -> None:
    """Fails when the scanner stops seeing a kind, which would let new literals pass the guard."""
    assert expected in _scan(path, text)


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("a.py", f'"""Runs on {MODEL} at http://127.0.0.1:8765 every 30 s."""\n'),
        ("a.py", f"x = 1  # {MODEL}, timeout=30\n"),
        ("a.sh", f"# {MODEL} --timeout 30\n"),
        ("a.py", "run(argv, timeout=30)  # not-a-parameter: the kernel fixes this value\n"),
        ("a.yaml", "script: |\n  sleep 30  # not-a-parameter: the kernel fixes this value\n  echo hi\n"),
        ("a.py", 'get({"per_page": 1})\n'),
        ("a.py", "MAX_RETRIES = 0\nSCHEMA_VERSION = 3\nTIMEOUT_EXIT_CODE = 124\n"),
        ("a.py", 'NULL = "/dev/null"\nURL = "https://json-schema.org/draft"\n'),
        ("a.service.j2", "TimeoutStartSec={{ unit_timeout }}\n"),
    ],
)
def test_scanner_ignores_what_is_not_a_parameter(path: str, text: str) -> None:
    """Fails when comments, identifiers or marked lines start to block unrelated changes."""
    assert not _scan(path, text)


def test_comparison_reports_only_growth_as_new() -> None:
    """Fails when a removed literal hides an added one of another kind in the same file."""
    rows = scanner.scan_text("a.py", "MAX_BYTES = 9\n", VOCABULARY)
    new, stale = scanner.compare(rows, {"a.py": {"interval_timeout": 1}})
    assert len(new) == 1 and "a.py: 1 limit literals, 0 allowed" in new[0] and "MAX_BYTES = 9" in new[0]
    assert stale == ["a.py: interval_timeout allows 1, only 0 remain"]


def test_configured_duplicate_and_gate_raise_the_risk() -> None:
    """Fails when a value that the configuration also holds is no longer reported with its key."""
    rows = scanner.assess(scanner.scan_text("a.py", f'A = "{MODEL}"\nif m == "{MODEL}": pass\n', VOCABULARY), VOCABULARY)
    assert [(item.risk, item.config) for item in rows] == [
        ("high:shadow", "agent_defaults.yaml:agents.claude.default_model"),
        ("high:gate", "agent_defaults.yaml:agents.claude.default_model"),
    ]
