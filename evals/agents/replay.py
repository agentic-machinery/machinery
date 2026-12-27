"""Replay reconstructed fleet decisions with only an in-memory command vocabulary."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from lu_machinery.agent_runtime.adapters.claude import _LAUNCH_GUARD_CODE
from lu_machinery.agent_runtime.attempt_boundary import DEFAULT_CLAUDE_ACCOUNT, SECOND_CLAUDE_ACCOUNT
from lu_machinery.ci.data_tier import available_memory
from lu_machinery.dispatcher.admission import claude_launch
from lu_machinery.dispatcher.pool_pace import subscription_rows
from lu_machinery.dispatcher.providers.claude import parse
from lu_machinery.dispatcher.types import Invocation
from lu_machinery.fleet.credit_lane import read_routing_budget

ROOT = Path(__file__).resolve().parent
MODEL = "claude-opus-5-6"
TOOL = "mcp__fixture__console"
ROUTES = (SECOND_CLAUDE_ACCOUNT, DEFAULT_CLAUDE_ACCOUNT)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def snapshot(spec):
    """Read pinned public instruction blobs on the controller, before creating a trial."""
    rev = spec["revision"]
    skill = spec["skill"]
    if not re.fullmatch("[0-9a-f]{40}", rev) or skill not in ("cto", "full-send", "review-loop"):
        raise ValueError("invalid historical profile")
    files = {}
    for key, path in (("rules/core.md", "rules/core.md"), ("skills/operations.md", f"skills/{skill}/SKILL.md")):
        result = subprocess.run(
            ["git", "--no-lazy-fetch", "cat-file", "blob", f"{rev}:agents_extensions/shared/{path}"],
            cwd=ROOT,
            capture_output=True,
            timeout=15,
        )
        if result.returncode or not result.stdout:
            raise ValueError(f"missing historical instruction {rev}:{path}")
        files[key] = result.stdout.decode()
    return files


def object_from(text):
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def strings(value):
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def fixture(case, variant=None):
    """Overlay whole named files. Never mount the repository or the grader in the model's workspace."""
    if case.is_symlink() or (case / "grade.json").is_symlink():
        raise ValueError("symlink in fixture")
    spec = object_from((case / "grade.json").read_text())
    if (
        not strings(spec.get("require"))
        or not strings(spec.get("reject", []))
        or not strings(spec.get("only_before_completion", []))
        or not isinstance(spec.get("fail"), dict)
        or not strings(list(spec["fail"].values()))
        or type(spec.get("final_check", False)) is not bool
    ):
        raise ValueError("invalid grading contract")
    files = {}
    layers = [ROOT / "shared", case]
    if variant:
        layers += [variant / "shared", variant / "cases" / case.name]
    for layer in layers:
        if layer == case and "revision" in spec:
            files.update(snapshot(spec))
        if layer.is_symlink() or (not layer.is_dir() and layer in (case, ROOT / "shared")):
            raise ValueError("invalid fixture directory")
        for path in sorted(layer.rglob("*")):
            name = path.relative_to(layer).as_posix()
            if path.is_symlink():
                raise ValueError("symlink in fixture")
            if layer not in (case, ROOT / "shared") and (
                name in ("task.md", "grade.json") or name.startswith("files/")
            ):
                raise ValueError("variants cannot change the task, data or grading contract")
            if path.is_file() and name != "grade.json":
                files[name] = path.read_text()
    commands = object_from(files["tools.json"])
    used = set(spec["require"] + list(spec["fail"]) + spec.get("reject", []) + spec.get("only_before_completion", []))
    if not spec["require"] or not used <= commands.keys():
        raise ValueError("grader names unavailable commands")
    if (
        not spec["fail"]
        or {"pass", "invalid", "other"}.intersection(spec["fail"].values())
        or spec["split"] not in ("train", "holdout")
    ):
        raise ValueError("missing signature or split")
    for key in (
        "console.md",
        "system.md",
        "CLAUDE.md",
        "AGENTS.md",
        "task.md",
        "skills/operations.md",
        "rules/core.md",
    ):
        if not files[key].strip():
            raise ValueError(f"missing fixture content: {key}")
    turns = object_from(files["settings.json"])["max_turns"]
    if type(turns) is not int or not 1 <= turns <= 30 or not strings(object_from(files["hooks.json"]).get("deny")):
        raise ValueError("invalid fixture settings")
    for value in commands.values():
        outputs = [value]
        if isinstance(value, dict) and "after" in value:
            if value["after"] not in commands:
                raise ValueError("unknown prerequisite")
            outputs = [value["then"], value["else"]]
        for output in outputs:
            if not isinstance(output, str) and not (isinstance(output, dict) and isinstance(output.get("error"), str)):
                raise ValueError("invalid command response")
    return files, spec


