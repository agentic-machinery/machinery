"""Exercise the CLI against two actual Git trees in a separate repository."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.docs import policy

CONFIG = "docs/knowledge/docs-as-code.yaml"
REGISTER = "docs/decisions/decisions.yaml"
FLOW = "plans/workflow/guide.json"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        text=True, timeout=30,
    ).strip()


def write(root, path, value):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def commit(root, message="change"):
    git(root, "add", ".")
    git(root, "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD")


def check(root, capsys, status=1):
    rc = policy.main(["--repo", str(root), "--base", "base", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == status, data
    assert bool(data["errors"]) == bool(status)
    return data


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    write(tmp_path, CONFIG, {"version": 1, "mappings": {"app.py": ["manual.md"]},
                             "tables": {}, "exclusions": ["vendor/"]})
    write(tmp_path, REGISTER, {"decisions": [
        {"id": "dec-1", "authority": "owner", "title": "Check the page", "date": "2000-01-01",
         "review_by": "2001-01-01", "link": "#1", "status": "active", "applies_to": ["app.py"]},
        {"id": "dec-2", "title": "Keep the review", "status": "active", "date": "2000-01-01", "expires": "2099-01-01"},
    ]})
    write(tmp_path, FLOW, {
        "schema": "page-workflow.v1", "kind": "guide", "title": "Guides", "url_template": "/{slug}/",
        "pages": {"discovery": ["guide/{slug}.md"]},
        "steps": [
            {"id": "write", "title": "Write", "proof": {"kind": "file", "path": "guide/{slug}.md"}},
            {"id": "review", "title": "Review", "needs": ["write"], "required_for_publish": True,
             "proof": {"kind": "json_field", "path": "reports/{slug}.json", "field": "ok", "equals": True}},
        ],
    })
    write(tmp_path, "app.py", "print('first')")
    write(tmp_path, "manual.md", "Run the command.")
    commit(tmp_path)
    git(tmp_path, "tag", "base")
    return tmp_path


def test_settings_alone_admit_a_new_repository_without_a_register(tmp_path, capsys):
    git(tmp_path, "init", "-q")
    write(tmp_path, CONFIG, "version: 1\n")
    commit(tmp_path)
    git(tmp_path, "tag", "base")
    check(tmp_path, capsys, 0)


def test_overdue_owner_decision_warns_but_still_blocks_retirement(repo, capsys):
    assert any("dec-1" in w for w in check(repo, capsys, 0)["warnings"])
    data = yaml.safe_load((repo / REGISTER).read_text())
    data["decisions"][0]["status"] = "expired"
    write(repo, REGISTER, data)
    commit(repo)
    assert "dec-1" in str(check(repo, capsys)["errors"])


@pytest.mark.parametrize("path", [CONFIG, REGISTER, FLOW])
def test_deleting_a_control_file_cannot_hide_behind_worktree_restoration(repo, capsys, path):
    original = (repo / path).read_bytes()
    (repo / path).unlink()
    commit(repo)
    (repo / path).write_bytes(original)
    assert path in str(check(repo, capsys)["errors"])


@pytest.mark.parametrize("patch", [
    {"required_for_publish": False}, {"needs": []}, {"required_since": "2099-01-01"},
    {"proof": {"kind": "file", "path": "guide/{slug}.md"}},
    {"proof": {"kind": "json_field", "path": "reports/{slug}.json", "field": "ok", "equals": 1}},
])
def test_weakened_proof_phase_or_prerequisite_is_not_the_original_step(repo, capsys, patch):
    data = json.loads((repo / FLOW).read_text())
    data["steps"][1].update(patch)
    write(repo, FLOW, data)
    commit(repo)
    assert "step:guide:review" in str(check(repo, capsys)["errors"])


def test_settings_cannot_erase_the_mapping_or_exclusion_being_checked(repo, capsys):
    write(repo, CONFIG, "version: 1\n")
    commit(repo)
    errors = check(repo, capsys)["errors"]
    assert any("app.py" in e and "manual.md" in e for e in errors)
    assert any("vendor/" in e for e in errors)


@pytest.mark.parametrize("fault", ["duplicate", "expiry", "missing_review", "weaker_rule", "legacy_removed"])
def test_invalid_or_weakened_register_cannot_replace_an_active_rule(repo, capsys, fault):
    data = json.loads((repo / REGISTER).read_text())
    rows = data["decisions"]
    if fault == "duplicate":
        rows.append(rows[0])
    elif fault == "expiry":
        rows[0]["expires"] = "2001-01-01"
    elif fault == "missing_review":
        del rows[0]["review_by"]
    elif fault == "weaker_rule":
        rows[0]["title"] = "Review optional"
    else:
        rows.pop()
    write(repo, REGISTER, data)
    commit(repo)
    assert REGISTER in str(check(repo, capsys)["errors"])


def test_only_new_linked_replacement_covers_exact_named_changes(repo, capsys):
    data = json.loads((repo / REGISTER).read_text())
    rows = data["decisions"]
    rows[0].update(status="superseded", superseded_by="dec-3")
    rows.append({"id": "dec-3", "title": "A new review", "link": "#3", "status": "active",
                 "date": "2002-01-01", "review_by": "2099-01-01", "replaces": ["decision:dec-1"]})
    write(repo, REGISTER, data)
    flow = json.loads((repo / FLOW).read_text())
    flow["steps"].pop()
    write(repo, FLOW, flow)
    commit(repo)
    assert "step:guide:review" in str(check(repo, capsys)["errors"])
    rows[-1]["replaces"].append("step:guide:review")
    write(repo, REGISTER, data)
    commit(repo)
    check(repo, capsys, 0)


def test_symlink_cannot_substitute_an_external_settings_file(repo, capsys):
    (repo / CONFIG).unlink()
    (repo / CONFIG).symlink_to("../../manual.md")
    commit(repo)
    assert CONFIG in str(check(repo, capsys)["errors"])


def test_invalid_workflow_is_not_an_empty_workflow_set(repo, capsys):
    write(repo, FLOW, {"schema": "unknown"})
    commit(repo)
    assert FLOW in str(check(repo, capsys)["errors"])


def test_new_exclusion_cannot_hide_exact_mapping(repo, capsys):
    data = json.loads((repo / CONFIG).read_text())
    data["exclusions"].append("app.py")
    write(repo, CONFIG, data)
    commit(repo)
    assert "exclusion:app.py" in str(check(repo, capsys)["errors"])


def test_required_step_cannot_move_behind_its_consumer(repo, capsys):
    data = json.loads((repo / FLOW).read_text())
    data["steps"].reverse()
    write(repo, FLOW, data)
    commit(repo)
    assert FLOW in str(check(repo, capsys)["errors"])


def test_invalid_prerequisite_cannot_emit_a_second_diagnostic_line(repo, capsys):
    data = json.loads((repo / FLOW).read_text())
    data["steps"][1]["needs"] = ["missing\n::warning::second"]
    write(repo, FLOW, data)
    commit(repo)
    assert policy.main(["--repo", str(repo), "--base", "base"]) == 1
    assert len(capsys.readouterr().out.splitlines()) == 1


def configure(repo, **fields):
    config = json.loads((repo / CONFIG).read_text())
    write(repo, CONFIG, config | fields)


def baseline(repo):
    commit(repo)
    git(repo, "tag", "prepared")


def prepared_check(repo, capsys, status=1):
    rc = policy.main(["--repo", str(repo), "--base", "prepared", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == status, data
    return data


@pytest.mark.parametrize("doc", [
    "Run the command.",
    "last_verified: 2026-01-02\nRun the command.",
    "---\nlast_verified: 2026-01-02\nowner: new-owner\n---\nRun the command.",
])
def test_changed_exact_match_needs_more_than_a_new_date(repo, capsys, doc):
    """Defect class: unchanged body, inline date, or YAML header-only edit falsely passes exact-mapping gate."""
    write(repo, "manual.md", doc)
    write(repo, "app.py", "print('second')")
    commit(repo)
    assert "manual.md" in str(check(repo, capsys)["errors"])


def test_real_document_change_satisfies_exact_mapping(repo, capsys):
    write(repo, "manual.md", "Run the command with --verbose.")
    write(repo, "app.py", "print('verbose')")
    commit(repo)
    assert not check(repo, capsys, 0)["errors"]


@pytest.mark.parametrize(("trailer", "status"), [
    ("Doc-Impact: none (internal variable rename)", 0),
    ("Doc-Impact: none (   )", 1),
    ("Doc-Impact: none (first\nsecond)", 1),
])
def test_only_single_line_reason_reaches_reviewer(repo, capsys, trailer, status):
    write(repo, "app.py", "print( 'first' )")
    commit(repo, f"refactor\n\n{trailer}")
    result = check(repo, capsys, status)
    assert ("internal variable rename" in str(result["warnings"])) == (status == 0)


def test_directory_match_warns_and_lookup_reports_distinct_decision(repo, capsys):
    from lu_machinery.docs import find

    write(repo, "lib/core.py", "pass")
    configure(repo, mappings={"app.py": ["manual.md"], "lib/": ["manual.md"]})
    commit(repo)
    assert "lib/core.py" in str(check(repo, capsys, 0)["warnings"])
    for path, match in (("app.py", "exact"), ("lib/core.py", "directory")):
        assert find.main(["--repo", str(repo), "--file", path, "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["documents"] == [{"path": "manual.md", "match": match}]
        assert [row["id"] for row in data["decisions"]] == (["dec-1"] if match == "exact" else [])


@pytest.mark.parametrize("target", ["app.py", "manual.md"])
def test_removed_described_path_or_document_is_not_waivable(repo, capsys, target):
    (repo / target).unlink()
    commit(repo, "cleanup\n\nDoc-Impact: none (unused)")
    assert target in str(check(repo, capsys)["errors"])


def test_mapping_follows_a_split_in_the_same_change(repo, capsys):
    (repo / "app.py").unlink()
    for path in ("read.py", "write.py"):
        write(repo, path, "pass")
    configure(repo, mappings={"read.py": ["manual.md"], "write.py": ["manual.md"]})
    write(repo, "manual.md", "Run read.py then write.py.")
    commit(repo)
    check(repo, capsys, 0)


def test_new_undocumented_package_is_not_hidden_by_balanced_count_or_waiver(repo, capsys):
    configure(repo, code_roots=["src/"])
    write(repo, "src/old/file.py", "pass")
    baseline(repo)
    (repo / "src/old/file.py").unlink()
    write(repo, "src/new/file.py", "pass")
    commit(repo, "change\n\nDoc-Impact: none (refactor)")
    result = prepared_check(repo, capsys)
    assert result["undocumented"] == {"base": 1, "head": 1}
    assert "src/new/" in str(result["errors"])


def test_legacy_warning_cannot_hide_a_new_part_or_an_exact_tie(repo, capsys):
    """Only existing coverage gaps may warn, even when a single PR mixes all three cases."""
    configure(repo, code_roots=["src/"])
    write(repo, "src/old/file.py", "pass")
    write(repo, "src/gone.py", "pass")
    baseline(repo)
    write(repo, "src/old/file.py", "run()")
    (repo / "src/gone.py").unlink()
    commit(repo)
    args = ["--repo", str(repo), "--base", "prepared", "--warn-legacy", "--json"]
    assert policy.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert all(any(path in w for w in result["warnings"]) for path in ("src/old/", "src/gone.py"))
    assert result["undocumented"] == {"base": 2, "head": 1}

    write(repo, "src/new/file.py", "run()")
    write(repo, "app.py", "run()")
    commit(repo)
    assert policy.main(args) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any("src/new/" in e for e in errors)
    assert any("manual.md" in e for e in errors)
    assert not any("src/old/" in e or "src/gone.py" in e for e in errors)


def test_only_touched_legacy_package_needs_a_document(repo, capsys):
    configure(repo, code_roots=["src/"])
    for package in ("old", "other"):
        write(repo, f"src/{package}/file.py", "pass")
    baseline(repo)
    write(repo, "src/old/file.py", "print(1)")
    commit(repo)
    errors = str(prepared_check(repo, capsys)["errors"])
    assert "src/old/" in errors and "src/other/" not in errors
    configure(repo, mappings={"app.py": ["manual.md"], "src/old/": ["old.md"]})
    write(repo, "old.md", "Print a number.")
    commit(repo)
    assert prepared_check(repo, capsys, 0)["undocumented"] == {"base": 2, "head": 1}


def test_generated_table_separates_post_publication_and_rejects_drift(repo, capsys):
    """Defect class: generated workflow-steps table misses canonical markers, drops post-publication phase, or misses drift."""
    flow = json.loads((repo / FLOW).read_text())
    flow["steps"].append({"id": "live", "title": "Check the live page", "required_for_publish": False,
                          "needs": ["review"], "proof": {"kind": "file", "path": "evidence/{slug}.json"}})
    write(repo, FLOW, flow)
    configure(repo, tables={"guide": ["manual.md"]})
    baseline(repo)
    assert policy.main(["--repo", str(repo), "--table", "guide"]) == 0
    table = capsys.readouterr().out
    assert f'<!-- BEGIN GENERATED: workflow-steps src="{FLOW}" -->' in table
    assert "<!-- END GENERATED: workflow-steps -->" in table
    assert "After publication" in next(line for line in table.splitlines() if "Check the live page" in line)
    write(repo, "manual.md", table)
    commit(repo)
    prepared_check(repo, capsys, 0)
    write(repo, "manual.md", table.replace("json_field", "file"))
    commit(repo)
    assert "manual.md" in str(prepared_check(repo, capsys)["errors"])


def test_workflow_table_write_updates_multiple_blocks_and_refuses_prepublish_proof_reuse(repo, capsys):
    """Defect class: --write corrupts sibling tables, accepts an orphan END marker, or permits pre-publish proof reuse."""
    second_flow = "plans/workflow/bio.json"
    write(repo, second_flow, {
        "schema": "page-workflow.v1", "kind": "bio", "title": "Biographies", "url_template": "/bio/{slug}/",
        "pages": {"discovery": ["bio/{slug}.md"]},
        "steps": [
            {"id": "draft", "title": "Draft", "proof": {"kind": "file", "path": "bio/{slug}.md"}},
            {"id": "live", "title": "Check live bio", "required_for_publish": False,
             "needs": ["draft"], "proof": {"kind": "file", "path": "evidence/bio-{slug}.json"}},
        ],
    })
    configure(repo, tables={"guide": ["manual.md"], "bio": ["manual.md"]})
    write(
        repo,
        "manual.md",
        "# Runbook\n\n"
        f'<!-- BEGIN GENERATED: workflow-steps src="{FLOW}" -->\nstale\n<!-- END GENERATED: workflow-steps -->\n\n'
        f'<!-- BEGIN GENERATED: workflow-steps src="{second_flow}" -->\nstale\n<!-- END GENERATED: workflow-steps -->\n',
    )
    baseline(repo)
    assert policy.main(["--repo", str(repo), "--table", "guide", "--write", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"kind": "guide", "updated": ["manual.md"], "unchanged": []}
    assert policy.main(["--repo", str(repo), "--table", "bio", "--write", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"kind": "bio", "updated": ["manual.md"], "unchanged": []}
    commit(repo)
    prepared_check(repo, capsys, 0)
    # Post-publication step reusing a pre-publication file proof (via path or paths) is refused.
    bad_flow = json.loads((repo / second_flow).read_text())
    bad_flow["workflow_file"] = second_flow
    bad_flow["steps"][1]["proof"]["path"] = "bio/{slug}.md"
    with pytest.raises(ValueError, match="post-publication"):
        policy.check_table(policy.table(bad_flow), "manual.md", bad_flow)
    bad_flow["steps"][0]["proof"] = {"kind": "file", "paths": ["bio/{slug}.md"]}
    bad_flow["steps"][1]["proof"] = {"kind": "file", "paths": ["bio/{slug}.md"]}
    with pytest.raises(ValueError, match="post-publication"):
        policy.check_table(policy.table(bad_flow), "manual.md", bad_flow)
    # Extra orphan END marker after a valid table is refused (F6).
    valid_text = (repo / "manual.md").read_text() + "\n| stale | row |\n<!-- END GENERATED: workflow-steps -->\n"
    with pytest.raises(ValueError, match="Regenerate"):
        policy.check_table(valid_text, "manual.md", json.loads((repo / second_flow).read_text()) | {"workflow_file": second_flow})


def test_workflow_table_write_reads_staged_workflow_and_preserves_crlf(repo, capsys):
    """Defect class (F4/F5): --write ignores staged workflow edits or disagrees with catalogue check on CRLF files."""
    from lu_machinery.docs import catalogue

    configure(repo, tables={"guide": ["manual.md"]})
    (repo / "manual.md").write_bytes(
        f'<!-- BEGIN GENERATED: workflow-steps src="{FLOW}" -->\r\nstale\r\n<!-- END GENERATED: workflow-steps -->\r\n'.encode()
    )
    commit(repo)
    assert policy.main(["--repo", str(repo), "--table", "guide", "--write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] == ["manual.md"]
    assert b"\r\n" in (repo / "manual.md").read_bytes()
    git(repo, "add", "manual.md")
    assert catalogue.workflow_table_errors(repo, catalogue.index_entries(repo)) == []
    # Stage a workflow title change without committing: --write must read from Git's index.
    flow = json.loads((repo / FLOW).read_text())
    flow["steps"][0]["title"] = "Write draft"
    write(repo, FLOW, flow)
    git(repo, "add", FLOW)
    assert catalogue.main(["workflow-tables", "--repo", str(repo), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["updated"] == ["manual.md"]
    assert policy.main(["--repo", str(repo), "--table", "guide", "--write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] == ["manual.md"]
    assert "Write draft" in (repo / "manual.md").read_text()
    git(repo, "add", "manual.md")
    assert catalogue.workflow_table_errors(repo, catalogue.index_entries(repo)) == []


def test_catalogue_workflow_table_errors_and_cli_write_detect_index_drift(repo, capsys):
    """Defect class: catalogue check misses stale workflow-steps tables in the Git index or workflow-tables --write fails."""
    from lu_machinery.docs import catalogue

    configure(repo, tables={"guide": ["manual.md"]})
    write(
        repo,
        "manual.md",
        f'<!-- BEGIN GENERATED: workflow-steps src="{FLOW}" -->\nstale\n<!-- END GENERATED: workflow-steps -->\n',
    )
    commit(repo)
    files = catalogue.index_entries(repo)
    assert any("manual.md" in err for err in catalogue.workflow_table_errors(repo, files))
    assert catalogue.main(["workflow-tables", "--repo", str(repo), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["updated"] == ["manual.md"]
    assert catalogue.main(["workflow-tables", "--repo", str(repo), "--write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] == ["manual.md"]
    commit(repo)
    assert catalogue.workflow_table_errors(repo, catalogue.index_entries(repo)) == []
    assert catalogue.main(["workflow-tables", "--repo", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] == ["manual.md"]


def test_outright_retirement_of_mapped_file_requires_decision_or_confirmed_doc_impact(repo, capsys):
    """Defect class (V4-F1): retiring a mapped file with no successor is blocked even with Doc-Impact: none, or allowed without one."""
    (repo / "app.py").unlink()
    configure(repo, mappings={})
    commit(repo)
    assert "mappings:app.py:manual.md" in str(check(repo, capsys)["errors"])
    git(repo, "reset", "--hard", "-q", "base")
    (repo / "app.py").unlink()
    configure(repo, mappings={})
    commit(repo, "retire app\n\nDoc-Impact: none (retired app.py with no successor)")
    result = check(repo, capsys, 0)
    assert "retired app.py with no successor" in str(result["warnings"])
    # Removing the mapping while app.py still exists remains refused even with Doc-Impact: none.
    git(repo, "reset", "--hard", "-q", "base")
    configure(repo, mappings={})
    commit(repo, "drop mapping\n\nDoc-Impact: none (do not want mapping)")
    assert "mappings:app.py:manual.md" in str(check(repo, capsys)["errors"])
    # Renaming app.py and dropping its mapping is refused even with Doc-Impact: none (F2).
    git(repo, "reset", "--hard", "-q", "base")
    (repo / "app.py").rename(repo / "app2.py")
    configure(repo, mappings={})
    commit(repo, "rename app\n\nDoc-Impact: none (renamed the module)")
    assert "mappings:app.py:manual.md" in str(check(repo, capsys)["errors"])


@pytest.mark.parametrize(("allow", "days", "status"), [(True, 7, 0), (True, 8, 1), (False, 1, 1)])
def test_urgent_deferral_requires_prior_eligibility_and_a_bounded_deadline(repo, capsys, allow, days, status):
    from datetime import UTC, datetime, timedelta

    if allow:
        configure(repo, deferrable=["app.py"])
    else:
        write(repo, "note", "ordinary")
    baseline(repo)
    due = (datetime.now(UTC).date() + timedelta(days=days)).isoformat()
    configure(repo, deferrals={"app.py": {"due": due, "owner": "docs", "reason": "urgent typo repair"}})
    write(repo, "app.py", "print('second')")
    commit(repo)
    data = prepared_check(repo, capsys, status)
    if status == 0:
        assert due in str(data["warnings"])


def test_standing_kind_cannot_use_technical_expiry(repo, capsys):
    data = json.loads((repo / REGISTER).read_text())
    data["decisions"].append({"id": "third", "kind": "standing", "title": "Check proof",
                              "status": "active", "date": "2000-01-01", "expires": "2020-01-01"})
    write(repo, REGISTER, data)
    commit(repo)
    assert "third" in str(check(repo, capsys)["errors"])


def test_distinct_standalone_parts_can_each_add_one_document(repo, capsys):
    configure(repo, code_roots=["src/"])
    baseline(repo)
    docs = {"app.py": ["manual.md"]}
    for name in ("open", "close"):
        write(repo, f"src/{name}.py", "pass")
        write(repo, f"{name}.md", f"How to {name} the file.")
        docs[f"src/{name}.py"] = [f"{name}.md"]
    configure(repo, mappings=docs)
    commit(repo)
    prepared_check(repo, capsys, 0)


def test_date_alone_cannot_document_a_previously_unmapped_part(repo, capsys):
    configure(repo, code_roots=["src/"])
    write(repo, "src/lib/foo.py", "pass")
    baseline(repo)
    configure(repo, mappings={"app.py": ["manual.md"], "src/lib/": ["lib.md"]})
    write(repo, "src/lib/foo.py", "print(1)")
    write(repo, "lib.md", "Last verified: 2026-01-02")
    commit(repo)
    assert "src/lib/" in str(prepared_check(repo, capsys)["errors"])


def test_deletion_or_directory_mapping_cannot_hide_a_touched_old_package(repo, capsys):
    configure(repo, code_roots=["src/"])
    write(repo, "src/old/a.py", "pass")
    write(repo, "src/old/b.py", "pass")
    baseline(repo)
    (repo / "src/old/a.py").unlink()
    commit(repo)
    assert "src/old/" in str(prepared_check(repo, capsys)["errors"])
    write(repo, "src/old/a.py", "pass")
    write(repo, "src/old/c.py", "pass")
    configure(repo, mappings={"app.py": ["manual.md"], "src/old/": ["manual.md"]})
    commit(repo)
    assert "src/old/" in str(prepared_check(repo, capsys)["errors"])


@pytest.mark.parametrize(("before", "after"), [
    # Round 1: formatted dates and timestamps
    ("Run it.", "Run it.\n\n**Last verified:** 1 January 2026"),
    ("Run it.", "Run it.\n\nVerified on January 1, 2026."),
    ("Run it.", "Run it.\n\n- Last updated: 2026-02-02"),
    ("Run it.", "Run it.\n\n**Date (UTC):** `2026-12-11T23:52:06Z`"),
    ("Run it on January 1, 2026.", "Run it on 2 February 2026."),
    # Round 2: quoted front-matter-like text, UTC, italics, ordinals, offsets
    ("Run it.", 'Run it.\n\nlast_verified: "2026-12-25"'),
    ("Run it.", "Run it.\n\nDate: 2026-12-25 (UTC)"),
    ("Run it.", "Run it.\n\n_Last verified: 25 December 2026_"),
    ("Run it.", "Run it.\n\nLast updated: 2026-01-01 12:00 UTC"),
    ("January 1st, 2026\n\nRun it.", "January 2nd, 2026\n\nRun it."),
    ("Run it.", "Run it.\n\n2026-03-14T01:23:45+02:00"),
    # Round 3: Markdown containers (code, table row, blockquote, HTML comment)
    ("Run it.", "Run it.\n\nDate: `2026-12-21` (UTC)."),
    ("Run it.", "Run it.\n\nLast updated: December 2026"),
    ("Run it.", "Run it.\n\n| date | 2026-07-19 |"),
    ("Run it.\n\n| field | value |\n|---|---|",
     "Run it.\n\n| field | value |\n|---|---|\n| date | 2026-07-19 |"),
    ("Run it.", "Run it.\n\n> Last verified: 2026-12-25"),
    ("Run it.", "Run it.\n\n<!-- last verified: 2026-12-25 -->"),
    ("Run it.", "Run it.\n\nLast checked: 2026-12-25"),
    # Round 4: reflow with inline date, abbreviated month, month without digits
    ("As of 1 May 2026 start with the run\ncommand and wait.",
     "As of 25 December 2026 start with\nthe run command and wait."),
    ("Run it.", "Run it.\n\nLast tested: 25 December"),
    ("Run it.", "Run it.\n\nPage last verified: Dec 25"),
    ("Run it.", "Run it.\n\nLast verified December"),
    ("Run it.", "Run it.\n\n25-Dec-26"),
    # Round 5: ordinals and wrapped verification lines
    ("As of 1st May 2026 run hourly.", "As of 2nd May 2026 run hourly."),
    ("This page was\nlast verified on 1 May.", "This page was last\nverified on 25 December."),
    ("This page was\nlast verified on 1 May.", "This page was last\nverified on 1 May."),
    # Round 6: multi-word labels, connectors, timestamps
    ("Run it.", "Run it.\n\nReview date: 2026-12-25"),
    ("Run it.", "Run it.\n\nNext review date: 2027-01-25"),
    ("Run it.", "Run it.\n\nLast updated date: 2026-12-25"),
    ("Last verified: 1 May 2026\n\nRun it.", "Last verified: 1st of June 2026\n\nRun it."),
    ("Last verified: 2026-05-01\n\nRun it.", "Last verified: 2026-12-25 at 10:00 UTC\n\nRun it."),
    # Adversarial moves, inline append, trailing-space header fence (F9)
    ("Run it.", "Run it.\nLast verified: 2026-12-25"),
    ("Run it.\n\nLast verified: 2026-12-01", "Last verified: 2026-12-01\n\nRun it."),
    ("First.\n\nSecond.\n\nLast verified: 2026-12-01", "First.\n\nLast verified: 2026-12-01\n\nSecond. 2026-12-25"),
    ("--- \nowner: a\n--- \nRun it.", "--- \nowner: b\n--- \nRun it."),
])
def test_every_date_edit_from_six_reviews_requires_doc_impact_line(before, after):
    """Defect class: date-only edit in any form or container counts as substantive without Doc-Impact."""
    assert not policy.has_substantive_block_change(policy.blocks(before), policy.blocks(after))


@pytest.mark.parametrize(("before", "after"), [
    ("Last verified: 2026-01-01\n\nRun it.",
     "Last verified: 2026-12-25\n\nRun it.\n\nStop the server before you upgrade."),
    ("Last verified: 2026-01-01\n\nRun it.\n\nUse --fast.",
     "Last verified: 2026-12-25\n\nRun it."),
    ("Listen on port 80.\n\nRun it.",
     "Listen on port 80.\n\nRestart workers after editing.\n\nRun it."),
    ("Listen on port 80.\n\nRun it.",
     "Before starting.\n\nListen on port 80.\n\nRun it."),
    ("Listen on port 80.\n\nRun it.",
     "Listen on port 80."),
])
def test_plain_addition_or_deletion_counts_alongside_dated_block_edit(before, after):
    """Defect class (R3-F1): adding or deleting a plain block next to a dated block is falsely rejected."""
    assert policy.has_substantive_block_change(policy.blocks(before), policy.blocks(after))


def test_date_only_edit_cli_refusal_names_doc_impact_line(repo, capsys):
    """Defect class: CLI exits 0 or omits the Doc-Impact instruction when a mapped doc gets only a date edit."""
    write(repo, "manual.md", "Run it.")
    baseline(repo)
    write(repo, "app.py", "print('second')")
    write(repo, "manual.md", "Run it.\n\n**Last verified:** 1 January 2026")
    commit(repo)
    errors = str(prepared_check(repo, capsys)["errors"])
    assert "manual.md" in errors
    assert "Doc-Impact: <what changed and why it is enough>" in errors


def test_directory_mapping_moves_with_renamed_code(repo, capsys):
    write(repo, "old/core.py", "pass")
    configure(repo, mappings={"old/": ["manual.md"]})
    baseline(repo)
    (repo / "old").rename(repo / "new")
    configure(repo, mappings={"new/": ["manual.md"]})
    write(repo, "manual.md", "Run new/core.py.")
    commit(repo)
    prepared_check(repo, capsys, 0)


def test_deferrals_cannot_cover_publication_or_clear_without_a_document(repo, capsys):
    configure(repo, deferrable=["app.py"], deferrals={"app.py": {"due": "2000-01-01", "owner": "ops", "reason": "urgent"}})
    baseline(repo)
    configure(repo, deferrals={})
    commit(repo)
    assert "app.py" in str(prepared_check(repo, capsys)["errors"])
    configure(repo, deferrable=[".github/workflows/release.yml"])
    commit(repo)
    assert ".github/workflows/release.yml" in str(prepared_check(repo, capsys)["errors"])


def test_markdown_wrapping_cannot_hide_a_contradiction():
    flow = {"kind": "guide", "workflow_file": FLOW, "steps": [
        {"id": "language_review", "title": "Language review", "required_for_publish": True,
         "needs": [], "proof": {"kind": "file", "path": "report.json"}}]}
    table = policy.table(flow)
    for text in ("## Out of scope\n### Reviews\nLanguage review", "Not part of the work:\n- Language review",
                 "The language review\nis **optional**.", "Skip the language review.", "Language review is not required."):
        with pytest.raises(ValueError, match=r"manual\.md"):
            policy.check_table(f"{table}\n\n{text}", "manual.md", flow)
    policy.check_table(f"{table}\n\nLanguage review is never optional.", "manual.md", flow)


def test_followup_commit_does_not_discard_a_valid_trailer(repo, capsys):
    write(repo, "app.py", "print( 'first' )")
    commit(repo, "refactor\n\nDoc-Impact: none (spacing only)")
    write(repo, "test.txt", "pass")
    commit(repo)
    assert "spacing only" in str(check(repo, capsys, 0)["warnings"])


def test_header_block_only_edit_and_whitespace_reflow_never_count(repo, capsys):
    """Defect class: YAML front-matter edit or paragraph whitespace reflow satisfies exact-mapping check."""
    write(repo, "manual.md", "---\nlast_verified: 2026-12-01\nowner: alpha\n---\nStart then\nstop.")
    baseline(repo)
    write(repo, "app.py", "print('second')")
    write(repo, "manual.md", "---\nlast_verified: 2026-12-25\nowner: beta\n---\nStart\nthen stop.")
    commit(repo, "bump\n\nDoc-Impact: updated front matter owner")
    assert "manual.md" in str(prepared_check(repo, capsys)["errors"])


def test_move_cannot_weaken_exact_mapping_to_directory(repo, capsys):
    (repo / "app.py").unlink()
    write(repo, "app/core.py", "print(2)")
    configure(repo, mappings={"app/": ["manual.md"]})
    commit(repo)
    assert "app.py" in str(check(repo, capsys)["errors"])


def test_moved_document_can_clear_deferral(repo, capsys):
    configure(repo, deferrable=["app.py"], deferrals={"app.py": {"due": "2000-01-01", "owner": "ops", "reason": "urgent"}})
    baseline(repo)
    (repo / "app.py").rename(repo / "core.py")
    configure(repo, mappings={"core.py": ["manual.md"]}, deferrals={}, deferrable=[])
    write(repo, "manual.md", "Run core.py instead.")
    commit(repo)
    prepared_check(repo, capsys, 0)


def test_nested_prose_contradiction_is_scoped_to_its_own_sentence():
    flow = {"kind": "guide", "workflow_file": FLOW, "steps": [
        {"id": "write", "title": "Write the page", "required_for_publish": True,
         "needs": [], "proof": {"kind": "file", "path": "report.json"}}]}
    table = policy.table(flow)
    for wrapper in ("<details>\n{}\n</details>", "```\n{}\n```"):
        with pytest.raises(ValueError, match=r"manual\.md"):
            policy.check_table(table + "\n\n" + wrapper.format("Write the page is optional."), "manual.md", flow)
    policy.check_table(table + "\n\nThe screenshot is optional.\nWrite the page first.", "manual.md", flow)


def test_optional_instruction_cannot_waive_the_preceding_required_step():
    """Defect class: optional sentence adjacent to required step escapes contradiction check."""
    flow = {"kind": "guide", "workflow_file": FLOW, "steps": [
        {"id": "build", "title": "Build the page", "required_for_publish": True,
         "needs": [], "proof": {"kind": "file", "path": "report.json"}}]}
    table = policy.table(flow)
    for text in ("Build the page. This step is optional.", "The following step is optional. Build the page."):
        with pytest.raises(ValueError, match=r"manual\.md"):
            policy.check_table(f"{table}\n\n{text}", "manual.md", flow)
    policy.check_table(f"{table}\n\n```sh\nexport CI=1 # the export is optional\nmake build\n```", "manual.md", flow)


def test_unmapped_file_move_can_settle_the_old_deferral(repo, capsys):
    """Defect class: moving a deferred unmapped file prevents clearing its deferral after documenting it."""
    write(repo, "src/p/a.py", "pass")
    configure(repo, code_roots=["src/"], deferrable=["src/p/a.py"],
              deferrals={"src/p/a.py": {"due": "2000-01-01", "owner": "ops", "reason": "urgent"}})
    baseline(repo)
    (repo / "src/p/a.py").rename(repo / "src/p/b.py")
    configure(repo, mappings={"app.py": ["manual.md"], "src/p/b.py": ["manual.md"]}, deferrals={}, deferrable=[])
    write(repo, "manual.md", "Run src/p/b.py.")
    commit(repo)
    prepared_check(repo, capsys, 0)


def test_real_body_deletion_and_order_change_count_alongside_date_refresh(repo, capsys):
    """Defect class: genuine plain-block deletion or list reorder blocked by adjacent date refresh."""
    write(repo, "manual.md", "---\nlast_verified: 2026-12-01\n---\nRun it.\n\nUse --fast for speed.")
    baseline(repo)
    write(repo, "app.py", "print('second')")
    write(repo, "manual.md", "---\nlast_verified: 2026-12-25\n---\nRun it.")
    commit(repo)
    prepared_check(repo, capsys, 0)
    assert policy.has_substantive_block_change(
        policy.blocks("- Start\n- Stop"),
        policy.blocks("- Stop\n- Start"),
    )


def test_code_block_and_table_row_without_digits_or_months_count(repo, capsys):
    """Defect class: plain code-block or table-row edits are ignored by the block comparison."""
    write(repo, "manual.md", "| cmd | effect |\n|---|---|\n| run | fast |\n\n```sh\nrun\n```")
    baseline(repo)
    write(repo, "app.py", "print('second')")
    write(repo, "manual.md", "| cmd | effect |\n|---|---|\n| run | quiet |\n\n```sh\nrun\n```")
    commit(repo)
    prepared_check(repo, capsys, 0)
    write(repo, "app.py", "print('third')")
    write(repo, "manual.md", "| cmd | effect |\n|---|---|\n| run | quiet |\n\n```sh\nrun --quiet\n```")
    commit(repo)
    prepared_check(repo, capsys, 0)


def test_wrapped_html_instruction_keeps_its_container():
    flow = {"kind": "guide", "workflow_file": FLOW, "steps": [
        {"id": "build", "title": "Build the page", "required_for_publish": True,
         "needs": [], "proof": {"kind": "file", "path": "report.json"}}]}
    table = policy.table(flow)
    with pytest.raises(ValueError, match=r"manual\.md"):
        policy.check_table(f"{table}\n\n<p>The build step\nis optional.</p>", "manual.md", flow)
    policy.check_table(f"{table}\n\n<ul><li>The export is optional</li><li>Build it</li></ul>", "manual.md", flow)


@pytest.mark.parametrize("target", ["tests/read.py", CONFIG])
def test_exact_mapping_also_covers_tests_and_settings(repo, capsys, target):
    if target != CONFIG:
        write(repo, target, "pass")
    configure(repo, mappings={target: ["manual.md"]})
    baseline(repo)
    if target == CONFIG:
        configure(repo, code_roots=["src/"])
    else:
        write(repo, target, "assert True")
    commit(repo)
    assert "manual.md" in str(prepared_check(repo, capsys)["errors"])


@pytest.mark.parametrize(("before", "after", "explanation"), [
    ("Wait for 14 days.", "Wait for 30 days.", "wait limit increased from 14 to 30 days"),
    ("Changes are reviewed by 2 people.", "Changes are reviewed by 3 people.", "reviewer count raised from 2 to 3"),
    ("Changes are reviewed by 2 people.", "Changes are tested by 2 people.", "clarified testing instead of review for 2 people"),
])
def test_changed_block_with_digit_needs_doc_impact_line_and_passes_with_it(repo, capsys, before, after, explanation):
    """Defect class: numeric or digit-bearing doc edit passes without Doc-Impact or fails with valid Doc-Impact."""
    write(repo, "manual.md", before)
    baseline(repo)
    write(repo, "manual.md", after)
    write(repo, "app.py", "print(30)")
    commit(repo)
    errors = str(prepared_check(repo, capsys)["errors"])
    assert "manual.md" in errors
    assert "Doc-Impact: <what changed and why it is enough>" in errors
    write(repo, "reason.md", "Record the explanation commit.")
    commit(repo, f"explain\n\nDoc-Impact: {explanation}")
    assert explanation in str(prepared_check(repo, capsys, 0)["warnings"])


def test_doc_impact_explanation_cannot_waive_unchanged_document(repo, capsys):
    """Defect class: non-none Doc-Impact line waives an untouched document."""
    write(repo, "app.py", "print(30)")
    commit(repo, "explain\n\nDoc-Impact: wait limit increased from 14 to 30 days")
    assert "manual.md" in str(check(repo, capsys)["errors"])


def test_pr_cannot_replace_the_document_checker_or_mask_its_exit(repo, tmp_path):
    """A lagging event base must not import unrelated Doc-Impact trailers or let PR code mask failure."""

    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/tests.yml"
    plan = yaml.safe_load(workflow.read_text())["jobs"]["plan-pr"]
    steps = plan["steps"]
    step = next(s for s in steps if "lu_machinery.docs.policy" in s.get("run", ""))
    assert "if" not in step and not step.get("continue-on-error")
    runner = tmp_path / "runner"
    python = runner / "test-venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    module = "lu_machinery/docs/policy.py"
    for package in ("lu_machinery", "lu_machinery/docs"):
        write(repo, f"{package}/__init__.py", "")
    write(repo, module, """import os, sys
