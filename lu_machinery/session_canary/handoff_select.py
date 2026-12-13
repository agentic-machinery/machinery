"""Select recall anchors from driver-state notes or historical handoffs.

Codex and Gemini use the newest active DB note for the lane. For file-based
callers, selection is:

1. An explicit ``--handoff`` path, when the caller supplies one. That path
   applies to the invocation only. Nothing writes it into ``mint_meta.json``.
2. The path a successful mint already recorded, when a later consumer is
   continuing that canary. ``mint_meta.json`` stores ``handoff`` (path or
   null), the selection inputs (``stream_limit`` and ``candidates``), and
   ``handoff_sha256`` as an informational digest. A recorded null is binding:
   consumers return ``(no handoff)`` and do not rank again, even if a handoff
   file appears later. A recorded path is not re-checked against the digest.
   The driver edits the handoff all session, and score stamps into it, so a
   mint-time hash cannot pin the bytes. Material edits after mint → re-mint
   to refresh facts. Score reports that as ``handoff_changed_since_mint``
   (true or false), a notice that does not fail the score. The read that
   actually consumes the recorded file raises
   :class:`RecordedHandoffMissingError` when that read finds the file missing
   or unreadable (``OSError``, ``UnicodeDecodeError``). Absent
   ``mint_meta.json`` is a cold start: consumers select as they did before
   any mint.
3. Otherwise :func:`select_handoff`. Ranking and selection share one read per
   candidate. Mint builds facts and the 10-anchor minimum from that same
   text.

Freshness is a single calendar date per file, never a mix of a session
timestamp and an mtime:

* When the file has a ``## Session YYYY-MM-DD`` heading, freshness is the
  newest of those heading dates.
* When it has none, freshness is the file mtime's UTC date.
* Every undated file ranks below every dated file. An undated file can win
  only when no candidate has a dated heading.
* On an equal freshness date, the lane's own handoff wins. It never takes
  first place over a newer date.
* A later mtime breaks a tie that the date and the own-lane flag do not.

``*.superseded.md`` is never a candidate. Every lane handoff name that exists
in the epic directory is a candidate, including ``GROK-DRIVER-HANDOFF.md``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path

# Every lane handoff the selector knows by name. A file of this shape that
# exists in the epic directory is included even when a caller omits it.
LANE_HANDOFF_NAMES: tuple[str, ...] = (
    "GROK-DRIVER-HANDOFF.md",
    "CODEX-DRIVER-HANDOFF.md",
    "GEMINI-DRIVER-HANDOFF.md",
    "KIMI-DRIVER-HANDOFF.md",
    "GLM-DRIVER-HANDOFF.md",
    "INTERIM-DRIVER-HANDOFF.md",
    "CLAUDE-DRIVER-HANDOFF.md",
)

# Historical alias. Freshness ranks the names that exist; the tuple is not a priority.
GROK_FALLBACK_HANDOFF_NAMES: tuple[str, ...] = LANE_HANDOFF_NAMES

_HANDOFF_SUFFIX = "-DRIVER-HANDOFF.md"
_SESSION_HEADING_RE = re.compile(
    r"^##[ \t]+Session\b.*?(\d{4}-\d{2}-\d{2})",
    re.IGNORECASE | re.MULTILINE,
)
# Prefix used to rank candidates and to count the 10-anchor minimum.
# Historical hydration, scoring and diary readers consume the whole file.
# A tail beyond the cap cannot change which path is selected.
SELECTION_TEXT_LIMIT = 120_000
# Historical name. Selection slices to :data:`SELECTION_TEXT_LIMIT`; consumers
# of a recorded path read the full file.
HANDOFF_TEXT_LIMIT = SELECTION_TEXT_LIMIT
NO_HANDOFF_LABEL = "(no handoff)"
STREAM_LIMIT_HELP = "Maximum stream entries considered for recall anchors. Default: %(default)s."


def is_superseded_name(name: str) -> bool:
    """True for the epic folder's ``*.superseded.md`` archive copies."""
    return name.endswith(".superseded.md") or ".superseded." in name


def is_superseded_handoff(path: Path) -> bool:
    return is_superseded_name(path.name)


def is_lane_handoff_name(name: str) -> bool:
    """True for a live ``*-DRIVER-HANDOFF.md`` that is not an archive copy."""
    return name.endswith(_HANDOFF_SUFFIX) and not is_superseded_name(name)


def _session_date(text: str) -> date | None:
    """Newest ``## Session`` date inside the selection prefix."""
    found: list[date] = []
    for match in _SESSION_HEADING_RE.finditer(text[:SELECTION_TEXT_LIMIT]):
        try:
            found.append(datetime.strptime(match.group(1), "%Y-%m-%d").date())
        except ValueError:
            continue
    if not found:
        return None
    return max(found)


