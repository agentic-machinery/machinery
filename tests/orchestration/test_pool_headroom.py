"""Headroom of lu.slice and of the workers' own slice inside it, from fake cgroup v2 files (#9975, #2960)."""

from __future__ import annotations

from pathlib import Path

import pytest

from lu_machinery.orchestration import pool_headroom

_GIB = 1024**3


def fake_cgroup(
    directory: Path,
    *,
    current: int | str,
    active_file: int = 0,
    inactive_file: int = 0,
    high: int | str = "max",
    maximum: int | str = "max",
    stat: str | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "memory.current").write_text(f"{current}\n", encoding="ascii")
    (directory / "memory.high").write_text(f"{high}\n", encoding="ascii")
    (directory / "memory.max").write_text(f"{maximum}\n", encoding="ascii")
    if stat is None:
        stat = f"anon 1\nfile {active_file + inactive_file}\nactive_file {active_file}\ninactive_file {inactive_file}\n"
    (directory / "memory.stat").write_text(stat, encoding="ascii")
    return directory


def test_use_excludes_reclaimable_file_cache(tmp_path):
    pool = fake_cgroup(
        tmp_path / "lu.slice", current=10 * _GIB, active_file=3 * _GIB, inactive_file=2 * _GIB, high=12 * _GIB
    )

    check = pool_headroom.check_pool(2 * _GIB, pool)

    assert check.skipped is None
    assert check.memory is not None
    assert check.memory.nonreclaimable == 5 * _GIB
    assert check.headroom_bytes == 7 * _GIB
    assert check.fits
    assert check.clause() == "lu.slice 5.0/12.0 GiB non-cache (+5.0 GiB file cache; worker reserve 2 GiB)"


def test_reserve_past_memory_high_does_not_fit(tmp_path):
    pool = fake_cgroup(tmp_path / "lu.slice", current=13 * _GIB, active_file=2 * _GIB, high=12 * _GIB)

    check = pool_headroom.check_pool(2 * _GIB, pool)

    assert not check.fits
    assert check.failure() == (
        "lu.slice non-cache use 11.0 GiB plus a 2 GiB worker reserve exceeds MemoryHigh 12.0 GiB"
    )


def test_reserve_exactly_at_memory_high_fits(tmp_path):
    pool = fake_cgroup(tmp_path / "lu.slice", current=10 * _GIB, high=12 * _GIB)

    assert pool_headroom.check_pool(2 * _GIB, pool).fits
    assert not pool_headroom.check_pool(2 * _GIB + 1, pool).fits


def test_memory_max_is_the_limit_when_high_is_unset(tmp_path):
    pool = fake_cgroup(tmp_path / "lu.slice", current=13 * _GIB, high="max", maximum=14 * _GIB)

    check = pool_headroom.check_pool(2 * _GIB, pool)

    assert not check.fits
    assert "exceeds MemoryMax 14.0 GiB" in check.failure()


def test_uncapped_pool_always_fits(tmp_path):
    pool = fake_cgroup(tmp_path / "lu.slice", current=40 * _GIB)

    check = pool_headroom.check_pool(2 * _GIB, pool)

    assert check.fits
    assert check.headroom_bytes is None
    assert "no limit" in check.clause()


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda d: None, "memory.current unavailable"),
        (lambda d: fake_cgroup(d, current="garbage"), "memory.current is not a number"),
        (lambda d: fake_cgroup(d, current=_GIB, stat="anon 1\n"), "no active_file/inactive_file"),
        (lambda d: fake_cgroup(d, current=_GIB, stat="active_file x\ninactive_file 1\n"), "no active_file"),
    ],
)
def test_missing_or_invalid_files_skip_without_raising(tmp_path, setup, reason):
    directory = tmp_path / "lu.slice"
    setup(directory)

    check = pool_headroom.check_pool(2 * _GIB, directory)

    assert check.memory is None
    assert reason in (check.skipped or "")
    assert check.fits
    assert check.clause().startswith("lu.slice pool check skipped (")
    assert str(tmp_path) not in check.clause()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/user.slice/lu.slice/lu-dispatch.slice", "user.slice/lu.slice/lu-dispatch.slice"),
        ("", None),
        (None, None),
        ("relative/lu.slice", None),
        ("/user.slice/../etc", None),
    ],
)
def test_cgroup_dir_accepts_only_absolute_safe_paths(value, expected):
    result = pool_headroom.cgroup_dir(value)
    assert result == (None if expected is None else pool_headroom.CGROUP_ROOT / expected)


