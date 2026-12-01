"""M1 defect-class tests: a receipt or restore never attests bytes it did not verify."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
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

    candidate = selector.parent / "stage.db"
    _make_sqlite_file(candidate, ["next"], journal_mode="WAL")
    with generations.writer_lock(selector) as held, pytest.raises(generations.GenerationError) as pub_exc:
        generations.publish_generation(candidate, held, mode="publish")
    assert pub_exc.value.reason == "selected_receipt_mismatch"
    assert generations.read_receipt(g_broken)["state"] == "staged"  # type: ignore[index]

    # Explicit verified restore to g1 succeeds under the lock even when g_broken is selected with bad staged receipt.
    with generations.writer_lock(selector) as held:
        pub = generations.publish_generation(g1, held, mode="restore")
    assert pub.generation == g1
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
    """Defect class: receipt written as staged before os.replace leaves staged receipt on switch failure."""
    selector, gen_dir = _make_store(tmp_path)
    monkeypatch.setattr(generations, "live_store_path", lambda: selector)
    monkeypatch.setenv(generations.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(generations.WAL_CEILING_ENV, "0")

    g0 = _add_generation(gen_dir, "20261130T010000Z", ["g0"], journal_mode="WAL")
    _select(selector, g0)

    candidate = selector.parent / "candidate.db"
    _make_sqlite_file(candidate, ["g0", "g1"], journal_mode="WAL")
    stamp = datetime(2026, 11, 30, 12, 5, 0, tzinfo=UTC)
    expected_new = gen_dir / generations.generation_name(_sha256_bytes(candidate), stamp)

    real_replace = os.replace

    def fail_selector_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == selector:
            raise OSError("injected selector replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(generations.os, "replace", fail_selector_replace)
    with (
        generations.writer_lock(selector) as held,
        pytest.raises(OSError, match="injected selector replace failure"),
    ):
        generations.publish_generation(candidate, held, mode="publish", now=stamp)

    assert selector.resolve() == g0.resolve()
    g0_receipt = generations.read_receipt(g0)
    new_receipt = generations.read_receipt(expected_new)
    assert g0_receipt is not None and g0_receipt["state"] == "published"
    assert new_receipt is not None and new_receipt["state"] == "published"
    assert new_receipt["sha256"] == _sha256_bytes(expected_new)

    # Same invariant for restore when selector os.replace fails: both receipts remain published, selector unchanged.
    g_target = _add_generation(gen_dir, "20261130T020000Z", ["restore-target"], journal_mode="DELETE")
    target_receipt_before = generations.receipt_path(g_target).read_bytes()
    with (
        generations.writer_lock(selector) as held,
        pytest.raises(OSError, match="injected selector replace failure"),
    ):
        generations.publish_generation(g_target, held, mode="restore")

    assert selector.resolve() == g0.resolve()
    assert generations.read_receipt(g0)["state"] == "published"  # type: ignore[index]
    assert generations.read_receipt(g_target)["state"] == "published"  # type: ignore[index]
    assert generations.receipt_path(g_target).read_bytes() == target_receipt_before