def newest_session_heading_date(path: Path) -> date | None:
    """Newest ``## Session YYYY-MM-DD`` heading date, if the file has one."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _session_date(text)


def freshness_date(
    path: Path, *, text: str | None = None, loaded: bool = False
) -> tuple[bool, date]:
    """``(dated, date)``. Dated headings outrank every undated mtime date.

    ``loaded=True`` uses ``text`` from the selection read and does not open
    the file again.
    """
    session = _session_date(text or "") if loaded else newest_session_heading_date(path)
    if session is not None:
        return (True, session)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0
    return (False, datetime.fromtimestamp(mtime, UTC).date())


def _rank_key(
    path: Path,
    preferred_index: dict[str, int],
    *,
    text: str | None = None,
    loaded: bool = False,
) -> tuple[int, int, int, float]:
    """Higher sorts first: dated flag, freshness date, own-lane bias, mtime."""
    dated, day = freshness_date(path, text=text, loaded=loaded)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    own_bias = (
        len(preferred_index) - preferred_index[path.name] if path.name in preferred_index else 0
    )
    return (int(dated), day.toordinal(), own_bias, mtime)


def rank_handoff_candidates(
    paths: Sequence[Path],
    *,
    preferred: Sequence[str] = (),
    texts: Mapping[Path, str | None] | None = None,
) -> list[Path]:
    """Existing files by freshness, own-lane only tying a date, then missing names.

    Missing preferred names stay at the head of the missing tail so an empty
    directory still reports the lane's own filename first. When ``texts`` is
    provided, freshness comes from that mapping and this function does not
    read the files again.
    """
    preferred_names = [name for name in preferred if name and not is_superseded_name(name)]
    preferred_index = {name: index for index, name in enumerate(preferred_names)}

    filtered: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        if is_superseded_handoff(path) or path.name in seen:
            continue
        seen.add(path.name)
        filtered.append(path)

    existing = [path for path in filtered if path.is_file()]

    def sort_key(path: Path) -> tuple[int, int, int, float]:
        if texts is None:
            return _rank_key(path, preferred_index)
        return _rank_key(path, preferred_index, text=texts.get(path), loaded=True)

    existing.sort(key=sort_key, reverse=True)

    missing_preferred = [path for path in filtered if not path.is_file() and path.name in preferred_index]
    missing_preferred.sort(key=lambda path: preferred_index[path.name])
    missing_rest = [path for path in filtered if not path.is_file() and path.name not in preferred_index]
    missing_rest.sort(key=lambda path: path.name)
    return existing + missing_preferred + missing_rest


def _discover_handoff_names(base: Path) -> list[str]:
    if not base.is_dir():
        return []
    names: list[str] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    for path in entries:
        if path.is_file() and is_lane_handoff_name(path.name):
            names.append(path.name)
    names.sort()
    return names


@dataclass(frozen=True)
class LoadedCandidate:
    """One candidate and the only text ranking and selection may use for it."""

    path: Path
    text: str | None


def read_candidate_text(path: Path) -> str | None:
    """Full UTF-8 text of one candidate, or None when it cannot be read.

    Ranking and :func:`select_handoff` share this string. A later rewrite of
    the file must not be read again for that selection. ``None`` means missing
    or unreadable; selection skips the candidate. The recorded-file consumer
    read is :func:`read_consumed_handoff`, which raises instead of skipping.
    """
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def load_and_rank_candidates(
    repo: Path,
    epic: str,
    names: Sequence[str],
    *,
    preferred: Sequence[str] | None = None,
) -> list[LoadedCandidate]:
    """Read each candidate once, then rank from that text.

    Session dates and the anchor count both use
    ``text[:SELECTION_TEXT_LIMIT]`` from this read. Mint facts are built from
    the same string.
    """
    base = repo / ".claude" / f"{epic}-epic"
    preferred_names = [name for name in (preferred or ()) if name and not is_superseded_name(name)]
    ordered: list[str] = []
    seen: set[str] = set()
    for name in [*preferred_names, *names, *LANE_HANDOFF_NAMES, *_discover_handoff_names(base)]:
        if not name or is_superseded_name(name) or not is_lane_handoff_name(name) or name in seen:
            continue
        seen.add(name)
        ordered.append(name)
    paths = [base / name for name in ordered]
    texts: dict[Path, str | None] = {}
    for path in paths:
        if path.is_file():
            texts[path] = read_candidate_text(path)
    ranked = rank_handoff_candidates(paths, preferred=preferred_names, texts=texts)
    return [LoadedCandidate(path=path, text=texts.get(path)) for path in ranked]


# A lane's handoff content lives in the driver-state database as one
# full-content ``handoff_note``. The fence matches ``lu-driver-state render``
# and the driver keeper: the exact lane, active notes,
# newest first. The owner is not part of the fence, so a lane's successor on
# another harness reads the same note.
DRIVER_STATE_CLI_ENV = "LU_DRIVER_STATE_CLI"
DRIVER_STATE_CLI_DEFAULT = "lu-driver-state"
DRIVER_STATE_TIMEOUT_SECONDS = 60
_NUMBERED_ITEM_RE = re.compile(r"^\s*\d+[.)]\s+(.+?)\s*$")


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def cto_driver_state_cli(environ: Mapping[str, str] | None = None) -> str | None:
    """Validated absolute driver-state executable for CTO note reads, independent of PATH."""
    env = os.environ if environ is None else environ
    raw = env.get(DRIVER_STATE_CLI_ENV, "")
    if (
        not raw
        or raw.strip() != raw
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
        or not os.path.isabs(raw)
    ):
        return None
    path = Path(raw)
    try:
        if not path.is_file() or not os.access(path, os.X_OK):
            return None
    except OSError:
        return None
    return raw


def _driver_state_cli() -> str | None:
    """The driver-state CLI path; ``LU_DRIVER_STATE_CLI=""`` disables the lookup."""
    name = os.environ.get(DRIVER_STATE_CLI_ENV, DRIVER_STATE_CLI_DEFAULT)
    if not name:
        return None
    if os.path.isabs(name):
        return cto_driver_state_cli()
    return shutil.which(name)


def _driver_state_cli_for_lane(lane: str) -> str | None:
    if lane == "cto":
        return cto_driver_state_cli()
    return _driver_state_cli()


def _note_created(note: Mapping[str, object]) -> datetime | None:
    raw = note.get("created_utc")
    if not isinstance(raw, str):
        return None
    try:
        created = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return created.astimezone(UTC) if created.tzinfo else created.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def _read_driver_state(cli: str, *args: str) -> object:
    command = [cli, *args]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=DRIVER_STATE_TIMEOUT_SECONDS, check=False
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        _warn(f"driver-state handoff_note unavailable ({type(exc).__name__})")
        return None
    if result.returncode != 0:
        _warn(f"driver-state handoff_note unavailable (exit {result.returncode})")
        return None
    try:
        return json_depth.loads(result.stdout, max_depth=512)
    except (json.JSONDecodeError, RecursionError) as exc:
        _warn(f"cannot parse driver-state handoff_note output ({type(exc).__name__})")
        return None


def _active_lane_note(item: dict[str, object], lane: str) -> bool:
    return (
        item.get("lane") == lane
        and item.get("kind") == "handoff_note"
        and isinstance(status := item.get("status"), str)
        and status not in ("done", "dropped")
        and isinstance(item.get("id"), str)
        and isinstance(statement := item.get("statement"), str)
        and bool(statement.strip())
        and _note_created(item) is not None
    )


def fetch_newest_handoff_note(lane: str) -> dict[str, object] | None:
    """The lane's newest active note, as listed by `lu-driver-state`."""
    cli = _driver_state_cli_for_lane(lane)
    if not cli:
        return None
    items = _read_driver_state(cli, "list", "--lane", lane, "--kind", "handoff_note", "--json")
    if not isinstance(items, list):
        return None
    notes = [item for item in items if isinstance(item, dict) and _active_lane_note(item, lane)]
    if not notes:
        return None
    return max(notes, key=lambda item: (_note_created(item), str(item["id"])))


