"""Tests for scripts/lint/lint_prompts.py — prompt template linting."""
from __future__ import annotations

from pathlib import Path

import pytest

from lu_machinery.lint_prompts import (
    check_b2_prompt_contracts,
    extract_curriculum_level_keys,
    extract_curriculum_level_types,
)

ROOT = Path(__file__).resolve().parent.parent


pytestmark = pytest.mark.repo_wide

# ---------- Unit tests for individual rules ----------


# ---------- Template variable tests ----------


# ---------- Integration tests ----------


# ---------- Orchestrator suite contract tests ----------


class TestOrchestratorSuiteContracts:
    """Tests for docs/prompts/orchestrators suite hardening."""

    def test_extract_curriculum_level_keys(self, tmp_path: Path):
        manifest = tmp_path / "curriculum.yaml"
        manifest.write_text(
            "version: '1.0'\n"
            "levels:\n"
            "  c1:\n"
            "    type: core\n"
            "# column-zero comments should not end levels parsing\n"
            "  lit-humor:\n"
            "    type: seminar\n"
            "other: ignored\n",
            encoding="utf-8",
        )
        assert extract_curriculum_level_keys(manifest) == {"c1", "lit-humor"}
        assert extract_curriculum_level_types(manifest) == {
            "c1": "core",
            "lit-humor": "seminar",
        }

    def test_b2_production_prompt_does_not_require_retired_telemetry_route(self, tmp_path: Path):
        """Defect class: lint rejects B2 production prompts after the module-builds telemetry route retires."""
        b2_dir = tmp_path / "b2"
        b2_dir.mkdir()
        (b2_dir / "production-build-orchestrator.md").write_text(
            "\n".join(
                [
                    "## Helper Swarm Policy",
                    "gpt-5.4-mini",
                    "gpt-5.3-codex-spark",
                    "Do not let helpers read secrets",
                    "## Independent-Family Review Gate",
                    "Claude Opus 4.8",
                    "Gemini 3.1 Pro High",
                    "unresolved findings are blockers",
                    "pr_number",
                    "pr_url",
                    "reviewer identity",
                ]
            ),
            encoding="utf-8",
        )
        assert check_b2_prompt_contracts(tmp_path) == []
