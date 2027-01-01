"""The author family sets that may fall back to the mixed-family review pair. Every reader imports this module.

An eligible whole-head reviewer outside all author families always takes precedence; these sets
take the pair only when no eligible outside reviewer exists and their commits can be partitioned.
A valid shared commit still requires a whole-head reviewer outside all its author families (#2088).
It stays free of imports so that importing it never changes a reader's import closure:
reviewer_resolver re-exports it, and integration_sweep reads it without loading the resolver.
"""

MIXED_REVIEW_SETS = frozenset({
    frozenset({"anthropic", "google"}),
    frozenset({"anthropic", "openai"}),
    frozenset({"anthropic", "google", "openai"}),
})
