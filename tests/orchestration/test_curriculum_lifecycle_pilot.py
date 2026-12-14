"""Track-agnostic validation and fail-closed tests for curriculum_lifecycle_pilot."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from lu_machinery.orchestration import curriculum_lifecycle_pilot as pilot

_MATRIX_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "curriculum-lifecycle-pilot-matrix.v1",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "mode", "identity_paths", "rows"],
    "properties": {
        "schema_version": {"const": "curriculum-lifecycle-pilot-matrix.v1"},
        "mode": {"const": "shadow"},
        "identity_paths": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": {"type": "string", "minLength": 1},
        },
        "rows": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "kind",
                    "scenario",
                    "selector",
                    "family",
                    "expected",
                    "transitions",
                    "resume_evidence",
                ],
                "properties": {
                    "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$"},
                    "kind": {"enum": ["repository", "historical", "fixture"]},
                    "scenario": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$"},
                    "selector": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*$"},
                    "family": {"enum": ["core", "seminar", "fixture"]},
                    "prompt_profile": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$"},
                    "prompt_assertions": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["required", "forbidden"],
                        "properties": {
                            "required": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                            "forbidden": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                    "expected": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "module_state",
                            "preparation_state",
                            "state",
                            "next_action",
                            "disposition",
                            "cleanup_state",
                        ],
                        "properties": {
                            "module_state": {"enum": ["built", "unbuilt", "partial", "fixture"]},
                            "preparation_state": {"enum": ["current", "missing", "stale", "fixture"]},
                            "state": {"type": "string"},
                            "next_action": {"type": "string"},
                            "disposition": {"type": "string"},
                            "cleanup_state": {"enum": ["unchanged", "not-required"]},
                        },
                    },
                    "transitions": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["event", "from", "to"],
                            "properties": {
                                "event": {"type": "string"},
                                "from": {"type": "string"},
                                "to": {"type": "string"},
                            },
                        },
                    },
                    "resume_evidence": {"type": "string", "minLength": 1},
                    "wave": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["id", "position"],
                        "properties": {
                            "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$"},
                            "position": {"type": "integer", "minimum": 1},
                        },
                    },
                    "provenance": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["issue", "pull_request", "merge_sha", "outcome"],
                        "properties": {
                            "issue": {"type": "integer", "minimum": 1},
                            "pull_request": {"type": "integer", "minimum": 1},
                            "merge_sha": {"type": "string", "pattern": "^[0-9a-f]{40,64}$"},
                            "outcome": {"enum": ["material-repair-pass", "minimal-repair-pass"]},
                        },
                    },
                },
            },
        },
    },
}


def _fixture_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for scenario, entry in pilot.FIXTURE_ENTRIES.items():
        rows.append(
            {
                "id": f"{scenario}-fixture",
                "kind": "fixture",
                "scenario": scenario,
                "selector": f"fixture/{scenario}",
                "family": "fixture",
                "expected": {
                    **entry,
                    "disposition": "fixture-disposition",
                    "cleanup_state": "unchanged",
                },
                "transitions": [{"event": "FIXTURE_EVENT", "from": "start", "to": "end"}],
                "resume_evidence": "issue-1",
            }
        )
    return rows


def _repo_row(
    row_id: str,
    *,
    scenario: str,
    selector: str,
    family: str,
    kind: str = "repository",
    wave: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": row_id,
        "kind": kind,
        "scenario": scenario,
        "selector": selector,
        "family": family,
        "prompt_profile": f"{family}-profile",
        "prompt_assertions": {"required": ["marker"], "forbidden": []},
        "expected": {
            "module_state": "built",
            "preparation_state": "stale",
            "state": "built-preparation-drift",
            "next_action": "prepare",
            "disposition": "material-repair-pass" if kind == "historical" else "preparation-repair-required",
            "cleanup_state": "unchanged",
        },
        "transitions": [{"event": "PREPARATION_STALE", "from": "built-preparation-drift", "to": "preparation-required"}],
        "resume_evidence": "issue-1",
    }
    if wave is not None:
        row["wave"] = wave
    if provenance is not None:
        row["provenance"] = provenance
    return row


def _write_pilot_repo(
    tmp_path: Path,
    rows: list[dict[str, Any]],
    *,
    levels: dict[str, Any] | None = None,
) -> Path:
    schema_path = tmp_path / pilot.MATRIX_SCHEMA_PATH
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.write_text(json.dumps(_MATRIX_SCHEMA), encoding="utf-8")

    identity_file = tmp_path / "docs/pilot-input.md"
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text("pilot input\n", encoding="utf-8")

    if levels is not None:
        manifest_path = tmp_path / "curriculum/l2-uk-en/curriculum.yaml"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(yaml.safe_dump({"levels": levels}, sort_keys=False), encoding="utf-8")

    matrix = {
        "schema_version": "curriculum-lifecycle-pilot-matrix.v1",
        "mode": "shadow",
        "identity_paths": ["docs/pilot-input.md"],
        "rows": rows,
    }
    matrix_path = tmp_path / pilot.DEFAULT_MATRIX_PATH
    matrix_path.parent.mkdir(parents=True, exist_ok=True)
    matrix_path.write_text(yaml.safe_dump(matrix, sort_keys=False), encoding="utf-8")
    return tmp_path


@pytest.fixture
def fake_gates(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    gates = SimpleNamespace(
        resolve_manifest_module_track=lambda track, _slug, _tracks: track,
    )
    monkeypatch.setattr(pilot, "readiness_gates", lambda **_kwargs: gates)
    return gates


def test_load_matrix_accepts_non_folk_modules_and_generic_wave(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: hardcoded-track-requirement in pilot matrix validator.

    Uses arbitrary non-folk tracks (alpha, beta) with no folk track or folk
    scenarios anywhere in the manifest or matrix, proving the validator never
    requires a specific track's modules or wave ID.
    """
    rows = [
        _repo_row("alpha-m01", scenario="built-alpha", selector="alpha/intro", family="core"),
        _repo_row(
            "beta-m01",
            scenario="built-beta-wave",
            selector="beta/first-topic",
            family="seminar",
            wave={"id": "beta-wave", "position": 1},
        ),
        _repo_row(
            "beta-m02",
            scenario="built-beta-wave",
            selector="beta/second-topic",
            family="seminar",
            wave={"id": "beta-wave", "position": 2},
        ),
        *_fixture_rows(),
    ]
    repo = _write_pilot_repo(
        tmp_path,
        rows,
        levels={
            "alpha": {"type": "core", "modules": ["intro"]},
            "beta": {"type": "seminar", "modules": ["first-topic", "second-topic"]},
        },
    )

    loaded = pilot.load_matrix(repo_root=repo)

    assert [row["id"] for row in loaded["rows"][:3]] == ["alpha-m01", "beta-m01", "beta-m02"]
    assert all("folk" not in row["selector"] for row in loaded["rows"])


