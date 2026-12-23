"""The rules core that every bridge prompt starts with."""

from lu_machinery.lib import rules_core


def require_core_or_exit(who: str) -> None:
    """Exit naming the missing path unless the rules core is present.

    Every public ask entry calls this first, before a message is sent, an ask is
    registered or a background process is launched; ``with_core_or_exit`` stays at
    prompt build as defence in depth.
    """
    try:
        rules_core.require_core()
    except rules_core.RulesCoreMissing as exc:
        raise SystemExit(f"{who}: refused: {exc}; the rules core is required") from exc


def with_core_or_exit(prompt: str, who: str) -> str:
    """Lead with the rules core, or refuse a missing source or conflicting prefix."""
    try:
        return rules_core.with_core(prompt)
    except rules_core.RulesCoreMissing as exc:
        raise SystemExit(f"{who}: refused: {exc}; the rules core is required") from exc
    except rules_core.RulesCoreError as exc:
        raise SystemExit(f"{who}: refused: {exc}") from exc
