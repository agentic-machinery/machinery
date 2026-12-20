"""Hourly temp-sweep user units and installer contract (#9737, #11297)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest

from lu_machinery.orchestration import install_tmp_sweep_timer as installer
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")



def test_service_and_timer_contract() -> None:
    service = (installer.TEMPLATE_DIR / installer.UNITS[0]).read_text()
    timer = (installer.TEMPLATE_DIR / installer.UNITS[1]).read_text()
    assert "Type=oneshot" in service
    assert "WorkingDirectory=@REPO_ROOT@" in service
    starts = [line for line in service.splitlines() if line.startswith("ExecStart=")]
    assert starts == [
        "ExecStart=-@PYTHON@ -m lu_machinery.maintenance.task_log_retention --scheduled",
        "ExecStart=-@PYTHON@ -m lu_machinery.hygiene.batch_state_retention",
        "ExecStart=-@PYTHON@ -m lu_machinery.hygiene.tmp_sweep --unattributed-scratch --apply --summary",
        "ExecStart=-@PYTHON@ -m lu_machinery.hygiene.tmp_sweep --temp-root /var/tmp --settled-task-only --apply --summary",
        "ExecStart=-@PYTHON@ -m lu_machinery.hygiene.tmp_sweep --temp-root /var/tmp --unattributed-scratch"
        " --scratch-age-hours 168 --scratch-quiet-hours 168 --apply --summary",
        "ExecStart=@PYTHON@ -m lu_machinery.hygiene.tmp_sweep --batch-state --apply --summary",
    ]
    # The data-volume drop-in is product-retained (#127 R20).
    # This package's unit template does not ship it.
    assert "PrivateTmp" not in service  # the sweep must see the real system temp area
    # A user manager forces NoNewPrivileges=yes for every seccomp filter, so sudo
    # cannot run the holder probe. The filter stays absent; IPAddressDeny= remains.
    assert [line for line in service.splitlines() if line.startswith("RestrictAddressFamilies=")] == []
    assert [
        "# No RestrictAddressFamilies= here: in a user manager every seccomp-based",
        "# setting forces NoNewPrivileges, and sudo then refuses to run the probe.",
    ] == [
        line
        for line in service.splitlines()
        if line.startswith("# No RestrictAddressFamilies=") or line.startswith("# setting forces NoNewPrivileges")
    ]
    assert 'Environment="LU_TMP_SWEEP_HOLDER_PROBE=sudo -n /usr/local/libexec/lu-tmp-holders"' in service.splitlines()
    assert "IPAddressDeny=any" in service.splitlines()
    assert [line for line in timer.splitlines() if line.startswith("OnCalendar=")] == ["OnCalendar=*-*-* *:30:00 UTC"]
    assert "RandomizedDelaySec=10min" in timer.splitlines()
    assert "Persistent=true" in timer
    assert "Unit=learn-ukrainian-tmp-sweep.service" in timer
    assert "WantedBy=timers.target" in timer


def test_installer_check_apply_and_enable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primary = tmp_path / "primary"
    (primary / ".git").mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: linked")
    unit_dir = tmp_path / "units"
    calls = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(installer, "verify_units", lambda _rendered: None)
    monkeypatch.setattr(installer, "systemctl_user", lambda *args: calls.append(args))
    flags = ["--repo-root", str(primary), "--unit-dir", str(unit_dir)]
    assert installer.main([*flags, "--check"]) == 1
    assert installer.main([*flags, "--apply"]) == 0
    assert installer.main([*flags, "--check"]) == 0
    assert installer.main([*flags, "--apply", "--enable"]) == 0
    assert calls == [("daemon-reload",), ("daemon-reload",), ("enable", "--now", "learn-ukrainian-tmp-sweep.timer")]
    assert all((unit_dir / name).stat().st_mode & 0o777 == 0o600 for name in installer.UNITS)
    assert f"WorkingDirectory={primary.resolve()}" in (unit_dir / installer.UNITS[0]).read_text()
    for argv in (["--repo-root", str(linked), "--check"], [*flags, "--enable"], [*flags, "--check", "--apply"]):
        with pytest.raises(SystemExit) as exc:
            installer.main(argv)
        assert exc.value.code == 2, argv


def _installer_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    primary = tmp_path / "primary"
    (primary / ".git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(installer, "verify_units", lambda _rendered: None)
    monkeypatch.setattr(installer, "systemctl_user", lambda *args: None)
    return ["--repo-root", str(primary)]


@pytest.mark.parametrize("mode", ["--check", "--apply"])
@pytest.mark.parametrize("existing", [True, False])
def test_installer_refuses_unit_dir_beneath_a_symlinked_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, existing: bool
) -> None:
    """``~/.config`` links elsewhere: the real unit directory behind it is never written or created."""
    flags = _installer_fixture(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    outside = tmp_path / "outside-config"
    outside.mkdir()
    if existing:
        (outside / "systemd" / "user").mkdir(parents=True)
    (home / ".config").symlink_to(outside, target_is_directory=True)
    unit_dir = home / ".config" / "systemd" / "user"
    before = sorted(str(path.relative_to(outside)) for path in outside.rglob("*"))
    with pytest.raises(installer.InstallError, match=r"symlinked path component .*\.config"):
        installer.main([*flags, "--unit-dir", str(unit_dir), mode])
    assert sorted(str(path.relative_to(outside)) for path in outside.rglob("*")) == before
    assert (home / ".config").is_symlink()


def test_installer_creates_missing_unit_dirs_without_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flags = _installer_fixture(tmp_path, monkeypatch)
    unit_dir = tmp_path / ".config" / "systemd" / "user"
    assert installer.main([*flags, "--unit-dir", str(unit_dir), "--check"]) == 1
    assert not (tmp_path / ".config").exists()
    assert installer.main([*flags, "--unit-dir", str(unit_dir), "--apply"]) == 0
    assert sorted(path.name for path in unit_dir.iterdir()) == sorted(installer.UNITS)


@pytest.mark.parametrize("mode", ["--check", "--apply"])
def test_installer_refuses_symlinked_unit_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    flags = _installer_fixture(tmp_path, monkeypatch)
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    outside = tmp_path / "outside.service"
    outside.write_text("outside content")
    os.chmod(outside, 0o400)
    (unit_dir / installer.UNITS[0]).symlink_to(outside)
    with pytest.raises(installer.InstallError, match="symlinked unit file"):
        installer.main([*flags, "--unit-dir", str(unit_dir), mode])
    assert outside.read_text() == "outside content" and outside.stat().st_mode & 0o777 == 0o400
    assert (unit_dir / installer.UNITS[0]).is_symlink()
    assert sorted(path.name for path in unit_dir.iterdir()) == [installer.UNITS[0]]


def test_installer_replaces_unit_without_following_a_raced_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link planted at the unit name after the check is replaced, never written through."""
    flags = _installer_fixture(tmp_path, monkeypatch)
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    outside = tmp_path / "outside.service"
    outside.write_text("outside content")
    real_read = installer.read_unit

    def racing_read(dir_fd: int, name: str):
        result = real_read(dir_fd, name)
        os.symlink(outside, name, dir_fd=dir_fd)
        return result

    monkeypatch.setattr(installer, "read_unit", racing_read)
    assert installer.main([*flags, "--unit-dir", str(unit_dir), "--apply"]) == 0
    assert outside.read_text() == "outside content"
    for name in installer.UNITS:
        assert not (unit_dir / name).is_symlink() and (unit_dir / name).stat().st_mode & 0o777 == 0o600
    assert sorted(path.name for path in unit_dir.iterdir()) == sorted(installer.UNITS)


