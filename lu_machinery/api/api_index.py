"""The ``GET /api`` index: every active Monitor route, grouped by purpose.

The index is built from the app's own OpenAPI schema, so it lists exactly the routes
the running Monitor serves, product routes included. Deprecated operations (retired
stubs that answer 410) are left out. Each machinery path segment belongs to one group
below; a segment no group names lands in the product group.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import FastAPI

from . import opsec_scan

SCHEMA_VERSION = "api-index.v1"
PRODUCT_GROUP = "product"

# (name, purpose, first path segments after /api). Order is the order served.
GROUPS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("start", "Start here: this index, service health, rules, one-shot orientation, the daily brief "
              "and your session handoff.", frozenset({"", "health", "rules", "orient", "monitor", "session"})),
    ("work", "Dispatched tasks, coordinators, session streams, epic leases and the coordination ledger.",
     frozenset({"delegate", "coordination", "session-streams", "epics"})),
    ("fleet", "Fleet Comms message plane, inbox counts, deliveries, seats, requests, dead letters, "
              "hosts, workers and model statistics.", frozenset({"comms", "fleet", "observer", "occupancy"})),
    ("github", "Pull requests, branch cleanup, issues, milestones, worktrees and releases.",
     frozenset({"git", "issues", "milestones", "worktrees", "releases"})),
    ("runtime", "Agent runtime and ACP conversations, subscription usage, pace, routing budget and "
                "decisions, sign-ins, auth, credits, owner waits, the cold-start manifest and, on a product "
                "Monitor, curriculum module state.",
     frozenset({"runtime", "ai-accounts", "credits", "state"})),
    ("ops", "Host disk, load, alerts, test slots, retention, cluster readiness and telemetry "
            "(tasks, traces, errors, CI tests, servers).", frozenset({"ops", "cluster", "telemetry"})),
    ("knowledge", "Research and document lookup, the project journal, news and CTO retros.",
     frozenset({"knowledge", "journal", "news", "cto"})),
)
PRODUCT_PURPOSE = ("Routes the product adds under its own prefixes (curriculum builds, artifacts, sources, wiki, "
                   "site); parameters in /openapi.json.")
_SUMMARY_LIMIT = 120  # not-a-parameter: the width of a one-line summary in the index format
_METHOD_ORDER = ("get", "post", "put", "patch", "delete")


def segment(path: str) -> str:
    """The first path segment after ``/api`` (``""`` for ``/api`` itself)."""
    return path.removeprefix("/api").lstrip("/").split("/", 1)[0]


def group_of(path: str) -> str:
    """The name of the group that lists ``path``."""
    first = segment(path)
    return next((name for name, _, segments in GROUPS if first in segments), PRODUCT_GROUP)


def _first_sentence(text: str) -> str:
    sentence = re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]
    return sentence if len(sentence) <= _SUMMARY_LIMIT else sentence[: _SUMMARY_LIMIT - 1].rstrip() + "…"


def _summary(operation: dict[str, Any]) -> str:
    """One line: the docstring's first sentence, else FastAPI's generated summary, else nothing.

    Docstrings are developer notes. A line the OPSEC scanner flags (a host path, address or
    transcript file name) is never published; the next candidate is used instead.
    """
    for candidate in (operation.get("description"), operation.get("summary")):
        line = _first_sentence(str(candidate or ""))
        if line and not opsec_scan.scan_text(line):
            return line
    return ""


def build_index(openapi: dict[str, Any]) -> dict[str, Any]:
    """Group the active ``/api`` operations of an OpenAPI document by purpose."""
    routes: dict[str, list[dict[str, str]]] = {}
    for path in sorted(openapi.get("paths", {})):
        if path != "/api" and not path.startswith("/api/"):
            continue
        operations = openapi["paths"][path]
        for method in sorted(operations, key=lambda m: (*_METHOD_ORDER, m).index(m)):
            operation = operations[method]
            if not isinstance(operation, dict) or operation.get("deprecated"):
                continue
            routes.setdefault(group_of(path), []).append(
                {"method": method.upper(), "path": path, "summary": _summary(operation)})
    purposes = [(name, purpose) for name, purpose, _ in GROUPS] + [(PRODUCT_GROUP, PRODUCT_PURPOSE)]
    return {
        "schema_version": SCHEMA_VERSION,
        "about": "Every active Monitor API route, grouped by purpose and generated from the live OpenAPI "
                 "schema. Ask here instead of guessing a URL.",
        "openapi": "/openapi.json",
        "docs": "/docs",
        "groups": [
            {"name": name, "purpose": purpose, "routes": routes[name]}
            for name, purpose in purposes if name in routes
        ],
    }


def app_index(app: FastAPI) -> dict[str, Any]:
    """The index for ``app``, built once: its routes are fixed when the app is created."""
    cached = getattr(app.state, "api_index", None)
    if cached is None:
        cached = app.state.api_index = build_index(app.openapi())
    return cached
