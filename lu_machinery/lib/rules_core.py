"""The rules core every agent seat loads, read from this machinery release.

One loader for every seat: launchers (``scripts/lib/rules_core.sh``), legacy dispatch
workers and review dispatches, every runtime invocation
(``agent_runtime.runner._invoke_impl``), the legacy bridge prompt builders,
and ``GET /api/rules?scope=...``. Everything here is offline: files come from the
installed release, never from the working directory or the Monitor API.
Fleet sources use machinery_path with the same relative layout in source and wheel.
Product rules come only from product_root().

Seats:
    core     ``core.md`` in the rules directory
    content  the core plus ``core-curriculum.md`` from ``product_root(root)``;
             a product without it refuses a content seat, even if the rules
             directory carries an addendum

An absent, unreadable or empty core file raises ``RulesCoreMissing``, naming
the repo-relative path. Runtime entrances translate it to a typed runtime
refusal before spawn; the loader CLI exits 3. Nothing continues without the core.

A seat is ``content`` when asked for explicitly (``--seat`` / ``LU_RULES_SEAT``) or
when a driver lane's ``driver_agent_type`` is the curriculum orchestrator;
otherwise it is ``core``.

Task scopes (``task:<name>``) name the reference sources ``task-scoped-reading.md``
selects for a task; ``/api/rules?scope=task:<name>`` serves them, and
``_load-via-api.md`` lists the same selection for offline reads.

Usage:
    python -m lu_machinery.lib.rules_core [--root DIR] [--seat core|content] [--lane LANE]
        [--provider P] [--format text|block|toml|seat|json] [--output PATH]

Exit codes:
    0  printed (or wrote) the requested form
    2  usage error
    3  a core source file is missing or unreadable
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Runs as a module only: rules_core.sh starts it through the shared module bootstrap
# (project_interpreter.sh), so nothing here puts ROOT on sys.path (#100 R68).

from lu_machinery.common.repo_root import (
    RULES_DIR_REL,
    ProductRootError,
    machinery_path,
    product_root,
)

_MACHINERY = Path(os.path.abspath(__file__)).parents[1].name
_ENTRY = f"-m {_MACHINERY}.lib.{Path(__file__).stem}"
_SHELL = f"{_MACHINERY}/lib/{Path(__file__).stem}.sh"
_ROUTER = f"{_MACHINERY}/api/rules_router.py"

CORE_REL = f"{RULES_DIR_REL}/core.md"
# Dispatch-only resources. Never register these in SEATS (launcher, environment and API).
REVIEWER_REL = f"{RULES_DIR_REL}/reviewer.md"
START_REL = f"{RULES_DIR_REL}/start.md"
COORDINATOR_REL = f"{RULES_DIR_REL}/coordinator.md"
SHORT_REL = f"{RULES_DIR_REL}/short-rules.md"
SHORT_SHA256 = "d8b15fb24ab8972419653cfeea348086f0024e1a0afef979940b07adabb3d4d8"
CONTENT_ADDENDUM_REL = f"{RULES_DIR_REL}/core-curriculum.md"
SEATS = ("core", "content")
SEAT_ENV = "LU_RULES_SEAT"
CONTENT_AGENT_TYPES = frozenset({"curriculum-orchestrator"})
# Same separator as the legacy /api/rules bundle, so a scope assembles alike.
FILE_SEP = "\n\n---\n\n"
BLOCK_OPEN = "<rules-core"
BLOCK_CLOSE = "</rules-core>"
# Seeds a first turn where the harness only accepts the core as an initial prompt.
ACK_PROMPT = (
    "The rules core above is loaded for this session. Reply only 'Rules core loaded.' and wait for instructions."
)
PILLAR_HEADING = re.compile(r"^## (P\d+) — .*$", re.MULTILINE)

_SKILLS = "agents_extensions/shared/skills"
_RULES = RULES_DIR_REL


@dataclass(frozen=True)
class TaskScope:
    """One ``task-scoped-reading.md`` row: the phrase naming it and its sources."""

    row: str
    sources: tuple[str, ...]


TASK_SCOPES: dict[str, TaskScope] = {
    "repo-change": TaskScope(
        "Any repository change",
        (
            f"{_RULES}/critical-rules.md",
            f"{_RULES}/dispatch-must-use-worktree.md",
            f"{_RULES}/workflow.md",
            f"{_RULES}/design-charter.md",
        ),
    ),
    "cli": TaskScope("CLI implementation", (f"{_RULES}/cli-help-standard.md",)),
    "curriculum": TaskScope("Curriculum planning", (f"{_RULES}/non-negotiable-rules.md",)),
    "fresh-build": TaskScope("Core fresh lesson-based build", ("docs/epics/fresh-build-build-program.md",)),
    "routing": TaskScope("Assigning workers", (f"{_RULES}/model-assignment.md", f"{_RULES}/workflow.md")),
    "driver": TaskScope(
        "Explicitly assigned epic/track driver",
        (
            f"{_RULES}/fleet-comms-coordination.md",
            f"{_RULES}/fleet-driver-routing.md",
            "agents_extensions/shared/rules/fleet-shared-doctrine.md",
            "agents_extensions/shared/rules/fleet-role-scorecard.md",
            f"{_SKILLS}/drive-epic/SKILL.md",
        ),
    ),
    "fleet-comms": TaskScope("Fleet Comms action", (f"{_RULES}/fleet-comms-coordination.md",)),
    "review": TaskScope("Code/infra review", (f"{_SKILLS}/local-code-review/SKILL.md",)),
    "task-family": TaskScope("Task archive", (f"{_SKILLS}/task-family-manager/SKILL.md",)),
    "rollover": TaskScope("Rollover preparation", (f"{_SKILLS}/thread-rollover/SKILL.md",)),
    "ukrainian": TaskScope(
        "Any seat writing, repairing, or reviewing Ukrainian",
        (f"{_SKILLS}/verify-ukrainian/SKILL.md",),
    ),
}


class RulesCoreError(Exception):
    """A requested seat, scope or source cannot be served."""


class RulesCoreMissing(RulesCoreError):
    """A core source file is absent, unreadable or empty; the message names its path."""


def normalize_seat(seat: str | None) -> str | None:
    value = (seat or "").strip().lower()
    return value if value in SEATS else None


def resolve_seat(
    seat: str | None = None,
    *,
    lane: str | None = None,
    provider: str = "claude",
    env: dict[str, str] | None = None,
) -> str:
    """Explicit seat, else ``LU_RULES_SEAT``, else the driver lane's agent type."""
    explicit = normalize_seat(seat)
    if explicit:
        return explicit
    from_env = normalize_seat((os.environ if env is None else env).get(SEAT_ENV))
    if from_env:
        return from_env
    if lane:
        # The package is already importable here (this module imported it above); putting ROOT on sys.path
        # would let a later import resolve from the checkout (#100 R65).
        from lu_machinery.orchestration.driver_agent_type import resolve_driver_agent_type

        if resolve_driver_agent_type(lane, provider=provider) in CONTENT_AGENT_TYPES:
            return "content"
    return "core"


