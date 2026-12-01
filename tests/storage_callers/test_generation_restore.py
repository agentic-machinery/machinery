"""Exercise generation publication, recovery and restore with scratch stores."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections import namedtuple
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.storage import cli, generations
from lu_machinery.storage.topology import GENERATIONS_DIRNAME, SELECTOR_NAME
from lu_machinery.storage.wal_permissions import hold_database, lift_database

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_sqlite_file(path: Path, rows: list[str], *, journal_mode: str = "DELETE") -> None:
    conn = sqlite3.connect(path)
    try:
        actual = str(conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0]).lower()
        assert actual == journal_mode.lower()
        conn.execute("CREATE TABLE IF NOT EXISTS items (value TEXT)")
        for row in rows:
            conn.execute("INSERT INTO items VALUES (?)", (row,))
        conn.commit()
        if actual == "wal":
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    # Ensure no stray sidecars remain after clean close.
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


def _create_wal_sidecars(db_path: Path, *, held: bool = True, wal_bytes: bytes = b"") -> tuple[Path, Path]:
    """Create a real WAL-index (-shm) and specified -wal sidecar for a WAL database."""
    shm_path = Path(f"{db_path}-shm")
    wal_path = Path(f"{db_path}-wal")
    # Capture a real SQLite-initialized -shm header from a temporary reader on a copy.
    probe = db_path.with_name(db_path.name + ".shm-probe")
    shutil.copyfile(db_path, probe)
    try:
        conn = sqlite3.connect(probe)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            shm_data = Path(f"{probe}-shm").read_bytes()
        finally:
            conn.close()
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{probe}{suffix}")
            if p.exists():
                p.unlink()
    shm_path.write_bytes(shm_data)
    wal_path.write_bytes(wal_bytes)
    mode = 0o444 if held else 0o644
    shm_path.chmod(mode)
    wal_path.chmod(mode)
    return wal_path, shm_path


def _write_published_receipt(
    generation: Path,
    *,
    previous: str | None = None,
    sha256: str | None = None,
    size_bytes: int | None = None,
    state: str = "published",
    mode: str = "publish",
    published_at: str = "2026-11-30T00:00:00Z",
) -> Path:
    target = generations.receipt_path(generation)
    payload = {
        "schema": generations.RECEIPT_SCHEMA,
        "generation": generation.name,
        "previous": previous,
        "sha256": _sha256_bytes(generation) if sha256 is None else sha256,
        "size_bytes": generation.stat().st_size if size_bytes is None else size_bytes,
        "published_at": published_at,
        "mode": mode,
        "state": state,
    }
    target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def _make_store(tmp_path: Path, name: str = "live") -> tuple[Path, Path]:
    data_dir = tmp_path / name / "data"
    gen_dir = data_dir / GENERATIONS_DIRNAME
    gen_dir.mkdir(parents=True)
    return data_dir / SELECTOR_NAME, gen_dir


def _select(selector: Path, generation: Path) -> None:
    if selector.is_symlink() or selector.exists():
        selector.unlink()
    selector.symlink_to(f"{GENERATIONS_DIRNAME}/{generation.name}")


def _add_generation(
    gen_dir: Path,
    stamp: str,
    rows: list[str],
    *,
    journal_mode: str = "DELETE",
    previous: str | None = None,
    hold: bool = True,
    with_receipt: bool = True,
    receipt_state: str = "published",
) -> Path:
    tmp = gen_dir.parent / f".build-{stamp}.db"
    _make_sqlite_file(tmp, rows, journal_mode=journal_mode)
    digest = _sha256_bytes(tmp)
    gen = gen_dir / f"sources.{stamp}-{digest[:12]}.db"
    tmp.rename(gen)
    if hold:
        hold_database(gen)
    if with_receipt:
        _write_published_receipt(gen, previous=previous, state=receipt_state)
    return gen


def test_restore_keeps_verified_receipt_bytes_identical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: restore overwrites a verified published receipt (and can leave it staged on crash)."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    # Use a WAL generation with held sidecars first so main reaches receipt handling and fails on overwrite.
    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    _create_wal_sidecars(g0, held=True)
    g1 = _add_generation(gen_dir, "20261130T020000Z", ["g0", "g1"], journal_mode="WAL", previous=g0.name)
    _create_wal_sidecars(g1, held=True)
    _select(selector, g1)

    receipt_file = generations.receipt_path(g0)
    before_bytes = receipt_file.read_bytes()
    before_stat = receipt_file.lstat()

    with generations.writer_lock(selector) as held:
        pub = generations.publish_generation(g0, held, mode="restore")

    assert pub.generation == g0
    assert pub.mode == "restore"
    assert selector.resolve() == g0.resolve()
    assert receipt_file.read_bytes() == before_bytes
    after_stat = receipt_file.lstat()
    assert after_stat.st_ino == before_stat.st_ino
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns

    # DELETE generations also keep their verified receipt byte-identical on restore (not refused as candidate_not_wal).
    g_del = _add_generation(gen_dir, "20261130T023000Z", ["del"], journal_mode="DELETE", previous=g0.name)
    del_receipt_file = generations.receipt_path(g_del)
    del_before = del_receipt_file.read_bytes()
    with generations.writer_lock(selector) as held:
        pub_del = generations.publish_generation(g_del, held, mode="restore")
    assert pub_del.generation == g_del
    assert selector.resolve() == g_del.resolve()
    assert del_receipt_file.read_bytes() == del_before

    # Also verify restoring a legacy staged receipt whose bytes match promotes it under the lock.
    g_staged = _add_generation(
        gen_dir, "20261130T030000Z", ["staged"], journal_mode="DELETE", receipt_state="staged"
    )
    _select(selector, g_staged)
    with generations.writer_lock(selector) as held:
        pub_staged = generations.publish_generation(g_staged, held, mode="restore")
    assert pub_staged.generation == g_staged
    staged_receipt = generations.read_receipt(g_staged)
    assert staged_receipt is not None and staged_receipt["state"] == "published"
    assert staged_receipt["sha256"] == _sha256_bytes(g_staged)


def test_restore_refuses_receipt_mismatch_without_expected_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: restore succeeds on a drifted generation and preserves a stale digest."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    _create_wal_sidecars(g0, held=True)
    g1 = _add_generation(gen_dir, "20261130T020000Z", ["g0", "g1"], journal_mode="WAL", previous=g0.name)
    _create_wal_sidecars(g1, held=True)
    _select(selector, g1)

    # Simulate in-place drift on g0 (file bytes changed while receipt still records the old digest and size).
    g0_receipt = generations.receipt_path(g0)
    stale_receipt_bytes = g0_receipt.read_bytes()
    lift_database(g0)
    conn = sqlite3.connect(g0)
    try:
        conn.execute("INSERT INTO items VALUES ('drifted-row')")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    _create_wal_sidecars(g0, held=True)
    hold_database(g0)

    with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as exc:
        generations.publish_generation(g0, held, mode="restore")
    assert exc.value.reason == "restore_receipt_mismatch"
    assert selector.resolve() == g1.resolve()
    assert g0_receipt.read_bytes() == stale_receipt_bytes

    # Also verify a broken legacy staged receipt on the currently selected generation
    # blocks ordinary publish but still permits explicit verified restore to a good target.
    g_broken = _add_generation(
        gen_dir, "20261130T030000Z", ["broken"], journal_mode="WAL", receipt_state="staged"
    )
    _write_published_receipt(g_broken, sha256="0" * 64, size_bytes=123, state="staged")
    _create_wal_sidecars(g_broken, held=True)
    _select(selector, g_broken)

    with pytest.raises(generations.GenerationError) as pub_exc, generations.writer_lock(selector):
        pytest.fail("an ordinary writer acquired a lock with a mismatched staged selected receipt")
    assert pub_exc.value.reason == "selected_receipt_mismatch"
    assert generations.read_receipt(g_broken)["state"] == "staged"  # type: ignore[index]

    # Explicit verified restore to g1 succeeds under the lock even when g_broken is selected with bad staged receipt.
    assert cli.main(["restore-generation", "--store", str(selector), str(g1)]) == 0
    assert selector.resolve() == g1.resolve()


def test_restore_reattests_only_when_expected_digest_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: restore re-attests without verifying the operator's expected digest."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    old_sha = _sha256_bytes(g0)
    g1 = _add_generation(gen_dir, "20261130T020000Z", ["g0", "g1"], journal_mode="WAL", previous=g0.name)
    _create_wal_sidecars(g1, held=True)
    _select(selector, g1)

    # Drift g0 so its receipt no longer matches.
    lift_database(g0)
    conn = sqlite3.connect(g0)
    try:
        conn.execute("INSERT INTO items VALUES ('drifted')")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    _create_wal_sidecars(g0, held=True)
    hold_database(g0)
    actual_sha = _sha256_bytes(g0)
    assert actual_sha != old_sha

    g0_receipt = generations.receipt_path(g0)
    before_bytes = g0_receipt.read_bytes()

    # Wrong expected digest refuses via CLI and leaves selector + receipt untouched.
    wrong_sha = ("a" if actual_sha[0] != "a" else "b") + actual_sha[1:]
    rc = cli.main(["restore-generation", "--store", str(selector), "--expect-sha256", wrong_sha, str(g0)])
    assert rc == 3
    assert selector.resolve() == g1.resolve()
    assert g0_receipt.read_bytes() == before_bytes

    # Malformed expected digest also refuses.
    rc_bad = cli.main(["restore-generation", "--store", str(selector), "--expect-sha256", "not-a-digest", str(g0)])
    assert rc_bad == 3
    assert selector.resolve() == g1.resolve()

    # Matching expected digest re-attests with a fresh published receipt carrying reattested_from_sha256.
    rc_ok = cli.main(["restore-generation", "--store", str(selector), "--expect-sha256", actual_sha, str(g0)])
    assert rc_ok == 0
    assert selector.resolve() == g0.resolve()
    updated = generations.read_receipt(g0)
    assert updated is not None
    assert updated["state"] == "published"
    assert updated["sha256"] == actual_sha
    assert updated["size_bytes"] == g0.stat().st_size
    assert updated["mode"] == "restore"
    assert updated["previous"] == g1.name
    assert updated["reattested_from_sha256"] == old_sha


def test_live_restore_refuses_receiptless_generation_with_mismatched_name_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: live restore selects receiptless bytes that disagree with the generation name."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    selected = _add_generation(gen_dir, "20261130T010000Z", ["selected"])
    _select(selector, selected)
    candidate = _add_generation(gen_dir, "20261130T020000Z", ["candidate"], with_receipt=False)
    digest = _sha256_bytes(candidate)
    wrong_sha12 = ("a" if digest[0] != "a" else "b") + digest[1:12]
    mismatched = candidate.rename(gen_dir / f"sources.20261130T020000Z-{wrong_sha12}.db")

    for expected in ([], ["--expect-sha256", digest]):
        assert cli.main(["restore-generation", "--store", str(selector), *expected, str(mismatched)]) == 3
        assert capsys.readouterr().err == "restore-generation refused: restore_generation_name_hash_mismatch\n"
        assert selector.resolve() == selected
        assert not generations.receipt_path(mismatched).exists()


def test_live_restore_selects_receiptless_generation_with_matching_name_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: live restore rejects a receiptless generation whose name matches its bytes."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    candidate = _add_generation(gen_dir, "20261130T020000Z", ["restored"], with_receipt=False)

    assert cli.main(["restore-generation", "--store", str(selector), str(candidate)]) == 0
    assert selector.resolve() == candidate
    receipt = generations.read_receipt(candidate)
    assert receipt is not None and receipt["state"] == "published"
    assert receipt["sha256"] == _sha256_bytes(candidate)
    with open_readonly(selector) as reader:
        assert reader.execute("SELECT value FROM items").fetchall() == [("restored",)]


def test_live_restore_of_wal_generation_requires_held_shm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: live WAL restore switches onto unreadable sidecarless WAL or unauthenticated WAL/journal bytes."""
    live_selector, live_gen_dir = _make_store(tmp_path, "live")
    monkeypatch.setattr(generations, "live_store_path", lambda: live_selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    g_del = _add_generation(live_gen_dir, "20261130T010000Z", ["del"], journal_mode="DELETE")
    g_wal = _add_generation(live_gen_dir, "20261130T020000Z", ["wal-base"], journal_mode="WAL", with_receipt=False)
    _select(live_selector, g_del)

    # 1. Live WAL restore with no -shm refuses.
    with generations.writer_lock(live_selector) as held, pytest.raises(generations.GenerationError) as no_shm:
        generations.publish_generation(g_wal, held, mode="restore")
    assert no_shm.value.reason == "restore_wal_without_sidecars"
    assert live_selector.resolve() == g_del.resolve()

    # 2. Live WAL restore with writable (unheld) -shm refuses.
    wal_file, shm_file = _create_wal_sidecars(g_wal, held=False)
    with generations.writer_lock(live_selector) as held, pytest.raises(generations.GenerationError) as unheld_shm:
        generations.publish_generation(g_wal, held, mode="restore")
    assert unheld_shm.value.reason == "restore_wal_without_sidecars"

    # 3. Live WAL restore with held -shm but missing -wal also refuses (fails mode=ro in a 0555 dir).
    shm_file.chmod(0o444)
    wal_file.unlink()
    with generations.writer_lock(live_selector) as held, pytest.raises(generations.GenerationError) as missing_wal:
        generations.publish_generation(g_wal, held, mode="restore")
    assert missing_wal.value.reason == "restore_wal_without_sidecars"

    # 4. Sol v3 F5: non-empty -wal that adds unauthenticated rows while main file digest still matches refuses.
    # Build a real non-empty WAL on a scratch copy without checkpointing, then pair with g_wal.
    wal_probe = tmp_path / "wal-probe.db"
    shutil.copyfile(g_wal, wal_probe)
    wal_probe.chmod(0o644)
    conn = sqlite3.connect(wal_probe)
    try:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO items VALUES ('unauthenticated-wal-row')")
        conn.commit()
        nonempty_wal = Path(f"{wal_probe}-wal").read_bytes()
        assert len(nonempty_wal) > 0
    finally:
        conn.close()
    wal_file.write_bytes(nonempty_wal)
    wal_file.chmod(0o444)
    with generations.writer_lock(live_selector) as held, pytest.raises(generations.GenerationError) as nonempty_exc:
        generations.publish_generation(g_wal, held, mode="restore")
    assert nonempty_exc.value.reason == "restore_wal_not_empty"

    # 5. Rollback -journal present refuses.
    wal_file.chmod(0o644)
    wal_file.write_bytes(b"")
    wal_file.chmod(0o444)
    journal_file = Path(f"{g_wal}-journal")
    journal_file.write_bytes(b"stale-journal")
    journal_file.chmod(0o444)
    with generations.writer_lock(live_selector) as held, pytest.raises(generations.GenerationError) as journal_exc:
        generations.publish_generation(g_wal, held, mode="restore")
    assert journal_exc.value.reason == "restore_journal_present"
    journal_file.unlink()

    # 6. Held -shm + held empty -wal on live selector succeeds and reads cleanly inside a 0555 directory.
    with generations.writer_lock(live_selector) as held:
        pub = generations.publish_generation(g_wal, held, mode="restore")
    assert pub.generation == g_wal
    assert live_selector.resolve() == g_wal.resolve()
    live_receipt = generations.read_receipt(g_wal)
    assert live_receipt is not None and live_receipt["sha256"] == _sha256_bytes(g_wal)

    ro_dir = tmp_path / "ro-probe"
    ro_dir.mkdir()
    for path in (g_wal, wal_file, shm_file):
        os.link(path, ro_dir / path.name)
    ro_dir.chmod(0o555)
    try:
        with open_readonly(ro_dir / g_wal.name) as reader:
            assert reader.execute("SELECT value FROM items").fetchall() == [("wal-base",)]
    finally:
        ro_dir.chmod(0o755)

    # 7. Non-live scratch tree (like restic restore) allows WAL with no sidecars and writes a fresh receipt.
    scratch_selector, scratch_gen_dir = _make_store(tmp_path, "scratch")
    scratch_wal = _add_generation(
        scratch_gen_dir, "20261130T030000Z", ["restored"], journal_mode="WAL", hold=False, with_receipt=False
    )
    with generations.writer_lock(scratch_selector, allow_missing=True) as held:
        scratch_pub = generations.publish_generation(scratch_wal, held, mode="restore")
    assert scratch_pub.generation == scratch_wal
    assert scratch_selector.resolve() == scratch_wal.resolve()
    scratch_receipt = generations.read_receipt(scratch_wal)
    assert scratch_receipt is not None and scratch_receipt["state"] == "published"
    assert scratch_receipt["sha256"] == _sha256_bytes(scratch_wal)


def test_restore_admits_with_metadata_margin_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: restore demands full copy+floor+WAL space instead of metadata margin, blocking rollback."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    _create_wal_sidecars(g0, held=True)
    g1 = _add_generation(gen_dir, "20261130T020000Z", ["g0", "g1"], journal_mode="WAL", previous=g0.name)
    _create_wal_sidecars(g1, held=True)
    _select(selector, g1)

    # Disk has 2 MiB free: far below default floor (10 GiB) + WAL ceiling (4 GiB), above 1 MiB restore margin.
    two_mib = 2 * 1024**2
    monkeypatch.setattr(generations.shutil, "disk_usage", lambda _path: _DiskUsage(100 * 1024**3, 99 * 1024**3, two_mib))
    with generations.writer_lock(selector) as held:
        pub = generations.publish_generation(g0, held, mode="restore")
    assert pub.generation == g0
    assert selector.resolve() == g0.resolve()

    # Below metadata margin (512 KiB < default 1 MiB) still refuses fail-closed.
    half_mib = 512 * 1024
    monkeypatch.setattr(generations.shutil, "disk_usage", lambda _path: _DiskUsage(100 * 1024**3, 99 * 1024**3, half_mib))
    with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as low:
        generations.publish_generation(g1, held, mode="restore")
    assert low.value.reason == "insufficient_free_space"
    assert selector.resolve() == g0.resolve()

    # Setting LU_SOURCES_RESTORE_MARGIN_BYTES overrides the margin cleanly.
    monkeypatch.setenv("LU_SOURCES_RESTORE_MARGIN_BYTES", str(256 * 1024))
    with generations.writer_lock(selector) as held:
        pub2 = generations.publish_generation(g1, held, mode="restore")
    assert pub2.generation == g1


def test_publish_hashes_only_after_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: publish hashes a writable candidate before holding it read-only."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    _select(selector, g0)

    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["g0", "g1"], journal_mode="WAL")
    assert not generations.is_held(candidate)

    observed_held_at_hash: list[bool] = []
    real_sha256 = hashlib.sha256

    def spy_sha256(*args: object, **kwargs: object) -> hashlib._Hash:
        observed_held_at_hash.append(generations.is_held(candidate))
        return real_sha256(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(generations.hashlib, "sha256", spy_sha256)
    with generations.writer_lock(selector) as held:
        pub = generations.publish_generation(
            candidate, held, mode="publish", now=datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
        )

    assert observed_held_at_hash, "expected publish_generation to hash candidate"
    assert all(observed_held_at_hash), f"candidate was hashed while writable: {observed_held_at_hash}"
    assert stat.S_IMODE(pub.generation.lstat().st_mode) == 0o444


def test_failure_at_replace_leaves_both_receipts_published_and_selector_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a pre-switch error leaves a staged receipt or destroys the retry candidate."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    _select(selector, g0)
    g_target = _add_generation(gen_dir, "20261130T020000Z", ["restore-target"])
    target_receipt_before = generations.receipt_path(g_target).read_bytes()
    initial_retained = set(gen_dir.iterdir())

    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["g0", "g1"], journal_mode="WAL")
    stamp = datetime(2026, 11, 30, 12, 5, 0, tzinfo=UTC)
    real_replace = os.replace

    def fail_selector_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == selector:
            target = selector.parent / os.readlink(src)
            for path in (g0, target):
                receipt = generations.read_receipt(path)
                assert receipt is not None and receipt["state"] == "published"
                assert receipt["sha256"] == _sha256_bytes(path)
            if target != g_target:
                assert not candidate.exists()
            raise OSError("injected selector replace failure")
        real_replace(src, dst)

    def fail_receipt_write(generation, payload):
        assert generation != g0
        assert not candidate.exists()
        raise OSError(errno.ENOSPC, "injected receipt write failure")

    for module, attribute, fault in (
        (generations.os, "replace", fail_selector_replace),
        (generations, "_write_receipt", fail_receipt_write),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(module, attribute, fault)
            with (
                generations.writer_lock(selector) as held,
                pytest.raises(generations.GenerationError, match="publish_failed_retryable"),
            ):
                generations.publish_generation(candidate, held, mode="publish", now=stamp)
        assert selector.resolve() == g0
        assert set(gen_dir.iterdir()) == initial_retained
        with contextlib.closing(open_readonly(candidate)) as connection:
            assert connection.execute("SELECT value FROM items ORDER BY rowid").fetchall() == [("g0",), ("g1",)]

    # Same invariant for restore when selector os.replace fails: both receipts remain published, selector unchanged.
    with monkeypatch.context() as patch:
        patch.setattr(generations.os, "replace", fail_selector_replace)
        with (
            generations.writer_lock(selector) as held,
            pytest.raises(generations.GenerationError, match="publish_failed_retryable"),
        ):
            generations.publish_generation(g_target, held, mode="restore")

    assert selector.resolve() == g0
    assert generations.read_receipt(g0)["state"] == "published"  # type: ignore[index]
    assert generations.read_receipt(g_target)["state"] == "published"  # type: ignore[index]
    assert generations.receipt_path(g_target).read_bytes() == target_receipt_before
    with generations.writer_lock(selector) as held:
        retry = generations.publish_generation(candidate, held, mode="publish", now=stamp)
    assert selector.resolve() == retry.generation
    assert retry.sha256 == _sha256_bytes(retry.generation)


@pytest.fixture
def publish_store(tmp_path, monkeypatch):
    selector, directory = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")
    previous = _add_generation(directory, "20261130T010000Z", ["previous"])
    _select(selector, previous)
    return selector, directory, previous


def test_seal_refuses_writable_fd_held_by_other_process(publish_store):
    """Defect class: a published inode can still be written through another process's fd."""
    selector, directory, previous = publish_store
    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["candidate"])
    script = (
        "import os, sys; fd = os.open(sys.argv[1], os.O_RDWR); "
        "print('ready', flush=True); sys.stdin.read(); os.close(fd)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(candidate)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 10)[0], "child did not open candidate"
        assert child.stdout.readline() == b"ready\n"
        with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as refusal:
            generations.publish_generation(candidate, held)
        assert refusal.value.reason == "stage_writable_handle_open"
        assert selector.resolve() == previous
        assert list(directory.glob("*.db")) == [previous]
    finally:
        child.kill()
        child.communicate(timeout=10)


def test_seal_refuses_change_between_seal_and_lease(publish_store, monkeypatch):
    """Defect class: journal, integrity or file identity changes after the writable SQLite check."""
    selector, directory, previous = publish_store
    real_fchmod = os.fchmod
    real_fcntl = fcntl.fcntl
    candidate = selector.parent / "candidate.db"
    for damage, reason in (
        ("mtime", "stage_changed_after_seal"),
        ("inode", "stage_changed_after_seal"),
        ("header", "stage_not_delete"),
        ("integrity", "stage_integrity_check_failed"),
        ("sidecar", "stage_sidecars_present"),
    ):
        _make_sqlite_file(candidate, ["candidate"])

        def inject(fd, command, argument=0, *, damage=damage):
            if command == fcntl.F_SETLEASE and argument == fcntl.F_RDLCK:
                info = candidate.stat()
                if damage == "mtime":
                    os.utime(candidate, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
                elif damage == "inode":
                    moved = candidate.with_suffix(".moved")
                    candidate.rename(moved)
                    shutil.copy2(moved, candidate)
                    moved.unlink()
                elif damage == "sidecar":
                    Path(f"{candidate}-journal").touch()
            return real_fcntl(fd, command, argument)

        def damage_before_hold(fd, mode, *, damage=damage):
            if damage in {"header", "integrity"}:
                info = candidate.stat()
                with candidate.open("r+b") as stream:
                    stream.seek(18 if damage == "header" else 100)
                    stream.write(b"\x02\x02" if damage == "header" else b"\0")
                os.utime(candidate, ns=(info.st_atime_ns, info.st_mtime_ns))
            real_fchmod(fd, mode)

        with monkeypatch.context() as patch:
            patch.setattr(fcntl, "fcntl", inject)
            patch.setattr(os, "fchmod", damage_before_hold)
            with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as refusal:
                generations.publish_generation(candidate, held)
        assert refusal.value.reason == reason
        assert selector.resolve() == previous
        assert list(directory.glob("*.db")) == [previous]
        candidate.unlink()


def test_seal_refuses_busy_checkpoint(publish_store):
    """Defect class: an active WAL snapshot prevents a complete truncate checkpoint."""
    selector, directory, previous = publish_store
    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["before"], journal_mode="WAL")
    with (
        contextlib.closing(open_readonly(candidate)) as reader,
        contextlib.closing(sqlite3.connect(candidate)) as writer,
    ):
        reader.execute("BEGIN")
        assert reader.execute("SELECT value FROM items").fetchall() == [("before",)]
        writer.execute("INSERT INTO items VALUES ('after')")
        writer.commit()
        with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as refusal:
            generations.publish_generation(candidate, held)
        assert refusal.value.reason == "stage_checkpoint_busy"
        assert reader.execute("SELECT value FROM items").fetchall() == [("before",)]
        assert selector.resolve() == previous
        assert list(directory.glob("*.db")) == [previous]


def test_sealed_generation_has_delete_header_and_no_sidecars(publish_store):
    """Defect class: a new held generation still depends on SQLite companion files."""
    selector, _directory, previous = publish_store
    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["candidate"])
    with generations.writer_lock(selector) as held:
        publication = generations.publish_generation(candidate, held)
    assert selector.resolve() == publication.generation
    assert publication.generation.read_bytes()[18:20] == b"\x01\x01"
    assert stat.S_IMODE(publication.generation.stat().st_mode) == 0o444
    assert publication.previous == previous
    assert not list(publication.generation.parent.glob(f"{publication.generation.name}-*"))
    assert not candidate.exists()
    receipt = generations.read_receipt(publication.generation)
    assert receipt is not None and receipt["state"] == "published"
    assert receipt["sha256"] == _sha256_bytes(publication.generation)