def test_load_matrix_accepts_fixture_only_matrix_without_manifest_or_wave(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: mandatory-wave-or-track-on-fixture-only-matrix.

    A matrix containing only the deterministic safety fixtures and no wave rows
    must validate without requiring any curriculum track or manifest entry.
    """
    repo = _write_pilot_repo(tmp_path, _fixture_rows(), levels=None)

    loaded = pilot.load_matrix(repo_root=repo)

    assert {row["scenario"] for row in loaded["rows"]} == pilot.REQUIRED_FIXTURE_SCENARIOS


def test_load_matrix_rejects_missing_required_fixture_scenario(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: silent-safety-fixture-drop when a required fixture is omitted."""
    rows = [row for row in _fixture_rows() if row["scenario"] != "quota-pause"]
    repo = _write_pilot_repo(tmp_path, rows, levels=None)

    with pytest.raises(pilot.PilotError, match=r"fixture scenario coverage mismatch.*quota-pause"):
        pilot.load_matrix(repo_root=repo)


def test_load_matrix_rejects_non_fixture_row_reusing_fixture_scenario(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: fixture-scenario-spoofing by a repository row."""
    rows = [
        _repo_row("spoof-row", scenario="quota-pause", selector="alpha/intro", family="core"),
        *_fixture_rows(),
    ]
    repo = _write_pilot_repo(
        tmp_path,
        rows,
        levels={"alpha": {"type": "core", "modules": ["intro"]}},
    )

    with pytest.raises(pilot.PilotError, match="cannot reuse fixture scenario: spoof-row"):
        pilot.load_matrix(repo_root=repo)


def test_load_matrix_rejects_non_repository_wave_member(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: non-repository-wave-membership (fixture or historical row in a wave)."""
    fixture_with_wave = _fixture_rows()
    fixture_with_wave[0]["wave"] = {"id": "bad-wave", "position": 1}
    repo_fixture = _write_pilot_repo(tmp_path / "fixture-wave", fixture_with_wave, levels=None)

    with pytest.raises(pilot.PilotError, match="pilot wave bad-wave may contain repository rows only"):
        pilot.load_matrix(repo_root=repo_fixture)

    historical_with_wave = [
        _repo_row(
            "hist-wave",
            scenario="hist-repair",
            selector="alpha/intro",
            family="core",
            kind="historical",
            wave={"id": "hist-wave", "position": 1},
            provenance={
                "issue": 100,
                "pull_request": 101,
                "merge_sha": "a" * 40,
                "outcome": "material-repair-pass",
            },
        ),
        *_fixture_rows(),
    ]
    repo_hist = _write_pilot_repo(
        tmp_path / "hist-wave",
        historical_with_wave,
        levels={"alpha": {"type": "core", "modules": ["intro"]}},
    )

    with pytest.raises(pilot.PilotError, match="pilot wave hist-wave may contain repository rows only: hist-wave"):
        pilot.load_matrix(repo_root=repo_hist)


def test_load_matrix_rejects_invalid_wave_ordering_and_composition(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: wave-order-and-track-integrity (gaps, mixed tracks, reversals, duplicates)."""
    levels = {
        "alpha": {"type": "core", "modules": ["intro"]},
        "beta": {"type": "seminar", "modules": ["m01", "m02", "m03"]},
    }

    gap_rows = [
        _repo_row("w1", scenario="wave", selector="beta/m01", family="seminar", wave={"id": "beta-w", "position": 1}),
        _repo_row("w3", scenario="wave", selector="beta/m03", family="seminar", wave={"id": "beta-w", "position": 3}),
        *_fixture_rows(),
    ]
    with pytest.raises(pilot.PilotError, match=r"positions must be contiguous 1\.\.2"):
        pilot.load_matrix(repo_root=_write_pilot_repo(tmp_path / "gap", gap_rows, levels=levels))

    mixed_rows = [
        _repo_row("w1", scenario="wave", selector="alpha/intro", family="core", wave={"id": "mix-w", "position": 1}),
        _repo_row("w2", scenario="wave", selector="beta/m01", family="seminar", wave={"id": "mix-w", "position": 2}),
        *_fixture_rows(),
    ]
    with pytest.raises(pilot.PilotError, match="must stay within one manifest track"):
        pilot.load_matrix(repo_root=_write_pilot_repo(tmp_path / "mixed", mixed_rows, levels=levels))

    reversed_rows = [
        _repo_row("w1", scenario="wave", selector="beta/m02", family="seminar", wave={"id": "rev-w", "position": 1}),
        _repo_row("w2", scenario="wave", selector="beta/m01", family="seminar", wave={"id": "rev-w", "position": 2}),
        *_fixture_rows(),
    ]
    with pytest.raises(pilot.PilotError, match="must follow manifest order without duplicates"):
        pilot.load_matrix(repo_root=_write_pilot_repo(tmp_path / "reversed", reversed_rows, levels=levels))

    duplicate_rows = [
        _repo_row("w1", scenario="wave", selector="beta/m01", family="seminar", wave={"id": "dup-w", "position": 1}),
        _repo_row("w2", scenario="wave", selector="beta/m01", family="seminar", wave={"id": "dup-w", "position": 2}),
        *_fixture_rows(),
    ]
    with pytest.raises(pilot.PilotError, match="must follow manifest order without duplicates"):
        pilot.load_matrix(repo_root=_write_pilot_repo(tmp_path / "duplicate", duplicate_rows, levels=levels))


def test_load_matrix_rejects_inactive_manifest_module(
    tmp_path: Path,
    fake_gates: SimpleNamespace,
) -> None:
    """Defect class: deleted-module-still-referenced after removing a track or module."""
    rows = [
        _repo_row("stale-row", scenario="built-beta", selector="beta/removed-slug", family="seminar"),
        *_fixture_rows(),
    ]
    repo = _write_pilot_repo(
        tmp_path,
        rows,
        levels={"beta": {"type": "seminar", "modules": ["active-slug"]}},
    )

    with pytest.raises(pilot.PilotError, match="not active in curriculum manifest: beta/removed-slug"):
        pilot.load_matrix(repo_root=repo)