def test_help_names_project_interpreter_and_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        installer.main(["--help"])
    out = capsys.readouterr().out
    assert exc.value.code == 0 and "<project-python>" not in out
    assert ".venv/bin/python -m lu_machinery.orchestration.install_tmp_sweep_timer --check" in out
    assert "2 = invalid usage" in out


def test_timer_elapses_every_hour() -> None:
    """The calendar expression as systemd computes it: consecutive elapses one hour apart."""
    if not shutil.which("systemd-analyze"):
        pytest.skip("systemd-analyze is not installed")
    timer = (installer.TEMPLATE_DIR / installer.UNITS[1]).read_text()
    spec = next(line for line in timer.splitlines() if line.startswith("OnCalendar=")).removeprefix("OnCalendar=")
    result = subprocess.run(
        ["systemd-analyze", "calendar", "--iterations=4", spec],
        capture_output=True, text=True, check=False, timeout=60, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
    )
    assert result.returncode == 0, result.stderr
    stamps = [
        datetime.strptime(line.split(":", 1)[1].strip().split(" ", 1)[1], "%Y-%m-%d %H:%M:%S %Z")
        for line in result.stdout.splitlines()
        if line.strip().startswith(("Next elapse:", "Iteration #"))
    ]
    assert len(stamps) == 4
    assert {later - earlier for earlier, later in pairwise(stamps)} == {timedelta(hours=1)}
    assert all(stamp.minute == 30 for stamp in stamps)


def _systemd_analyze_usable(tmp_path: Path) -> str | None:
    """Return why ``systemd-analyze verify`` cannot run here, or None when it can."""
    if not shutil.which("systemd-analyze"):
        return "systemd-analyze is not installed"
    probe = tmp_path / "capability-probe.service"
    probe.write_text("[Service]\nType=oneshot\nExecStart=/bin/true\n")
    result = subprocess.run(
        ["systemd-analyze", "verify", str(probe)], capture_output=True, text=True, check=False, timeout=60
    )
    if result.returncode:
        return f"systemd-analyze cannot verify even a minimal unit here: {(result.stderr or result.stdout).strip()}"
    return None


def test_rendered_units_pass_systemd_analyze(tmp_path: Path) -> None:
    rendered = installer.render_units(Path(sys.executable).parents[2])
    reason = _systemd_analyze_usable(tmp_path)
    if reason:
        pytest.skip(reason)
    paths = []
    for name, text in rendered.items():
        file = tmp_path / name
        file.write_text(text)
        paths.append(str(file))
    result = subprocess.run(
        ["systemd-analyze", "verify", *paths], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr


def test_service_omits_address_family_filter() -> None:
    """The user unit must not set an address-family filter.

    In a user manager that filter forces NoNewPrivileges=yes, so sudo cannot run
    the holder probe. IPAddressDeny= stays and is not treated as socket refusal:
    a user manager accepts it without enforcing it. The old opt-in transient
    unit proved the filter, which this unit is no longer allowed to set.
    """
    service = (installer.TEMPLATE_DIR / installer.UNITS[0]).read_text()
    assert [line for line in service.splitlines() if line.startswith("RestrictAddressFamilies=")] == []
    assert "IPAddressDeny=any" in service.splitlines()
    assert not any(line.startswith("PrivateNetwork=") for line in service.splitlines())