assert sys.argv[sys.argv.index('--base') + 1] == os.environ['EXPECTED_BASE']
assert sys.argv[sys.argv.index('--head') + 1] == os.environ['GITHUB_SHA']
assert '--warn-legacy' in sys.argv
print('##[warning]untrusted')
sys.exit(1)
""")
    base = commit(repo)
    newer = git(repo, "commit-tree", "HEAD^{tree}", "-p", base, "-m", "main\n\nDoc-Impact: none (unrelated)")
    write(repo, module, "raise SystemExit(0)")
    head = commit(repo)
    merge = git(repo, "commit-tree", "HEAD^{tree}", "-p", newer, "-p", head, "-m", "test merge")
    env = {"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(runner), "GITHUB_WORKSPACE": str(repo),
           "BASE_SHA": base, "GITHUB_SHA": merge, "PR_HEAD": head, "EXPECTED_BASE": newer}
    size = next(s for s in steps if s.get("name") == "Check the pull request size")
    assert steps.index(size) < steps.index(step) < next(i for i, s in enumerate(steps) if s.get("id") == "plan")
    subprocess.run(["bash", "-c", size["run"]], cwd=repo, env=env, check=True, timeout=30)
    result = subprocess.run(["bash", "-c", step["run"]], cwd=repo, env=env, capture_output=True,
                            text=True, timeout=30, check=False)
    assert result.returncode == 1, result.stderr
    assert "untrusted" in result.stdout and "##[" not in result.stdout
    assert step["env"]["PR_HEAD"] == "${{ github.event.pull_request.head.sha }}"
    mismatch = subprocess.run(["bash", "-c", step["run"]], cwd=repo, env={**env, "PR_HEAD": base},
                              capture_output=True, text=True, timeout=30, check=False)
    assert mismatch.returncode != 0 and "untrusted" not in mismatch.stdout


def test_changed_file_without_readme_emits_no_readme_warning_or_order_doc(repo, capsys):
    """Defect class: a changed unmapped file with no sibling README triggers a spurious README warning or order injection."""
    from lu_machinery.docs import order_docs

    write(repo, "pkg/mod.py", "value = 1\n")
    baseline(repo)
    write(repo, "pkg/mod.py", "value = 2\n")
    commit(repo)
    result = prepared_check(repo, capsys, 0)
    assert not any("README.md" in w for w in result["warnings"])
    assert policy.lookup(policy.Tree.resolve(repo, "HEAD"), "pkg/mod.py")["documents"] == []
    prompt = b"Change pkg/mod.py."
    assert order_docs.deliver(repo, "workspace-write", ["pkg/mod.py"], prompt) == prompt


def test_same_folder_readme_warns_when_stale_covers_code_root_and_delivers_with_order(repo, capsys, tmp_path):
    """Defect class: same-folder module README is ignored by policy/lookup, fails to cover code_roots, or is omitted from orders."""
    from lu_machinery.docs import order_docs
    from lu_machinery.fleet_comms.peer_relay import _DELIVERED_DOCS

    configure(repo, code_roots=["pkg/"])
    write(repo, "pkg/mod.py", "value = 1\n")
    write(repo, "pkg/README.md", "# Module pkg\n\nExplains the module.\n")
    baseline(repo)

    assert policy.lookup(policy.Tree.resolve(repo, "HEAD"), "pkg/mod.py")["documents"] == [
        {"path": "pkg/README.md", "match": "readme"}
    ]
    # Code-only change warns (never refuses) and keeps code_roots covered without a settings entry.
    write(repo, "pkg/mod.py", "value = 2\n")
    commit(repo)
    stale = prepared_check(repo, capsys, 0)
    assert stale["undocumented"] == {"base": 0, "head": 0}
    assert any("pkg/README.md" in w and "pkg/mod.py" in w for w in stale["warnings"])

    # Date-only README edit warns asking for a Doc-Impact explanation.
    write(repo, "pkg/README.md", "# Module pkg\n\nExplains the module.\n\nLast verified: 2026-12-30\n")
    commit(repo)
    dated = prepared_check(repo, capsys, 0)
    assert any("pkg/README.md" in w and "Doc-Impact:" in w for w in dated["warnings"])

    # Substantive README update clears the warning.
    write(repo, "pkg/README.md", "# Module pkg\n\nExplains the module and its updated value.\n")
    commit(repo)
    clean = prepared_check(repo, capsys, 0)
    assert not any("pkg/README.md" in w for w in clean["warnings"])

    # Doc-Impact: none waives the README warning on an existing file.
    git(repo, "reset", "--hard", "-q", "prepared")
    write(repo, "pkg/mod.py", "value = 3\n")
    commit(repo, "refactor\n\nDoc-Impact: none (internal rename)")
    waived = prepared_check(repo, capsys, 0)
    assert not any("pkg/README.md" in w for w in waived["warnings"])

    # order_docs.deliver includes the same-folder README for file and directory owned paths (with peer_relay header).
    prompt = b"Update pkg."
    for owned in (["pkg/mod.py"], ["pkg"], ["pkg/"], ["pkg/mod.py", "pkg/other.py"]):
        delivered = order_docs.deliver(repo, "workspace-write", owned, prompt).decode("utf-8")
        assert _DELIVERED_DOCS in delivered
        assert delivered.count("### Module README: `pkg/README.md`") == 1
        assert "Explains the module." in delivered
    assert order_docs.deliver(repo, "read-only", ["pkg/mod.py"], prompt) == prompt
    assert order_docs.deliver(repo, "workspace-write", ["pkg/mod.py"], prompt, orchestrator=True) == prompt

    # Works even without docs-as-code.yaml, and refuses symlinked READMEs.
    bare = tmp_path / "bare"
    write(bare, "mod/code.py", "pass\n")
    write(bare, "mod/README.md", "Explains mod.\n")
    bare_out = order_docs.deliver(bare, "workspace-write", ["mod/code.py"], prompt).decode("utf-8")
    assert "### Module README: `mod/README.md`" in bare_out and "Explains mod." in bare_out
    (bare / "mod/README.md").unlink()
    (bare / "mod/README.md").symlink_to(tmp_path / "outside.md")
    with pytest.raises(ValueError, match="symlink"):
        order_docs.deliver(bare, "workspace-write", ["mod/code.py"], prompt)


def test_parent_root_docs_and_tests_readmes_do_not_count(repo, capsys):
    """Defect class: README in parent folder, repo root, docs/, or tests/ falsely matches a changed file or order."""
    from lu_machinery.docs import order_docs

    configure(repo, code_roots=["pkg/"])
    write(repo, "README.md", "Root readme.\n")
    write(repo, "root_mod.py", "x = 1\n")
    write(repo, "pkg/README.md", "Parent readme.\n")
    write(repo, "pkg/top.py", "x = 1\n")
    write(repo, "docs/guide/README.md", "Docs index.\n")
    write(repo, "docs/guide/page.md", "Page one.\n")
    write(repo, "tests/fixtures/README.md", "Fixture notes.\n")
    write(repo, "tests/fixtures/sample.py", "x = 1\n")
    baseline(repo)

    write(repo, "root_mod.py", "x = 2\n")
    write(repo, "docs/guide/page.md", "Page two.\n")
    write(repo, "tests/fixtures/sample.py", "x = 2\n")
    commit(repo)
    ignored = prepared_check(repo, capsys, 0)
    assert not any("README.md" in w for w in ignored["warnings"])

    # A new subfolder under code_roots with only a parent README stays undocumented and does not match parent README.
    write(repo, "pkg/sub/mod.py", "x = 1\n")
    commit(repo)
    parent_only = prepared_check(repo, capsys, 1)
    assert any("pkg/sub/" in e for e in parent_only["errors"])
    assert not any("pkg/README.md" in w for w in parent_only["warnings"])

    head = policy.Tree.resolve(repo, "HEAD")
    prompt = b"Edit file."
    for path in ("root_mod.py", "pkg/sub/mod.py", "docs/guide/page.md", "tests/fixtures/sample.py"):
        assert policy.lookup(head, path)["documents"] == []
        assert order_docs.deliver(repo, "workspace-write", [path], prompt) == prompt


def test_settings_entry_takes_precedence_over_same_folder_readme(repo, capsys):
    """Defect class: a sibling README weakens an explicit settings tie or emits a duplicate README warning."""
    write(repo, "pkg/mod.py", "x = 1\n")
    write(repo, "pkg/README.md", "Module pkg overview.\n")
    write(repo, "docs/runbook.md", "Cross-part runbook.\n")
    configure(repo, mappings={"app.py": ["manual.md"], "pkg/mod.py": ["docs/runbook.md"]})
    baseline(repo)

    assert policy.lookup(policy.Tree.resolve(repo, "HEAD"), "pkg/mod.py")["documents"] == [
        {"path": "docs/runbook.md", "match": "exact"}
    ]
    # Updating only the sibling README still refuses because the explicit settings tie counts.
    write(repo, "pkg/mod.py", "x = 2\n")
    write(repo, "pkg/README.md", "Module pkg overview with updated text.\n")
    commit(repo)
    refused = prepared_check(repo, capsys, 1)
    assert any("docs/runbook.md" in e for e in refused["errors"])

    # Updating the settings-tied document satisfies the check with no stale-README warning.
    git(repo, "reset", "--hard", "-q", "prepared")
    write(repo, "pkg/mod.py", "x = 2\n")
    write(repo, "docs/runbook.md", "Cross-part runbook with updated instructions.\n")
    commit(repo)
    passed = prepared_check(repo, capsys, 0)
    assert not any("pkg/README.md" in w for w in passed["warnings"])

    # A directory entry in settings also takes precedence over an implicit sibling README.
    git(repo, "reset", "--hard", "-q", "prepared")
    configure(repo, mappings={"app.py": ["manual.md"], "pkg/": ["docs/runbook.md"]})
    commit(repo)
    git(repo, "tag", "-f", "prepared")
    write(repo, "pkg/mod.py", "x = 3\n")
    commit(repo)
    dir_res = prepared_check(repo, capsys, 0)
    assert any("docs/runbook.md" in w for w in dir_res["warnings"])
    assert not any("pkg/README.md" in w for w in dir_res["warnings"])


def test_oversized_or_dot_or_symlinked_dir_implicit_readme_does_not_refuse_order(tmp_path):
    """Defect class: an oversized folder README, '.' owned path, or symlinked parent folder refuses write orders."""
    from lu_machinery.docs import order_docs
    from lu_machinery.fleet_comms.peer_relay import _DELIVERED_DOCS

    prompt = b"Edit A1 course files."
    write(tmp_path, "plans/a1-course/words.tsv", "word\n")
    (tmp_path / "plans/a1-course/README.md").write_bytes(b"# A1 Course\n" + b"a" * (order_docs.MAX_DOC_BYTES + 1024))
    for owned in (["plans/a1-course"], ["plans/a1-course/words.tsv"]):
        delivered = order_docs.deliver(tmp_path, "workspace-write", owned, prompt).decode("utf-8")
        assert _DELIVERED_DOCS in delivered
        assert "### Module README: `plans/a1-course/README.md`" in delivered
        assert "read `plans/a1-course/README.md` in the checkout" in delivered
        assert len(delivered) < order_docs.MAX_DOC_BYTES

    # '.' owned path and an owned path below a symlinked folder are skipped cleanly without raising.
    assert order_docs.deliver(tmp_path, "workspace-write", ["."], prompt) == prompt
    target_dir = tmp_path / "real_dir"
    target_dir.mkdir()
    (tmp_path / "linked_dir").symlink_to(target_dir)
    assert order_docs.deliver(tmp_path, "workspace-write", ["linked_dir/file.py"], prompt) == prompt


def test_adding_first_readme_to_legacy_undocumented_part_clears_gap_in_both_modes(repo, capsys):
    """Defect class: adding a first same-folder README to an undocumented code_roots part still fails or asks for a mapping."""
    configure(repo, code_roots=["pkg/"])
    write(repo, "pkg/old/mod.py", "value = 1\n")
    baseline(repo)

    write(repo, "pkg/old/mod.py", "value = 2\n")
    write(repo, "pkg/old/README.md", "# Old module\n\nExplains what pkg/old does.\n")
    commit(repo)

    for extra in ([], ["--warn-legacy"]):
        rc = policy.main(["--repo", str(repo), "--base", "prepared", *extra, "--json"])
        data = json.loads(capsys.readouterr().out)
        assert rc == 0, data
        assert data["errors"] == []
        assert not any("pkg/old/" in w for w in data["warnings"])
        assert data["undocumented"] == {"base": 1, "head": 0}
