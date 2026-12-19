"""Exercise generation publication, recovery and restore with scratch stores."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import hashlib
import itertools
import json
import os
import selectors
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
from collections import namedtuple
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lu_machinery.api.resilience import connect_sqlite
from lu_machinery.lib import readonly_sqlite
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.storage import cli, generation_backups, generations, topology
from lu_machinery.storage.topology import GENERATIONS_DIRNAME, SELECTOR_NAME
from lu_machinery.storage.wal_permissions import StorePermissionRefused, hold_database, lift_database
from tests.wait_helpers import wait_until

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])
_REAL_LIVE_STORE_PATH = topology.live_store_path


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
        hold_database(gen, allow_store_file=True)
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
    lift_database(g0, allow_store_file=True)
    conn = sqlite3.connect(g0)
    try:
        conn.execute("INSERT INTO items VALUES ('drifted-row')")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    _create_wal_sidecars(g0, held=True)
    hold_database(g0, allow_store_file=True)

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
    lift_database(g0, allow_store_file=True)
    conn = sqlite3.connect(g0)
    try:
        conn.execute("INSERT INTO items VALUES ('drifted')")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    _create_wal_sidecars(g0, held=True)
    hold_database(g0, allow_store_file=True)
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
    monkeypatch.setattr(topology, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv("LU_SOURCES_STAGE_GROWTH_BYTES", "0")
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
        with selectors.PollSelector() as poller:
            poller.register(child.stdout, selectors.EVENT_READ)
            assert poller.select(10), "child did not open candidate"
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


def test_store_writer_committed_row_then_exception_keeps_old_hash_and_selector(publish_store):
    """Defect class: a committed write inside store_writer mutates the published generation on exception."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    with pytest.raises(RuntimeError, match="abort after commit"), generations.store_writer(selector) as stage:
        assert stage != previous and stage != selector
        with contextlib.closing(sqlite3.connect(stage)) as conn:
            conn.execute("INSERT INTO items VALUES ('committed-then-aborted')")
            conn.commit()
        raise RuntimeError("abort after commit")
    assert selector.resolve() == previous
    assert _sha256_bytes(previous) == before_hash
    assert stat.S_IMODE(previous.lstat().st_mode) == 0o444
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items").fetchall() == [("previous",)]


def test_child_nonzero_after_commit_discards_stage(publish_store):
    """Defect class: storage write publishes committed stage rows when the child exits non-zero."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    child_code = (
        "import sqlite3, sys\n"
        "from pathlib import Path\n"
        "from lu_machinery.storage import generations\n"
        "sel = Path(sys.argv[1])\n"
        "with generations.store_writer(sel) as stage:\n"
        "    c = sqlite3.connect(stage)\n"
        "    c.execute(\"INSERT INTO items VALUES ('child-aborted')\")\n"
        "    c.commit()\n"
        "    c.close()\n"
        "sys.exit(7)\n"
    )
    rc = cli.main(["write", "--store", str(selector), "--", sys.executable, "-c", child_code, str(selector)])
    assert rc == 7
    assert selector.resolve() == previous
    assert _sha256_bytes(previous) == before_hash
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items").fetchall() == [("previous",)]


def test_escaped_setsid_descendant_with_writable_fd_blocks_publish(publish_store, capsys):
    """Defect class: an escaped setsid descendant holding a writable stage fd still allows publish."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    grandchild_pid: int | None = None
    peer: socket.socket | None = None
    try:
        grandchild_code = (
            "import os, socket, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR)\n"
            "sock = socket.create_connection(('127.0.0.1', int(sys.argv[2])), timeout=10)\n"
            "sock.sendall(f'{os.getpid()}\\n'.encode())\n"
            "print('ready', flush=True)\n"
            "sock.recv(1)\n"
            "os.close(fd)\n"
        )
        parent_code = (
            "import selectors, sqlite3, subprocess, sys\n"
            "from pathlib import Path\n"
            "from lu_machinery.storage import generations\n"
            "sel = Path(sys.argv[1])\n"
            "port = sys.argv[2]\n"
            "gc_code = sys.argv[3]\n"
            "with generations.store_writer(sel) as stage:\n"
            "    c = sqlite3.connect(stage)\n"
            "    c.execute(\"INSERT INTO items VALUES ('escaped')\")\n"
            "    c.commit()\n"
            "    c.close()\n"
            "    gc = subprocess.Popen(\n"
            "        [sys.executable, '-c', gc_code, str(stage), port],\n"
            "        start_new_session=True,\n"
            "        stdout=subprocess.PIPE,\n"
            "        stdin=subprocess.DEVNULL,\n"
            "        close_fds=True,\n"
            "    )\n"
            "    assert gc.stdout is not None\n"
            "    with selectors.PollSelector() as selector:\n"
            "        selector.register(gc.stdout, selectors.EVENT_READ)\n"
            "        assert selector.select(10)\n"
            "    assert gc.stdout.readline() == b'ready\\n'\n"
            "    gc.stdout.close()\n"
        )
        rc = cli.main(
            [
                "write",
                "--store",
                str(selector),
                "--",
                sys.executable,
                "-c",
                parent_code,
                str(selector),
                str(port),
                grandchild_code,
            ]
        )
        err = capsys.readouterr().err
        assert rc == 3
        assert "stage_writable_handle_open" in err
        assert selector.resolve() == previous
        assert _sha256_bytes(previous) == before_hash
        assert list(directory.glob("*.db")) == [previous]
        assert not list(selector.parent.glob(".sources-staging.*"))

        server.settimeout(5.0)
        peer, _ = server.accept()
        peer.settimeout(5.0)
        grandchild_pid = int(peer.recv(64).decode().strip())
    finally:
        if peer is not None:
            peer.close()
        server.close()
        if grandchild_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(grandchild_pid, signal.SIGKILL)


def _process_dead(pid: int) -> bool:
    """Return True when ``pid`` is absent or a zombie/dead task awaiting reaping."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    if not Path("/proc/self/stat").exists():
        return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)
    except (FileNotFoundError, ProcessLookupError):
        return True
    except PermissionError:
        return False
    if len(fields) != 2:
        return False
    tokens = fields[1].split()
    return bool(tokens) and tokens[0] in {b"Z", b"X"}


def test_timeout_kills_process_group(publish_store, capsys):
    """Defect class: storage write --timeout leaves process-group descendants alive or publishes partial writes."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(2)
    port = server.getsockname()[1]
    pids: list[int] = []
    peers: list[socket.socket] = []
    try:
        grandchild_code = (
            "import os, socket, sys\n"
            "sock = socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=10)\n"
            "sock.sendall(f'{os.getpid()}\\n'.encode())\n"
            "print('gc-ready', flush=True)\n"
            "sock.recv(1)\n"
        )
        parent_code = (
            "import os, selectors, socket, sqlite3, subprocess, sys\n"
            "from pathlib import Path\n"
            "from lu_machinery.storage import generations\n"
            "sel = Path(sys.argv[1])\n"
            "port = sys.argv[2]\n"
            "gc_code = sys.argv[3]\n"
            "with generations.store_writer(sel) as stage:\n"
            "    c = sqlite3.connect(stage)\n"
            "    c.execute(\"INSERT INTO items VALUES ('timed-out')\")\n"
            "    c.commit()\n"
            "    c.close()\n"
            "    gc = subprocess.Popen(\n"
            "        [sys.executable, '-c', gc_code, port],\n"
            "        stdout=subprocess.PIPE,\n"
            "        stdin=subprocess.DEVNULL,\n"
            "    )\n"
            "    assert gc.stdout is not None\n"
            "    with selectors.PollSelector() as selector:\n"
            "        selector.register(gc.stdout, selectors.EVENT_READ)\n"
            "        assert selector.select(10)\n"
            "    assert gc.stdout.readline() == b'gc-ready\\n'\n"
            "    sock = socket.create_connection(('127.0.0.1', int(port)), timeout=10)\n"
            "    sock.sendall(f'{os.getpid()}\\n'.encode())\n"
            "    sock.recv(1)\n"
        )
        rc = cli.main(
            [
                "write",
                "--store",
                str(selector),
                "--timeout",
                "1.0",
                "--",
                sys.executable,
                "-c",
                parent_code,
                str(selector),
                str(port),
                grandchild_code,
            ]
        )
        assert rc == 124
        assert "stage is discarded" in capsys.readouterr().err
        assert selector.resolve() == previous
        assert _sha256_bytes(previous) == before_hash
        assert list(directory.glob("*.db")) == [previous]
        assert not list(selector.parent.glob(".sources-staging.*"))

        server.settimeout(5.0)
        for _ in range(2):
            conn, _ = server.accept()
            peers.append(conn)
            conn.settimeout(5.0)
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(64)
                assert chunk, "expected PID line before EOF"
                data += chunk
            pids.append(int(data.decode().strip()))
            # SIGKILL closes the remote socket fd; EOF confirms exit started,
            # and _process_dead treats an unreaped zombie (state Z/X) as dead.
            assert conn.recv(1) == b""
        for pid in pids:
            wait_until(functools.partial(_process_dead, pid), timeout=5.0, message=f"process {pid} to exit")
    finally:
        for conn in peers:
            conn.close()
        server.close()
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_inherited_child_writes_stage_never_publishes(publish_store, tmp_path):
    """Defect class: an inherited child publishes prematurely or writes directly to the selected generation."""
    selector, _directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    marker = tmp_path / "child-report.txt"
    child_code = (
        "import os, sqlite3, sys\n"
        "from pathlib import Path\n"
        "from lu_machinery.lib.readonly_sqlite import open_readonly\n"
        "from lu_machinery.storage import generations\n"
        "sel = Path(sys.argv[1])\n"
        "prev = Path(sys.argv[2])\n"
        "report = Path(sys.argv[3])\n"
        "expected_stage = Path(os.environ['LU_SOURCES_STAGING']).resolve()\n"
        "with generations.store_writer(sel) as stage:\n"
        "    assert stage.resolve() == expected_stage and stage.resolve() != prev.resolve()\n"
        "    c = sqlite3.connect(stage)\n"
        "    c.execute(\"INSERT INTO items VALUES ('from-child')\")\n"
        "    c.commit()\n"
        "    c.close()\n"
        "assert sel.resolve() == prev.resolve(), 'child published instead of parent'\n"
        "with open_readonly(prev) as reader:\n"
        "    assert reader.execute('SELECT value FROM items').fetchall() == [('previous',)]\n"
        "report.write_text('child-wrote-stage-only')\n"
    )
    rc = cli.main(
        [
            "write",
            "--store",
            str(selector),
            "--",
            sys.executable,
            "-c",
            child_code,
            str(selector),
            str(previous),
            str(marker),
        ]
    )
    assert rc == 0
    assert marker.read_text() == "child-wrote-stage-only"
    published = selector.resolve()
    assert published != previous
    assert _sha256_bytes(previous) == before_hash
    assert not list(selector.parent.glob(".sources-staging.*"))
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items ORDER BY rowid").fetchall() == [
            ("previous",),
            ("from-child",),
        ]


