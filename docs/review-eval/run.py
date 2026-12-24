"""Run the approved reviewer test and report it. Runs on the main server, from the primary checkout.

    .venv/bin/python docs/review-eval/run.py start --split test --out <absolute dir>
    .venv/bin/python docs/review-eval/run.py report --split test --out <absolute dir>

``start`` opens one detached tmux session per seat and returns. Each seat reviews its first case, then
stops unless that review succeeded and used at most twice its planned cost. The same command resumes.
``report`` prints, per seat, the counts, the real use and whether the rule in README.md proposes removal.
Both build on ``lu_machinery.bakeoff.review_eval``, which plans, dispatches, judges and scores.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from lu_machinery.bakeoff import review_eval as runner
from lu_machinery.common.task_store_paths import tasks_dir

SEATS = ("sol", "opus", "neon")
APPROVED = {  # SHA-256 of the files the CTO approved on 2026-12-24
    "protocol.yaml": "e712e1bfb76a4c9f738003e826b5e76a21871ae5ba0d96f03f46a2105c6c8c82",
    "known-answers.yaml": "c1d7f409c288ce3ec121eca8039c6e819f99c0108ca56b5139cd63214f01f1f2",
    "controls.yaml": "4515cdcbe2891b27602cdcf5b2edd0ced116ac3ced7a7fb97f57488a1ce2b9a8",
}
# List price per million tokens: fresh input, cached input, output. Neon's cached price is not in the model
# catalog, so its cached input counts as fresh and its figure is an upper limit.
PRICES = {"gpt": (2, 0.1, 10), "claude": (4, 0.2, 20), "gemini": (3, 3, 15)}


def use(label: str, seat: str, cases: set[str]) -> dict[str, Any]:
    """Real use of one seat's settled tasks on ``cases``, judgements included, from the usage rows."""
    path = tasks_dir().parent / "model-stats" / "rows.jsonl"
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else ():
        if f'"reval-{label}-{seat}-' in line:
            row = json.loads(line)
            if row["task_id"].rsplit("-", 2)[0].removeprefix(f"reval-{label}-{seat}-") in cases:
                rows[row["task_id"]] = row  # the last row of a task counts
    usd, unknown = 0.0, 0
    for row in rows.values():
        t, price = row["tokens"], PRICES.get(str(row["model"]).split("-")[0])
        if price is None or not row["usage_known"]:
            unknown += 1
        else:
            usd += (t["fresh_input"] * price[0] + t["cached_input"] * price[1] + t["output"] * price[2]) / 1e6
    return {"usd": round(usd, 2), "tasks": len(rows), "unknown": unknown}


def run_seat(args: argparse.Namespace) -> int:
    for name in [n for n in os.environ if n.startswith(("CLAUDE", "ANTHROPIC"))]:
        del os.environ[name]  # else the dispatcher refuses the Opus seat: claude_account_ambient_conflict
    evalset = runner.load_set(HERE)
    items = runner.plan(evalset, args.seat, args.split, args.label)
    estimate = runner.estimate(evalset, items)
    spent = use(args.label, args.seat, {i.entry["id"] for i in items})
    if spent["usd"] > estimate["usd_worst_case_with_retries"]:
        print(f"stop: {args.seat} already used ${spent['usd']}, more than its worst case")
        return 1
    out, first = args.out / f"{args.seat}-{args.split}", items[0].entry
    # The first case alone, in the same output directory and under the same label, so the full run reuses it.
    canary = out / "canary-set"
    canary.mkdir(parents=True, exist_ok=True)
    (canary / "known-answers.yaml").write_text(yaml.safe_dump({"cases": [first]}), encoding="utf-8")
    (canary / "controls.yaml").write_text("controls: []\n", encoding="utf-8")
    (canary / "protocol.yaml").write_bytes((HERE / "protocol.yaml").read_bytes())
    command = ["--seat", args.seat, "--split", args.split, "--run-label", args.label, "--out", str(out)]
    code = runner.main([*command, "--set-dir", str(canary)])
    rows = [r for r in runner._rows(out / "results.jsonl") if r["case_id"] == first["id"]] if code == 0 else []
    if not rows or rows[-1]["status"] != "done":
        print(f"stop: the first case of {args.seat} failed; journal.jsonl holds the reason")
        return 1
    limit = 2 * (evalset.protocol["seats"][args.seat]["usd_per_review"]
                 + runner.judge_seat(evalset.protocol, evalset.protocol["seats"][args.seat]["family"])["usd_per_judgement"])
    for _ in range(12):  # the usage row follows the settlement within seconds
        spent = use(args.label, args.seat, {first["id"]})
        if spent["tasks"]:
            break
        time.sleep(args.poll)
    print(f"first case of {args.seat}: {json.dumps(spent)}, limit ${limit:.2f}")
    if (not spent["tasks"] or spent["unknown"] or spent["usd"] > limit) and not args.accept_use:
        print("stop: use is above twice the plan or unknown; ask the CTO, then start again with --accept-use")
        return 1
    return runner.main([*command, "--set-dir", str(HERE)])


