"""A notebook ``ask-*`` runs on the job host over SSH, and names neither that host nor its paths (#7172, #7515)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from lu_machinery.ai_agent_bridge import _acp_compat, _job_host_forward
from lu_machinery.fleet_comms.paths import RETIRED_LOCAL_MARKER
from tests.helpers.product_tree import configured_roots as configured_roots

# Synthetic checkout path: never a real deployment run-root.
_SYNTHETIC_REPO = "/srv/writer/learn-ukrainian"


def test_resolve_ask_forward_target_prefers_job_dispatch_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LU_JOB_DISPATCH_HOST", "job-alias")
    monkeypatch.setenv("LU_JOB_REPO", _SYNTHETIC_REPO)
    monkeypatch.delenv("LU_SERVICES_SSH_HOST", raising=False)
    target = _job_host_forward.resolve_ask_forward_target()
    assert target is not None
    assert target.host == "job-alias"
    assert target.remote_repo == _SYNTHETIC_REPO


def test_resolve_ask_forward_target_falls_back_to_services_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LU_JOB_DISPATCH_HOST", raising=False)
    monkeypatch.delenv("ATLAS_RUNNER_HOST", raising=False)
    monkeypatch.delenv("LU_JOB_REPO", raising=False)
    monkeypatch.setenv("LU_SERVICES_SSH_HOST", "services-alias")
    monkeypatch.setenv("LU_SERVICES_REMOTE_ROOT", _SYNTHETIC_REPO)
    target = _job_host_forward.resolve_ask_forward_target()
    assert target is not None
    assert target.host == "services-alias"
    assert target.remote_repo == _SYNTHETIC_REPO


def test_resolve_ask_forward_target_host_without_repo_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#7515 follow-up: no default run-root — host alone must not resolve."""
    for host_var in (
        "LU_JOB_DISPATCH_HOST",
        "ATLAS_RUNNER_HOST",
        "LU_SERVICES_SSH_HOST",
    ):
        monkeypatch.setenv(host_var, "configured-alias")
    monkeypatch.delenv("LU_JOB_REPO", raising=False)
    monkeypatch.delenv("LU_SERVICES_REMOTE_ROOT", raising=False)
    assert _job_host_forward.resolve_ask_forward_target() is None