def test_stage_classified_tracked_and_guarded(publish_store, tmp_path, monkeypatch):
    """Defect class: stages escape classification, connection tracking, data-dir resolution, or lock guards."""
    selector, _directory, previous = publish_store
    stage = selector.parent / ".sources-staging.0123456789abcdef.db"
    stage.write_bytes(b"placeholder")

    # 1. Classification, corpus name, data dir, and guard without a lock.
    ref = topology.store_kind(stage)
    assert ref == topology.StoreRef("stage", selector, selector.parent)
    assert readonly_sqlite.corpus_database_name(stage) == "sources.db"
    assert topology.store_data_dir(stage) == selector.parent.resolve()
    assert readonly_sqlite.writable_store_refusal(stage) == "writer_lock_not_held"
    with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused):
        readonly_sqlite.refuse_writable_corpus_database(stage)

    # 2. Classifying a non-store path never opens the live store header (P1 residual).
    live_root = tmp_path / "live-header-check"
    (live_root / ".git").mkdir(parents=True)
    (live_root / "data").mkdir()
    live_db = live_root / "data" / "sources.db"
    live_db.write_bytes(b"not-a-header-read")
    live_db.chmod(0o000)
    real_open = Path.open

    def forbid_live_open(self: Path, *args: object, **kwargs: object):
        if self.resolve() == live_db.resolve():
            pytest.fail("store_kind opened the live store header")
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    try:
        with monkeypatch.context() as patch:
            patch.setenv("LU_PRODUCT_ROOT", str(live_root))
            patch.setattr(topology, "live_store_path", _REAL_LIVE_STORE_PATH.__wrapped__)
            patch.setattr(Path, "open", forbid_live_open)
            unrelated = tmp_path / "unrelated.db"
            unrelated.write_bytes(b"x")
            assert topology.store_kind(unrelated) == topology.StoreRef("other")
    finally:
        live_db.chmod(0o644)

    # 3. Direct stage naming is refused by store_writer; wrong stage refused under lock; tracked connections close before seal.
    with pytest.raises(generations.GenerationError) as direct_err, generations.store_writer(stage):
        pytest.fail("store_writer accepted a stage directly")
    assert direct_err.value.reason == "stage_named_directly"

    with generations.writer_lock(selector):
        # Owner acquisition recovers any stray stage left outside a session.
        assert not stage.exists()
        stage.write_bytes(b"placeholder")
        try:
            assert readonly_sqlite.writable_store_refusal(stage) == "not_staging_target"
        finally:
            stage.unlink()

    tracked_conn: sqlite3.Connection | None = None
    with generations.store_writer(selector) as active_stage:
        assert readonly_sqlite.writable_store_refusal(active_stage) is None
        other_stage = selector.parent / ".sources-staging.fedcba9876543210.db"
        other_stage.write_bytes(b"other")
        try:
            assert readonly_sqlite.writable_store_refusal(other_stage) == "not_staging_target"
        finally:
            other_stage.unlink()
        tracked_conn = sqlite3.connect(active_stage)
        generations.track_connection(active_stage, tracked_conn)
        tracked_conn.execute("INSERT INTO items VALUES ('tracked-open')")
        tracked_conn.commit()
        # Deliberately leave tracked_conn open; store_writer must close it before sealing/lease.
    assert tracked_conn is not None
    with pytest.raises(sqlite3.ProgrammingError):
        tracked_conn.execute("SELECT 1")
    assert selector.resolve() != previous
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items ORDER BY rowid").fetchall() == [
            ("previous",),
            ("tracked-open",),
        ]


def test_selector_request_resolves_to_stage_during_session(tmp_path, monkeypatch):
    """Defect class: resolve_store_for_write returns the selector/generation instead of the active stage."""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    data = root / "data"
    gen_dir = data / GENERATIONS_DIRNAME
    gen_dir.mkdir(parents=True)
    selector = data / SELECTOR_NAME
    previous = _add_generation(gen_dir, "20261130T010000Z", ["seed"])
    _select(selector, previous)
    before_hash = _sha256_bytes(previous)
    monkeypatch.setattr(topology, "_store_locality", lambda _path: "local")
    monkeypatch.setattr(topology, "live_store_path", lambda: selector)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv("LU_SOURCES_STAGE_GROWTH_BYTES", "0")

    request = topology._prepare_store_write_target("sources", root, intent="update", env={})
    assert isinstance(request, topology.ExplicitStoreWriteTarget)
    assert topology.resolve_store_for_write("sources", root, intent="update", target=request) == topology.StoreRefusal(
        "sources", "writer_lock_not_held"
    )
    with generations.store_writer(selector) as stage:
        binding = topology.resolve_store_for_write("sources", root, intent="update", target=request)
        assert isinstance(binding, topology.WriteStoreBinding)
        assert binding.path == stage.resolve()
        assert binding.sqlite_uri == stage.resolve().as_uri() + "?mode=rw"
        with contextlib.closing(sqlite3.connect(binding.sqlite_uri, uri=True)) as conn:
            conn.execute("INSERT INTO items VALUES ('via-binding')")
            conn.commit()
    assert topology.resolve_store_for_write("sources", root, intent="update", target=request) == topology.StoreRefusal(
        "sources", "writer_lock_not_held"
    )
    assert selector.resolve() != previous
    assert _sha256_bytes(previous) == before_hash
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items ORDER BY rowid").fetchall() == [
            ("seed",),
            ("via-binding",),
        ]


def test_raw_rw_open_of_selected_refused(publish_store, monkeypatch):
    """Defect class: a writer opens the selected generation or selector read-write directly."""
    selector, _directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    monkeypatch.setattr(readonly_sqlite, "_stack_refusal", lambda _factory: None)

    for target in (selector, previous):
        assert readonly_sqlite.writable_store_refusal(target) == "selected_generation_immutable"
        with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
            readonly_sqlite.refuse_writable_corpus_database(target)

    with generations.store_writer(selector):
        for target in (selector, previous):
            assert readonly_sqlite.writable_store_refusal(target) == "selected_generation_immutable"
            with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                readonly_sqlite.refuse_writable_corpus_database(target)
        if os.geteuid() != 0:
            with pytest.raises(PermissionError):
                os.open(previous, os.O_RDWR)
            with pytest.raises(sqlite3.OperationalError):
                conn = sqlite3.connect(previous.as_uri() + "?mode=rw", uri=True)
                try:
                    conn.execute("INSERT INTO items VALUES ('illegal')")
                finally:
                    conn.close()
    assert _sha256_bytes(previous) == before_hash