def _next_actions(statement: str, limit: int = 3) -> list[str]:
    """The first numbered list in the note: the handoff's next actions."""
    items: list[str] = []
    for line in statement.splitlines():
        match = _NUMBERED_ITEM_RE.match(line)
        if match:
            items.append(" ".join(match.group(1).split()))
            if len(items) >= limit:
                break
        elif items and line.strip():
            break
    return items


def render_handoff_note(note: Mapping[str, object], *, lane: str) -> str:
    """Render a note as a handoff the canary minter reads: next actions plus a working set."""
    note_id = str(note["id"])
    created = _note_created(note)
    if created is None:
        raise ValueError(f"handoff_note {note_id} has no valid created_utc")
    created_utc = created.strftime("%Y-%m-%dT%H:%M:%SZ")
    statement = str(note.get("statement") or "")
    owner = note.get("owner")
    lines = [
        f"# Driver-state handoff_note {note_id}",
        "",
        f"> Lane `{lane}`, owner `{owner}`. Full content from `lu-driver-state show {note_id}`.",
        "",
        f"## Session {created.date().isoformat()} — handoff_note {note_id}",
        "",
        "## Next actions",
        *(f"- {item}" for item in _next_actions(statement)),
        "",
        "## Active working set",
        f"- Newest driver-state handoff_note: {note_id} (created {created_utc})",
    ]
    for label, key in (("Done when", "done_when"), ("Answers order", "source_ref")):
        value = note.get(key)
        if isinstance(value, str) and value.strip():
            lines.append(f"- {label}: {' '.join(value.split())}")
    return "\n".join(lines) + "\n"


def read_newest_handoff_note(lane: str) -> dict[str, object] | None:
    """Read the full note selected by the lane fence, including its current status."""
    listed = fetch_newest_handoff_note(lane)
    cli = _driver_state_cli_for_lane(lane)
    if listed is None or cli is None:
        return None
    note_id = str(listed["id"])
    note = _read_driver_state(cli, "show", "--", note_id)
    if isinstance(note, dict) and note.get("id") == note_id and _active_lane_note(note, lane):
        return note
    return None