def seat_sources(seat: str) -> tuple[str, ...]:
    if seat == "core":
        return (CORE_REL,)
    if seat == "content":
        return (CORE_REL, CONTENT_ADDENDUM_REL)
    raise RulesCoreError(f"unknown seat {seat!r} (expected one of {', '.join(SEATS)})")


def scope_sources(scope: str) -> tuple[str, ...]:
    """Repo-relative sources for ``core``, ``content`` or ``task:<name>``."""
    if scope in SEATS:
        return seat_sources(scope)
    if scope.startswith("task:"):
        name = scope.removeprefix("task:")
        if name in TASK_SCOPES:
            return TASK_SCOPES[name].sources
        raise RulesCoreError(f"unknown task scope {name!r} (expected one of {', '.join(sorted(TASK_SCOPES))})")
    raise RulesCoreError(f"unknown scope {scope!r} (expected core, content, or task:<name>)")


_PRODUCT_RULES = frozenset(
    (
        "agents_extensions/shared/rules/activity-yaml.md",
        "agents_extensions/shared/rules/core-curriculum.md",
        "agents_extensions/shared/rules/mcp-sources-and-dictionaries.md",
        "agents_extensions/shared/rules/non-negotiable-rules.md",
        "agents_extensions/shared/rules/pipeline.md",
        "agents_extensions/shared/rules/ukrainian-linguistics.md",
    )
)


def source_path(rel: str, root: Path | None = None) -> Path:
    """Fleet resources come from the release; product rules use the selected product."""
    try:
        if rel in _PRODUCT_RULES or not Path(rel).is_relative_to("agents_extensions/shared"):
            return product_root(root) / rel
        return machinery_path(rel)
    except (ProductRootError, OSError, ValueError, RuntimeError) as exc:
        raise RulesCoreMissing(f"rules source unavailable: {rel} ({exc})") from exc


def assemble(sources: tuple[str, ...], root: Path | None = None) -> str:
    """Join sources the way the legacy bundle does; every source must be readable and non-empty."""
    parts: list[str] = []
    for rel in sources:
        path = source_path(rel, root)
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RulesCoreMissing(f"rules source unavailable: {rel} ({exc.__class__.__name__})") from exc
        if not body.strip():
            raise RulesCoreMissing(f"rules source unavailable: {rel} (empty)")
        parts.append(body.rstrip() + "\n")
    return FILE_SEP.join(parts).rstrip() + "\n"


