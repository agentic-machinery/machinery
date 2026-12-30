
import json
import time

import pytest

from lu_machinery.agent_runtime import usage
from lu_machinery.secret_redactor import REDACTION, redact_text, redact_value


@pytest.mark.parametrize("key", ["PASSWORD", "PASS", "SECRET_KEY", "API_TOKEN", "ACCESS_KEY", "API_KEY"])
@pytest.mark.parametrize("key_quote", ["", "'", '"'])
@pytest.mark.parametrize(
    ("quote", "variant"),
    [
        (quote, variant)
        for quote in ("", "'", '"')
        for variant in ("plain", "embedded_quote", "trailing_backslash", "multiline", "continued", "unterminated")
        if quote or variant in {"plain", "embedded_quote", "trailing_backslash"}
    ],
)
@pytest.mark.parametrize("prefix", ["", "status: pending ", "https://"])
@pytest.mark.parametrize("gap", ["", " "])
def test_yaml_key_value_secret_masked_quoted_and_unquoted(key, key_quote, quote, prefix, variant, gap):
    value = _OPAQUE_TOKEN[:12]
    if variant == "embedded_quote":
        value += ("''" if quote == "'" else '\\"') + _OPAQUE_TOKEN[:12]
    elif variant == "trailing_backslash":
        value += "\\\\" if quote == '"' else "\\"
    elif variant in {"multiline", "continued"}:
        value = value[:6] + ("\\" if variant == "continued" else "") + "\n" + value[6:]
    closing = "" if variant == "unterminated" else quote
    prefix += f"{key_quote}{key}{key_quote}:{gap}"
    raw = f"{prefix}{quote}{value}{closing}"
    expected = f"{prefix}{quote}{REDACTION}{closing}"
    assert redact_text(raw) == expected


@pytest.mark.parametrize("punctuation", ["()", "[]", "{}", ","])
@pytest.mark.parametrize("prefix", ["", "count = 1 ", "'", '"'])
def test_spaced_assignment_with_code_punctuation_masked(punctuation, prefix):
    value = punctuation[0] + _OPAQUE_TOKEN[:12] + punctuation[-1]
    closing = prefix if prefix in {"'", '"'} else ""
    assert redact_text(f"{prefix}PASS = {value}{closing}") == f"{prefix}PASS = {REDACTION}"


@pytest.mark.parametrize("text", ["Warning: provider failed", "The lesson: ordinary prose.", "status: pending", "time: 12:30"])
def test_prose_with_colon_unchanged(text):
    assert redact_text(text) == text


def test_redact_text_handles_env_dump_and_known_token_shapes():
    text = "\n".join(
        [
            "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            "OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz123456",
            "GOOGLE_API_KEY=AIzaabcdefghijklmnopqrstuvwxyz123456",
            "normal text",
        ]
    )

    redacted = redact_text(text)

    assert "ghp_" not in redacted
    assert "sk-" not in redacted
    assert "AIza" not in redacted
    assert redacted.count(REDACTION) == 3
    assert "normal text" in redacted


@pytest.mark.parametrize(
    "cursor_key",
    ["key_" + "0" * 64, "key_" + "aB09" * 16, "crsr_" + "a0" * 20, "crsr_" + "Z9" * 32],
)
def test_redact_text_redacts_cursor_keys_in_worker_output(cursor_key):
    assert redact_text(f"worker output: '{cursor_key}' rejected") == (
        f"worker output: '{REDACTION}' rejected"
    )


@pytest.mark.parametrize(
    "text",
    [
        "key_" + "0" * 63,
        "key_" + "0" * 65,
        "key_" + "g" * 64,
        "crsr_" + "a" * 39,
        "key_name crsr_status",
    ],
)
def test_redact_text_preserves_non_cursor_key_shapes(text):
    assert redact_text(text) == text


def test_redact_text_masks_spaced_code_with_secret_named_lhs():
    lines = [
        "token_verdicts = vesum_gate.check_tokens(sentence)",
        "tokens = [t for t in words if len(t) > 1]",
        "secret_keys = set(pairwise(parts))",
    ]

    for line in lines:
        expected = line.split(" = ")[0] + " = " + REDACTION if line != lines[1] else line
        assert redact_text(line) == expected, line

    joined = "\n".join(lines)
    assert redact_text(joined) == "\n".join([f"token_verdicts = {REDACTION}", lines[1], f"secret_keys = {REDACTION}"])


def test_redact_text_still_redacts_real_secret_shaped_assignments():
    cases = {
        "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz1234567890": "ghp_",
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "wJalrXUtn",
    }

    for line, marker in cases.items():
        redacted = redact_text(line)
        assert marker not in redacted, line
        assert REDACTION in redacted, line


def test_redact_text_still_redacts_quoted_and_json_secret_values():
    assert "sk-ant-" not in redact_text("api_key = 'sk-ant-abcdefghijklmnop1234'")
    assert REDACTION in redact_text('{"password": "hunter2secret"}')
    assert "hunter2secret" not in redact_text('{"password": "hunter2secret"}')


