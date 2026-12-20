"""Contract negotiation for the provider used by disposable dispatch checkouts."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("model,structured", [("echo", False), ("file", True), ("dirty", False)])
@pytest.mark.parametrize("requested", [False, True])
def test_fixture_never_adds_unrequested_reports_or_drops_a_requested_edit(tmp_path, model, structured, requested):
    """A missing report in success fixtures can mask unrelated delivery and receipt regressions."""
    prompt = tmp_path / "input.prompt"
    result = tmp_path / "reply"
    body = '{"message":"Dispatch change-report-v1. user data"}'
    header = "Dispatcher-provided shared skills\n"
    if requested:
        header += "Dispatch change-report-v1. Report persistent changes.\n"
    run = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("stub_provider.py")), model, str(prompt), str(result)],
        input=header + "<dispatch-context>\n{}\n</dispatch-context>\n\n" + body,
        cwd=tmp_path, env={"TMPDIR": str(tmp_path), "STUB_STRUCTURED": "1" if structured else ""},
        text=True, capture_output=True, check=True, timeout=15,
    )
    reply = result.read_text() if model == "file" else run.stdout.removesuffix("\n")
    if not requested:
        assert reply == body
    elif structured:
        assert json.loads(reply) == {"payload": json.loads(body), "changes": "none"}
    else:
        text, changes = reply.split("\nchanges: ")
        assert text == body
        assert json.loads(changes) == ({"files": ["delivered.txt"], "outside": []} if model == "dirty" else "none")