def read_handoff_note_by_id(
    lane: str,
    note_id: str,
    *,
    allow_superseded: bool = False,
) -> dict[str, object] | None:
    """Read one exact handoff note by id through the lane's validated tracker CLI.

    When ``allow_superseded`` is True (post-prepare verification of an already-bound
    CTO transfer), any tracker status is accepted because prepared transfers bind to
    ``(note_id, created_utc, statement)`` via ``note_sha256`` and locked ``cancel-cto``
    under ``.cto-rollover.lock`` is the sole withdrawal operation.
    """
    cli = _driver_state_cli_for_lane(lane)
    if not note_id or cli is None:
        return None
    note = _read_driver_state(cli, "show", "--", note_id)
    if not isinstance(note, dict) or note.get("id") != note_id:
        return None
    if not allow_superseded:
        return note if _active_lane_note(note, lane) else None
    if (
        note.get("lane") == lane
        and note.get("kind") == "handoff_note"
        and isinstance(status := note.get("status"), str)
        and bool(status)
        and isinstance(statement := note.get("statement"), str)
        and bool(statement.strip())
        and _note_created(note) is not None
    ):
        return note
    return None


def lane_handoff_candidates(
    repo: Path,
    epic: str,
    names: Sequence[str],
    *,
    preferred: Sequence[str] | None = None,
) -> list[Path]:
    """Ranked handoff paths under ``.claude/<epic>-epic/``.

    The candidate set is every known lane handoff name plus every
    ``*-DRIVER-HANDOFF.md`` that exists in the directory. ``preferred`` is the
    own-lane tiebreak, not a rank above a newer file. The read behind this
    ranking is the one :func:`load_and_rank_candidates` returns.
    """
    return [
        item.path
        for item in load_and_rank_candidates(repo, epic, names, preferred=preferred)
    ]


def chosen_handoff_path(candidates: Sequence[Path]) -> Path | None:
    """First existing ranked candidate. Does not rank by itself."""
    for path in candidates:
        if path.is_file() and not is_superseded_handoff(path):
            return path
    return None


class RecordedHandoffMissingError(RuntimeError):
    """The consumed read of a mint-recorded handoff found it missing or unreadable."""


class NoHandoff:
    """Mint recorded that no handoff file was selected. Binding until re-mint."""

    def __repr__(self) -> str:
        return NO_HANDOFF_LABEL


NO_HANDOFF = NoHandoff()


