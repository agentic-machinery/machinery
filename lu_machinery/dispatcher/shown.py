"""What the owner's app may show of a run: its ``text`` (order title and log) or only its ``state``.

The dispatcher decides once, when it starts a run, and writes the answer into the run's record under ``KEY``. Later
only a private input can change it, and only to ``state``. The answer never decides who may take a run, where it runs
or what it may read. Whoever shows a run asks ``answer``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

KEY = "app_shows"
TEXT, STATE = "text", "state"
# not-a-parameter: a decision about private projects (claude-cto, 30 December 2026), changed by review only
_PRIVATE_WITH_TEXT = frozenset({"infra-private"})


def _may_have_text(record: Mapping[str, Any]) -> bool:
    """Whether project, card and data class allow text. Doubt means no."""
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos
    from lu_machinery.telemetry import emit

    raw_options = record.get("options")
    options: Mapping[str, Any] = raw_options if isinstance(raw_options, Mapping) else {}
    classes = [source["data_class"] for source in (record, options) if source.get("data_class") is not None]
    if not all(isinstance(c, str) and c.startswith("public-") and c == classes[0] for c in classes):
        return False
    try:
        repos = {key: replace(repo, visibility=emit.PUBLIC) if key in _PRIVATE_WITH_TEXT else repo
                 for key, repo in load_fleet_repos().items()}
    except (OSError, ValueError, RuntimeError):
        return False
    # The registry's own reading of a record: one known project, and a card of a project that may have text too.
    project = {name: record.get(name) for name in ("repo", "repository", "repository_id", "ticket")}
    return emit.record_visibility(project, repos) == emit.PUBLIC


def at_start(record: Mapping[str, Any], *, cards: Iterable[str | None] = (), closed: bool = False,
             continues: Mapping[str, Any] | None = None) -> str:
    """The answer for a run that starts now.

    ``cards`` are all that the starter, the order and the author of a reviewed change named, ``none``, or None for one
    that cannot be read. The record keeps only one of them, and here each has to allow text. ``closed``: the starter
    asked for ``state``, or a private input waits. ``continues`` is the record of the run whose session goes on.
    """
    if closed or (continues is not None and answer(continues) != TEXT) or not _may_have_text(record):
        return STATE
    return TEXT if all(card is not None and _may_have_text({**record, "ticket": card}) for card in cards) else STATE


def answer(record: Mapping[str, Any]) -> str:
    """What may be shown of a recorded run. A record without the field, or with an unknown value, is ``state``.

    The project and the class are read again, so a project that became private since then shows no text.
    """
    return TEXT if record.get(KEY) == TEXT and _may_have_text(record) else STATE


def unknown_inputs(options: Mapping[str, Any], folder: Path) -> bool:
    """Whether the run gets files that no task record vouches for: ``--input``, or laid into its ``.inputs`` by hand.

    Asked before the dispatcher stages the results of other runs there.
    """
    if options.get("inputs") is not None:
        return True
    try:
        return any(folder.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True
