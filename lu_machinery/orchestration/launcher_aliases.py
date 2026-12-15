"""Compatibility selectors shared by the shell launcher and work API."""

from __future__ import annotations

import functools
import re
from pathlib import Path

ALIASES_PATH = Path(__file__).resolve().parents[1] / "config/launcher_stream_aliases.tsv"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class AliasRowError(ValueError):
    def __init__(self, line: int, reason: str) -> None:
        super().__init__(reason)
        self.line = line


def load_launcher_bindings() -> dict[str, tuple[str, str]]:
    """Return selector-to-(stream, lane) bindings, rejecting malformed or duplicate rows."""
    from lu_machinery.config_layer.loader import runtime_config_bytes

    return parse_launcher_bindings(runtime_config_bytes(ALIASES_PATH).decode("utf-8"))


def parse_launcher_bindings(text: str) -> dict[str, tuple[str, str]]:
    aliases: dict[str, tuple[str, str]] = {}
    for line_number, line in enumerate(text.splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 3 or any(_TOKEN.fullmatch(field) is None for field in fields):
            raise AliasRowError(line_number, f"invalid launcher alias row {line_number}")
        selector, stream, lane = fields
        if selector in aliases:
            raise AliasRowError(line_number, f"duplicate launcher alias {selector!r}")
        aliases[selector] = (stream, lane)
    if not aliases:
        raise AliasRowError(1, "empty launcher alias table")
    return aliases


# Preserve the public cache_clear hook. The validated layer owns caching.
@functools.lru_cache(maxsize=0)
def load_launcher_aliases() -> dict[str, str]:
    """Return the existing selector-to-stream view of the validated bindings."""
    return {selector: stream for selector, (stream, _lane) in load_launcher_bindings().items()}