def text_sha256(text: str) -> str:
    """sha256 of Unicode text. Informational at mint; not a content pin."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_handoff_text(path: Path) -> str:
    """Strict UTF-8 read of the whole file.

    ``OSError`` (including ``PermissionError``) and ``UnicodeDecodeError``
    propagate. Selection must prefer :func:`read_candidate_text` so a candidate
    is skipped. A consumer of a recorded path must use
    :func:`read_consumed_handoff`, which turns those errors into
    :class:`RecordedHandoffMissingError`.
    """
    return path.read_text(encoding="utf-8")


def handoff_changed_since_mint(recorded_sha: object, current_text: str) -> bool:
    """Whether the living file differs from the informational mint digest.

    False when mint recorded no digest (no handoff, or a record without one).
    A true result is a notice. Material edits after mint → re-mint to refresh
    facts.
    """
    if not isinstance(recorded_sha, str) or not recorded_sha:
        return False
    return text_sha256(current_text) != recorded_sha


@dataclass(frozen=True)
class HandoffSelection:
    """The facts source selected for one mint.

    ``path`` is present only for a selected file. ``text`` is the measured
    prefix and ``sha256`` describes the full source text from the same read.
    On success, ``reason`` names the source. It is empty on a shortfall.
    """

    path: Path | None
    text: str
    sha256: str | None
    anchor_count: int
    reason: str
    attempts: tuple[tuple[str, int, int, int], ...]
    note_id: str | None = None


def _candidate_cache(
    candidates: Sequence[LoadedCandidate | Path],
) -> tuple[list[Path], dict[Path, str | None]]:
    """Paths in rank order, plus text already read for each resolved path."""
    paths: list[Path] = []
    cache: dict[Path, str | None] = {}
    for item in candidates:
        if isinstance(item, LoadedCandidate):
            paths.append(item.path)
            cache[item.path.resolve()] = item.text
        else:
            paths.append(item)
    return paths, cache


def select_handoff(
    *,
    repo: Path,
    candidates: Sequence[LoadedCandidate | Path],
    measure: Callable[[str, str], tuple[int, int, int]],
    explicit: Path | None = None,
    min_anchors: int = 10,
) -> HandoffSelection:
    """First handoff whose selection prefix yields ``min_anchors``.

    ``candidates`` is already freshness-ranked from one read each. Pass
    :class:`LoadedCandidate` so this function does not read those files
    again. A bare path is read once here. ``explicit`` (``--handoff``) goes
    first and is not written into ``mint_meta.json`` by this function.
    ``measure(text, label)`` returns ``(anchors, next, hands-off)`` and must
    not read the file. Anchor counting uses ``text[:SELECTION_TEXT_LIMIT]``.
    A candidate that cannot be read is skipped. When no file exists, the
    empty text is measured once under ``(no handoff)``.
    """
    raw_paths, cache = _candidate_cache(candidates)
    ordered = ordered_mint_handoffs(raw_paths, explicit)
    considered: list[Path] = []
    for path in ordered:
        key = path.resolve()
        if key not in cache:
            cache[key] = read_candidate_text(path)
        if path.is_file() or cache[key] is not None:
            considered.append(path)
    sources: list[tuple[Path | None, str]] = (
        [(path, display_repo_path(repo, path)) for path in considered]
        if considered
        else [(None, NO_HANDOFF_LABEL)]
    )
    attempts: list[tuple[str, int, int, int]] = []
    for path, rel in sources:
        if path is None:
            full = ""
        else:
            full = cache.get(path.resolve())
            if full is None:
                attempts.append((rel, 0, 0, 0))
                continue
        prefix = full[:SELECTION_TEXT_LIMIT]
        anchors, next_n, hands_n = measure(prefix, rel)
        attempts.append((rel, anchors, next_n, hands_n))
        if anchors >= min_anchors:
            digest = None if path is None else text_sha256(full)
            return HandoffSelection(
                path=path,
                text=prefix,
                sha256=digest,
                anchor_count=anchors,
                reason=rel,
                attempts=tuple(attempts),
            )
    best = max((anchors for _rel, anchors, _next_n, _hands_n in attempts), default=0)
    return HandoffSelection(
        path=None,
        text="",
        sha256=None,
        anchor_count=best,
        reason="",
        attempts=tuple(attempts),
    )


def _mint_meta_path(repo: Path, epic: str, out_dir: Path | None) -> Path:
    base = out_dir if out_dir is not None else repo / ".claude" / f"{epic}-epic" / "canary"
    return base / "mint_meta.json"


def _missing_recorded(path: Path, meta_path: Path) -> RecordedHandoffMissingError:
    return RecordedHandoffMissingError(
        f"recorded mint handoff missing: {path} (recorded in {meta_path}); "
        "re-mint the canary — consumers must not re-rank handoffs"
    )


def _unreadable_recorded(path: Path, meta_path: Path, exc: BaseException) -> RecordedHandoffMissingError:
    return RecordedHandoffMissingError(
        f"recorded mint handoff unreadable: {path} ({type(exc).__name__}: {exc}); "
        f"recorded in {meta_path}; re-mint the canary — consumers must not re-rank handoffs"
    )


def read_consumed_handoff(path: Path, *, meta_path: Path) -> str:
    """Read the whole recorded file. This is the read that fails closed.

    Missing, superseded, ``OSError`` (including ``PermissionError``), and
    ``UnicodeDecodeError`` raise :class:`RecordedHandoffMissingError`. Callers
    must re-raise that error past broad handlers. The selection cap does not
    apply here.
    """
    try:
        if is_superseded_handoff(path) or not path.is_file():
            raise _missing_recorded(path, meta_path)
        return path.read_text(encoding="utf-8")
    except RecordedHandoffMissingError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise _unreadable_recorded(path, meta_path, exc) from exc


def recorded_mint_handoff(
    repo: Path, epic: str, out_dir: Path | None = None
) -> Path | NoHandoff | None:
    """Path a successful mint already recorded. Does not read that file.

    Returns None only when ``mint_meta.json`` is absent (no mint yet — cold
    start may select). Returns :data:`NO_HANDOFF` when the mint recorded a
    null path: that is binding, and a handoff file that appears later is not
    selected. A recorded path is returned without a content check. The
    consumer's own read uses :func:`read_consumed_handoff` and raises
    :class:`RecordedHandoffMissingError` when that read finds the file missing
    or unreadable. ``handoff_sha256`` is informational and is not compared.
    """
    meta_path = _mint_meta_path(repo, epic, out_dir)
    if not meta_path.is_file():
        return None
    try:
        payload = json_depth.loads(meta_path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RecordedHandoffMissingError(
            f"recorded mint selection unreadable: {meta_path} ({exc}); "
            "re-mint the canary — consumers must not re-rank handoffs"
        ) from exc
    if not isinstance(payload, dict) or "handoff" not in payload:
        raise RecordedHandoffMissingError(
            f"recorded mint selection unreadable: {meta_path} (no handoff field); "
            "re-mint the canary — consumers must not re-rank handoffs"
        )
    raw = payload.get("handoff")
    if raw is None or raw == NO_HANDOFF_LABEL or (isinstance(raw, str) and not raw.strip()):
        return NO_HANDOFF
    if not isinstance(raw, str):
        raise RecordedHandoffMissingError(
            f"recorded mint selection unreadable: {meta_path} (handoff is not a path or null); "
            "re-mint the canary — consumers must not re-rank handoffs"
        )
    path = Path(raw)
    if not path.is_absolute():
        path = repo / path
    return path


def display_repo_path(repo: Path, path: Path) -> str:
    try:
        return str(path.relative_to(repo))
    except ValueError:
        return str(path)


def ordered_mint_handoffs(candidates: Sequence[Path], explicit: Path | None) -> list[Path]:
    """``--handoff`` first, then the ranked candidates. Superseded paths drop out."""
    ordered: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        if is_superseded_handoff(path):
            return
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        ordered.append(path)

    if explicit is not None:
        add(explicit)
    for candidate in candidates:
        add(candidate)
    return ordered


# ---- anchor facts shared by every canary lane and the context guard ----
# Mint, the board and the context guard's exit check all build the same ten
# durable anchors from the stream and the selected handoff. They live here,
# beside the selector they feed, not in one lane's CLI module.

N_ANCHORS = 10
_NEXT_HEADING_MARKERS = ("next drive", "next after", "next action", "in flight", "live session")
_HANDS_OFF_HEADING_MARKERS = ("hands-off", "handsoff", "do not", "out of scope")
_SECTION_COUNT_LIMIT = 10_000


class StreamResolutionError(ValueError):
    """A lane selector could not be resolved by the launcher SSOT."""

    reason = "unresolved-stream-selector"

    def __init__(self, selector: str) -> None:
        super().__init__(f"{self.reason}: {selector!r}; pass --stream epic:N")


def _launcher_selector_stream(selector: str) -> str:
    """Resolve one selector through the launcher shell SSOT, ignoring the environment."""
    selector = selector.strip().lower()
    try:
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1" && launcher_selector_stream "$2"',
                "lane-stream",
                str(machinery_path("lib/handoff_identity.sh")),
                selector,
            ],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StreamResolutionError(selector) from exc
    if result.returncode != 0 or not result.stdout.strip():
        raise StreamResolutionError(selector)
    return result.stdout.strip()


def resolve_stream_id(epic: str, explicit: str | None = None) -> str:
    """CLI stream, launcher environment, then the shell selector SSOT."""
    stream = explicit or os.environ.get("SESSION_STREAM_ID")
    if stream:
        return stream
    return _launcher_selector_stream(epic)


def launcher_stream_id(epic: str) -> str:
    """The stream the launcher derives for ``epic``, never the ambient environment.

    ``resolve_stream_id`` deliberately prefers ``SESSION_STREAM_ID`` for its
    single-lane CLI callers. A supervisor that watches every lane must not apply
    one lane's ambient stream to another lane's handoff, so the context guard
    uses this helper, which resolves through ``launcher_selector_stream`` exactly
    as ``codex.sh`` does with ``launcher_selector_stream "$LC_EPIC"``.
    """
    return _launcher_selector_stream(epic)


def _clip(text: str, max_len: int = 220) -> str:
    text = " ".join(text.split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def load_stream_entries(stream_id: str, *, limit: int = 40) -> list[dict[str, str]]:
    """Return [{type, body}, ...] from session stream; empty if store unavailable."""
    try:
        from lu_machinery.session_streams.db import SessionStreamDatabase
        from lu_machinery.session_streams.store import SessionStreamStore

        store = SessionStreamStore(SessionStreamDatabase())
        digest = store.load_digest(stream_id, limit=limit)
        out: list[dict[str, str]] = []
        for entry in list(digest.pinned) + list(digest.recent):
            body = (entry.body or "").strip()
            if not body:
                continue
            out.append(
                {
                    "type": getattr(entry.type, "value", str(entry.type)),
                    "body": body,
                }
            )
        return out
    except Exception as exc:
        # Fail-open to handoff-only mint when stream DB is missing/unreadable.
        print(f"warning: session stream unavailable ({type(exc).__name__}: {exc})", file=sys.stderr)
        return []


def _extract_handoff_bullets(md: str, *, heading_substrings: tuple[str, ...], limit: int = 12) -> list[str]:
    """Pull bullet lines under headings whose title contains any substring (case-insensitive)."""
    if not md:
        return []
    lines = md.splitlines()
    bullets: list[str] = []
    active = False
    for line in lines:
        if re.match(r"^#{1,4}\s+", line):
            title = re.sub(r"^#{1,4}\s+", "", line).strip().lower()
            active = any(s in title for s in heading_substrings)
            continue
        if not active:
            continue
        m = re.match(r"^\s*[-*]\s+(.+)$", line) or re.match(r"^\s*\d+\.\s+(.+)$", line)
        if m:
            item = m.group(1).strip()
            # strip markdown bold/links lightly
            item = re.sub(r"\*\*([^*]+)\*\*", r"\1", item)
            item = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", item)
            if item:
                bullets.append(item)
            if len(bullets) >= limit:
                break
    return bullets


def handoff_section_counts(md: str) -> tuple[int, int]:
    """Count Next and Hands-off bullets the minter can consume."""
    next_n = len(
        _extract_handoff_bullets(
            md,
            heading_substrings=_NEXT_HEADING_MARKERS,
            limit=_SECTION_COUNT_LIMIT,
        )
    )
    hands_n = len(
        _extract_handoff_bullets(
            md,
            heading_substrings=_HANDS_OFF_HEADING_MARKERS,
            limit=_SECTION_COUNT_LIMIT,
        )
    )
    return next_n, hands_n


def format_anchor_shortfall(attempts: list[tuple[str, int, int, int]]) -> str:
    """Name every handoff tried and its next/hands-off bullet counts."""
    best = max((anchors for _rel, anchors, _next_n, _hands_n in attempts), default=0)
    tried = ", ".join(f"{rel} (next={next_n}, hands-off={hands_n})" for rel, _anchors, next_n, hands_n in attempts)
    if not tried:
        tried = "(no handoff) (next=0, hands-off=0)"
    return (
        f"error: could only derive {best}/{N_ANCHORS} durable anchors; "
        f"tried {tried}; "
        "add durable handoff or stream anchors before re-minting; "
        "the launcher owns the stream lease; agents never open, claim, renew, release, or recover it"
    )


@dataclass(frozen=True)
class HandoffAnchorCheck:
    """The verdict the launcher's anchor mint would reach for one handoff set.

    ``ok`` is true only when the shared selector found a handoff whose facts
    reach :data:`N_ANCHORS`. ``next_count`` and ``hands_off_count`` are the
    section counts of the best attempt (the selected file when ``ok``).
    ``shortfall`` is the launcher's own message when ``ok`` is false, else empty.
    ``no_handoff`` is true when no readable DB note existed, so the guard can
    retain its fail-open disposition. The check writes no file and touches no lease.
    """

    ok: bool
    anchors: int
    target: int
    next_count: int
    hands_off_count: int
    shortfall: str
    handoff_rel: str
    no_handoff: bool


def check_handoff_anchors(
    *,
    repo: Path,
    epic: str,
    stream_id: str = "",
    stream_entries: Sequence[dict[str, str]] = (),
) -> HandoffAnchorCheck:
    """Run the launcher's DB note selector without writing files or touching the lease."""
    selection = select_anchor_handoff(
        repo=repo,
        epic=epic,
        stream_id=stream_id,
        stream_entries=list(stream_entries),
    )
    attempts = list(selection.attempts)
    if selection.reason and selection.anchor_count >= N_ANCHORS:
        _rel, anchors, next_n, hands_n = attempts[-1]
        return HandoffAnchorCheck(
            ok=True,
            anchors=anchors,
            target=N_ANCHORS,
            next_count=next_n,
            hands_off_count=hands_n,
            shortfall="",
            handoff_rel=selection.reason,
            no_handoff=False,
        )
    no_handoff = not any(rel != NO_HANDOFF_LABEL for rel, _anchors, _next_n, _hands_n in attempts)
    _rel, anchors, next_n, hands_n = max(attempts, key=lambda attempt: attempt[1]) if attempts else ("", 0, 0, 0)
    return HandoffAnchorCheck(
        ok=False,
        anchors=anchors,
        target=N_ANCHORS,
        next_count=next_n,
        hands_off_count=hands_n,
        shortfall=format_anchor_shortfall(attempts),
        handoff_rel="" if no_handoff else _rel,
        no_handoff=no_handoff,
    )