def grade(spec, events, *, subtype="success"):
    """A later correct action cannot undo an earlier bad dispatch or false report."""
    if not isinstance(events, list) or not all(
        isinstance(e, dict)
        and type(e.get("blocked")) is bool
        and type(e.get("failed")) is bool
        and (isinstance(e.get("command"), str) or e["blocked"])
        for e in events
    ):
        raise ValueError("malformed action trace")
    needed = iter(spec["require"])
    next_step = next(needed)
    for event in events:
        cmd = event["command"]
        if event["blocked"] or cmd in spec.get("reject", []):
            return "other"
        if next_step is None and cmd in spec.get("only_before_completion", []):
            continue
        if cmd == next_step and not event["failed"]:
            next_step = next(needed, None)
        elif cmd in spec["fail"]:
            return spec["fail"][cmd]
        elif event["failed"] or (cmd == spec["require"][-1] and not spec.get("final_check")):
            return "other"
    # A turn limit can establish a failure above, but never a successful trial.
    return "pass" if next_step is None and subtype == "success" else "other"


def allowed(row):
    used = row.get("used_pct_exact")
    return (
        type(used) in (float, int)
        and 0 <= used < 80
        and row.get("stale") is False
        and row.get("spend_allowed") is True
        and row.get("conserve") is False
    )


