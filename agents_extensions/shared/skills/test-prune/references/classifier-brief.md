# Classifier brief (Haiku swarm)

Dispatch one read-only `claude-haiku-5-5` task per batch of about 25 test files, at most 8 at
once, with this brief (fill the braces) and the schema below (`--output-schema`). Never put
security-area or keep-list files in a batch. The output is a proposal list for the frontier
check, never a deletion.

```bash
"$PY" -m lu_machinery.dispatch dispatch --agent claude --model claude-haiku-5-5 --effort high \
  --mode read-only --research-task-family mechanical_classification --research-role classification \
  --owned-path <each test file in the batch> --verify-command '<schema check>' \
  --repo <repo> --task-id <run>-cls-<nn> --prompt-file brief-<nn>.md \
  --output-schema schema.json --task-card '#<card>' --hard-timeout 2700
```

A refusal by host admission (exit 3) is retryable: wait for a running batch to settle.

Feed the measured candidates straight to the frontier check: most tests cite an issue number, so the swarm alone proposes little.

## Brief

# Read-only classification brief: test-prune batch {BATCH} (card {CARD})

Role: read-only classifier. Repository: {REPO} at origin/main {BASE SHA}. Write nothing, run no tests,
open nothing on GitHub, send no messages. Your only output is the final JSON object (schema bound).

## Task
Read every test function (and parametrization) in the {COUNT} files listed below. Propose a test for
deletion or merging ONLY when it clearly belongs to one of these categories. When unsure, leave it out:
everything you do not list is kept. A stronger reviewer and CI measurements (coverage, mutation testing,
failure history) check every proposal; your proposal never deletes anything by itself.

{CATEGORIES: paste the Categories and Protected sections of categories.md without the `subsumed-by-coverage` row, which only CI coverage can show; use the other slugs exactly}

Never propose a protected test, or anything that touches OpenRouter, OpenCode, Gemma, DeepSeek or open-model-data.

## Output rules
- test: the pytest node id, e.g. tests/x/test_y.py::TestZ::test_name (for one parametrization case add
  its id in brackets when you can tell it).
- reason: one line naming the concrete evidence in the code (e.g. "asserts SKILL.md contains the phrase
  'Step 0'"), never a general opinion.
- protected_hint: "" when none; otherwise what you saw (you should then normally not propose it).
- merge_into: required for action merge, else "".
- files_read and tests_seen: your honest counts.
Prefer precision over recall: a wrong proposal costs reviewer time; a missed one is found next week.

## Files ({COUNT})
{FILES}

## Schema

```json
{"type": "object", "additionalProperties": false, "required": ["batch", "files_read", "tests_seen", "proposals"], "properties": {"batch": {"type": "string"}, "files_read": {"type": "integer"}, "tests_seen": {"type": "integer"}, "proposals": {"type": "array", "items": {"type": "object", "additionalProperties": false, "required": ["test", "category", "action", "reason", "protected_hint"], "properties": {"test": {"type": "string"}, "category": {"type": "string", "enum": ["config-echo", "lint-duplicate", "prose-pinning", "mock-tautology", "library-behaviour", "structure-pinning", "duplicate-parametrization", "dead-code", "slow-duplicate-integration", "timing-flaky"]}, "action": {"type": "string", "enum": ["delete", "merge"]}, "merge_into": {"type": "string"}, "reason": {"type": "string"}, "protected_hint": {"type": "string"}}}}}}
```