def start(args: argparse.Namespace) -> int:
    if (found := runner.load_set(HERE).digests) != APPROVED:
        print(f"refused: the files are not the approved ones: {found}")
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    code = 0
    for seat in args.seat or SEATS:
        log = args.out / f"{seat}-{args.split}.log"
        inner = [sys.executable, str(HERE / "run.py"), "seat", "--seat", seat, "--split", args.split,
                 "--out", str(args.out), "--label", args.label, *(["--accept-use"] if args.accept_use else [])]
        code |= subprocess.run(["tmux", "new-session", "-d", "-s", f"review-eval-{seat}-{args.split}", "-c", str(ROOT),
                                "bash", "-c", 'exec "$@" >>"$0" 2>&1', str(log), *inner], check=False).returncode
        print(f"{seat}: follow {log}")
    return code


def report(args: argparse.Namespace) -> int:
    evalset = runner.load_set(HERE)
    excluded = {tuple(pair.split(":", 1)) for pair in args.exclude}
    seats: dict[str, Any] = {}
    blamed: dict[str, dict[str, bool]] = {}
    for seat in SEATS:
        items = [i for split in args.split for i in runner.plan(evalset, seat, split, args.label)]
        paths = [args.out / f"{seat}-{split}" / "results.jsonl" for split in args.split]
        rows = {r["case_id"]: r for p in paths if p.exists() for r in runner._rows(p)}
        for case_id in rows:
            if (seat, case_id) in excluded:
                rows[case_id] = {"seat": seat, "case_id": case_id, "status": "failed"}
        done = {c: r for c, r in rows.items() if r["status"] == "done"}
        faulty = [i.entry["id"] for i in items if i.kind == "defect"]
        clean = [i.entry["id"] for i in items if i.kind == "control"]
        blamed[seat] = {c: any(f["priority"] in runner.BLOCKING for f in done[c]["findings"]) for c in clean if c in done}
        seats[seat] = {
            "faulty_caught": sum(bool(done.get(c, {}).get("matched")) for c in faulty), "faulty": len(faulty),
            "clean_blamed": sum(blamed[seat].values()), "clean": len(clean),
            "clean_rejected": sum(done[c]["correctness"] == "incorrect" for c in clean if c in done),
            **runner.score(evalset, items, list(rows.values()))[seat],
            "real_use": use(args.label, seat, {i.entry["id"] for i in items}),
        }
    complete = not any(s["reviews_missing"] for s in seats.values())
    for seat, own in seats.items():  # the rule in README.md, against each other seat separately
        remove, sure = [], []
        for name in SEATS:
            if name == seat:
                continue
            other = seats[name]
            gap = min(other["recall"] - own["recall"],
                      other["recall_other_family_sources"] - own["recall_other_family_sources"])
            both = blamed[seat].keys() & blamed[name].keys()
            more = sum(blamed[seat][c] - blamed[name][c] for c in both)
            counts = len(both) >= 0.9 * own["clean"]
            remove.append(gap >= 0.15 or (counts and more > own["clean"] / 10))
            sure.append("remove" if gap > 0.25 or (counts and more >= 3) else
                        "keep" if gap < 0.05 and counts and more <= 1 else "open")
            own[f"against_{name}"] = {"recall_gap": round(gap, 3), "more_clean_blamed": more, "clean_compared": len(both)}
        own["advice"] = ("remove" if any(remove) else "keep") if complete else "none: reviews are missing"
        own["clear_after_one_step"] = complete and ("remove" in sure or set(sure) == {"keep"})
    print(json.dumps(seats, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subs = parser.add_subparsers(dest="command", required=True)
    for name, text in (("start", "start or resume the run, detached"), ("seat", "one seat; called by start"),
                       ("report", "print the result per seat")):
        sub = subs.add_parser(name, help=text, description=text)
        sub.add_argument("--out", type=Path, required=True, help="absolute output directory, the same for every call")
        sub.add_argument("--label", default="r1", help="run label in the task ids (default: r1)")
        if name == "report":
            sub.add_argument("--split", action="append", choices=runner.SPLITS, required=True,
                             help="split to count (repeat for both)")
            sub.add_argument("--exclude", action="append", default=[], metavar="SEAT:CASE",
                             help="count this review as failed, e.g. sol:machinery-349 (repeatable)")
            continue
        sub.add_argument("--split", choices=runner.SPLITS, required=True, help="split to run: test first")
        sub.add_argument("--accept-use", action="store_true",
                         help="go on although the first case used too much or an unknown amount (CTO decision)")
        sub.add_argument("--poll", type=float, default=5, help="seconds between looks for the usage row (default: 5)")
        if name == "start":
            sub.add_argument("--seat", action="append", choices=SEATS, help="only this seat (default: all three)")
        else:
            sub.add_argument("--seat", choices=SEATS, required=True, help="the seat to run")
    args = parser.parse_args()
    if not args.out.is_absolute():
        parser.error("--out must be absolute")
    return {"start": start, "seat": run_seat, "report": report}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