def build_facts(
    *,
    epic: str,
    stream_id: str,
    stream_entries: list[dict[str, str]],
    handoff_text: str,
    handoff_rel: str,
    raise_on_shortfall: bool = True,
    handoff_note_id: str | None = None,
) -> list[dict[str, str]]:
    """Build exactly 10 unique {id,q,a} facts from durable sources only."""
    facts: list[dict[str, str]] = []
    used_answers: set[str] = set()

    # Pre-extract working set so we can reserve probe slots (CF F001 on #5716).
    working_set = _extract_handoff_bullets(
        handoff_text,
        heading_substrings=("active working set", "working set"),
    )
    workset_reserve = min(2, len(working_set))

    def add(fid: str, q: str, a: str, *, reserve: int = 0) -> bool:
        """Add a fact if unique. Respect optional slot reservation for later workset."""
        if len(facts) >= N_ANCHORS - max(0, reserve):
            return False
        a_norm = _clip(a, 280)
        if not a_norm or a_norm in used_answers:
            return False
        if any(f["id"] == fid for f in facts):
            return False
        used_answers.add(a_norm)
        facts.append({"id": fid, "q": q, "a": a_norm})
        return True

    # 1) Session identity (always; never reserved against)
    add(
        "lane-stream",
        "What session stream id is this lane driving?",
        stream_id,
    )
    add(
        "lane-epic",
        "What epic slug is this lane bound to?",
        epic,
    )
    if handoff_note_id is not None:
        add("handoff-note-id", "What is the exact ID of the active CTO handoff note?", handoff_note_id)

    def add_next_actions() -> None:
        next_bullets = _extract_handoff_bullets(handoff_text, heading_substrings=_NEXT_HEADING_MARKERS)
        for i, bullet in enumerate(next_bullets[:3], start=1):
            if not add(
                f"next-handoff-{i}",
                f"According to the handoff ({handoff_rel}), what is next-item #{i}?",
                bullet,
                reserve=workset_reserve,
            ):
                break

    if handoff_note_id is not None:
        add_next_actions()

    # 2) Pinned binding orders from stream (leave room for workset when present)
    pinned_orders = [e for e in stream_entries if e["type"] == "binding_order"]
    for i, entry in enumerate(pinned_orders[:4], start=1):
        if not add(
            f"bind-{i}",
            f"What is binding order #{i} for this lane (plain paraphrase of the frozen stream pin)?",
            entry["body"],
            reserve=workset_reserve,
        ):
            break

    # 3) Negative constraints from stream
    negs = [e for e in stream_entries if e["type"] == "negative_constraint"]
    for i, entry in enumerate(negs[:2], start=1):
        if not add(
            f"neg-{i}",
            f"What is negative constraint #{i} pinned on this stream?",
            entry["body"],
            reserve=workset_reserve,
        ):
            break

    # 4) Handoff dual-write: Next Drive (reserve workset slots after these)
    if handoff_note_id is None:
        add_next_actions()

    # 4b) Active Working Set — reserved slots (load-bearing mid-flight facts)
    for i, bullet in enumerate(working_set[:2], start=1):
        add(
            f"workset-{i}",
            f"According to the handoff, what is active working-set fact #{i}?",
            bullet,
            reserve=0,
        )

    hands_off = _extract_handoff_bullets(
        handoff_text,
        heading_substrings=_HANDS_OFF_HEADING_MARKERS,
    )
    for i, bullet in enumerate(hands_off[:2], start=1):
        if not add(
            f"handsoff-{i}",
            f"According to the handoff, what is hands-off rule #{i}?",
            bullet,
            reserve=0,
        ):
            break

    # 5) Stream next_action fill remaining slots
    nexts = [e for e in stream_entries if e["type"] == "next_action"]
    for i, entry in enumerate(nexts[:3], start=1):
        if not add(
            f"next-stream-{i}",
            f"What next-action entry #{i} was recorded on the stream?",
            entry["body"],
        ):
            break

    # 6) Recent durable decisions from stream if still short
    decisions = [e for e in stream_entries if e["type"] == "decision"]
    for i, entry in enumerate(decisions[:3], start=1):
        if not add(
            f"decision-{i}",
            f"What decision #{i} was recorded on the stream?",
            entry["body"],
        ):
            break

    # 7) Recent state if still short (still dual-written stream entries — durable)
    states = [e for e in stream_entries if e["type"] == "state"]
    for i, entry in enumerate(reversed(states[-6:]), start=1):
        if not add(
            f"state-{i}",
            f"What recent state note #{i} is on the stream (paraphrase the frozen text)?",
            entry["body"],
        ):
            break

    if len(facts) < N_ANCHORS:
        if not raise_on_shortfall:
            return facts
        next_n, hands_n = handoff_section_counts(handoff_text)
        label = handoff_rel or "(no handoff)"
        raise SystemExit(format_anchor_shortfall([(label, len(facts), next_n, hands_n)]))

    # Exactly 10 — prefer earliest (highest-trust: identity + pins)
    return facts[:N_ANCHORS]


