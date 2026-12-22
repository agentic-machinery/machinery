"""Shared test helpers."""

from __future__ import annotations

import functools
import os
from pathlib import Path


@functools.cache
def machinery_package() -> str:
    """The machinery package's directory name: ``scripts`` here, ``lu_machinery`` once renamed.

    Tests that build a checkout or name a machinery file write ``root / machinery_package() / ...``
    instead of spelling ``scripts/...``: the machinery-move rename rewrites imports and module
    names, not paths, so a spelled path would name a directory the extracted layout lacks. The
    name comes from the imported package's unresolved file location (design-v1 amendment 1).
    """
    from lu_machinery.common import repo_root

    return Path(os.path.abspath(repo_root.__file__)).parents[1].name


def machinery_module(suffix: str) -> str:
    """The dotted name of the machinery module ``suffix`` (for example ``"review.closeout_cli"``)."""
    return f"{machinery_package()}.{suffix}"


def product_checkout() -> Path:
    """The product checkout whose files these tests use, such as the root ``start-*.sh`` wrappers.

    This checkout here (the product checkout holds the machinery today); the configured product
    root (``LU_PRODUCT_ROOT``) when the machinery runs from its own repository. Product files are
    read from it through :func:`scripts.common.repo_root.product_root`, never from the machinery
    checkout (C-4746, C-4764).
    """
    from lu_machinery.common import repo_root

    return repo_root.product_root()


@functools.cache
def current_sol() -> str:
    """The model catalog's current Sol: the ``openai_frontier`` seat holder (``gpt-6.2-sol`` since 2026-11-17).

    Tests whose intent is "the current Sol" (a live dispatch, reviewer, default or seat) read it here,
    so the next Sol replacement is a catalog edit. Tests about historical records keep literal ids.
    """
    import yaml

    from lu_machinery.review.model_catalog import CATALOG_PATH

    # Plain read: leaves load_model_catalog's cache cold for tests that patch or clear it.
    return yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))["seats"]["openai_frontier"]["model_id"]


@functools.cache
def configured_claude(seat: str) -> str:
    """The configured model of a Claude seat: ``cto``, ``driver`` or ``interactive`` (``config/driver_lanes.json``)."""
    import json

    from lu_machinery.common.repo_root import machinery_path

    return json.loads(machinery_path("config/driver_lanes.json").read_text(encoding="utf-8"))["claude_models"][seat]