def test_redact_text_still_redacts_known_token_shapes_anywhere():
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456"
    assert "eyJ" not in redact_text(f"the token is {jwt} in prose")
    assert REDACTION in redact_text(f"the token is {jwt} in prose")


_OPAQUE_TOKEN = "9f8e7d6c5b4a3f2e1d0c9b8a7f6e5d4c"


@pytest.mark.parametrize(
    ("prose", "opaque_token"),
    [
        ('{"detail": "refresh failed for ' + _OPAQUE_TOKEN + '"}', _OPAQUE_TOKEN),
        ('{"error_description": "token ' + _OPAQUE_TOKEN + ' is expired"}', _OPAQUE_TOKEN),
        ('{"message": "bad token ' + _OPAQUE_TOKEN + '"}', _OPAQUE_TOKEN),
        ("refresh failed: " + _OPAQUE_TOKEN + " rejected", _OPAQUE_TOKEN),
        (
            "provider returned bW9ja1Rva2VuQWxwaGE5ODc2NTQzMjEwQmV0YQ== in an error",
            "bW9ja1Rva2VuQWxwaGE5ODc2NTQzMjEwQmV0YQ==",
        ),
        (
            "provider returned AbCdEfGhIjKlMnOpQrSt/UvWxYz0123456789abcdef in an error",
            "AbCdEfGhIjKlMnOpQrSt/UvWxYz0123456789abcdef",
        ),
        (
            "provider returned aBqLmNwErTyUiOpAsDfGhJkLzXcVbNmQ in an error",
            "aBqLmNwErTyUiOpAsDfGhJkLzXcVbNmQ",
        ),
    ],
)
def test_redact_text_redacts_opaque_high_entropy_tokens_embedded_in_prose(prose, opaque_token):
    """Regression for #5825: unrecognised opaque values must not leak in prose."""
    redacted = redact_text(prose)

    assert REDACTION in redacted
    assert opaque_token not in redacted


def test_redact_text_preserves_natural_language_and_low_entropy_identifiers():
    text = (
        "The pneumonoultramicroscopicsilicovolcanoconiosis lesson covers "
        "release-2026-08-production-candidate, chapter-2026-08-Production-Candidate, "
        "and abcabcabcabcabcabcabcabc1234."
    )

    assert redact_text(text) == text


def test_redact_text_redacts_unquoted_passphrase_and_secret_named_code():
    redacted = redact_text("PASSWORD=correct horse battery staple")
    assert "correct horse" not in redacted
    assert REDACTION in redacted

    code = "secret = compute(a, b) + other[0]"
    assert redact_text(code) == f"secret = {REDACTION}"


@pytest.mark.parametrize(
    "line",
    [
        # Findings 1-3: tight env secrets with @ / $ / ! that the old shape
        # allowlist let leak — must be redacted again.
        "POSTGRES_PASSWORD=p@ssw0rdwithat123456",
        "DB_PASS=my$uper$ecretlongvalue1234",
        "FOO_TOKEN=verylongwith!exclaim12345",
        # Finding: tight passphrase with a trailing comment / double spaces.
        "PASSWORD=correct horse battery staple # production",
        "MY_SECRET=word1  word2 word3",
        # Finding 6-ish: spaced INI-style bare value (no code punctuation) stays
        # redacted — correct side of the trade for a security control.
        "password = hunter2captain",
    ],
)
def test_redact_text_still_redacts_secret_assignments(line):
    redacted = redact_text(line)
    assert REDACTION in redacted, line
    # The secret material must be gone.
    for leak in ("p@ssw0rd", "my$uper", "!exclaim", "correct horse", "word1", "hunter2"):
        assert leak not in redacted, line


@pytest.mark.parametrize(
    "code",
    [
        "token_verdicts = vesum_gate.check_tokens(sentence)",
        "tokens = [t for t in words if len(t) > 1]",
        "secret_keys = set(pairwise(parts))",
        "secret = compute(a, b) + other[0]",
        "tokens = {t: 1 for t in words}",
    ],
)
def test_redact_text_masks_secret_named_spaced_code_expressions(code):
    key = code.split(" = ")[0]
    expected = code if key == "tokens" else f"{key} = {REDACTION}"
    assert redact_text(code) == expected


def test_redact_text_expected_fail_closed_over_redacts_spaced_dotted_ref():
    # EXPECTED FAIL-CLOSED: a spaced bare dotted reference assigned to a
    # secret-named key has no code punctuation (() [] {} ,), so it cannot be told
    # apart from an INI-style secret value. We accept the over-redaction — a rare
    # mangled code line beats a leaked secret.
    line = "token_fn = vesum_gate.check_tokens"
    redacted = redact_text(line)
    assert REDACTION in redacted
    assert "vesum_gate" not in redacted


def test_redact_value_recursively_redacts_secret_keys_and_values():
    value = {
        "nested": {
            "OPENAI_API_KEY": "sk-abcdefghijklmnopqrstuvwxyz123456",
            "note": "token github_pat_abcdefghijklmnopqrstuvwxyz1234567890",
        }
    }

    redacted = redact_value(value)

    assert redacted["nested"]["OPENAI_API_KEY"] == REDACTION
    assert "github_pat_" not in redacted["nested"]["note"]