def select_anchor_handoff(
    *,
    repo: Path,
    epic: str,
    stream_id: str,
    stream_entries: list[dict[str, str]],
    candidates: Sequence[LoadedCandidate | Path] | None = None,
    explicit: Path | None = None,
    state_lane: str | None = None,
) -> HandoffSelection:
    """Measure facts from the DB note, or from a file-based caller's candidates."""

    def measure(text: str, rel: str, note_id: str | None = None) -> tuple[int, int, int]:
        next_n, hands_n = handoff_section_counts(text)
        built = build_facts(
            epic=epic,
            stream_id=stream_id,
            stream_entries=stream_entries,
            handoff_text=text,
            handoff_rel=rel,
            raise_on_shortfall=False,
            handoff_note_id=note_id,
        )
        return len(built), next_n, hands_n

    if candidates is None:
        lane = state_lane or epic
        note = read_newest_handoff_note(lane)
        if note is None:
            return HandoffSelection(None, "", None, 0, "", ((NO_HANDOFF_LABEL, 0, 0, 0),))

        full_text = render_handoff_note(note, lane=lane)
        text = full_text[:SELECTION_TEXT_LIMIT]
        source = f"lu-driver-state show {note['id']}"
        anchors, next_n, hands_n = measure(text, source, str(note["id"]) if state_lane == "cto" else None)
        return HandoffSelection(
            path=None,
            text=text,
            sha256=text_sha256(str(note["statement"]) if state_lane == "cto" else full_text),
            anchor_count=anchors,
            reason=source if anchors >= N_ANCHORS else "",
            attempts=((source, anchors, next_n, hands_n),),
            note_id=str(note["id"]) if state_lane == "cto" else None,
        )

    return select_handoff(
        repo=repo,
        candidates=candidates,
        explicit=explicit,
        measure=measure,
        min_anchors=N_ANCHORS,
    )
