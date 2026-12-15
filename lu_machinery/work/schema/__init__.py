"""Load the packaged Work projection schema."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth

SCHEMA_FILENAME = "work_projection.v1.json"


@lru_cache(maxsize=1)
def schema_path() -> Path:
    return Path(__file__).with_name(SCHEMA_FILENAME)


@lru_cache(maxsize=1)
def load_schema() -> dict[str, Any]:
    return json_depth.loads(schema_path().read_text(encoding="utf-8"), max_depth=512)


__all__ = [
    "SCHEMA_FILENAME",
    "load_schema",
    "schema_path",
]