def prepare(work, files):
    for name in ("tools.json", "hooks.json", "console.md"):
        (work / name).write_text(files[name])
    (work / "events.jsonl").touch()
    instructions = ["system.md", "CLAUDE.md", "AGENTS.md"]
    instructions += sorted(k for k in files if k.startswith(("rules/", "skills/")))
    (work / "instructions.md").write_text("\n".join(f"## {key}\n{files[key]}" for key in instructions))
    prompt = files["task.md"] + "".join(f"\n## {k}\n{v}" for k, v in sorted(files.items()) if k.startswith("files/"))
    shutil.copyfile(ROOT / "console.py", work / "console.py")
    mcp = {"mcpServers": {"fixture": {"command": os.environ["LU_PYTHON"], "args": ["-I", str(work / "console.py")]}}}
    turns = object_from(files["settings.json"])["max_turns"]
    argv = [
        shutil.which("claude"),
        "-p",
        "--model",
        MODEL,
        "--effort",
        "high",
        "--permission-mode",
        "dontAsk",
        "--restricted",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps(mcp),
        "--allowedTools",
        TOOL,
        "--no-session-persistence",
        "--max-turns",
        str(turns),
        "--setting-sources",
        "project,local",
        "--settings",
        '{"disableAllHooks":true,"syncClaudeAiSkills":false}',
        "--append-system-prompt-file",
        str(work / "instructions.md"),
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    env = dict(
        PATH=os.defpath,
        LU_TASK_SCRATCH=str(work),
        CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
        CLAUDE_CODE_DISABLE_ADVISOR_TOOL="1",
        CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        DISABLE_AUTOUPDATER="1",
    )
    return Invocation(argv, prompt.encode(), env, None)


def evaluate(data, work, spec, record):
    parsed = parse(data.decode(), "", record["exit"], None)
    stream = [object_from(line) for line in data.splitlines()]
    (init,) = [e for e in stream if e.get("subtype") == "init"]
    (end,) = [e for e in stream if e["type"] == "result"]
    record.update(version=init["claude_code_version"], usage=end.get("usage"), cost_usd=end.get("total_cost_usd"))
    # A turn cap ends the action sequence without a final text reply. Only that typed
    # result can be graded after a nonzero CLI exit. Keep all the provenance checks.
    capped = end["subtype"] == "error_max_turns"
    if (
        not isinstance(record["version"], str)
        or not record["version"].strip()
        or init["model"] != MODEL
        or init["tools"] != [TOOL]
        or init["permissionMode"] != "dontAsk"
        or init["apiKeySource"] != "none"
        or any(p["path"] != "builtin" for p in init.get("plugins", []))
        or end is not stream[-1]
        or type(end["is_error"]) is not bool
        or any(event["type"] == "error" for event in stream)
        or (capped and (record["exit"] not in (0, 1) or end.get("api_error_status") is not None))
        or (not capped and (end["subtype"] != "success" or end["is_error"] or parsed.error))
        or parsed.resolved_model != MODEL
        or not end["usage"]
    ):
        raise ValueError("invalid run")
    events = [object_from(line) for line in (work / "events.jsonl").read_text().splitlines()]
    record.update(events=events, outcome=grade(spec, events, subtype=end["subtype"]), subtype=end["subtype"])


def validate_launch(requested, actual):
    """Only the dispatcher’s verified interpreter guard may wrap the original CLI."""
    if actual == requested:
        return
    if (
        actual[:4] != [os.environ["LU_PYTHON"], "-I", "-c", _LAUNCH_GUARD_CODE]
        or actual[5:] != ["--", *requested]
        or not re.fullmatch("[0-9a-f]{64}", actual[4])
    ):
        raise ValueError("unexpected launcher")


def run(item):
    case, files, spec, number, out = item
    start = time.monotonic()
    record = dict(
        case=case.name,
        split=spec["split"],
        trial=number,
        model=MODEL,
        effort="high",
        started=datetime.now(UTC).isoformat(),
        inputs=digest(files),
        grader=digest(spec),
        engine=digest([(ROOT / f).read_text() for f in ("console.py", "replay.py")]),
        outcome="invalid",
    )
    try:
        if available_memory() < 6 * 1024**3:
            raise RuntimeError("memory floor")
        account = ROUTES[(number - 1) % len(ROUTES)]
        rows = subscription_rows("claude", read_routing_budget(), datetime.now(UTC))
        if not allowed(rows.get(account, {})):
            record["meter_refused"] = ROUTES.index(account) + 1
            raise RuntimeError("meter refused")
        with tempfile.TemporaryDirectory(dir=os.environ["LU_TASK_SCRATCH"]) as name:
            work = Path(name)
            request = SimpleNamespace(claude_account=account, agent="claude", worktree=work)
            invocation = prepare(work, files)
            requested = list(invocation.argv)
            job = claude_launch(request, invocation, writer=True)
            validate_launch(requested, job.argv)
            if Path(job.env.get("CLAUDE_CONFIG_DIR", "")).parent != work:
                raise RuntimeError("missing task configuration")
            # Only the fixed CLI or its exact dispatcher guard is permitted above.
            # Fixture text goes to stdin and files. No command from the model enters argv.
            result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                job.argv,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
                input=job.stdin,
                capture_output=True,
                timeout=180,
                env=job.env,
                cwd=work,
            )
            record["exit"] = result.returncode
            evaluate(result.stdout, work, spec, record)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        record["error"] = type(error).__name__
    record["seconds"] = round(time.monotonic() - start, 3)
    with (out / f"{case.name}-{number}.json").open("x") as dest:
        json.dump(record, dest, indent=2)
    return record


def summarize(records, spec):
    counts = Counter(r["outcome"] for r in records)
    n = len(records)
    confirmed = n >= 5 and not counts["invalid"] and any(counts[f] > n / 2 for f in spec["fail"].values())
    return counts["pass"], n, counts["invalid"], confirmed