@pytest.mark.parametrize(
    "case",
    [
        "unselected_and_uris",
        "generation_aliases",
        "pre_bootstrap_live_file",
    ],
)
def test_sources_store_aliases_unselected_and_pre_bootstrap_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Defect class: an alias or unselected generation of the Sources store opens writable."""
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.STAGE_GROWTH_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    if case == "pre_bootstrap_live_file":
        live = tmp_path / "preboot" / "data" / SELECTOR_NAME
        live.parent.mkdir(parents=True)
        _make_sqlite_file(live, ["legacy"])
        before_hash = _sha256_bytes(live)
        live_alias = tmp_path / "legacy-alias.db"
        live_alias.symlink_to(live)
        monkeypatch.setattr(topology, "live_store_path", lambda: live)
        monkeypatch.setattr(generations, "live_store_path", lambda: live)

        assert topology.store_kind(live) == topology.StoreRef("legacy_live", live, live.parent)
        assert topology.store_kind(live_alias) == topology.StoreRef("legacy_live", live, live.parent)
        assert readonly_sqlite.corpus_database_name(live) == SELECTOR_NAME
        assert readonly_sqlite.corpus_database_name(live_alias) == SELECTOR_NAME

        with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match=r"corpus database sources\.db"):
            readonly_sqlite.refuse_writable_corpus_database(live)
        with contextlib.closing(connect_sqlite(live.as_uri() + "?mode=ro", uri=True)) as reader:
            assert reader.execute("SELECT value FROM items").fetchall() == [("legacy",)]

        monkeypatch.setattr(readonly_sqlite, "_stack_refusal", lambda _factory: None)
        for target in (live, live_alias):
            assert readonly_sqlite.writable_store_refusal(target) == "selected_generation_immutable"
            for database, uri_flag in (
                (str(target), False),
                (target.as_uri(), False),
                (target.as_uri(), True),
                (target.as_uri() + "?mode=rw", True),
            ):
                with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                    connect_sqlite(database, uri=uri_flag)

        with generations.writer_lock(live):
            assert readonly_sqlite.writable_store_refusal(live) == "selected_generation_immutable"
            with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                connect_sqlite(str(live))

        with pytest.raises(generations.GenerationError) as legacy_err, generations.store_writer(live):
            pytest.fail("store_writer accepted pre-bootstrap regular live file")
        assert legacy_err.value.reason == "selector_is_regular_file"

        unrelated = tmp_path / "fixture" / SELECTOR_NAME
        unrelated.parent.mkdir()
        assert topology.store_kind(unrelated) == topology.StoreRef("other")
        assert readonly_sqlite.writable_store_refusal(unrelated) is None
        with contextlib.closing(connect_sqlite(str(unrelated))) as conn:
            conn.execute("CREATE TABLE synthetic (id INTEGER)")
            conn.commit()
        assert unrelated.is_file()
        assert _sha256_bytes(live) == before_hash
        return

    selector, directory = _make_store(tmp_path)
    monkeypatch.setattr(topology, "live_store_path", lambda: selector)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    old = _add_generation(directory, "20261130T010000Z", ["old"])
    current = _add_generation(directory, "20261130T020000Z", ["current"], previous=old.name)
    _select(selector, current)
    old_hash = _sha256_bytes(old)
    current_hash = _sha256_bytes(current)

    if case == "unselected_and_uris":
        with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match=r"corpus database sources\.db"):
            readonly_sqlite.refuse_writable_corpus_database(old)

        for target, expected in ((current, "current"), (old, "old")):
            with contextlib.closing(connect_sqlite(target.as_uri() + "?mode=ro", uri=True)) as reader:
                assert reader.execute("SELECT value FROM items").fetchall() == [(expected,)]

        monkeypatch.setattr(readonly_sqlite, "_stack_refusal", lambda _factory: None)
        for target in (selector, old, current):
            assert generations.writable_open_refusal(target) == "selected_generation_immutable"

        writable_targets = (
            (str(old), False),
            (old.as_uri(), False),
            (old.as_uri(), True),
            (old.as_uri() + "?mode=rw", True),
            (current.as_uri(), False),
            (current.as_uri(), True),
            (current.as_uri() + "?mode=rw", True),
            (current.as_uri() + "?mode=ro", False),
            (current.as_uri() + "?mode=ro&mode=rw", True),
            (selector.as_uri(), False),
            (selector.as_uri() + "?mode=rw", True),
        )
        for database, uri_flag in writable_targets:
            with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                connect_sqlite(database, uri=uri_flag)

        with generations.writer_lock(selector):
            for target in (selector, current, old):
                assert generations.writable_open_refusal(target) == "selected_generation_immutable"
            with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                connect_sqlite(old.as_uri() + "?mode=rw", uri=True)

        with generations.store_writer(selector):
            assert generations.writable_open_refusal(old) == "selected_generation_immutable"
            with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                connect_sqlite(str(old))

        for gen in (old, current):
            with pytest.raises(generations.GenerationError) as direct_err, generations.store_writer(gen):
                pytest.fail(f"store_writer accepted generation {gen.name} directly")
            assert direct_err.value.reason == "generation_named_directly"
    else:
        named_vesum = tmp_path / "vesum.db"
        named_vesum.symlink_to(current)
        other_alias = tmp_path / "alias.db"
        other_alias.symlink_to(old)
        linked_parent = tmp_path / "linked-generations"
        linked_parent.symlink_to(directory)
        aliases = (named_vesum, other_alias, linked_parent / current.name, linked_parent / old.name)

        monkeypatch.setattr(readonly_sqlite, "_stack_refusal", lambda _factory: None)
        for alias in aliases:
            assert readonly_sqlite.corpus_database_name(alias) == SELECTOR_NAME
            assert readonly_sqlite.corpus_database_name(alias.as_uri()) == SELECTOR_NAME
            assert readonly_sqlite.corpus_database_name(alias.as_uri() + "?mode=rw") == SELECTOR_NAME
            assert readonly_sqlite.writable_store_refusal(alias) == "selected_generation_immutable"
            for database, uri_flag in (
                (str(alias), False),
                (alias.as_uri(), False),
                (alias.as_uri(), True),
                (alias.as_uri() + "?mode=rw", True),
            ):
                with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                    connect_sqlite(database, uri=uri_flag)
            with pytest.raises(generations.GenerationError) as direct_err, generations.store_writer(alias):
                pytest.fail(f"store_writer accepted generation alias {alias.name} directly")
            assert direct_err.value.reason == "generation_named_directly"

        with generations.store_writer(selector):
            for alias in aliases:
                assert readonly_sqlite.writable_store_refusal(alias) == "selected_generation_immutable"
                with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match="selected_generation_immutable"):
                    connect_sqlite(str(alias))

        outside = tmp_path / old.name
        assert readonly_sqlite.corpus_database_name(outside) is None
        assert readonly_sqlite.writable_store_refusal(outside) is None

    assert _sha256_bytes(old) == old_hash
    assert _sha256_bytes(current) == current_hash


def test_storage_lift_store_refused(publish_store, tmp_path, capsys):
    """Defect class: storage lift/hold or direct wal_permissions helpers make a published generation writable."""
    selector, _directory, previous = publish_store
    stage = selector.parent / ".sources-staging.0123456789abcdef.db"
    stage.write_bytes(b"stage")
    for command, operation in (("lift", lift_database), ("hold", hold_database)):
        for target in (selector, previous, stage):
            with pytest.raises(StorePermissionRefused) as helper_refused:
                operation(target)
            assert helper_refused.value.reason == "selected_generation_immutable"
            rc = cli.main([command, str(target)])
            assert rc == 3
            assert "selected_generation_immutable" in capsys.readouterr().err
    assert stat.S_IMODE(previous.lstat().st_mode) == 0o444

    # Non-boolean publisher flag fails closed before touching any file.
    with pytest.raises(TypeError):
        lift_database(previous, allow_store_file="yes")  # type: ignore[arg-type]
    assert stat.S_IMODE(previous.lstat().st_mode) == 0o444

    # A plain database whose -wal companion is a hard link to a generation is also refused before chmod.
    decoy = tmp_path / "decoy.db"
    decoy.write_bytes(b"decoy")
    decoy.chmod(0o600)
    decoy_wal = Path(f"{decoy}-wal")
    decoy_wal.hardlink_to(previous)
    try:
        for operation in (lift_database, hold_database):
            with pytest.raises(StorePermissionRefused) as companion_refused:
                operation(decoy)
            assert companion_refused.value.reason in {"selected_generation_immutable", "store_alias"}
        assert stat.S_IMODE(decoy.lstat().st_mode) == 0o600
        assert stat.S_IMODE(previous.lstat().st_mode) == 0o444
    finally:
        decoy_wal.unlink()

    # The publisher's explicit flag allows lifting and re-holding a generation file.
    assert lift_database(previous, allow_store_file=True) == [previous]
    assert stat.S_IMODE(previous.lstat().st_mode) == 0o644
    assert hold_database(previous, allow_store_file=True) == [previous]
    assert stat.S_IMODE(previous.lstat().st_mode) == 0o444

    with pytest.raises(TypeError):
        generations.writer_lock(selector, lift=True)  # type: ignore[call-arg]
    stage.unlink()


def test_noop_session_publishes_nothing(publish_store):
    """Defect class: a no-op write session publishes a duplicate generation or skips staging."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)

    with generations.store_writer(selector) as stage, contextlib.closing(sqlite3.connect(stage)) as conn:
        assert stage != previous and stage != selector
        assert topology.store_kind(stage).kind == "stage"
        assert conn.execute("SELECT value FROM items").fetchall() == [("previous",)]
        conn.execute("CREATE TABLE IF NOT EXISTS items (value TEXT)")
        conn.commit()
    assert selector.resolve() == previous
    assert list(directory.glob("*.db")) == [previous]
    assert _sha256_bytes(previous) == before_hash
    assert not list(selector.parent.glob(".sources-staging.*"))

    rc = cli.main(["write", "--store", str(selector), "--", sys.executable, "-c", "pass"])
    assert rc == 0
    assert selector.resolve() == previous
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))


def test_session_refuses_journal_mode_change(publish_store):
    """Defect class: a session writer switches the DELETE stage to WAL and publishes journal-mode drift."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    with (
        pytest.raises(generations.GenerationError) as refusal,
        generations.store_writer(selector) as stage,
        contextlib.closing(sqlite3.connect(stage)) as conn,
    ):
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert refusal.value.reason == "stage_journal_mode_changed"
    assert selector.resolve() == previous
    assert _sha256_bytes(previous) == before_hash
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))


def test_same_size_content_drift_refused(publish_store, capsys):
    """Defect class: same-size content drift on the selected generation passes size checks and gets staged."""
    selector, directory, previous = publish_store
    receipt = generations.read_receipt(previous)
    assert receipt is not None

    clean = generations.verify_selection_hash(selector)
    assert clean.ok is True
    assert clean.alert is False
    assert clean.reason == "ok"
    assert clean.hash_checked is True
    assert clean.generation == previous.name
    assert clean.expected_sha256 == receipt["sha256"]
    assert clean.actual_sha256 == receipt["sha256"]
    assert clean.expected_size_bytes == receipt["size_bytes"]
    assert clean.actual_size_bytes == receipt["size_bytes"]
    assert cli.main(["verify-selection", "--store", str(selector), "--json"]) == 0
    clean_out = capsys.readouterr().out
    assert str(selector.parent) not in clean_out
    assert json.loads(clean_out)["ok"] is True
    assert cli.main(["verify-selection", "--store", str(selector)]) == 0
    clean_text = capsys.readouterr().out
    assert "status: ok (ok)" in clean_text
    assert str(selector.parent) not in clean_text

    # Unhealthy selector states return typed alerts without hashing.
    missing = generations.verify_selection_hash(selector.parent / "absent" / "sources.db")
    assert missing.ok is False and missing.alert is True and missing.reason == "selector_missing"
    assert missing.hash_checked is False

    raw = bytearray(previous.read_bytes())
    idx = raw.index(b"previous")
    raw[idx : idx + len(b"previous")] = b"PREVIOUS"
    lift_database(previous, allow_store_file=True)
    writable = generations.verify_selection_hash(selector)
    assert writable.ok is False and writable.alert is True and writable.reason == "current_generation_writable"
    assert writable.hash_checked is False
    previous.write_bytes(bytes(raw))
    hold_database(previous, allow_store_file=True)
    assert previous.stat().st_size == receipt["size_bytes"]
    drifted_sha = _sha256_bytes(previous)
    assert drifted_sha != receipt["sha256"]

    drifted = generations.verify_selection_hash(selector)
    assert drifted.ok is False
    assert drifted.alert is True
    assert drifted.reason == "selected_hash_mismatch"
    assert drifted.hash_checked is True
    assert drifted.generation == previous.name
    assert drifted.expected_sha256 == receipt["sha256"]
    assert drifted.actual_sha256 == drifted_sha
    assert drifted.expected_size_bytes == receipt["size_bytes"]
    assert drifted.actual_size_bytes == receipt["size_bytes"]
    assert cli.main(["verify-selection", "--store", str(selector), "--json"]) == 1
    drifted_out = capsys.readouterr().out
    assert str(selector.parent) not in drifted_out
    drifted_payload = json.loads(drifted_out)
    assert drifted_payload["schema"] == generations.SELECTION_VERIFY_SCHEMA
    assert drifted_payload["ok"] is False
    assert drifted_payload["alert"] is True
    assert drifted_payload["reason"] == "selected_hash_mismatch"
    assert drifted_payload["actual_sha256"] == drifted_sha

    with pytest.raises(generations.GenerationError) as refusal, generations.store_writer(selector):
        pytest.fail("drifted generation was admitted into a write session")
    assert refusal.value.reason == "selected_receipt_mismatch"
    assert selector.resolve() == previous
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))


def test_copy_preallocation_enospc_refuses_before_data(publish_store, monkeypatch):
    """Defect class: stage copy writes partial blocks before posix_fallocate reserves space or leaks the stage."""
    selector, directory, previous = publish_store
    writes_seen: list[int] = []
    real_write = os.write

    def spy_write(fd: int, data: bytes | memoryview) -> int:
        writes_seen.append(len(data))
        return real_write(fd, data)

    def fail_fallocate(_fd: int, _offset: int, _length: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(generations.os, "posix_fallocate", fail_fallocate)
    monkeypatch.setattr(generations.os, "write", spy_write)
    with pytest.raises(generations.GenerationError) as refusal, generations.store_writer(selector):
        pytest.fail("stage session entered after posix_fallocate ENOSPC")
    assert refusal.value.reason == "stage_copy_failed"
    assert writes_seen == []
    assert selector.resolve() == previous
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))


def test_headroom_after_growth_refuses_and_frees_stage(publish_store, monkeypatch):
    """Defect class: post-growth free space below the floor still publishes or fails without freeing stage blocks."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    floor = 10 * 1024**2
    growth = 2 * 1024**2
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, str(floor))
    monkeypatch.setenv(generations.STAGE_GROWTH_ENV, str(growth))
    free_bytes = [50 * 1024**2]
    monkeypatch.setattr(
        generations.shutil,
        "disk_usage",
        lambda _path: _DiskUsage(100 * 1024**2, 100 * 1024**2 - free_bytes[0], free_bytes[0]),
    )
    with pytest.raises(generations.GenerationError) as refusal, generations.store_writer(selector) as stage:
        with contextlib.closing(sqlite3.connect(stage)) as conn:
            conn.execute("INSERT INTO items VALUES ('grew')")
            conn.commit()
        # Free space drops below floor after stage growth, before seal/publish.
        free_bytes[0] = 5 * 1024**2
    assert refusal.value.reason == "insufficient_headroom_after_growth"
    assert selector.resolve() == previous
    assert _sha256_bytes(previous) == before_hash
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))


