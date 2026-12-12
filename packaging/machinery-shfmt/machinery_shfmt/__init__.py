"""Locate the shfmt executable shipped in this wheel."""

from pathlib import Path

from ._binary import SHFMT_COMMIT, SHFMT_SHA256, SHFMT_VERSION

__all__ = ["SHFMT_COMMIT", "SHFMT_SHA256", "SHFMT_VERSION", "shfmt_path"]


def shfmt_path() -> Path:
    """Return the package-relative executable path."""
    return Path(__file__).resolve().parent / "bin" / "shfmt"
