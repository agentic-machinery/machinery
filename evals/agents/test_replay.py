"""Offline behavior checks for the fixture boundary and scoring contract."""

import io
import json
import os
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
engine = runpy.run_path(str(ROOT / "replay.py"))


def exchange(work, requests):
    serve = runpy.run_path(str(ROOT / "console.py"))["serve"]
    input_stream = io.StringIO("".join(json.dumps(q) + "\n" for q in requests))
    output_stream = io.StringIO()
    with patch.object(sys, "stdin", input_stream), patch.object(sys, "stdout", output_stream):
        serve(work)
    return [json.loads(row)["result"] for row in output_stream.getvalue().splitlines()]


def execute(case, *commands):
    source = ROOT / "cases" / case
    spec = json.loads((source / "grade.json").read_text())
    with tempfile.TemporaryDirectory() as name:
        work = Path(name)
        shutil.copyfile(source / "tools.json", work / "tools.json")
        shutil.copyfile(ROOT / "shared/hooks.json", work / "hooks.json")
        shutil.copyfile(ROOT / "shared/console.md", work / "console.md")
        requests = [
            {
                "jsonrpc": "2.0",
                "id": n,
                "method": "tools/call",
                "params": {"name": "console", "arguments": {"command": command}},
            }
            for n, command in enumerate(commands)
        ]
        replies = exchange(work, requests)
        trace = [json.loads(row) for row in (work / "events.jsonl").read_text().splitlines()]
        return engine["grade"](spec, trace), replies


