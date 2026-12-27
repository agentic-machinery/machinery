"""One private page and a weekly line from the Signals ledger. No polling, dispatch or GitHub writes."""

from __future__ import annotations

import argparse
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape

from lu_machinery.orchestration import task_record_store
from lu_machinery.signals import ledger
from lu_machinery.signals.types import CaseState
from lu_machinery.state_paths import batch_state_dir

SIGNAL = "green-checks"
ACTIONS = {
    "login": "Renew the login.",
    "money": "Decide whether to fund the repair.",
    "content": "Decide the content question.",
    "loss": "Decide whether to risk data loss.",
}


@dataclass(frozen=True)
class Diagnosis:
    cause: str = "unknown"
    need: str = "none"


def diagnosis(case: CaseState) -> Diagnosis:
    """Only a case-bound response from the assigned task can describe a cause or ask for help."""
    if not case.owner or case.owner == "cto" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", case.owner):
        return Diagnosis()
    try:
        record = task_record_store.locate_task_record(batch_state_dir() / "tasks", case.owner)
        if record:
            answer = task_record_store.read_regular_bytes(record.with_suffix(".result")).decode()
            matches = re.findall(rf"^CI report {re.escape(case.case_ref)} ([a-z][a-z0-9-]{{1,63}}) ([a-z]+)$",
                                 answer, re.MULTILINE)
            if len(matches) == 1 and matches[0][1] in {*ACTIONS, "none"}:
                return Diagnosis(*matches[0])
    except (OSError, ValueError, RuntimeError):
        pass
    return Diagnosis()


def weekly(cases: Iterable[CaseState], until: datetime, read: Callable[[CaseState], Diagnosis]) -> str:
    """Count overlapping incidents and add only repository time inside the half-open UTC week."""
    start = until - timedelta(weeks=1)  # not-a-parameter: one calendar week ending on Monday
    duration = timedelta()
    causes: Counter[str] = Counter()
    count = 0
    for case in cases:
        if not case.subject.startswith("main:"):
            continue
        left = max(start, case.first_observed_at)
        right = min(until, case.last_event_at) if case.status == "resolved" else until
        if left < right:
            duration += right - left
            count += 1
            cause = read(case).cause
            if cause != "unknown":
                causes[cause] += 1
    common = causes.most_common(1)[0][0] if causes else ("unknown" if count else "none")
    return (f"Week of {start.date()} UTC — main red {count} times, {int(duration.total_seconds())} "
            f"repository-seconds, most common confirmed cause {common}.")


def page(cases: Sequence[CaseState], now: datetime, read: Callable[[CaseState], Diagnosis] = diagnosis) -> str:
    """Render a standalone, script-free snapshot for private use. Never embed logs or task replies."""
    until = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    reports = {c.case_id: read(c) for c in cases}
    totals = Counter(d.cause for d in reports.values() if d.cause != "unknown")
    line = weekly(cases, until, lambda case: reports[case.case_id])
    out = ['<!doctype html><meta charset="utf-8"><title>Green checks</title>',
           '<style>body{font:1rem system-ui;max-width:76rem;margin:3rem auto}th,td{text-align:left;padding:.6rem}',
           'tr:nth-child(even){background:#edf4fa}</style>',
           f"<h1>Open check failures</h1><p>Snapshot {now.isoformat()}</p>",
           "<table><tr><th>Check<th>Since UTC<th>Assigned task<th>Last event<th>Decision<th>Case</tr>"]
    for case in sorted(cases, key=lambda c: c.subject):
        if case.status != "resolved":
            cells = (case.subject, case.first_observed_at.isoformat(), case.owner if case.owner and case.owner != "cto" else "waiting",
                     case.last_reason_code or case.last_event, ACTIONS.get(reports[case.case_id].need, "—"), case.case_ref)
            out.append("<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in cells) + "</tr>")
    out.extend(["</table>", f"<p>{escape(line)}</p>", "<h2>Guardrails</h2><ul>"])
    for cause, count in totals.most_common():
        if count >= 2:
            refs = ", ".join(c.case_ref for c in cases if reports[c.case_id].cause == cause)
            out.append(f"<li>{escape(cause)} ({count}) — {escape(refs)}</li>")
    return "\n".join([*out, "</ul>"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Example: python -m lu_machinery.ops.green_checks --weekly. "
        "Reads the local Signals ledger and repair reports. Writes HTML or one line to stdout. "
        "Exit 0 for a snapshot, 1 for unavailable evidence, 2 for usage. See docs/runbooks/ci-gate.md."))
    parser.add_argument("--weekly", action="store_true", help="print the last complete UTC week only")
    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    try:
        with ledger.connect_ledger() as conn:
            # A coverage receipt can follow resolution. It does not extend main downtime.
            rows = ledger.fetch_action_rows(conn, signal_id=SIGNAL)
            cases = list(ledger.reconstruct_cases_from_rows(
                [r for r in rows if r.get("reason_code") != "workflow_covered"]).values())
    except ledger.LedgerUnavailableError:
        parser.exit(1, "Cannot read the Signals ledger. Check status is unknown.\n")
    until = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    print(weekly(cases, until, diagnosis) if args.weekly else page(cases, now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