@pytest.mark.usefixtures("configured_roots")
def test_run_compat_ask_forwards_instead_of_plane_root_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: notebook ask must not raise PlaneRootAnchorError when configured."""
    plane = tmp_path / "batch_state" / "fleet-comms" / "v1"
    plane.mkdir(parents=True)
    (plane / RETIRED_LOCAL_MARKER).write_text("canonical plane is on the job host\n", encoding="utf-8")
    # Anchor via FLEET_COMMS_ROOT so local_plane_is_retired sees the marker
    # without needing a real git primary layout under tmp_path.
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.delenv("FLEET_COMMS_ALLOW_LOCAL_SHADOW", raising=False)
    monkeypatch.setenv("LU_JOB_DISPATCH_HOST", "opaque-job")
    monkeypatch.setenv("LU_JOB_REPO", _SYNTHETIC_REPO)
    monkeypatch.delenv(_job_host_forward.ENV_FORWARD_DONE, raising=False)

    sentinel = SimpleNamespace(
        ok=True,
        response="forwarded-reply",
        stderr_excerpt=None,
        transport_outcome="replied",
        agent="agy",
        model="agy",
    )
    forward = MagicMock(return_value=sentinel)
    monkeypatch.setattr(_job_host_forward, "forward_compat_ask", forward)
    # Ensure AuthorityService is never opened on the notebook path.
    boom = MagicMock(side_effect=AssertionError("AuthorityService must not open locally"))
    monkeypatch.setattr(
        "lu_machinery.fleet_comms.authority.AuthorityService",
        boom,
    )

    result = _acp_compat.run_compat_ask(
        "agy",
        "notebook critic please",
        task_id="7172-forward",
        source="claude",
    )
    assert result is sentinel
    forward.assert_called_once()
    assert boom.call_count == 0


@pytest.mark.parametrize("returncode", [0, 255])
def test_forward_compat_ask_invokes_ssh_without_leaking_host(
    returncode: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LU_JOB_DISPATCH_HOST", "secret-alias-must-not-leak")
    monkeypatch.setenv("LU_JOB_REPO", "/srv/writer/secret-repo-must-not-leak")
    monkeypatch.delenv(_job_host_forward.ENV_FORWARD_DONE, raising=False)

    completed = SimpleNamespace(
        returncode=returncode,
        stdout=b"remote answer\n",
        stderr=(
            b"ssh: connect to host secret-alias-must-not-leak port 22\n"
            b"cd: /srv/writer/secret-repo-must-not-leak: No such file\n"
            b"remote reason\n"
        ),
    )

    def fake_run(argv, **kwargs):
        assert argv[0] == "ssh"
        assert "BatchMode=yes" in argv
        assert "secret-alias-must-not-leak" in argv
        assert kwargs.get("input")
        # Prompt travels in stdin script, not argv.
        joined = " ".join(argv)
        assert "notebook critic" not in joined
        return completed

    monkeypatch.setattr(_job_host_forward.subprocess, "run", fake_run)

    result = _job_host_forward.forward_compat_ask(
        "agy",
        "notebook critic",
        task_id="7172-ssh",
        source="claude",
        stdout_only=True,
    )
    assert result.ok is (returncode == 0)
    assert result.agent == "agy"
    assert result.response == "remote answer\n"
    assert result.stderr_excerpt == (None if returncode == 0 else "remote reason")
    assert getattr(result, "seat_substitution", None) is None
    captured = capsys.readouterr()
    assert "secret-alias-must-not-leak" not in captured.out
    assert "secret-alias-must-not-leak" not in captured.err
    assert "/srv/writer/secret-repo-must-not-leak" not in captured.err


def test_forward_success_surfaces_seat_substitution(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A substituted remote ask exits 0; the note and the answering seat still show."""
    monkeypatch.setenv("LU_JOB_DISPATCH_HOST", "secret-alias-must-not-leak")
    monkeypatch.setenv("LU_JOB_REPO", "/srv/writer/secret-repo-must-not-leak")
    monkeypatch.delenv(_job_host_forward.ENV_FORWARD_DONE, raising=False)
    note = (
        "ACP substitution: codex -> cursor (reason: rate_limited); "
        "explicit model/effort overrides dropped — the substitute's registered pins apply"
    )
    completed = SimpleNamespace(
        returncode=0,
        stdout=b"cursor answer\n",
        stderr=(
            f"{note}\ndeprecated ask-codex: ACP transport; outcome=ok\nsecret-alias-must-not-leak banner\n"
        ).encode(),
    )
    monkeypatch.setattr(_job_host_forward.subprocess, "run", lambda *_args, **_kwargs: completed)

    result = _job_host_forward.forward_compat_ask(
        "codex",
        "notebook critic",
        task_id="8499-forward-sub",
        source="claude",
        model="gpt-6.1-sol",
        effort="high",
        stdout_only=True,
    )

    assert result.ok is True
    assert result.agent == "cursor"
    assert result.response == "cursor answer\n"
    assert result.stderr_excerpt is None
    assert result.seat_substitution == {
        "from": "codex",
        "to": "cursor",
        "reason": "rate_limited",
    }
    assert result.substitution is None
    captured = capsys.readouterr()
    assert note in captured.err
    assert "secret-alias-must-not-leak" not in captured.out
    assert "secret-alias-must-not-leak" not in captured.err
    assert "/srv/writer/secret-repo-must-not-leak" not in captured.err


def test_forward_script_sets_loop_guard_and_stdout_only() -> None:
    script = _job_host_forward._build_remote_ask_script(
        command_target="kimi",
        remote_repo=_SYNTHETIC_REPO,
        task_id="loop-guard",
        source="claude",
        model=None,
        effort="xhigh",
        data="attached",
        hard_timeout=1800,
        prompt="please review",
    )
    text = script.decode("utf-8")
    assert "LU_ASK_JOB_HOST_FORWARD=1" in text
    assert "ask-kimi" in text
    assert "--stdout-only" in text
    assert "--effort" in text
    assert "xhigh" in text
    assert "please review" not in text  # base64 only
