"""Review contract preamble checks."""

from __future__ import annotations

from lu_machinery.ai_agent_bridge import _review_safety as safety


def test_review_contract_preamble_states_exact_accepted_tokens_without_own_verdict():
    from lu_machinery.review.verdict_parser import recognized_verdicts, unsupported_verdict_tokens

    prompt = safety.prepend_read_only_contract("Review this change.")
    assert "APPROVE, APPROVED, CHANGES_REQUESTED, REQUEST_CHANGES, BLOCKED" in prompt
    assert prompt.startswith(safety.READ_ONLY_REVIEW_CONTRACT)
    assert safety.prepend_read_only_contract(prompt) == prompt
    assert recognized_verdicts(prompt) == unsupported_verdict_tokens(prompt) == []