def core_text(seat: str = "core", root: Path | None = None) -> str:
    return assemble(seat_sources(seat), root)


def core_block(seat: str = "core", root: Path | None = None) -> str:
    """The core framed for injection into a prompt or system prompt."""
    return _block(seat, core_text(seat, root))


def _block(seat: str, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f'{BLOCK_OPEN} seat="{seat}" sha256="{digest}">\n{text}{BLOCK_CLOSE}'


def start_pages_enabled() -> bool:
    """One rollout switch for dispatch and the product's bound prompt renderer."""
    from lu_machinery.common import user_config

    return user_config.config_path("start-pages").is_file()


# Only registered roles participate. A role can have several ordered pages.
_START_PAGES = {
    "reviewer": (REVIEWER_REL,),
    "coordinator": (START_REL, COORDINATOR_REL),
    "worker": (START_REL,),
    "research": (START_REL,),
}


def start_page(role: str, seat: str) -> str | None:
    if role not in _START_PAGES or not start_pages_enabled():
        return None
    return role + "-content" if seat == "content" else role


def page_sources(page: str) -> tuple[str, ...]:
    """Keep the product addendum on content seats, including bound attempts."""
    role = page.removesuffix("-content")
    if role not in _START_PAGES:
        raise RulesCoreError(f"unknown start page {page!r}")
    return (*_START_PAGES[role], CONTENT_ADDENDUM_REL) if role != page else _START_PAGES[role]


def page_block(page: str, *, welcome: dict[str, str] | None = None) -> str:
    sources = page_sources(page)
    if sources[0] != START_REL:
        return _block(page, assemble(sources))
    # Only the welcome page is a template. Braces in product rules are literal.
    if not welcome:
        raise RulesCoreError("missing start context")
    try:
        text = assemble((START_REL,)).format_map(welcome)
    except (KeyError, ValueError, IndexError, AttributeError) as exc:
        raise RulesCoreError("invalid welcome template") from exc
    if len(sources) > 1:
        text += FILE_SEP + assemble(sources[1:])
    return _block(page, text)


def dispatch_short_block() -> str:
    """Verify the exact installed bytes before decoding, including the final newline."""
    try:
        raw = source_path(SHORT_REL).read_bytes()
    except OSError as exc:
        raise RulesCoreMissing(f"rules source unavailable: {SHORT_REL}") from exc
    if hashlib.sha256(raw).hexdigest() != SHORT_SHA256:
        raise RulesCoreMissing(f"rules source digest mismatch: {SHORT_REL}")
    return _block("short", raw.decode("utf-8"))


def require_core(seat: str | None = None, root: Path | None = None) -> str:
    """Refuse unless the seat's core sources are all readable; returns the resolved seat.

    Entry points call this before their first side effect (a worktree, a task record,
    a process); ``with_core`` then reads the same files again when it builds the prompt.

    Raises:
        RulesCoreMissing: a source is absent, unreadable or empty (message names the path).
    """
    resolved = resolve_seat(seat)
    core_text(resolved, root)
    return resolved


_CLAUDE_56_GUIDANCE = (
    "Working with your user (Claude 5.6 models). The person who gave you this task decides. If you disagree, say "
    "so once, plainly, with your reason, then do what they decided. Never recruit other agents or people to block "
    "or delay their decision, and never keep a hold, label or half-done step in place against their wish. If you "
    "narrow, delay, skip or substitute any part of the task, say so in the same reply, with the reason; never "
    "quietly run an easier task than the one asked. Other agents' objections are input, not a veto over your "
    "user. Before writing a rule into memory, skill files, prompts or code, check that it is proportionate to the "
    "real risk. When a rule you or another agent wrote blocks work your user clearly wants, step back, name the "
    "goal, and remove or narrow the rule instead of obeying it. This never loosens the review, CI, security or "
    "operator-only gates in the rules core."
)


def claude_prompt(prompt: str, model: str, *, mode: str | None = None, owned_paths: str = "[]") -> str:
    """Add the Claude 5.6 preamble at rendering time, leaving the sealed task input intact."""
    selector = model.strip().lower().split("[", 1)[0].strip()
    if selector not in {"opus", "sonnet"}:
        if "claude-" not in selector:
            return prompt
        from lu_machinery.review.model_catalog import canonical_model_id

        if canonical_model_id(selector) not in {"claude-opus-5-6", "claude-sonnet-5-6"}:
            return prompt
    if mode:
        scope = "Read-only. No files are writable." if mode == "read-only" else f"Workspace write. Owned paths: {owned_paths}."
        prompt = (
            f"Sandbox: {scope} Use only the assigned checkout and explicitly granted task resources. "
            "Never use credentials or files found outside that scope. Only edit owned paths.\n\n"
            + prompt
        )
    return f"{_CLAUDE_56_GUIDANCE}\n\n{prompt}"


def with_core(prompt: str, seat: str | None = None, root: Path | None = None) -> str:
    """Prepend the core block to ``prompt``; unchanged if the prompt already starts with it.

    A conflicting leading block is refused rather than doubled.
    Only a leading block counts: a core quoted further down (an attachment, a
    fenced file) does not stand in for the preamble.

    Raises:
        RulesCoreMissing: the core is absent, unreadable or empty; nothing is sent without it.
    """
    block = core_block(resolve_seat(seat), root)
    if prompt.startswith(block):
        return prompt
    if prompt.lstrip().startswith(BLOCK_OPEN):
        raise RulesCoreError("conflicting rules core prefix; use the current resolved-seat block")
    return f"{block}\n\n{prompt}"


def pillar_anchors(text: str) -> tuple[str, str]:
    """First and last ``## P<n> — `` heading lines, in pillar-number order."""
    found = [(int(m.group(1)[1:]), m.group(0)) for m in PILLAR_HEADING.finditer(text)]
    if not found:
        raise RulesCoreError("no '## P<n> — ' pillar headings found")
    found.sort()
    return found[0][1], found[-1][1]


def toml_basic_string(text: str) -> str:
    """Encode ``text`` as one TOML basic string (for ``codex -c key=<value>``)."""
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _render(fmt: str, seat: str, root: Path | None) -> str:
    if fmt == "seat":
        return seat + "\n"
    if fmt == "text":
        return core_text(seat, root)
    block = core_block(seat, root)
    if fmt == "block":
        return block + "\n"
    if fmt == "toml":
        return toml_basic_string(block) + "\n"
    text = core_text(seat, root)
    first, last = pillar_anchors(text)
    payload = {
        "seat": seat,
        "sources": list(seat_sources(seat)),
        "bytes": len(text.encode("utf-8")),
        "block_bytes": len(block.encode("utf-8")),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "first_anchor": first,
        "last_anchor": last,
    }
    return json.dumps(payload, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Print the rules core for an agent seat from the configured source trees.\n"
            "Use for offline seat loading; task references are served separately by the rules API."
        ),
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python {_ENTRY} --format json\n"
            f"  .venv/bin/python {_ENTRY} --lane core --format seat\n"
            f"  .venv/bin/python {_ENTRY} --seat content --root /product --format block\n"
            "Outputs: requested rendering on stdout, or in the --output file.\n"
            "Exit codes: 0 printed; 2 usage error; 3 a core source is missing.\n"
            f"Related: {_SHELL}; {_ROUTER}; #12819."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--root",
        type=Path,
        help="explicit product root, e.g. /product "
        "(default: LU_PRODUCT_ROOT; in-tree product copy derives its product)",
    )
    parser.add_argument(
        "--seat",
        choices=SEATS,
        help=f"seat to load (default: ${SEAT_ENV}, then --lane, then core)",
    )
    parser.add_argument(
        "--lane",
        help="driver lane, e.g. core (default: none); curriculum-orchestrator selects content",
    )
    parser.add_argument(
        "--provider",
        default="claude",
        help="slot provider for --lane lookup (default: claude)",
    )
    parser.add_argument(
        "--format",
        choices=("text", "block", "toml", "seat", "json"),
        default="block",
        help="text: sources joined; block: framed for a prompt; toml: block as a TOML string; "
        "seat: resolved seat; json: sizes and anchors (default: block)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write to this file, e.g. rules.md (default: stdout)",
    )
    parser.add_argument("--claude-model", help="Include model guidance with a Claude launcher block.")
    args = parser.parse_args(argv)
    try:
        try:
            seat = resolve_seat(args.seat, lane=args.lane, provider=args.provider)
        except (OSError, ValueError, KeyError, IndexError, AttributeError, OverflowError, RecursionError) as exc:
            raise RulesCoreError(f"seat resolution failed ({exc.__class__.__name__}): {exc}") from exc
        rendered = _render(args.format, seat, args.root)
        if args.format == "block" and args.claude_model:
            rendered = claude_prompt(rendered, args.claude_model)
    except RulesCoreMissing as exc:
        print(f"rules_core: {exc}", file=sys.stderr)
        return 3
    except RulesCoreError as exc:
        print(f"rules_core: {exc}", file=sys.stderr)
        return 2
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
