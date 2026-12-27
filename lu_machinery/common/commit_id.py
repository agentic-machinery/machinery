"""Canonical full Git object names, for SHA-1 and SHA-256 repositories."""

import re
from typing import TypeGuard

COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def is_commit_id(value: object) -> TypeGuard[str]:
    """Check spelling only. Existence, object type and the repository's format are Git's to verify."""
    return isinstance(value, str) and COMMIT_ID.fullmatch(value) is not None
