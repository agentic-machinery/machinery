"""The author family sets that take the mixed-family review pair. Every reader imports this module.

These sets take the pair when their commits can be partitioned. A valid shared commit
requires a whole-head reviewer outside all its author families (#2088).
It stays free of imports so that importing it never changes a reader's import closure:
reviewer_resolver re-exports it, and integration_sweep reads it without loading the resolver.
"""

MIXED_REVIEW_SETS = frozenset({frozenset({"anthropic", "openai"}), frozenset({"anthropic", "google", "openai"})})