def test_redact_value_does_not_redact_pass_substrings_or_status_flags():
    value = {
        "bypass_validation": True,
        "compass_heading": "north",
        "api_key_present": False,
        "DB_PASSWORD": "secret",
    }

    redacted = redact_value(value)

    assert redacted["bypass_validation"] is True
    assert redacted["compass_heading"] == "north"
    assert redacted["api_key_present"] is False
    assert redacted["DB_PASSWORD"] == REDACTION


def test_redact_text_redacts_private_key_blocks():
    ssh_header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    ssh_footer = "-----END " + "OPENSSH PRIVATE KEY-----"
    text = f"before\n{ssh_header}\nabc\ndef\n{ssh_footer}\nafter"

    redacted = redact_text(text)

    assert "OPENSSH PRIVATE KEY" not in redacted
    assert "abc" not in redacted
    assert REDACTION in redacted


def test_redact_text_superlinear_redaction_scan_stays_linear():
    """Defect class: superlinear redaction scan (PR 1509 F4 and its siblings).

    Each unit once made a scan restart at every match or word boundary and
    reread the rest of the text: the URL iterator, the URL scheme search, the
    private-key block and the JWT pattern. Eight times the input costs about
    8x when linear and 64x when quadratic; the bound is 24x. Those rescans ran
    inside a single C regex call, which no Python-level counter can observe, so
    each size is timed as this process's CPU time (``time.process_time``: time
    spent descheduled behind other test workers is not counted), best of three
    runs, on inputs large enough that the small size takes about 40 ms or more.
    """
    header = "-----BEGIN " + "PRIVATE KEY-----"
    for unit, small_size in (("a://-", 128 * 1024), ("a.", 256 * 1024), ("eyJ-", 256 * 1024), (header, 256 * 1024)):
        small, large = (unit * (size // len(unit)) for size in (small_size, 8 * small_size))
        small_best, large_best = (min(_redaction_seconds(text) for _ in range(3)) for text in (small, large))
        assert large_best < 24 * small_best, (unit, small_best, large_best)


def _redaction_seconds(text):
    started = time.process_time()
    redact_text(text)
    return time.process_time() - started


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            "PASSWORD='" + "\\'" * 50_000,
            f"PASSWORD='{REDACTION}",
            id="alert-66-single-quoted-equals",
        ),
        pytest.param(
            "PASSWORD='" + "''" * 50_000 + "trailing-suffix\\",
            f"PASSWORD='{REDACTION}",
            id="alert-66-single-quoted-equals-unterminated-after-escape",
        ),
        pytest.param(
            'PASSWORD="' + '\\"' * 50_000,
            f'PASSWORD="{REDACTION}',
            id="alert-66-double-quoted",
        ),
        pytest.param(
            "PASSWORD: '" + "''" * 50_000 + "trailing-suffix",
            f"PASSWORD: '{REDACTION}",
            id="alert-66-single-quoted-yaml",
        ),
    ],
)
def test_quoted_assignment_redaction_completes_in_bounded_time(raw, expected):
    """Defect class: polynomial-ReDoS backtracking and fail-open unterminated quotes (machinery-infra#1580)."""
    started = time.perf_counter()
    redacted = redact_text(raw)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5, f"redact_text took {elapsed:.3f}s on {len(raw)}-char input"
    assert redacted == expected


def test_redact_text_handles_quoted_and_spaced_assignments():
    text = "\n".join(
        [
            "DB_PASSWORD = hunter2 with spaces",
            'OPENAI_API_KEY = "sk-abcdefghijklmnopqrstuvwxyz123456"',
        ]
    )

    redacted = redact_text(text)

    assert "hunter2" not in redacted
    assert "sk-" not in redacted
    assert redacted.count(REDACTION) == 2


@pytest.fixture(autouse=True)
def _synthetic_publishing_rules(synthetic_opsec, publisher_transport, monkeypatch):
    """Use synthetic private tooling and an explicit destination for send spies."""
    monkeypatch.setenv("GH_REPO", "unit/public")


def test_usage_records_and_their_write_errors_are_redacted(tmp_path, monkeypatch, capsys):
    """Defect class: a provider error with a key in it reaches the usage log or stderr as it is."""
    monkeypatch.setattr(usage, "_usage_dir", lambda: tmp_path)
    record = {"agent": "probe", "entrypoint": "unit", "model": "m", "outcome": "error",
              "error": f"API_KEY={_OPAQUE_TOKEN}"}
    usage.write_record(record)
    [log] = tmp_path.glob("usage_probe-unit_*.jsonl")
    assert json.loads(log.read_text())["error"] == f"API_KEY={REDACTION}"

    def fail(*args, **kwargs):
        raise OSError(f"API_KEY={_OPAQUE_TOKEN}")

    monkeypatch.setattr(usage, "_usage_file", fail)
    usage.write_record(record)
    printed = capsys.readouterr().err
    assert REDACTION in printed
    assert _OPAQUE_TOKEN not in printed
