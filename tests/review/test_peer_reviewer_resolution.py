"""A placed PR author asks the main scheduler to evaluate routing."""

import json
import subprocess

import pytest

from lu_machinery.dispatcher import git
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.review import closeout_cli
from tests.helpers.review_scope import init_review_repo


@pytest.mark.parametrize("filename", ["author-task.json", "archive/author-task.json", "archive"])
def test_unreadable_review_record_names_the_file_and_repair_in_local_and_placed_resolution(
    tmp_path, monkeypatch, capsys, filename,
):
    """A damaged author record or unreadable archive must give the same repair instruction locally and via relay."""
    from lu_machinery.fleet import credit_lane

    monkeypatch.delenv("LU_PLACED_WORKTREE", raising=False)
    tasks = tmp_path / "tasks"
    damaged = tasks / filename
    damaged.parent.mkdir(parents=True)
    damaged.write_text('{"schema_version":2,', encoding="utf-8")
    repo, base = init_review_repo(tmp_path)
    (repo / "ordinary.py").write_text("value = 2\n")
    subprocess.run(["git", "commit", "-qam", "work\n\nX-Agent: codex/author-task"], cwd=repo, check=True, timeout=30)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, timeout=30).strip()
    target = closeout_cli.ReviewTarget("pr", base, head, ("ordinary.py",), 1, True, "PR 17", "main")
    monkeypatch.setattr(git, "resolve_repo", lambda key: (repo, {}))
    monkeypatch.setattr(closeout_cli, "resolve_review_target", lambda *a, **k: target)
    monkeypatch.setattr(closeout_cli, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **kwargs: None)
    state = tmp_path / "review.json"
    state.write_text(json.dumps({
        "target": vars(target),
        "target_args": {"mode": "pr", "repo_root": str(repo), "pr": 17},
    }), encoding="utf-8")
    assert closeout_cli.main([
        "--state-file", str(state), "resolve-reviewer", "--author-model", "gpt-6.2-sol",
        "--repository", "example/machinery", "--task-root", str(tasks),
    ]) == 1
    local = json.loads(capsys.readouterr().out)
    assert json.loads(state.read_text(encoding="utf-8"))["resolved_reviewer"] == local
    code, placed = closeout_cli.resolve_placed_pr("machinery", "example/machinery", 17, head, "gpt-6.2-sol", {})
    assert code == 1
    assert placed == local
    assert local["selected"] is None
    assert local["reason_code"] == "REVIEW_RECORDS_UNREADABLE"
    message = local["fail_closed_reason"]
    assert damaged.name in message and "cannot read" in message and "restore" in message.lower() and "retry" in message
    assert str(tmp_path) not in message and "\n" not in message
    assert "no other qualified reviewer family" not in message


@pytest.mark.parametrize(("profile", "browser", "first"), [
    ("infra", False, None), ("infra", True, None), ("code", False, None),
    ("ukrainian", False, None), ("ukrainian", False, "gemini-4-neon-high"),
])
def test_placed_pr_resolution_uses_the_authority_reply(tmp_path, monkeypatch, capsys, profile, browser, first):
    """A placed author must reach the authority without losing the domain or the first seat's exclusion."""
    state = tmp_path / "review.json"
    head = "b" * 40
    state.write_text(json.dumps({
        "target": {
            "mode": "pr", "base_sha": "a" * 40, "head_sha": head, "changed_paths": ["runtime.py"],
            "non_test_loc": 1, "clean_tree": True, "description": "example PR", "base_ref_name": "main",
        },
        "target_args": {"mode": "pr", "pr": 17},
    }), encoding="utf-8")
    monkeypatch.setenv("LU_PLACED_WORKTREE", str(tmp_path))
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "placed-writer")
    monkeypatch.setenv(peer_relay.RELAY_ENV, "test-authority")
    monkeypatch.setattr(peer_relay, "task_scope", lambda *_: {"run_nonce": "a" * 32})
    result = {"selected": {"name": "authority-selected"}, "quorum": [], "fail_closed_reason": None}

    def ssh(alias, request, body):
        assert alias == "test-authority"
        request = peer_relay.parse_request(json.dumps(request))
        assert request["verb"] == "review-resolve" and request["head"] == head and request["pr"] == 17
        assert request.get("required_capability") == (["browser"] if browser else None)
        assert request["profile"] == request["domain"] == profile
        assert request.get("first_seat_model") == first
        return subprocess.CompletedProcess([], 0, json.dumps(result).encode(), b"")

    monkeypatch.setattr(peer_relay, "_ssh", ssh)
    assert closeout_cli.main([
        "--state-file", str(state), "resolve-reviewer", "--author-model", "gpt-6.2-sol",
        "--review-profile", profile, "--domain", profile, "--risk", "critical", "--repository", "example/machinery",
        *(["--first-seat-model", first] if first else []),
        *(["--required-capability", "browser"] if browser else []),
    ]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert json.loads(state.read_text(encoding="utf-8"))["resolved_reviewer"] == result


@pytest.mark.parametrize("freshness", ["fresh", "unknown", "stale"])
def test_authority_requires_fresh_routing_before_returning_a_seat(tmp_path, monkeypatch, freshness):
    """Defect class: the peer is given a seat after the authority falls back on missing routing telemetry."""
    head = "b" * 40
    target = closeout_cli.ReviewTarget("pr", "a" * 40, head, ("runtime.py",), 1, True, "PR 17", "main")
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))

    def resolve_target(mode, root, *, pr_number, expected_head_sha):
        assert (mode, root, pr_number, expected_head_sha) == ("pr", tmp_path, 17, head)
        return target

    def run_main(args):
        path = args[1]
        assert "--required-capability=browser" in args
        with open(path, encoding="utf-8") as file:
            state = json.load(file)
        assert state["target"]["head_sha"] == head
        state["resolved_reviewer"] = {
            "selected": {"name": "authority-seat", "invocation": "dispatch --agent agy", "capacity": {"remaining_pct": 45}},
            "routing_snapshot": {"source": "live", "freshness": freshness, "fallback_reason": None},
        }
        with open(path, "w", encoding="utf-8") as file:
            json.dump(state, file)
        return 0

    monkeypatch.setattr(closeout_cli, "resolve_review_target", resolve_target)
    monkeypatch.setattr(closeout_cli, "main", run_main)
    code, result = closeout_cli.resolve_placed_pr(
        "machinery", "example/machinery", 17, head, "gpt-6.2-sol", {"required_capability": ["browser"]},
    )
    if freshness == "fresh":
        assert code == 0
        assert result["selected"] == {"name": "authority-seat", "invocation": "dispatch --agent agy"}
    else:
        assert code == 1
        assert result["selected"] is None and result["reason_code"] == "relay_review_routing_unavailable"


@pytest.mark.parametrize("capabilities", ["browser", ["--browser"]])
def test_placed_resolution_refuses_malformed_capability_fields(capabilities):
    """Defect class: malformed optional relay fields reach the authority's resolver."""
    request = {
        "verb": "review-resolve", "task": "placed-writer", "nonce": "a" * 32, "head": "b" * 40,
        "required_capability": capabilities,
    }
    with pytest.raises(peer_relay.Refused, match="relay_request_invalid"):
        peer_relay.parse_request(json.dumps(request))
