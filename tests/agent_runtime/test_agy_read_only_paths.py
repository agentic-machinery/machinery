"""Read requirements, rather than incidental path mentions, decide AGY read-only admission."""

import json
import os
from pathlib import Path

import pytest

from lu_machinery.agent_runtime.adapters import agy

# Public review-prompt fragments that name paths, commands and routes without requiring a file read.
ADMITTED = json.loads((Path(__file__).parents[1] / "fixtures/agy/read_only_admission.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("prompt", [prompt for group in ADMITTED.values() for prompt in group])
def test_incidental_review_wording_is_admitted(tmp_path, prompt):
    agy.validate_agy_read_only_paths(prompt, mode="read-only", cwd=tmp_path, tool_config={"review_profile": "code"})


@pytest.mark.parametrize(
    "prompt,refused",
    [
        ("The interpreter is /home/example/project/.venv/bin/python.", False),
        ("The API route is /api/rules.", False),
        ("GET /api/knowledge/record/{id}?task={your-task-id}", False),
        ("Settings live in ~/.config/settings.json.", False),
        ("The example refers to ../sibling/file.", False),
        ("Review this snippet:\n```sh\n#!/usr/bin/env bash\n```", False),
        ("Review this snippet:\n```sh\n#! /usr/bin/env bash\n```", False),
        ("Review this snippet:\n```sh\n/home/example/project/.venv/bin/python -m pytest\n```", False),
        ("The service returns 404 for /health.", False),
        ("Review the implementation that returns 404 for /health.", False),
        ("Use the /effort command.", False),
        ("Review the /effort command.", False),
        (f"Files under {os.sep}tmp are scratch.", False),
        ("Review scripts/a.py:12.", False),
        ("Read https://example.org/guide.", False),
        ('Read "docs/evidence with spaces.txt".', False),
        ("Review and/or inspect the implementation.", False),
        ("Review the A/B test.", False),
        ("Review the date 2026/10/09.", False),
        ("Review the API endpoint /health.", False),
        ("Read /api/rules?scope=core.", False),
        ("Do not read `../evidence.txt`.", False),
        ("Review the snippet: `cat /workspace/evidence.txt`.", False),
        ("Review the snippet:\n```sh\nhead /workspace/evidence.txt\n```", False),
        ("Do not read `cat /workspace/evidence.txt`.", False),
        ("Read the directory reference `../sibling/no-extension`.", False),
        ("Read the file `../sibling/file.txt`.", True),
        ("Read `~/evidence.txt`.", True),
        ("Open the file `/etc/evidence.conf`.", True),
        ("Inspect the files under /tmp.", True),
        ("Read the file `/api/evidence.json`.", True),
        ("Read the file /effort command input.", True),
        ("Review API implementation in `/home/example/outside.py`.", True),
        ("Read these files:\n```text\n../evidence.txt\n```", True),
        ("Read:\n- `../evidence.txt`", True),
        ("Read the command output:\n```sh\ncat ../evidence.txt\n```", True),
        ("Read FULL /workspace/evidence.txt.", True),
        ("Read /evidence:12.", True),
        ("Read COMPLETE audit at /workspace/evidence.txt.", True),
        ("Read global semantic contract v2 in /workspace/evidence.txt.", True),
        ("Inspect exact prospective packet /workspace/evidence.txt.", True),
        ("Inspect exact head commit `9dc756cb` inside /workspace/review.", True),
        ("Read `docs/a.md` and the diagnosis /workspace/evidence.txt.", True),
        ("Read the driver's private evidence at /workspace/evidence.txt.", True),
        ("Read `scripts/a.py`, and `/workspace/evidence.txt`.", True),
        ("Read `head /workspace/evidence.txt`.", True),
        ("Read `tail /workspace/evidence.txt`.", True),
        ("Read `less /workspace/evidence.txt`.", True),
        ("Read the command output:\n```sh\nhead /workspace/evidence.txt\n```", True),
        ("The interpreter is /home/example/bin/python. Read `../evidence.txt`.", True),
    ],
)
def test_prompt_path_probe_shapes(tmp_path, prompt, refused):
    """Defect class: a file the review must read outside its workspace is admitted, or a path only mentioned is refused."""
    config = {"review_profile": "code"}
    if refused:
        with pytest.raises(agy.AgyReviewPermissionError, match="agy_read_only_path_outside_workspace"):
            agy.validate_agy_read_only_paths(prompt, mode="read-only", cwd=tmp_path, tool_config=config)
    else:
        agy.validate_agy_read_only_paths(prompt, mode="read-only", cwd=tmp_path, tool_config=config)
