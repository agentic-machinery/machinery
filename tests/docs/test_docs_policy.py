"""Exercise the CLI against two actual Git trees in a separate repository."""

import json
import subprocess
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
