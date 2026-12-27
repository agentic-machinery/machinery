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