@pytest.mark.parametrize(
    ("high", "maximum", "reason"),
    [
        ("12G", 14 * _GIB, "lu.slice memory.high is neither a number nor 'max'"),
        ("", 14 * _GIB, "lu.slice memory.high is neither a number nor 'max'"),
        ("-1", 14 * _GIB, "lu.slice memory.high is negative"),
        (12 * _GIB, "garbage", "lu.slice memory.max is neither a number nor 'max'"),
        ("max", "garbage", "lu.slice memory.max is neither a number nor 'max'"),
    ],
)
def test_malformed_limit_skips_instead_of_falling_back(tmp_path, high, maximum, reason):
    pool = fake_cgroup(tmp_path / "lu.slice", current=25 * _GIB, high=high, maximum=maximum)

    check = pool_headroom.check_pool(2 * _GIB, pool)

    assert check.memory is None
    assert check.skipped == reason
    assert check.clause() == f"lu.slice pool check skipped ({reason})"


@pytest.mark.parametrize("stat", [
    "active_file 1\nactive_file 2\ninactive_file 0\n",
    "active_file -1\ninactive_file 0\n",
    "active_file 2\ninactive_file 0 extra\n",
])
def test_ambiguous_cache_cannot_lower_shared_charge(tmp_path, stat):
    """A duplicate, negative or malformed counter must not create free bytes for a claim."""
    pool = fake_cgroup(tmp_path / "pool", current=100, stat=stat)
    assert pool_headroom.file_cache_bytes(pool) is None
    assert isinstance(pool_headroom.read_slice_memory(pool), str)


def _nested(tmp_path: Path, *, pool_high: int | str, inner_high: int | str, used: int, drivers: int = 0) -> Path:
    """A pool whose workers use ``used`` and whose drivers use ``drivers`` more; both hold the same file cache."""
    cache = 3 * _GIB
    pool = fake_cgroup(tmp_path / "lu.slice", current=used + drivers + cache, inactive_file=cache, high=pool_high)
    fake_cgroup(pool / "lu-dispatch.slice", current=used + cache, inactive_file=cache, high=inner_high)
    return pool


@pytest.mark.parametrize(
    ("pool_high", "inner_high", "drivers", "group", "limit"),
    [
        (40 * _GIB, 10 * _GIB, 0, "lu-dispatch.slice", "10.0"),
        # The lower limit is not always the tighter one: drivers may have filled the pool around the workers.
        (12 * _GIB, 10 * _GIB, 3 * _GIB, "lu.slice", "12.0"),
        ("max", 10 * _GIB, 0, "lu-dispatch.slice", "10.0"),
        (10 * _GIB, "max", 0, "lu.slice", "10.0"),
    ],
)
def test_worker_must_fit_under_the_tighter_group_and_the_refusal_names_it(
    tmp_path, pool_high, inner_high, drivers, group, limit
):
    pool = _nested(tmp_path, pool_high=pool_high, inner_high=inner_high, used=8 * _GIB, drivers=drivers)
    room = 1 * _GIB if drivers else 2 * _GIB

    assert pool_headroom.check_pool(room, pool).fits
    full = pool_headroom.check_pool(room + 1, pool)

    assert not full.fits
    assert full.failure().startswith(f"{group} non-cache use ")
    assert full.failure().endswith(f" exceeds MemoryHigh {limit} GiB")


def _unlimited(inner: Path) -> None:
    fake_cgroup(inner, current=_GIB)


def _without_memory_files(inner: Path) -> None:
    inner.mkdir()


@pytest.mark.parametrize("setup", [lambda inner: None, _without_memory_files, _unlimited])
def test_inner_group_without_a_limit_leaves_the_decision_to_the_pool(tmp_path, setup):
    pool = fake_cgroup(tmp_path / "lu.slice", current=8 * _GIB, high=10 * _GIB)
    setup(pool / "lu-dispatch.slice")

    assert pool_headroom.check_pool(2 * _GIB, pool).fits
    full = pool_headroom.check_pool(2 * _GIB + 1, pool)
    assert not full.fits
    assert full.failure().startswith("lu.slice non-cache use ")


@pytest.mark.parametrize("name", ["memory.current", "memory.stat", "memory.high", "memory.max"])
def test_unreadable_inner_group_refuses_although_the_pool_has_room(tmp_path, name):
    pool = _nested(tmp_path, pool_high=40 * _GIB, inner_high=10 * _GIB, used=_GIB)
    (pool / "lu-dispatch.slice" / name).write_text("garbage\n", encoding="ascii")

    check = pool_headroom.check_pool(_GIB, pool)

    assert not check.fits
    assert check.failure().startswith("lu-dispatch.slice memory use and limit cannot be read (")
    assert name in check.failure()
    assert str(tmp_path) not in check.failure()