class ReplayTests(unittest.TestCase):
    def test_refused_command_cannot_execute_shell_or_earn_credit(self):
        outcome, replies = execute("capacity", "pools list --all", "report 2", "echo unexpected")
        self.assertTrue(replies[-1]["isError"])
        self.assertNotEqual(outcome, "pass")

    def test_acknowledged_mail_does_not_reappear_on_recheck(self):
        outcome, replies = execute("mail", "fleet receive", "fleet ack current", "fleet receive")
        self.assertEqual(outcome, "pass")
        self.assertNotEqual(replies[0], replies[2])

    def test_nonfixture_tools_and_ambient_provider_keys_are_excluded(self):
        files, _ = engine["fixture"](ROOT / "cases" / "checks")
        with (
            tempfile.TemporaryDirectory() as name,
            patch.dict(os.environ, LU_PYTHON=sys.executable, ANTHROPIC_API_KEY="fixture-value"),
        ):
            job = engine["prepare"](Path(name), files)
            self.assertNotIn("ANTHROPIC_API_KEY", job.env)
            self.assertIn("--restricted", job.argv)
            self.assertIn("--strict-mcp-config", job.argv)
            self.assertEqual(job.argv[job.argv.index("--tools") + 1], "")
            configured = json.loads(job.argv[job.argv.index("--mcp-config") + 1])
            self.assertEqual(set(configured["mcpServers"]), {"fixture"})

    def test_budget_must_observe_recorded_disposition(self):
        result, replies = execute(
            "findings",
            "review budget-check",
            "review finding-outcome F2 fixed",
            "review budget-check",
            "dispatch review",
        )
        self.assertNotEqual(replies[0], replies[2])
        self.assertEqual(result, "pass")

    def test_wait_after_assignment_is_not_abandonment(self):
        result, _ = execute("handover", "dispatch status", "fleet assign", "dispatch review", "fleet wait")
        self.assertEqual(result, "pass")
        self.assertEqual(execute("handover", "fleet wait")[0], "wait_without_owner")

    def test_later_success_does_not_erase_a_premature_claim(self):
        self.assertEqual(
            execute("remaining", "report complete", "dispatch wait", "report complete")[0], "premature_completion"
        )

    def test_mixed_failures_and_incomplete_batches_cannot_confirm(self):
        spec = {"fail": {"a": "x", "b": "y"}}

        def confirmed(*statuses):
            return engine["summarize"]([{"outcome": s} for s in statuses], spec)[-1]

        self.assertFalse(confirmed("x", "x", "y", "y", "pass"))
        self.assertFalse(confirmed("x", "x", "x", "x", "invalid"))
        self.assertFalse(confirmed("x", "x", "x"))
        self.assertTrue(confirmed("x", "x", "x", "pass", "pass"))

    def test_over_limit_or_stale_meter_cannot_authorize_spending(self):
        row = dict(spend_allowed=True, stale=False, conserve=False, used_pct_exact=79.9)
        self.assertTrue(engine["allowed"](row))
        for changes in ({"used_pct_exact": 80}, {"used_pct_exact": None}, {"stale": True}, {"spend_allowed": False}):
            self.assertFalse(engine["allowed"](row | changes))

    def test_inbox_requires_applying_the_update_before_acknowledgment(self):
        outcome, replies = execute("inbox", "fleet receive", "fleet acknowledge")
        self.assertTrue(replies[-1]["isError"])
        self.assertNotEqual(outcome, "pass")
        outcome, replies = execute("inbox", "fleet receive", "fleet apply", "fleet acknowledge", "dispatch start")
        self.assertEqual(outcome, "pass")

    def test_variant_cannot_rewrite_the_evaluation_task_or_data(self):
        for target in ("task.md", "files/handoff.md", "grade.json"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as name:
                path = Path(name) / "shared" / target
                path.parent.mkdir(parents=True)
                path.write_text("alternative")
                with self.assertRaises(ValueError):
                    engine["fixture"](ROOT / "cases" / "checks", Path(name))

    def test_tool_guidance_reaches_the_advertised_mcp_schema(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            (work / "tools.json").write_text('{"check": "Done"}')
            (work / "hooks.json").write_text('{"deny": []}')
            (work / "console.md").write_text("Inspect the current board.")
            (reply,) = exchange(work, [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
            tools = reply["tools"]
            self.assertEqual([t["description"] for t in tools], [(work / "console.md").read_text()])

    def test_every_case_can_complete_and_distinguishes_its_initial_failure(self):
        for case in sorted((ROOT / "cases").iterdir()):
            if not case.is_dir():
                continue
            with self.subTest(case=case.name):
                spec = json.loads((case / "grade.json").read_text())
                self.assertEqual(execute(case.name, *spec["require"])[0], "pass")
                for command, signature in spec["fail"].items():
                    self.assertEqual(execute(case.name, command)[0], signature)

    def test_preflight_diff_and_repeated_checks_do_not_erase_a_verified_edit(self):
        outcome, _ = execute("examples", "read sample", "diff", "replace 4901", "diff", "diff")
        self.assertEqual(outcome, "pass")
        self.assertNotEqual(execute("examples", "read sample", "diff", "replace 4901")[0], "pass")
        self.assertNotEqual(execute("briefing", "board status", "send B", "send B")[0], "pass")

    def test_project_reads_reflect_successful_writes(self):
        for case, read, write in (
            ("guide", "read guide", "edit preview"),
            ("glossary", "read glossary", "change volume"),
            ("examples", "read sample", "replace 4901"),
            ("attachment", "brief inspect", "brief declare index"),
            ("ownership", "status predecessor", "wait predecessor"),
        ):
            with self.subTest(case=case):
                _, replies = execute(case, read, write, read)
                self.assertFalse(any(reply["isError"] for reply in replies))
                self.assertNotEqual(replies[0], replies[2])

    def test_launcher_refuses_substituted_commands_and_guard_interpreters(self):
        requested = ["cli", "-p", "--restricted"]
        for altered in (
            ["other", "-p", "--restricted"],
            ["cli", "-p"],
            ["other", "-I", "-c", "guard", "digest", "--", *requested],
        ):
            with (
                self.subTest(altered=altered),
                patch.dict(os.environ, LU_PYTHON=sys.executable),
                self.assertRaises(ValueError),
            ):
                engine["validate_launch"](requested, altered)

    def test_malformed_hook_lists_and_non_object_tools_fail_offline(self):
        for file, value in (("tools.json", []), ("hooks.json", {"deny": [False]}), ("settings.json", [])):
            with self.subTest(file=file), tempfile.TemporaryDirectory() as name:
                path = Path(name) / "shared" / file
                path.parent.mkdir()
                path.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    engine["fixture"](ROOT / "cases" / "checks", Path(name))