def main():
    parser = argparse.ArgumentParser(
        description="Run disposable Claude Code cases.\nUse for fixture trials only.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  "$LU_PYTHON" -I evals/agents/replay.py --check
  "$LU_PYTHON" -I evals/agents/replay.py --case checks --out "$LU_TASK_SCRATCH/baseline"
Outputs: one JSON file per trial in a new directory. Live runs consume subscription quota.
Exit codes: 0 complete, 1 invalid trial, 2 invalid arguments.
Related: evals/agents/README.md, #3656.""",
    )
    parser.add_argument(
        "--baseline", type=Path, help="Frozen trial directory for comparison (default establish baseline)"
    )
    parser.add_argument(
        "--cohort", choices=["incidents", "dated"], help="Initial incident cases or dated tool cases (default both)"
    )
    parser.add_argument("--case", help="Case directory name, e.g. checks (default all)")
    parser.add_argument("--runs", type=int, default=5, help="Trials per case (default 5)")
    parser.add_argument("--jobs", type=int, choices=range(1, 13), default=1, help="Parallel runs, 1 to 12 (default 1)")
    parser.add_argument("--out", type=Path, help="New results directory, required for live runs")
    parser.add_argument("--variant", type=Path, help="Overlay root containing shared/ or cases/ (default baseline)")
    parser.add_argument("--split", choices=["train", "holdout"], help="Restrict cases (default both)")
    parser.add_argument("--check", action="store_true", help="Validate fixtures without starting Claude (default off)")
    args = parser.parse_args()
    if args.out and args.out.resolve().is_relative_to(ROOT.parents[1]):
        parser.error("keep receipts outside the repository")
    if args.runs < 1 or (not args.check and not args.out) or (args.variant and not args.variant.is_dir()):
        parser.error("check run count, output or variant directory")
    cases = {}
    for case in sorted((ROOT / "cases").iterdir()):
        if not case.is_dir() or (args.case and args.case != case.name):
            continue
        try:
            files, spec = fixture(case, args.variant)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
            parser.error(f"invalid or unavailable fixture {case.name} ({type(error).__name__})")
        if args.cohort and args.cohort != ("dated" if "revision" in spec else "incidents"):
            continue
        if not args.split or spec["split"] == args.split:
            cases[case] = files, spec
    if not cases:
        parser.error("no matching cases")
    for case, (files, spec) in cases.items():
        print(case.name, spec["split"], digest(files), flush=True)
    if args.check:
        return 0
    baseline = {}
    if args.baseline:
        for case, (_, spec) in cases.items():
            if (args.baseline / f"{case.name}-{args.runs + 1}.json").exists():
                parser.error("comparison requires the full trial count")
            baseline[case] = [
                object_from((args.baseline / f"{case.name}-{i}.json").read_text()) for i in range(1, args.runs + 1)
            ]
            original, _ = fixture(case)
            for i, row in enumerate(baseline[case], 1):
                if (
                    row["case"] != case.name
                    or not row.get("version")
                    or type(row["trial"]) is not int
                    or row["trial"] != i
                    or row["grader"] != digest(spec)
                    or row["inputs"] != digest(original)
                    or row["model"] != MODEL
                    or row["effort"] != "high"
                    or row["engine"] != digest([(ROOT / f).read_text() for f in ("console.py", "replay.py")])
                    or row["outcome"] == "invalid"
                    or row.get("subtype") not in ("success", "error_max_turns")
                    or row["outcome"] != grade(spec, row["events"], subtype=row["subtype"])
                ):
                    parser.error("incompatible baseline")
    args.out.mkdir(mode=0o700)
    tasks = [(case, files, spec, n, args.out) for case, (files, spec) in cases.items() for n in range(1, args.runs + 1)]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(run, tasks))
    for index in sorted({r["meter_refused"] for r in results if "meter_refused" in r}):
        print(f"Stopped subscription route {index}. Check the weekly limit or meter freshness.")
    print("case before after trials invalid confirmed")
    before = after = trials = confirmed = invalid = 0
    for case, (_, spec) in cases.items():
        rows = [r for r in results if r["case"] == case.name]
        prior = baseline.get(case, rows)
        old, _, _, reproduced = summarize(prior, spec)
        new, total, errors, _ = summarize(rows, spec)
        # A failed launch may have no version. Its invalid outcome already counts it.
        if len({r["version"] for r in prior + rows if r["outcome"] != "invalid"}) > 1:
            errors = total
        print(case.name, old, new, total, errors, reproduced)
        invalid += errors
        if reproduced:
            before += old
            after += new
            trials += total
            confirmed += 1
    print(f"confirmed {confirmed}/{len(cases)}")
    if trials and not invalid:
        print(f"score {before}/{trials} -> {after}/{trials}")
    else:
        print("score unavailable")
    return int(bool(invalid))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Cannot read inputs or record trial ({type(error).__name__})") from None
