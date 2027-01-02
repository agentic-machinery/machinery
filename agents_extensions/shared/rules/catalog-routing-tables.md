# Catalog routing tables

Generated from `lu_machinery/config/model_catalog.yaml`; do not edit the tables.
Regenerate with the task-prescribed interpreter:

```bash
.venv/bin/python -m agents_extensions.shared.skills.drive-epic.scripts.render_catalog_tables --write
```

These are candidate identities and order, not permission or health evidence.
The reviewer resolver still applies author-family, subject-seat, risk, runtime
attestation, capability, data-egress and live-health gates before selection.
Excluded candidates can appear in a ladder; membership never grants admission.

## Driver seats

| seat | model_id | effort | escalate_model_id | escalate_effort |
| --- | --- | --- | --- | --- |
| agy | gemini-4-hydrogen | medium | gemini-4-hydrogen | medium |
| claude | claude-opus-5-6 | high | gpt-6.2-sol | high |
| codex | gpt-6.2-sol | high | gpt-6.2-sol | high |

## Review ladders

Rank follows the catalog; entries at the same rank are peers.

| risk | rank | candidate | model_id |
| --- | --- | --- | --- |
| critical | 1 | gemini-4-neon-high | gemini-4-neon |
| critical | 1 | gemini-4-neon-high-b | gemini-4-neon |
| critical | 2 | xai-grok5-native | xai-grok5 |
| critical | 3 | openai_astra_reviewer_b | gpt-6.3-astra |
| critical | 3 | openai_astra_reviewer | gpt-6.3-astra |
| critical | 4 | claude-opus-5-6 | claude-opus-5-6 |
| high | 1 | gemini-4-neon-high | gemini-4-neon |
| high | 1 | gemini-4-neon-high-b | gemini-4-neon |
| high | 2 | xai-grok5-native | xai-grok5 |
| high | 3 | openai_astra_reviewer_b | gpt-6.3-astra |
| high | 3 | openai_astra_reviewer | gpt-6.3-astra |
| high | 4 | claude-opus-5-6 | claude-opus-5-6 |
| medium | 1 | gemini-4-neon-high | gemini-4-neon |
| medium | 1 | gemini-4-neon-high-b | gemini-4-neon |
| medium | 2 | xai-grok5-native | xai-grok5 |
| medium | 3 | openai_astra_reviewer_b | gpt-6.3-astra |
| medium | 3 | openai_astra_reviewer | gpt-6.3-astra |
| medium | 4 | claude-opus-5-6 | claude-opus-5-6 |
| low | 1 | gemini-4-neon-high | gemini-4-neon |
| low | 1 | gemini-4-neon-high-b | gemini-4-neon |
| low | 2 | xai-grok5-native | xai-grok5 |
| low | 3 | openai_astra_reviewer_b | gpt-6.3-astra |
| low | 3 | openai_astra_reviewer | gpt-6.3-astra |
| low | 4 | claude-opus-5-6 | claude-opus-5-6 |
