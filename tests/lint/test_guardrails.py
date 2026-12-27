"""Structural guardrails checked on source, without importing the code under test."""

from lu_machinery.lint.guardrails import scan


def test_names_do_not_establish_that_an_entry_is_a_live_endpoint():
    example = """
def is_endpoint(entry):
    return stat.S_ISFIFO(entry.mode) or (entry.name and entry.name.startswith(prefixes))
"""
    assert list(scan(example)) == [(3, "scratch-retention")]
    assert not list(scan(example.replace(" or ", " and ")))
    assert not list(scan(example.replace("entry.name.startswith(prefixes)", "stat.S_ISSOCK(entry.mode)")))


def test_a_derived_marker_cannot_veto_an_explicit_root():
    example = """
MARK = "EXAMPLE_ROOT_DERIVED"
configured = env.get("EXAMPLE_ROOT")
if configured and configured != env.get(MARK):
    use(configured)
"""
    assert list(scan(example)) == [(4, "root-binding")]
    assert list(scan(example.replace("env.get(MARK)", 'env["EXAMPLE_ROOT_DERIVED"]'))) == [(4, "root-binding")]
    assert not list(scan(example.replace("EXAMPLE_ROOT_DERIVED", "OTHER_VALUE")))
    assert not list(scan(example.replace(" and configured != env.get(MARK)", "")))


def test_branch_or_language_hints_alone_must_not_trigger_review_independence():
    example = """
if args.branch and (typed or any((args.risk, args.review_mode, args.branch))):
    checks.check_branch_author_families(args)
"""
    assert list(scan(example)) == [(2, "branch-reading")]
    assert list(scan(example.replace(", args.branch", ", args.language_lane"))) == [(2, "branch-reading")]
    assert not list(scan(example.replace(", args.branch", "")))
    assert not list(scan(example.replace("check_branch_author_families", "describe_target")))


def test_release_holds_without_owner_identity_or_a_dead_owner_exit_stall_admission():
    example = """
record = {"schema": RELEASE_HOLD_SCHEMA, "pid": os.getpid(), "expires_at": end}
def refuse(record):
    if expired(record):
        return None
    return f"{RELEASE_HOLD_ACTIVE} blocked"
"""
    assert sorted(scan(example)) == [(2, "release-liveness"), (6, "release-liveness")]
    identified = example.replace('"pid":', '"owner_identity": identity, "pid":')
    assert list(scan(identified)) == [(6, "release-liveness")]
    assert not list(scan(identified.replace("expired(record)", "expired(record) or _release_hold_owner_dead(record)")))
    assert list(scan(identified.replace("expired(record)", "not _release_hold_owner_dead(record)"))) == [
        (6, "release-liveness")
    ]
