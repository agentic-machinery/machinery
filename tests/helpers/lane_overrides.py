"""Host overrides that give driver lanes invented models, for the seat configuration tests (#3170 D1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from lu_machinery.config_layer import load_config

INVENTED_MODEL = "vendor-model-1"  # Certified by the override catalog; no code or packaged file names it.
UNCERTIFIED_MODEL = "vendor-model-2"  # In the override catalog without the orchestration role.


def write_override(directory: Path, name: str, data: Any) -> None:
    path = directory / name
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o644)


def write_lanes(directory: Path, changes: dict[str, dict[str, Any]]) -> None:
    """Override ``driver_lanes.json`` with ``changes`` as {lane name: {field: value}}."""
    lanes = load_config("driver_lanes.json", env={}).data["lanes"]
    assert changes.keys() <= {lane["name"] for lane in lanes}
    write_override(directory, "driver_lanes.json", {"lanes": [{**lane, **changes.get(lane["name"], {})} for lane in lanes]})


def override_directory(tmp_path: Path, changes: dict[str, dict[str, Any]]) -> Path:
    """An override directory whose catalog knows two invented Claude models and whose lanes carry ``changes``."""
    directory = tmp_path / "lane-overrides"
    directory.mkdir(mode=0o755)
    seat = load_config("model_catalog.yaml", env={}).data["models"]["claude-opus-5-6"]
    base = {key: value for key, value in seat.items() if key != "notes"}
    seat_roles = [role for role in seat["roles"] if role != "ukrainian_review"]  # one Anthropic model may hold it
    models = {}
    for model, roles in ((INVENTED_MODEL, seat_roles), (UNCERTIFIED_MODEL, ["readonly_recon"])):
        models[model] = {
            **base, "roles": roles, "transports": ["native_claude"], "routing_wire_ids": {"native_claude": model},
        }
    write_override(directory, "model_catalog.yaml", {"models": models})
    write_lanes(directory, changes)
    return directory