def test_direct_publisher_wal_candidate_published_as_delete(publish_store):
    """Defect class: the direct publisher rejects or loses committed pages that are still in WAL."""
    selector, _directory, _previous = publish_store
    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["checkpointed"], journal_mode="WAL")
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os, sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
                "db.execute(\"INSERT INTO items VALUES ('only in WAL')\"); db.commit(); os._exit(0)"
            ),
            str(candidate),
        ],
        check=True,
        timeout=10,
    )
    assert Path(f"{candidate}-wal").stat().st_size > 0
    with generations.writer_lock(selector) as held:
        publication = generations.publish_generation(candidate, held)
    with contextlib.closing(open_readonly(selector)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert connection.execute("SELECT value FROM items ORDER BY rowid").fetchall() == [
            ("checkpointed",),
            ("only in WAL",),
        ]
    assert publication.sha256 == _sha256_bytes(publication.generation)
    assert not list(candidate.parent.glob(f"{candidate.name}-*"))
    assert not list(publication.generation.parent.glob(f"{publication.generation.name}-*"))


def test_dir_fsync_failure_after_replace_reports_not_durable_exit_4(publish_store, monkeypatch, capsys):
    """Defect class: a selector moved on disk but the CLI cannot confirm its directory entry is durable."""
    selector, directory, previous = publish_store
    target = _add_generation(directory, "20261130T020000Z", ["restore"])
    receipts = {path: generations.receipt_path(path).read_bytes() for path in (previous, target)}
    real_fsync_path = generations._fsync_path

    def fail_after_switch(path, *, directory=False):
        if directory and path == selector.parent and selector.resolve() == target:
            raise OSError(errno.EIO, "injected selector directory fsync failure")
        real_fsync_path(path, directory=directory)

    monkeypatch.setattr(generations, "_fsync_path", fail_after_switch)
    assert cli.main(["restore-generation", "--store", str(selector), str(target)]) == 4
    report = capsys.readouterr()
    assert "selector_switch_not_durable" in report.err
    assert report.out == ""
    assert selector.resolve() == target
    assert {path: generations.receipt_path(path).read_bytes() for path in (previous, target)} == receipts

    candidate = selector.parent / "candidate.db"
    for failure, expected in (
        (OSError(errno.EIO, "injected fsync failure"), generations.SelectorSwitchNotDurable),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ):
        prior = selector.resolve()
        prior_receipt = generations.receipt_path(prior).read_bytes()
        _make_sqlite_file(candidate, [type(failure).__name__])

        def fail_after_publish(path, *, directory=False, prior=prior, failure=failure):
            if directory and path == selector.parent and selector.resolve() != prior:
                raise failure
            real_fsync_path(path, directory=directory)

        monkeypatch.setattr(generations, "_fsync_path", fail_after_publish)
        with generations.writer_lock(selector) as held, pytest.raises(expected):
            generations.publish_generation(candidate, held)
        selected = selector.resolve()
        assert selected != prior
        result = generations.read_receipt(selected)
        assert result is not None and result["state"] == "published" and result["sha256"] == _sha256_bytes(selected)
        assert generations.receipt_path(prior).read_bytes() == prior_receipt
        assert not candidate.exists()


def test_recovery_removes_stage_link_and_receipt_temporaries_keeps_orphans(publish_store, caplog):
    """Defect class: crash cleanup leaves transient names or removes an unselected generation."""
    selector, directory, previous = publish_store
    orphan = _add_generation(directory, "20261130T020000Z", ["orphan"], with_receipt=False)
    staged_orphan = _add_generation(directory, "20261130T030000Z", ["staged orphan"], receipt_state="staged")
    stage = selector.parent / ".sources-staging.0123456789abcdef.db"
    selector_temp = selector.with_name(".sources.db.0123456789ab.link")
    receipt_temp = directory / f".{previous.name}.receipt.json.01234567.tmp"
    sidecar = Path(f"{stage}-wal")
    for path in (stage, sidecar, receipt_temp):
        path.write_bytes(b"interrupted")
    selector_temp.symlink_to(orphan.relative_to(selector.parent))
    with generations.writer_lock(selector):
        assert all(not os.path.lexists(path) for path in (stage, sidecar, receipt_temp, selector_temp))
        assert selector.resolve() == previous
        assert orphan.is_file() and generations.read_receipt(orphan) is None
        receipt = generations.read_receipt(staged_orphan)
        assert receipt is not None and receipt["state"] == "staged"
    for path in (orphan, staged_orphan):
        assert any("orphan_generation" in msg and path.name in msg for msg in caplog.messages)


def test_recovery_refuses_on_fsync_failure(publish_store, monkeypatch):
    """Defect class: lock acquisition admits another writer after a directory durability failure."""
    selector, directory, previous = publish_store
    stage = selector.parent / ".sources-staging.0123456789abcdef.db"
    stage.write_bytes(b"interrupted")
    real_fsync_path = generations._fsync_path
    for fail_path in (selector.parent, directory):

        def fail_fsync(path, *, directory=False, fail_path=fail_path):
            if directory and path == fail_path:
                raise OSError(errno.EIO, "injected recovery fsync failure")
            real_fsync_path(path, directory=directory)

        with monkeypatch.context() as patch:
            patch.setattr(generations, "_fsync_path", fail_fsync)
            with pytest.raises(generations.GenerationError) as refusal, generations.writer_lock(selector):
                pytest.fail("unhealthy filesystem admitted a writer")
        assert refusal.value.reason == "store_fs_unhealthy"
        assert stage.is_file()
        assert selector.resolve() == previous
    with generations.writer_lock(selector):
        assert not stage.exists()


def test_legacy_staged_selected_receipt_verified_then_published(publish_store):
    """Defect class: recovery yields the lock while the selected generation has a staged receipt."""
    selector, _directory, previous = publish_store
    _write_published_receipt(previous, state="staged")
    original = generations.read_receipt(previous)
    with generations.writer_lock(selector):
        assert original is not None
        assert generations.read_receipt(previous) == {**original, "state": "published"}
        assert selector.resolve() == previous


def test_pinned_reader_second_connection_after_switch_keeps_generation(publish_store):
    """Defect class: an open reader and a later connection to its pin see different generations."""
    selector, _directory, _previous = publish_store
    with generations.writer_lock(selector) as held:
        first_stage = selector.parent / "first.db"
        _make_sqlite_file(first_stage, ["pinned"])
        first = generations.publish_generation(first_stage, held)
    with generations.one_generation(), contextlib.ExitStack() as readers:
        pin = generations.reader_pin()
        assert pin is not None
        pin.generation = selector.resolve()
        original = readers.enter_context(contextlib.closing(open_readonly(pin.generation)))
        assert original.execute("SELECT value FROM items").fetchall() == [("pinned",)]

        with generations.writer_lock(selector) as held:
            second_stage = selector.parent / "second.db"
            _make_sqlite_file(second_stage, ["current"])
            second = generations.publish_generation(second_stage, held)
        assert selector.resolve() == second.generation
        pinned = readers.enter_context(contextlib.closing(open_readonly(pin.generation)))
        current = readers.enter_context(contextlib.closing(open_readonly(selector)))
        assert pinned.execute("SELECT value FROM items").fetchall() == [("pinned",)]
        assert original.execute("SELECT value FROM items").fetchall() == [("pinned",)]
        assert current.execute("SELECT value FROM items").fetchall() == [("current",)]
        assert not list(first.generation.parent.glob(f"{first.generation.name}-*"))