def test_sqlite_full_discards(publish_store):
    """Defect class: SQLITE_FULL during a staged write publishes partial rows or leaves a stage behind."""
    selector, directory, previous = publish_store
    before_hash = _sha256_bytes(previous)
    with (
        pytest.raises(sqlite3.OperationalError, match="database or disk is full"),
        generations.store_writer(selector) as stage,
    ):
        conn = sqlite3.connect(stage)
        try:
            conn.execute("INSERT INTO items VALUES ('before-full')")
            conn.commit()
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count = {pages}")
            conn.execute("INSERT INTO items VALUES (?)", ("x" * 65536,))
            conn.commit()
        finally:
            conn.close()
    assert selector.resolve() == previous
    assert _sha256_bytes(previous) == before_hash
    assert list(directory.glob("*.db")) == [previous]
    assert not list(selector.parent.glob(".sources-staging.*"))
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items").fetchall() == [("previous",)]


def test_rebaseline_requires_expected_digest_and_gate_exit_zero(tmp_path, monkeypatch, capsys):
    """Defect class: rebaseline publishes without matching expect_sha256, on gate failure, or without provenance."""
    selector, directory = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setattr(topology, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv("LU_SOURCES_STAGE_GROWTH_BYTES", "0")

    # Seed a legacy WAL generation with a stale receipt (mirrors G0 before activation).
    g0 = _add_generation(directory, "20261130T010000Z", ["g0-row"], journal_mode="WAL")
    _write_published_receipt(g0, sha256="0" * 64, size_bytes=123, state="published")
    _select(selector, g0)
    d0 = _sha256_bytes(g0)

    # Ordinary write sessions refuse legacy WAL.
    with pytest.raises(generations.GenerationError) as wal_refusal, generations.store_writer(selector):
        pytest.fail("ordinary session admitted legacy WAL")
    assert wal_refusal.value.reason == "selected_generation_legacy_wal"

    # Missing --maintenance-window fails argparse (exit 2).
    gate_ok = tmp_path / "gate_ok.py"
    gate_log = tmp_path / "gate.log"
    gate_ok.write_text(
        "import os, stat\n"
        "from pathlib import Path\n"
        "from lu_machinery.lib.readonly_sqlite import open_readonly\n"
        "cand = Path(os.environ['LU_SOURCES_CANDIDATE'])\n"
        "assert stat.S_IMODE(cand.lstat().st_mode) == 0o444\n"
        "assert cand.read_bytes()[18:20] == b'\\x01\\x01'\n"
        "assert not any(Path(f'{cand}{s}').exists() for s in ('-wal', '-shm', '-journal'))\n"
        "ro = cand.parent / '.gate-ro-probe'\n"
        "ro.mkdir(exist_ok=True)\n"
        "link = ro / cand.name\n"
        "os.link(cand, link)\n"
        "ro.chmod(0o555)\n"
        "try:\n"
        "    with open_readonly(link) as conn:\n"
        "        assert conn.execute('SELECT value FROM items').fetchall() == [('g0-row',)]\n"
        "finally:\n"
        "    ro.chmod(0o755)\n"
        "    link.unlink()\n"
        "    ro.rmdir()\n"
        f"Path({str(gate_log)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    gate_cmd = f"{sys.executable} {gate_ok}"
    with pytest.raises(SystemExit) as missing_flag:
        cli.main(["rebaseline", "--store", str(selector), "--expect-sha256", d0, "--gate-command", gate_cmd])
    assert missing_flag.value.code == 2
    capsys.readouterr()

    # Wrong --expect-sha256 refuses before running the gate.
    wrong_d0 = ("a" if d0[0] != "a" else "b") + d0[1:]
    rc_wrong = cli.main(
        [
            "rebaseline",
            "--maintenance-window",
            "--store",
            str(selector),
            "--expect-sha256",
            wrong_d0,
            "--gate-command",
            gate_cmd,
        ]
    )
    assert rc_wrong == 3
    assert "rebaseline_expected_digest_mismatch" in capsys.readouterr().err
    assert not gate_log.exists()
    assert selector.resolve() == g0
    assert not list(selector.parent.glob(".sources-staging.*"))

    # Non-zero gate exit discards stage and leaves selector on G0.
    gate_fail = tmp_path / "gate_fail.py"
    gate_fail.write_text("import os, sys; assert os.environ['LU_SOURCES_CANDIDATE']; sys.exit(5)\n", encoding="utf-8")
    rc_fail = cli.main(
        [
            "rebaseline",
            "--maintenance-window",
            "--store",
            str(selector),
            "--expect-sha256",
            d0,
            "--gate-command",
            f"{sys.executable} {gate_fail}",
        ]
    )
    assert rc_fail == 3
    assert "rebaseline_gate_failed" in capsys.readouterr().err
    assert selector.resolve() == g0
    assert list(directory.glob("*.db")) == [g0]
    assert not list(selector.parent.glob(".sources-staging.*"))

    # Matching digest + exit-0 gate (including 0555 hardlink read) publishes DELETE G1 with provenance.
    rc_ok = cli.main(
        [
            "rebaseline",
            "--maintenance-window",
            "--store",
            str(selector),
            "--expect-sha256",
            d0,
            "--gate-command",
            gate_cmd,
        ]
    )
    assert rc_ok == 0
    assert gate_log.read_text() == "ran"
    g1 = selector.resolve()
    assert g1 != g0
    assert g1.read_bytes()[18:20] == b"\x01\x01"
    assert stat.S_IMODE(g1.lstat().st_mode) == 0o444
    assert not list(g1.parent.glob(f"{g1.name}-*"))
    assert not list(selector.parent.glob(".sources-staging.*"))
    receipt = generations.read_receipt(g1)
    assert receipt is not None
    assert receipt["state"] == "published"
    assert receipt["mode"] == "rebaseline"
    assert receipt["previous"] == g0.name
    assert receipt["previous_receipt_verified"] is False
    assert receipt["source_sha256"] == d0
    assert receipt["sha256"] == _sha256_bytes(g1)
    assert receipt["size_bytes"] == g1.stat().st_size

    # Ordinary store_writer now succeeds on the rebaselined DELETE generation.
    with generations.store_writer(selector) as stage, contextlib.closing(sqlite3.connect(stage)) as conn:
        conn.execute("INSERT INTO items VALUES ('after-rebaseline')")
        conn.commit()
    g2 = selector.resolve()
    assert g2 != g1
    with contextlib.closing(open_readonly(selector)) as reader:
        assert reader.execute("SELECT value FROM items ORDER BY rowid").fetchall() == [
            ("g0-row",),
            ("after-rebaseline",),
        ]

    # Explicit --source converts an external/sidecarless WAL file cleanly too.
    ext_wal = tmp_path / "external-wal.db"
    _make_sqlite_file(ext_wal, ["ext-row"], journal_mode="WAL")
    ext_sha = _sha256_bytes(ext_wal)
    gate_ext = tmp_path / "gate_ext.py"
    gate_ext.write_text(
        "import os; from lu_machinery.lib.readonly_sqlite import open_readonly; "
        "conn = open_readonly(os.environ['LU_SOURCES_CANDIDATE']); "
        "assert conn.execute('SELECT value FROM items').fetchall() == [('ext-row',)]; conn.close()\n",
        encoding="utf-8",
    )
    rc_ext = cli.main(
        [
            "rebaseline",
            "--maintenance-window",
            "--store",
            str(selector),
            "--source",
            str(ext_wal),
            "--expect-sha256",
            ext_sha,
            "--gate-command",
            f"{sys.executable} {gate_ext}",
        ]
    )
    assert rc_ext == 0
    g3 = selector.resolve()
    assert g3 != g2 and g3.read_bytes()[18:20] == b"\x01\x01"
    receipt3 = generations.read_receipt(g3)
    assert receipt3 is not None and receipt3["source_sha256"] == ext_sha and receipt3["previous_receipt_verified"] is False


def _store_tree(data_dir: Path) -> dict[str, object]:
    """Names, link texts, modes and bytes of every file under a store's data directory."""
    state: dict[str, object] = {}
    for path in sorted(data_dir.rglob("*")):
        key = str(path.relative_to(data_dir))
        if path.is_symlink():
            state[key] = ("link", str(path.readlink()))
        elif path.is_file():
            state[key] = ("file", oct(stat.S_IMODE(path.lstat().st_mode)), _sha256_bytes(path))
    return state


def test_publisher_refuses_another_stores_generation_as_candidate(publish_store, tmp_path, monkeypatch):
    """Defect class: a foreign store's generation accepted by the publisher (#1735).

    The direct publisher checked the candidate against its own store only. On
    the same filesystem another store's selected legacy WAL generation was
    sealed (made writable and converted to DELETE) in place, linked into this
    store and unlinked from the other one, leaving its selector dangling. Every
    database of another store (selected or unselected generation, stage, a
    pre-bootstrap sources.db, vesum.db, lexdata.db, or a store configured
    through its override under any name) and a hard link to one must be refused
    before it is opened, leaving every store's bytes, names, modes, selectors
    and receipts unchanged.
    """
    selector, _directory, _previous = publish_store
    foreign_selector, foreign_dir = _make_store(tmp_path, "foreign")
    foreign_old = _add_generation(foreign_dir, "20261130T010000Z", ["foreign old"])
    foreign_selected = _add_generation(
        foreign_dir, "20261130T020000Z", ["foreign"], journal_mode="WAL", previous=foreign_old.name,
    )
    _select(foreign_selector, foreign_selected)
    foreign_stage = foreign_selector.parent / ".sources-staging.0123456789abcdef.db"
    shutil.copyfile(foreign_old, foreign_stage)
    alias = tmp_path / "candidate.db"
    alias.hardlink_to(foreign_selected)
    # A store before its bootstrap is a regular sources.db; vesum.db is the other corpus store.
    pre_bootstrap = tmp_path / "preboot" / "data" / SELECTOR_NAME
    pre_bootstrap.parent.mkdir(parents=True)
    _make_sqlite_file(pre_bootstrap, ["pre-bootstrap"], journal_mode="WAL")
    vesum = tmp_path / "preboot" / "data" / "vesum.db"
    _make_sqlite_file(vesum, ["vesum"])
    lexdata = tmp_path / "preboot" / "data" / "lexdata.db"
    _make_sqlite_file(lexdata, ["lexdata"])
    # Stores configured through their overrides may use any file name.
    configured = tmp_path / "configured"
    configured.mkdir()
    overrides = []
    for key, name in (
        (topology.ENV_SOURCES_DB, "configured-sources.db"),
        (topology.ENV_VESUM_DB, "configured-vesum.db"),
        (topology.ENV_LEXDATA_DB, "configured-lexdata.db"),
    ):
        _make_sqlite_file(configured / name, [name], journal_mode="WAL")
        monkeypatch.setenv(key, str(configured / name))
        overrides.append(configured / name)
    stores = (selector.parent, foreign_selector.parent, pre_bootstrap.parent, configured)

    with generations.writer_lock(selector) as held:
        before = {data_dir: _store_tree(data_dir) for data_dir in stores}
        candidates = (foreign_selected, foreign_old, foreign_stage, alias, pre_bootstrap, vesum, lexdata, *overrides)
        for candidate in candidates:
            with pytest.raises(generations.GenerationError) as refused:
                generations.publish_generation(candidate, held)
            assert refused.value.reason == "candidate_is_store_file", candidate
            assert {data_dir: _store_tree(data_dir) for data_dir in stores} == before
    assert alias.samefile(foreign_selected)


# --- storage prune (#1981): helpers for the two prune tests below -------------------------------------------

@pytest.fixture
def backup_run(tmp_path, monkeypatch):
    """A local restic CLI fixture serving independent snapshot bytes and completion receipts."""
    repo = tmp_path / "restic-fixture"
    repo.mkdir()
    script = repo / "restic"
    script.write_text(
        '#!/bin/sh\n'
        'cd "$RESTIC_REPOSITORY" || exit 1\n'
        'case "$1" in\n'
        'snapshots) cat snapshots.json ;;\n'
        'dump) file="./$2$3"\n'
        '  echo $$ > "$file.pid"\n'
        '  cat "$file" || exit 1\n'
        '  if test -p "$file.block"; then exec cat "$file.block"; fi\n'
        '  test ! -f "$file.fail" ;;\n'
        '*) exit 1 ;;\n'
        'esac\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{repo}:{os.environ['PATH']}")
    monkeypatch.setenv("RESTIC_REPOSITORY", str(repo))
    snapshots: list[dict] = []
    inventory = repo / "snapshots.json"
    inventory.write_text("[]")
    store = None
    sequence = itertools.count(1)

    def snapshot(generation, *, complete=True):
        nonlocal store
        if store != generation.parent:
            snapshots.clear()
            store = generation.parent
        run = str(len(snapshots))
        db, manifest = (f"{next(sequence):064x}" for _ in range(2))
        backup = repo / db / str(generation).lstrip("/")
        backup.parent.mkdir(parents=True)
        shutil.copyfile(generation, backup)
        entry = {"sha256": _sha256_bytes(backup), "bytes": backup.stat().st_size, "integrity": "ok"}
        database_manifest = repo / db / "lu-offsite/DATABASES.json"
        database_manifest.parent.mkdir()
        database_manifest.write_text(json.dumps({"run": run, "databases": {str(generation): entry}}))
        receipt = repo / manifest / "lu-offsite/RECEIPT.json"
        receipt.parent.mkdir(parents=True)
        status = "COMPLETE" if complete else "INCOMPLETE"
        receipt.write_text(json.dumps({
            "status": status, "run": run, "db_snapshots": [db],
            "databases": {str(generation): {**entry, "snapshot": db, "status": "covered"}},
        }))
        snapshots.extend([
            {"id": db, "tags": ["db", f"run-{run}"]},
            {"id": manifest, "tags": ["receipt", status.lower(), f"run-{run}"]},
        ])
        inventory.write_text(json.dumps(snapshots))
        return backup, receipt, database_manifest

    return snapshot


@pytest.mark.timeout(10)
@pytest.mark.parametrize("oversized", [False, True])
def test_prune_stalled_or_oversized_dump_releases_writer_lock(publish_store, backup_run, monkeypatch, oversized):
    """A restic child blocked after partial or excessive output must be reaped before prune returns."""
    selector, directory, old = publish_store
    current = _add_generation(directory, "20261130T020000Z", ["current"])
    with generations.writer_lock(selector) as held:
        generations.publish_generation(current, held, mode="restore")
    copy, _, _ = backup_run(old)
    os.mkfifo(f"{copy}.block")
    if oversized:
        # The default 30s idle deadline exceeds the test deadline. Size alone must stop it.
        copy.write_bytes(copy.read_bytes() + b"x")
    else:
        copy.write_bytes(b"x")
        monkeypatch.setattr(generation_backups, "_DUMP_IDLE_SECONDS", 0.5)
    with generations.writer_lock(selector):
        plan = generations.plan_prune(selector)
    assert _rows(plan)[old.name] == ("keep", ["backup_unverified"])
    assert not plan["remove"] and old.exists() and selector.resolve() == current
    with pytest.raises(ProcessLookupError):
        os.kill(int(Path(f"{copy}.pid").read_text()), 0)


def test_prune_lost_rollback_copy_or_disk_exhaustion(publish_store, backup_run, capsys, monkeypatch):
    """Only matching completed backups permit removal, even when restoring an older selection."""
    selector, directory, selected = publish_store
    old = _add_generation(directory, "20261130T020000Z", ["intermediate"])
    displaced = _add_generation(directory, "20261130T030000Z", ["last"])
    with generations.writer_lock(selector) as held:
        generations.publish_generation(displaced, held, mode="restore")
        generations.publish_generation(selected, held, mode="restore")
    store = ["--store", str(selector)]
    missing = ("keep", ["backup_unverified"])
    eligible = ("remove", ["eligible_for_prune"])
    with monkeypatch.context() as patch:
        patch.delenv("RESTIC_REPOSITORY")
        assert _rows(generations.plan_prune(selector)) == {
            selected.name: ("keep", ["selected"]), old.name: missing, displaced.name: missing,
        }
    backup_run(selected)
    backup_run(old, complete=False)
    copy, receipt, db_manifest = backup_run(displaced)
    assert cli.main(["prune", "--json", *store]) == 0
    partial = json.loads(capsys.readouterr().out)
    assert _rows(partial) == {selected.name: ("keep", ["selected"]), old.name: missing, displaced.name: eligible}
    original = copy.read_bytes()
    copy.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    assert _rows(generations.plan_prune(selector))[displaced.name] == missing
    assert cli.main(["prune", "--apply", "--expect-plan", partial["plan_sha256"], *store]) == 3
    assert "prune_plan_changed" in capsys.readouterr().err and displaced.exists()
    copy.write_bytes(original)
    failed = Path(f"{copy}.fail")
    failed.touch()
    assert _rows(generations.plan_prune(selector))[displaced.name] == missing
    failed.unlink()
    manifest = receipt.read_bytes()
    wrong_run = json.loads(manifest)
    wrong_run["run"] = "different"
    for bad in (b"{", json.dumps(wrong_run).encode(), manifest.replace(b"covered", b"failed")):
        receipt.write_bytes(bad)
        assert _rows(generations.plan_prune(selector))[displaced.name] == missing
    receipt.write_bytes(manifest)
    metadata = db_manifest.read_bytes()
    db_manifest.write_bytes(metadata.replace(b'"ok"', b'"failed"'))
    assert _rows(generations.plan_prune(selector))[displaced.name] == missing
    db_manifest.write_bytes(metadata)
    backup_run(old)
    # A later online copy with different bytes cannot hide an earlier exact backup.
    changed, _, _ = backup_run(old)
    changed.write_bytes(b"short")
    wal = Path(f"{old}-wal")
    wal.write_bytes(b"not backed up")
    assert _rows(generations.plan_prune(selector))[old.name] == ("keep", ["sidecar_data_present"])
    wal.unlink()
    assert cli.main(["prune", "--keep-newest", "1", "--json", *store]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["last_switch"]["displaced"] == displaced.name
    assert _rows(plan) == {selected.name: ("keep", ["selected"]), old.name: eligible, displaced.name: eligible}
    assert generations.plan_prune(selector)["plan_sha256"] == plan["plan_sha256"]
    assert cli.main(["prune", "--apply", "--expect-plan", plan["plan_sha256"], "--json", *store]) == 0
    assert _results(json.loads(capsys.readouterr().out)) == [(old.name, "removed"), (displaced.name, "removed")]
    assert selector.resolve() == selected and list(directory.glob("*.db")) == [selected]
    for row in plan["remove"]:
        tombstone = generations.read_receipt(directory / row["name"])
        assert tombstone and tombstone["state"] == "pruned" and tombstone["backup"] == row["backup"]


_PROTECTIONS = ("selected", "newest", "displaced", "pinned")


def _record_switch(selector: Path, displaced: str | None) -> None:
    """Write the switch record a recorded switch to the live selector link would have written."""
    info = selector.lstat()
    record = {
        "schema": generations.LAST_SWITCH_SCHEMA,
        "selected": os.readlink(selector).split("/", 1)[1],
        "displaced": displaced,
        "selector_identity": [info.st_dev, info.st_ino, info.st_mtime_ns],
        "prior": None,
        "switched_at": "2026-12-03T00:00:00Z",
    }
    (selector.parent / GENERATIONS_DIRNAME / generations.LAST_SWITCH_NAME).write_text(json.dumps(record))


def _pin(directory: Path, generation: Path) -> None:
    (directory / f"{generation.name}{generations.PIN_SUFFIX}").write_text("{}")


def _is_quarantine_name(name: str) -> bool:
    suffix = generations.QUARANTINE_SUFFIX
    return name.startswith(".") and name.endswith(suffix) and topology.is_generation_name(name[1 : -len(suffix)])


def _quarantine(generation: Path) -> Path:
    return generation.with_name(f".{generation.name}{generations.QUARANTINE_SUFFIX}")


class _FakeLeases:
    """Stands in for the write-lease probe: an outcome per entry name, recording which entries were probed."""

    def __init__(self, outcomes: dict[str, str] | None = None) -> None:
        self.outcomes = outcomes or {}
        self.probed: list[str] = []

    def __call__(self, paths, *, can_probe):
        name = Path(paths[0]).name
        self.probed.append(name)
        return self.outcomes.get(name, "free")


def _rows(plan: dict) -> dict[str, tuple[str, list[str]]]:
    """Every plan row by entry name; fails on a name that appears twice across the two sets."""
    rows: dict[str, tuple[str, list[str]]] = {}
    for action in ("keep", "remove"):
        for row in plan[action]:
            assert row["name"] not in rows, f"{row['name']} has two decisions"
            rows[row["name"]] = (action, row["reasons"])
    return rows


def _assert_partition(plan: dict, directory: Path) -> None:
    """Every present generation and quarantine entry has exactly one row; remove bytes come from remove rows only."""
    present = {
        path.name
        for path in directory.iterdir()
        if topology.is_generation_name(path.name) or _is_quarantine_name(path.name)
    }
    assert set(_rows(plan)) == present
    assert plan["remove_bytes"] == sum(row["size_bytes"] + row["sidecar_bytes"] for row in plan["remove"])
    for row in plan["remove"]:
        if row["kind"] == "generation" and row["requires"] is not None:
            names = [item["name"] for item in plan["remove"]]
            assert names.index(row["requires"]) < names.index(row["name"]), "a quarantine is removed after its name"


def _named_case(root: Path, bits: frozenset[str], static: str | None) -> tuple[Path, Path]:
    """A store whose target generation T carries exactly the protection ``bits`` and the ``static`` defect."""
    selector, directory = _make_store(root)
    if "newest" in bits:
        other = _add_generation(directory, "20261130T010000Z", ["other"])
        target = _add_generation(directory, "20261130T020000Z", ["target"])
    else:
        target = _add_generation(directory, "20261130T010000Z", ["target"])
        other = _add_generation(directory, "20261130T020000Z", ["other"])
    newest = _add_generation(directory, "20261130T030000Z", ["newest"])
    _select(selector, target if "selected" in bits else newest)
    _record_switch(selector, target.name if "displaced" in bits else other.name)
    if "pinned" in bits:
        _pin(directory, target)
    if static == "receipt_missing":
        generations.receipt_path(target).unlink()
    elif static == "bytes_mismatch":
        _write_published_receipt(target, sha256="0" * 64)
    elif static == "other_links":
        os.link(target, root / "alias.db")
    elif static == "sidecar_other_links":
        wal = Path(f"{target}-wal")
        wal.write_bytes(b"")
        os.link(wal, root / "alias.db-wal")
    elif static == "sidecar_not_regular":
        Path(f"{target}-wal").mkdir()
    elif static == "not_regular":
        target.chmod(0o644)
        target.unlink()
        target.symlink_to("nowhere")
    return selector, target


# (case, setup, lease outcomes for "q"/"n", expected Q decision, expected N decision); None = no row.
# Setup receives (root, directory, target, quarantine); the base store keeps T unprotected.
def _vacant(root, directory, target, quarantine):
    os.rename(target, quarantine)


def _q_copy(root, directory, target, quarantine):
    shutil.copy2(target, quarantine)


def _half_copy_at_name(root, directory, target, quarantine):
    _q_copy(root, directory, target, quarantine)
    data = target.read_bytes()
    target.chmod(0o644)
    target.write_bytes(data[: len(data) // 2])
    target.chmod(0o444)


def _reattested_other_bytes_at_name(root, directory, target, quarantine):
    _q_copy(root, directory, target, quarantine)
    target.chmod(0o644)
    target.unlink()
    _make_sqlite_file(target, ["a different valid backup"])
    hold_database(target, allow_store_file=True)
    _write_published_receipt(target, mode="restore")


def _receipt_missing_at_name(root, directory, target, quarantine):
    _q_copy(root, directory, target, quarantine)
    generations.receipt_path(target).unlink()


def _steps(*steps):
    def run(root, directory, target, quarantine):
        for step in steps:
            step(root, directory, target, quarantine)

    return run


_PAIR_CASES = [
    # Vacant name, quarantine present: never removable; recovery is a rename under the writer lock.
    ("vacant_ordinary", _vacant, {}, ("keep", ["quarantine_recovery_pending"]), None),
    ("vacant_busy", _vacant, {"q": "busy"}, ("keep", ["quarantine_recovery_pending"]), None),
    (
        "vacant_canonical_sidecar",
        _steps(_vacant, lambda r, d, t, q: Path(f"{t}-wal").write_bytes(b"")),
        {},
        ("keep", ["quarantine_recovery_pending"]),
        None,
    ),
    (
        "vacant_pinned_displaced",
        _steps(_vacant, lambda r, d, t, q: _pin(d, t), lambda r, d, t, q: _record_switch(d.parent / SELECTOR_NAME, t.name)),
        {},
        ("keep", ["pinned", "quarantine_recovery_pending"]),
        None,
    ),
    (
        "vacant_not_regular",
        lambda r, d, t, q: (t.chmod(0o644), t.unlink(), q.symlink_to("nowhere")),
        {},
        ("keep", ["not_regular_file"]),
        None,
    ),
    ("vacant_linked", _steps(_vacant, lambda r, d, t, q: os.link(q, r / "alias")), {}, ("keep", ["other_links"]), None),
    (
        "vacant_own_sidecar",
        _steps(_vacant, lambda r, d, t, q: Path(f"{q}-wal").write_bytes(b"")),
        {},
        ("keep", ["quarantine_sidecars_present"]),
        None,
    ),
    (
        "vacant_own_sidecar_not_regular",
        _steps(_vacant, lambda r, d, t, q: Path(f"{q}-wal").mkdir()),
        {},
        ("keep", ["sidecar_not_regular_file"]),
        None,
    ),
    ("vacant_unreadable", _vacant, {"q_lstat": "EACCES"}, ("keep", ["lease_unprovable"]), None),
    # Vacant name, no quarantine: a receipt, pin or displacement alone never creates a row.
    (
        "vacant_absent",
        lambda r, d, t, q: (t.chmod(0o644), t.unlink(), _pin(d, t), _record_switch(d.parent / SELECTOR_NAME, t.name)),
        {},
        None,
        None,
    ),
    # Occupied name, quarantine present: a retained quarantine keeps the generation at its name.
    (
        "occupied_not_regular",
        lambda r, d, t, q: q.symlink_to("nowhere"),
        {},
        ("keep", ["not_regular_file"]),
        ("keep", ["quarantine_present"]),
    ),
    (
        "occupied_linked",
        _steps(_q_copy, lambda r, d, t, q: os.link(q, r / "alias")),
        {},
        ("keep", ["other_links"]),
        ("keep", ["quarantine_present"]),
    ),
    ("occupied_unreadable", _q_copy, {"q_lstat": "EACCES"}, ("keep", ["lease_unprovable"]), ("keep", ["quarantine_present"])),
    (
        "occupied_own_sidecar",
        _steps(_q_copy, lambda r, d, t, q: Path(f"{q}-wal").write_bytes(b"")),
        {},
        ("keep", ["quarantine_sidecars_present"]),
        ("keep", ["quarantine_present"]),
    ),
    (
        "occupied_named_sidecar",
        _steps(_q_copy, lambda r, d, t, q: Path(f"{t}-wal").write_bytes(b"")),
        {},
        ("keep", ["quarantine_sidecars_present"]),
        ("keep", ["quarantine_present"]),
    ),
    (
        "occupied_sidecar_not_regular",
        _steps(_q_copy, lambda r, d, t, q: Path(f"{t}-wal").mkdir()),
        {},
        ("keep", ["sidecar_not_regular_file"]),
        ("keep", ["quarantine_present", "sidecar_not_regular_file"]),
    ),
    ("busy_identical", _q_copy, {"q": "busy"}, ("keep", ["open_reader"]), ("keep", ["quarantine_present"])),
    ("busy_unverified", _half_copy_at_name, {"q": "busy"}, ("keep", ["open_reader"]), ("keep", ["quarantine_present", "receipt_unverified"])),
    ("unprovable_identical", _q_copy, {"q": "unprovable"}, ("keep", ["lease_unprovable"]), ("keep", ["quarantine_present"])),
    (
        "unprovable_unverified",
        _reattested_other_bytes_at_name,
        {"q": "unprovable"},
        ("keep", ["lease_unprovable"]),
        ("keep", ["quarantine_present"]),
    ),
    (
        "free_half_copy",
        _half_copy_at_name,
        {},
        ("keep", ["restored_copy_unverified"]),
        ("keep", ["quarantine_present", "receipt_unverified"]),
    ),
    (
        "free_reattested_other_bytes",
        _reattested_other_bytes_at_name,
        {},
        ("keep", ["restored_copy_unverified"]),
        ("keep", ["quarantine_present"]),
    ),
    (
        "free_receipt_missing",
        _receipt_missing_at_name,
        {},
        ("keep", ["restored_copy_unverified"]),
        ("keep", ["quarantine_present", "receipt_unverified"]),
    ),
    ("free_identical", _q_copy, {}, ("remove", ["verified_quarantine_duplicate"]), ("remove", ["eligible_for_prune"])),
    (
        "free_identical_protected_name",
        _steps(_q_copy, lambda r, d, t, q: _pin(d, t)),
        {},
        ("remove", ["verified_quarantine_duplicate"]),
        ("keep", ["pinned"]),
    ),
    ("free_identical_busy_name", _q_copy, {"n": "busy"}, ("remove", ["verified_quarantine_duplicate"]), ("keep", ["open_reader"])),
]


def _pair_store(root: Path) -> tuple[Path, Path, Path]:
    """Generations O < T < Y < Z, Z selected, the last switch displaced Y: T is unprotected."""
    selector, directory = _make_store(root)
    _add_generation(directory, "20261130T010000Z", ["o"])
    target = _add_generation(directory, "20261130T020000Z", ["t"])
    displaced = _add_generation(directory, "20261130T030000Z", ["y"])
    _select(selector, _add_generation(directory, "20261130T040000Z", ["z"]))
    _record_switch(selector, displaced.name)
    return selector, directory, target


def _crash_at_quarantine_unlink(selector: Path, plan: dict) -> None:
    """Run apply and stop it between a generation's rename to its quarantine and the unlink (an interrupted apply)."""

    class _Crash(BaseException):
        pass

    real_unlink = Path.unlink

    def crash(self, *args, **kwargs):
        if self.name.endswith(generations.QUARANTINE_SUFFIX):
            raise _Crash
        return real_unlink(self, *args, **kwargs)

    with pytest.raises(_Crash), generations.writer_lock(selector) as held, pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "unlink", crash)
        generations.apply_prune(held, expect_plan=plan["plan_sha256"])


def _results(result: dict) -> list[tuple[str, str]]:
    return [(row["name"], row["result"]) for row in result["results"]]


def _spawn_open(path: Path) -> subprocess.Popen:
    """A child process that opens ``path`` read-only, prints ``ready`` and holds it until killed."""
    script = "import sys; f = open(sys.argv[1], 'rb'); f.read(16); print('ready', flush=True); sys.stdin.read()"
    return subprocess.Popen([sys.executable, "-c", script, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def _hold_open(path: Path) -> subprocess.Popen:
    """``_spawn_open``, returning once the child has the file open."""
    child = _spawn_open(path)
    assert child.stdout is not None
    with selectors.PollSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        assert selector.select(10), "child did not open the file"
    assert child.stdout.readline() == b"ready\n"
    return child


def _release(child: subprocess.Popen) -> None:
    child.kill()
    child.communicate(timeout=10)


def test_prune_plan_gives_every_generation_and_quarantine_state_one_decision(publish_store, tmp_path, capsys, backup_run):
    """Defect class: a generation or quarantine state drops out of both plan sets, or a retained quarantine
    does not keep its generation at its name (#1987 round-3 F7), so apply removes or skips the wrong entry.

    Table-driven over the reachable rows of the state table in storage-topology.md: the named table
    (every subset of selection, recency, displacement and pin x every reader result, and the structural overrides), the
    name/quarantine pair table, the real write-lease reader check, plan hash binding, and every F7
    transition through dry run and apply.
    """
    # Named table: every protection subset x every reader result for an occupied name without a quarantine.
    case = 0
    for size in range(len(_PROTECTIONS) + 1):
        for subset in itertools.combinations(_PROTECTIONS, size):
            bits = frozenset(subset)
            for reader in ("free", "busy", "unprovable"):
                case += 1
                selector, target = _named_case(tmp_path / f"named{case}", bits, None)
                backup_run(target)
                leases = _FakeLeases({target.name: reader})
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(generations, "_generation_lease", leases)
                    plan = generations.plan_prune(selector, keep_newest=2)
                _assert_partition(plan, target.parent)
                expected = [mark for mark in _PROTECTIONS if mark in bits and mark != "displaced"]
                if not expected:
                    expected = {"free": ["eligible_for_prune"], "busy": ["open_reader"], "unprovable": ["lease_unprovable"]}[reader]
                action = "remove" if expected == ["eligible_for_prune"] else "keep"
                assert _rows(plan)[target.name] == (action, expected), (bits, reader)
                assert (target.name in leases.probed) == (not (bits - {"displaced"})), (bits, reader)
    # Structural overrides take precedence over the reader probe and join the protections.
    statics = {
        "receipt_missing": ["receipt_unverified"],
        "other_links": ["other_links"],
        "sidecar_other_links": ["other_links"],
        "sidecar_not_regular": ["sidecar_not_regular_file"],
        "not_regular": ["not_regular_file"],
    }
    for static, reasons in statics.items():
        for bits in (frozenset(), frozenset({"pinned"})):
            case += 1
            selector, target = _named_case(tmp_path / f"named{case}", bits, static)
            leases = _FakeLeases()
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(generations, "_generation_lease", leases)
                plan = generations.plan_prune(selector)
            _assert_partition(plan, target.parent)
            assert _rows(plan)[target.name] == ("keep", [*sorted(bits), *reasons]), (static, bits)
            assert target.name not in leases.probed, static
    # Bytes that do not hash to the receipt are found only after the reader check; a protection skips both.
    for bits, expected in ((frozenset(), ["receipt_unverified"]), (frozenset({"pinned"}), ["pinned"])):
        case += 1
        selector, target = _named_case(tmp_path / f"named{case}", bits, "bytes_mismatch")
        assert _rows(generations.plan_prune(selector))[target.name] == ("keep", expected)

    # Pair table: the entry at a name and its quarantine are classified together.
    for name, setup, outcomes, expected_q, expected_n in _PAIR_CASES:
        root = tmp_path / f"pair-{name}"
        selector, directory, target = _pair_store(root)
        quarantine = _quarantine(target)
        backup_run(target)
        setup(root, directory, target, quarantine)
        leases = _FakeLeases({quarantine.name: outcomes.get("q", "free"), target.name: outcomes.get("n", "free")})
        real_lstat = generations._lstat_or_error

        def lstat(path, real_lstat=real_lstat, quarantine=quarantine, outcomes=outcomes):
            if path == quarantine and outcomes.get("q_lstat"):
                return PermissionError(errno.EACCES, "injected")
            return real_lstat(path)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(generations, "_generation_lease", leases)
            patch.setattr(generations, "_lstat_or_error", lstat)
            plan = generations.plan_prune(selector)
            _assert_partition(plan, directory)
        rows = _rows(plan)
        assert rows.get(quarantine.name) == expected_q, name
        assert rows.get(target.name) == expected_n, name
        # A quarantine is probed only once its structure is clear and its name is occupied; a generation only
        # when nothing else keeps it.
        assert (quarantine.name in leases.probed) == (name.split("_")[0] in ("busy", "unprovable", "free")), name
        assert (target.name in leases.probed) == (expected_n is not None and expected_n[1] in (["eligible_for_prune"], ["open_reader"])), name
        if expected_n == ("remove", ["eligible_for_prune"]):
            row = next(row for row in plan["remove"] if row["name"] == target.name)
            assert row["requires"] == quarantine.name

    # The real reader check: a write lease is refused while any process holds the file open.
    selector, directory, target = _pair_store(tmp_path / "real")
    backup_run(target)
    child = _hold_open(target)
    try:
        assert _rows(generations.plan_prune(selector))[target.name] == ("keep", ["open_reader"])
    finally:
        _release(child)
    assert _rows(generations.plan_prune(selector))[target.name] == ("remove", ["eligible_for_prune"])
    quarantine = _quarantine(target)
    shutil.copy2(target, quarantine)
    child = _hold_open(quarantine)
    try:
        rows = _rows(generations.plan_prune(selector))
        assert rows[quarantine.name] == ("keep", ["open_reader"])
        assert rows[target.name] == ("keep", ["quarantine_present"])
    finally:
        _release(child)
    quarantine.unlink()
    real_fcntl = fcntl.fcntl

    def refuse_lease(fd, command, *args):
        if command == fcntl.F_SETLEASE:
            raise OSError(errno.EACCES, "not the owner")
        return real_fcntl(fd, command, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(generations.fcntl, "fcntl", refuse_lease)
        assert _rows(generations.plan_prune(selector))[target.name] == ("keep", ["lease_unprovable"])
    with pytest.MonkeyPatch.context() as patch:
        patch.delattr(generations.fcntl, "F_SETLEASE")
        assert _rows(generations.plan_prune(selector))[target.name] == ("keep", ["lease_unprovable"])
    off_main: list[dict] = []
    worker = threading.Thread(target=lambda: off_main.append(generations.plan_prune(selector)))
    worker.start()
    worker.join(timeout=30)
    assert _rows(off_main[0])[target.name] == ("keep", ["lease_unprovable"])

    # The hash binds the whole plan: stable on stable input, changed by a reason-only change.
    first = generations.plan_prune(selector)
    assert generations.plan_prune(selector)["plan_sha256"] == first["plan_sha256"]
    displaced = directory / first["last_switch"]["displaced"]
    _pin(directory, displaced)
    pinned = generations.plan_prune(selector)
    assert _rows(pinned)[displaced.name] == ("keep", ["pinned"])
    assert pinned["remove"] == first["remove"] and pinned["plan_sha256"] != first["plan_sha256"]

    # F7 transitions through dry run and apply, on a store switched only by recorded restores.
    selector, directory, g1 = publish_store
    store = ["--store", str(selector)]
    g2 = _add_generation(directory, "20261130T020000Z", ["g2"], previous=g1.name)
    g3 = _add_generation(directory, "20261130T030000Z", ["g3"], previous=g2.name)
    g4 = _add_generation(directory, "20261130T040000Z", ["g4"], previous=g3.name)
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g3, held, mode="restore")
        generations.publish_generation(g4, held, mode="restore")
    capsys.readouterr()
    assert cli.main(["pin", g2.name, "--reason", "named by a tracked baseline", *store]) == 0
    backup_run(g1)
    backup_run(g2)
    assert cli.main(["prune", "--keep-newest", "0", *store]) == 3
    assert "prune refused: invalid_keep_newest" in capsys.readouterr().err
    assert cli.main(["prune", *store]) == 0
    human = capsys.readouterr().out
    assert f"keep   {g2.name}" in human and f"remove {g1.name}" in human and "plan_sha256: " in human
    backup = tmp_path / "backup.db"
    shutil.copy2(g1, backup)
    quarantine = _quarantine(g1)

    # Interrupted apply: the name is vacant and the quarantine stays pending; the next writer lock renames it
    # back, so the plan quoted beforehand no longer matches and nothing is deleted.
    plan = generations.plan_prune(selector)
    assert _rows(plan) == {
        g1.name: ("remove", ["eligible_for_prune"]),
        g2.name: ("keep", ["pinned"]),
        g3.name: ("keep", ["backup_unverified"]),
        g4.name: ("keep", ["selected"]),
    }
    _crash_at_quarantine_unlink(selector, plan)
    assert quarantine.exists() and not g1.exists()
    pending = generations.plan_prune(selector)
    assert _rows(pending)[quarantine.name] == ("keep", ["quarantine_recovery_pending"]) and pending["remove"] == []
    _assert_partition(pending, directory)
    assert cli.main(["prune", "--apply", "--expect-plan", pending["plan_sha256"], "--json", *store]) == 3
    assert "prune refused: prune_plan_changed" in capsys.readouterr().err
    assert g1.read_bytes() == backup.read_bytes() and not quarantine.exists()
    assert _rows(generations.plan_prune(selector))[g1.name] == ("remove", ["eligible_for_prune"])

    # A half copy staged at the vacant name never licenses the quarantine's removal, and keeps the name.
    _crash_at_quarantine_unlink(selector, generations.plan_prune(selector))
    g1.write_bytes(backup.read_bytes()[: backup.stat().st_size // 2])
    plan = generations.plan_prune(selector)
    assert _rows(plan)[quarantine.name] == ("keep", ["restored_copy_unverified"])
    assert _rows(plan)[g1.name] == ("keep", ["quarantine_present", "receipt_unverified"])
    g1.unlink()

    # A different backup re-attested at the name keeps both (F7 round 3): no row is planned that apply refuses.
    _make_sqlite_file(g1, ["a different backup"])
    hold_database(g1, allow_store_file=True)
    with generations.writer_lock(selector, allow_selected_receipt_mismatch=True) as held:
        generations.publish_generation(g1, held, mode="restore", expect_sha256=_sha256_bytes(g1))
        generations.publish_generation(g3, held, mode="restore")
        generations.publish_generation(g4, held, mode="restore")
    plan = generations.plan_prune(selector)
    assert _rows(plan)[quarantine.name] == ("keep", ["restored_copy_unverified"])
    assert _rows(plan)[g1.name] == ("keep", ["quarantine_present"])
    assert plan["remove"] == [] and plan["remove_bytes"] == 0
    with generations.writer_lock(selector) as held:
        assert generations.apply_prune(held, expect_plan=plan["plan_sha256"])["results"] == []
    assert quarantine.read_bytes() == backup.read_bytes()

    # The verified identical backup makes the quarantine a removable duplicate, removed before its name.
    g1.chmod(0o644)
    g1.unlink()
    shutil.copy2(backup, g1)
    with generations.writer_lock(selector, allow_selected_receipt_mismatch=True) as held:
        generations.publish_generation(g1, held, mode="restore", expect_sha256=_sha256_bytes(backup))
        generations.publish_generation(g3, held, mode="restore")
        generations.publish_generation(g4, held, mode="restore")
    plan = generations.plan_prune(selector)
    assert [(row["name"], row["reasons"]) for row in plan["remove"]] == [
        (quarantine.name, ["verified_quarantine_duplicate"]),
        (g1.name, ["eligible_for_prune"]),
    ]
    _assert_partition(plan, directory)

    # A quarantine refused at apply time (here busy) skips its generation with no deletion; exit 1 (partial).
    real_leases = generations._write_leases
    quarantine_leases: list[int] = []

    @contextlib.contextmanager
    def busy_quarantine(paths):
        # The re-derived plan probes the quarantine first (free); the reader arrives before apply's own lease.
        if Path(paths[0]) == quarantine:
            quarantine_leases.append(1)
            if len(quarantine_leases) > 1:
                yield ("busy", [])
                return
        with real_leases(paths) as state:
            yield state

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(generations, "_write_leases", busy_quarantine)
        assert cli.main(["prune", "--apply", "--expect-plan", plan["plan_sha256"], "--json", *store]) == 1
    partial = json.loads(capsys.readouterr().out)
    assert _results(partial) == [(quarantine.name, "kept_now_busy"), (g1.name, "kept_quarantine_present")]
    assert partial["unlinked_bytes"] == 0 and partial["complete"] is False
    assert quarantine.exists() and g1.exists()

    # A failed quarantine unlink skips its generation too.
    real_unlink = Path.unlink

    def fail_quarantine(self, *args, **kwargs):
        if self == quarantine:
            raise OSError(errno.EIO, "injected")
        return real_unlink(self, *args, **kwargs)

    with generations.writer_lock(selector) as held, pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "unlink", fail_quarantine)
        result = generations.apply_prune(held, expect_plan=plan["plan_sha256"])
    assert _results(result) == [(quarantine.name, "failed:EIO"), (g1.name, "kept_quarantine_present")]
    assert generations.read_receipt(g1)["state"] == "published"  # type: ignore[index]

    # Pin and selector changes before apply invalidate the quoted plan.
    _pin(directory, g1)
    with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as changed:
        generations.apply_prune(held, expect_plan=plan["plan_sha256"])
    assert changed.value.reason == "prune_plan_changed"
    (directory / f"{g1.name}{generations.PIN_SUFFIX}").unlink()
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g2, held, mode="restore")
        with pytest.raises(generations.GenerationError) as changed:
            generations.apply_prune(held, expect_plan=plan["plan_sha256"])
        assert changed.value.reason == "prune_plan_changed"
        generations.publish_generation(g3, held, mode="restore")
        generations.publish_generation(g4, held, mode="restore")

    # A protected (here selected) generation keeps its name while its duplicate quarantine goes; its receipt is
    # never touched by the quarantine row.
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g1, held, mode="restore")
    receipt_bytes = generations.receipt_path(g1).read_bytes()
    plan = generations.plan_prune(selector)
    assert _rows(plan)[quarantine.name] == ("remove", ["verified_quarantine_duplicate"])
    assert _rows(plan)[g1.name] == ("keep", ["selected"])
    with generations.writer_lock(selector) as held:
        assert _results(generations.apply_prune(held, expect_plan=plan["plan_sha256"])) == [(quarantine.name, "removed")]
    assert not quarantine.exists() and g1.read_bytes() == backup.read_bytes()
    assert generations.receipt_path(g1).read_bytes() == receipt_bytes
    shutil.copy2(g1, quarantine)
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g3, held, mode="restore")
        generations.publish_generation(g4, held, mode="restore")

    # Joint removal: the quarantine first, then the generation, with a tombstone receipt kept for restores.
    plan = generations.plan_prune(selector)
    assert cli.main(["prune", "--apply", "--expect-plan", plan["plan_sha256"], "--json", *store]) == 0
    done = json.loads(capsys.readouterr().out)
    assert _results(done) == [(quarantine.name, "removed"), (g1.name, "removed")] and done["complete"] is True
    assert done["unlinked_bytes"] == 2 * backup.stat().st_size
    assert not quarantine.exists() and not g1.exists() and g2.exists() and g3.exists() and g4.exists()
    tombstone = generations.read_receipt(g1)
    assert tombstone is not None and tombstone["state"] == "pruned" and tombstone["prune_plan_sha256"] == plan["plan_sha256"]
    assert cli.main(["generations", "--json", *store]) == 0
    status = {row["name"]: row for row in json.loads(capsys.readouterr().out)["generations"]}
    assert status[g1.name]["present"] is False and status[g2.name]["pinned"] is True

    # Late sidecars after the rename put the generation back with its published receipt (F6).
    assert cli.main(["unpin", g2.name, *store]) == 0
    plan = generations.plan_prune(selector)
    assert [row["name"] for row in plan["remove"]] == [g2.name]
    real_rename = os.rename

    def sidecar_after_rename(src, dst):
        real_rename(src, dst)
        if Path(src) == g2:
            Path(f"{g2}-wal").write_bytes(b"")

    with generations.writer_lock(selector) as held, pytest.MonkeyPatch.context() as patch:
        patch.setattr(generations.os, "rename", sidecar_after_rename)
        assert _results(generations.apply_prune(held, expect_plan=plan["plan_sha256"])) == [(g2.name, "kept_now_busy")]
    assert g2.exists() and not _quarantine(g2).exists()
    assert generations.read_receipt(g2)["state"] == "published"  # type: ignore[index]
    Path(f"{g2}-wal").unlink()

    # A reader that opens after apply's leases are taken breaks a lease and keeps the file (F1 named path).
    plan = generations.plan_prune(selector)
    real_write_receipt = generations._write_receipt
    late: list[subprocess.Popen] = []

    def open_during_tombstone(generation, payload):
        if generation == g2 and payload.get("state") == "pruned":
            leased = []
            for entry in Path("/proc/self/fd").iterdir():
                with contextlib.suppress(OSError):
                    if os.readlink(entry) == str(g2):
                        leased.append(int(entry.name))
            assert leased, "apply holds no descriptor on the generation while tombstoning it"
            late.append(_spawn_open(g2))
            wait_until(
                lambda: any(fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK for fd in leased),
                timeout=10,
                message="the late reader's open to break the write lease",
            )
        real_write_receipt(generation, payload)

    try:
        with generations.writer_lock(selector) as held, pytest.MonkeyPatch.context() as patch:
            patch.setattr(generations, "_write_receipt", open_during_tombstone)
            assert _results(generations.apply_prune(held, expect_plan=plan["plan_sha256"])) == [(g2.name, "kept_now_busy")]
        assert g2.exists() and generations.read_receipt(g2)["state"] == "published"  # type: ignore[index]
        assert late[0].stdout is not None
        with selectors.PollSelector() as poller:
            poller.register(late[0].stdout, selectors.EVENT_READ)
            assert poller.select(10)
        assert late[0].stdout.readline() == b"ready\n"
        assert _rows(generations.plan_prune(selector))[g2.name] == ("keep", ["open_reader"])
    finally:
        for child in late:
            _release(child)

    # Once the name is taken away under the leases, no open by name reaches the file; a failed directory
    # sync still counts the unlinked bytes and never reports the deletion as durable.
    plan = generations.plan_prune(selector)
    after_rename: list[int] = []
    unlinked: list[Path] = []
    real_fsync = generations._fsync_path

    def open_after_rename(src, dst):
        real_rename(src, dst)
        if Path(src) == g2:
            probe = "import sys; open(sys.argv[1], 'rb')"
            after_rename.append(
                subprocess.run([sys.executable, "-c", probe, str(g2)], stderr=subprocess.DEVNULL, timeout=10).returncode
            )

    def record_unlink(self, *args, **kwargs):
        real_unlink(self, *args, **kwargs)
        unlinked.append(self)

    def fail_sync_after_unlink(path, *, directory=False):
        if unlinked and directory:
            raise OSError(errno.EIO, "injected")
        real_fsync(path, directory=directory)

    size = g2.stat().st_size
    with generations.writer_lock(selector) as held, pytest.MonkeyPatch.context() as patch:
        patch.setattr(generations.os, "rename", open_after_rename)
        patch.setattr(Path, "unlink", record_unlink)
        patch.setattr(generations, "_fsync_path", fail_sync_after_unlink)
        result = generations.apply_prune(held, expect_plan=plan["plan_sha256"])
    assert _results(result) == [(g2.name, "unlinked_not_durable")]
    assert result["unlinked_bytes"] == size and result["complete"] is False
    assert after_rename == [1]
    assert not g2.exists() and not _quarantine(g2).exists()


def test_prune_refuses_unprovable_displacement(publish_store, capsys, backup_run):
    """Defect class: the generation displaced by an unrecorded selector switch is planned for removal.

    Prune still requires evidence of the last selector switch. Only a switch record
    bound to the live selector link proves which one that is: a legacy receipt's ``previous``, a record for
    another link, or a malformed record refuses the plan instead of guessing.
    """
    selector, directory, g1 = publish_store
    store = ["--store", str(selector)]
    g2 = _add_generation(directory, "20261130T020000Z", ["g2"], previous=g1.name)
    g3 = _add_generation(directory, "20261130T030000Z", ["g3"], previous=g2.name)
    g4 = _add_generation(directory, "20261130T040000Z", ["g4"], previous=g3.name)

    def refused() -> str:
        with pytest.raises(generations.GenerationError) as refusal:
            generations.plan_prune(selector)
        return refusal.value.reason

    def displaced() -> str | None:
        return generations.plan_prune(selector)["last_switch"]["displaced"]

    # Selections made before records existed (here by hand): the selected receipt's previous never stands in.
    _select(selector, g4)
    assert refused() == "last_switch_unresolved"
    capsys.readouterr()
    assert cli.main(["prune", *store]) == 3
    assert "the next publish or restore records it" in capsys.readouterr().err

    # Displacement remains auditable but does not keep a backed-up generation.
    for generation in (g1, g2, g3, g4):
        backup_run(generation)
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g2, held, mode="restore")
    assert displaced() == g4.name
    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["g2", "g5"])
    with generations.writer_lock(selector) as held:
        g5 = generations.publish_generation(
            candidate, held, mode="publish", now=datetime(2026, 11, 30, 5, 0, 0, tzinfo=UTC)
        ).generation
    plan = generations.plan_prune(selector)
    assert plan["last_switch"]["displaced"] == g2.name
    assert _rows(plan) == {
        g1.name: ("remove", ["eligible_for_prune"]),
        g2.name: ("remove", ["eligible_for_prune"]),
        g3.name: ("remove", ["eligible_for_prune"]),
        g4.name: ("remove", ["eligible_for_prune"]),
        g5.name: ("keep", ["selected"]),
    }

    # An unrecorded switch away and back leaves the selection's name unchanged but not its link: the generation
    # it displaced (g1) cannot be told from the recorded one (g2), so nothing is planned.
    _select(selector, g1)
    _select(selector, g5)
    assert refused() == "last_switch_unresolved"
    _select(selector, g3)
    assert refused() == "last_switch_unresolved"

    # Re-selecting the selected generation proves nothing when the live link is unrecorded: still refused.
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g3, held, mode="restore")
    assert refused() == "last_switch_unresolved"

    # The next recorded switch is provable again; re-selecting then carries the committed answer forward.
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g4, held, mode="restore")
    assert displaced() == g3.name
    with generations.writer_lock(selector) as held:
        generations.publish_generation(g4, held, mode="restore")
    assert displaced() == g3.name

    # A crash after the next switch is recorded but before the selector moves keeps the committed answer.
    class _Crash(BaseException):
        pass

    real_replace = os.replace

    def crash_at_selector(src, dst, *args, **kwargs):
        if Path(dst) == selector:
            raise _Crash
        return real_replace(src, dst, *args, **kwargs)

    with pytest.raises(_Crash), generations.writer_lock(selector) as held, pytest.MonkeyPatch.context() as patch:
        patch.setattr(generations.os, "replace", crash_at_selector)
        generations.publish_generation(g1, held, mode="restore")
    assert selector.resolve() == g4.resolve()
    assert displaced() == g3.name

    # A restore onto a missing selector displaces nothing and is recorded, so prune is not refused forever.
    selector.unlink()
    with generations.writer_lock(selector, allow_missing=True) as held:
        generations.publish_generation(g4, held, mode="restore")
    assert displaced() is None

    # A malformed record refuses.
    (directory / generations.LAST_SWITCH_NAME).write_text('{"schema": "sources-generation.last-switch.v1"}')
    assert refused() == "last_switch_malformed"
