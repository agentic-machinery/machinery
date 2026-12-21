"""Fail-closed logical store bindings; all data is synthetic and local."""

import os
import platform
import select
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

import pytest

from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.storage import topology as storage

STORES = ['sources', 'vesum', 'lexdata']
_REAL_FS_TYPE = storage._fs_type_for_path
_REAL_MOUNT_TABLE_CHANGED = storage._mount_table_changed
_REAL_READ_MOUNTS_FD = storage._read_mounts_fd
_REAL_PARSE_PROC_MOUNTS = storage._parse_proc_mounts


@pytest.fixture
def checkouts(tmp_path, monkeypatch):
    primary = tmp_path / 'primary'
    worktree = tmp_path / 'worker'
    for root in (primary, worktree):
        (root / 'scripts').mkdir(parents=True)
        (root / 'data').mkdir()
    gitdir = primary / '.git' / 'worktrees' / 'worker'
    gitdir.mkdir(parents=True)
    (worktree / '.git').write_text(f'gitdir: {gitdir}\n')
    monkeypatch.setattr(storage, '_fs_type_for_path', lambda path: 'ext4')
    return primary, worktree


def make_db(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE proof (value TEXT)')
        conn.execute("INSERT INTO proof VALUES ('intended')")
        conn.commit()
    return path


def refusal(result, reason):
    assert isinstance(result, storage.StoreRefusal)
    assert result.reason == reason
    assert not hasattr(result, 'path')


@pytest.mark.parametrize('store', STORES)
@pytest.mark.parametrize('linked', [False, True])
def test_primary_store_success(checkouts, store, linked):
    primary, worker = checkouts
    db = make_db(primary / 'data' / f'{store}.db')
    result = storage.resolve_store(store, worker if linked else primary, env={})
    assert result == storage.StoreBinding(store, db, provenance='primary_checkout')
    assert result.access_mode == 'read'
    with closing(open_readonly(result.path)) as conn:
        assert conn.execute('SELECT value FROM proof').fetchone() == ('intended',)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute('CREATE TABLE forbidden (x)')


@pytest.mark.parametrize('store', STORES)
@pytest.mark.parametrize('value,reason', [('', 'empty_override'), ('  ', 'empty_override'),
    ('relative/sources.db', 'relative_override'), ('file:/sources.db?mode=ro', 'uri_override')])
def test_invalid_override_has_no_path(checkouts, store, value, reason):
    primary, worker = checkouts
    make_db(primary / 'data' / f'{store}.db')
    refusal(storage.resolve_store(store, worker, env={f'LU_{store.upper()}_DB': value}), reason)


@pytest.mark.parametrize('store', STORES)
@pytest.mark.parametrize('directory', [False, True])
def test_missing_or_directory_override(checkouts, store, directory):
    primary, worker = checkouts
    path = primary / 'override'
    if directory:
        path.mkdir()
    refusal(storage.resolve_store(store, worker, env={f'LU_{store.upper()}_DB': str(path)}),
            'not_a_file' if directory else 'store_missing')
    assert not (primary / 'data' / f'{store}.db').exists()


@pytest.mark.parametrize('store', STORES)
def test_missing_primary_has_no_path(checkouts, store):
    _, worker = checkouts
    refusal(storage.resolve_store(store, worker, env={}), 'store_missing')


@pytest.mark.parametrize('fs,reason', [('nfs', 'locality_network'), ('cifs', 'locality_network'),
                                      (None, 'locality_unknown'), ('unrecognized', 'locality_unknown')])
@pytest.mark.parametrize('injected', [False, True])
def test_locality_fail_closed(checkouts, monkeypatch, fs, reason, injected):
    primary, worker = checkouts
    db = make_db(primary / 'override.db')
    monkeypatch.setattr(storage, '_fs_type_for_path', lambda path: fs)
    refusal(storage.resolve_store('sources', worker,
        binding=storage.StoreBinding('sources', db) if injected else None,
        env={'LU_SOURCES_DB': str(db)}), reason)


def test_locality_dependency_unavailable(checkouts, monkeypatch):
    import sys
    primary, worker = checkouts
    db = make_db(primary / 'override.db')
    monkeypatch.undo()
    monkeypatch.setattr(storage, '_PROC_MOUNTS_PATH', str(primary / 'no-such-mounts'))
    monkeypatch.setattr(storage, '_FILE_FS_TYPES', {})
    monkeypatch.setitem(sys.modules, 'psutil', None)
    storage._close_mounts_watch()
    try:
        refusal(storage.resolve_store('sources', worker, env={'LU_SOURCES_DB': str(db)}), 'locality_unknown')
    finally:
        storage._close_mounts_watch()


@pytest.mark.parametrize('store', STORES)
@pytest.mark.parametrize('symlink', [False, True, 'dangling'])
def test_worktree_store_refused_even_with_override(checkouts, store, symlink):
    primary, worker = checkouts
    db = make_db(primary / 'data' / f'{store}.db')
    own = worker / 'data' / f'{store}.db'
    if symlink:
        own.symlink_to(db if symlink is True else primary / 'absent.db')
    else:
        own.touch()
    refusal(storage.resolve_store(store, worker, env={f'LU_{store.upper()}_DB': str(db)}),
            'worktree_local_store')


@pytest.mark.parametrize('store', STORES)
@pytest.mark.parametrize('symlink', [False, True])
def test_special_override_and_injected_precedence(checkouts, monkeypatch, store, symlink):
    primary, worker = checkouts
    target = make_db(primary / 'special ?#% evidence.db')
    db = primary / 'alias ?#%.db'
    if symlink:
        db.symlink_to(target)
    else:
        db = target
    key = f'LU_{store.upper()}_DB'
    monkeypatch.setenv(key, str(db))
    assert storage.resolve_store(store, worker).path == target
    monkeypatch.setenv(key, '')
    result = storage.resolve_store(store, worker, binding=storage.StoreBinding(store, db))
    assert result.path == target and result.provenance == 'injected'
    refusal(storage.resolve_store(store, worker), 'empty_override')


def test_injected_binding_mismatch_and_write_refused(checkouts):
    primary, worker = checkouts
    db = make_db(primary / 'fixture.db')
    refusal(storage.resolve_store('sources', worker, binding=storage.StoreBinding('vesum', db)), 'invalid_binding')
    refusal(storage.resolve_store('sources', worker,
            binding=storage.StoreBinding('sources', db, access_mode='write')), 'invalid_binding')


def test_lexdata_override_never_reads_another_store(checkouts):
    primary, worker = checkouts
    make_db(primary / 'data' / 'sources.db')
    refusal(storage.resolve_store('lexdata', worker, env={'LU_SOURCES_DB': str(primary / 'data' / 'sources.db')}),
            'store_missing')


def test_unknown_and_network_locality_probes(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, '_fs_type_for_path', lambda path: '')
    assert storage._store_locality(tmp_path) == 'unknown'
    assert storage._store_locality(Path('//server/UkrainianData/store.db')) == 'network'


def test_injected_missing_store_never_falls_back(checkouts):
    primary, worker = checkouts
    make_db(primary / 'data' / 'sources.db')
    refusal(storage.resolve_store('sources', worker,
            binding=storage.StoreBinding('sources', primary / 'missing.db'), env={}), 'store_missing')


def test_uninspectable_path_has_no_path(checkouts, monkeypatch):
    _, worker = checkouts
    def unavailable(path, *args, **kwargs):
        raise OSError('unavailable')
    monkeypatch.setattr(storage, 'default_repository_root', unavailable)
    refusal(storage.resolve_store('sources', worker, env={}), 'store_unavailable')


@pytest.mark.parametrize('store', STORES)
@pytest.mark.parametrize('injected', [False, True])
def test_nul_path_returns_path_free_refusal(checkouts, store, injected):
    primary, worker = checkouts
    db = make_db(primary / 'data' / f'{store}.db')
    raw = str(db) + '\0'
    refusal(storage.resolve_store(store, worker,
        binding=storage.StoreBinding(store, Path(raw)) if injected else None,
        env={f'LU_{store.upper()}_DB': raw}), 'store_unavailable')


GENERATION = 'sources.20260101T000000Z-0123456789ab.db'


def make_selector(selector, text=f'sources-generations/{GENERATION}'):
    directory = selector.with_name('sources-generations')
    directory.mkdir(parents=True, exist_ok=True)
    generation = make_db(directory / GENERATION)
    selector.symlink_to(text)
    return generation


@pytest.mark.parametrize('linked', [False, True])
def test_primary_selector_resolves_to_its_generation(checkouts, linked):
    primary, worker = checkouts
    generation = make_selector(primary / 'data' / 'sources.db')
    result = storage.resolve_store('sources', worker if linked else primary, env={})
    assert result == storage.StoreBinding('sources', generation, provenance='primary_checkout')
    with closing(open_readonly(result.path)) as conn:
        assert conn.execute('SELECT value FROM proof').fetchone() == ('intended',)


@pytest.mark.parametrize('target,reason', [
    ('absolute', 'selector_target_outside_generations'),
    ('../escape.db', 'selector_target_outside_generations'),
    ('sources-generations/other.db', 'selector_target_outside_generations'),
    ('sources-generations/sources.20260102T000000Z-0123456789ab.db', 'selected_generation_missing'),
])
def test_primary_selector_outside_its_generation_directory_is_refused(checkouts, target, reason):
    primary, worker = checkouts
    elsewhere = make_db(primary / 'elsewhere.db')
    make_selector(primary / 'data' / 'sources.db', str(elsewhere) if target == 'absolute' else target)
    refusal(storage.resolve_store('sources', worker, env={}), reason)


def test_override_selector_needs_a_real_generation_directory(checkouts, tmp_path):
    _, worker = checkouts
    store = tmp_path / 'store'
    generation = make_selector(store / 'sources.db')
    env = {'LU_SOURCES_DB': str(store / 'sources.db')}
    assert storage.resolve_store('sources', worker, env=env).path == generation
    real = store / 'real-generations'
    (store / 'sources-generations').rename(real)
    (store / 'sources-generations').symlink_to(real)
    refusal(storage.resolve_store('sources', worker, env=env), 'generations_dir_not_real_directory')


def test_selector_keeps_locality_and_worktree_refusals(checkouts, monkeypatch):
    primary, worker = checkouts
    generation = make_selector(primary / 'data' / 'sources.db')
    monkeypatch.setattr(storage, '_fs_type_for_path', lambda path: 'nfs')
    refusal(storage.resolve_store('sources', worker, env={}), 'locality_network')
    monkeypatch.setattr(storage, '_fs_type_for_path', lambda path: 'ext4')
    (worker / 'data' / 'sources.db').symlink_to(f'sources-generations/{generation.name}')
    refusal(storage.resolve_store('sources', worker, env={}), 'worktree_local_store')


def _format_proc_mounts(mounts: dict[str, str] | list[tuple[str, str]]) -> bytes:
    """Format a synthetic Linux /proc/self/mountinfo table with procfs octal escapes."""
    items = mounts.items() if isinstance(mounts, dict) else mounts
    lines: list[bytes] = []
    for ident, (mountpoint, fstype) in enumerate(items, 1):
        escaped = (
            mountpoint.replace('\\', '\\134')
            .replace(' ', '\\040')
            .replace('\t', '\\011')
            .replace('\n', '\\012')
        )
        lines.append(os.fsencode(f'{ident} 0 8:1 / {escaped} rw shared:3 - {fstype} dev rw\n'))
    return b''.join(lines)


class _Partitions:
    """A fake ``psutil`` whose fallback ``disk_partitions`` scans the test counts."""

    def __init__(self, mounts: dict[str, str]):
        self.mounts = mounts
        self.calls = 0

    def disk_partitions(self, all=False):
        from types import SimpleNamespace
        self.calls += 1
        return [SimpleNamespace(mountpoint=mount, fstype=fs) for mount, fs in self.mounts.items()]


class _WatchedMounts:
    """Synthetic watched Linux /proc/self/mountinfo descriptor plus fallback ``psutil``."""

    def __init__(self, mounts_path: Path, mounts: dict[str, str], psutil_fallback: _Partitions):
        self.mounts_path = mounts_path
        self.mounts = mounts
        self.psutil = psutil_fallback
        self.visible_id: int | None = None
        self.watched_reads = 0
        self.pending = True  # a new watch has seen nothing yet
        self.watchable = True
        self.during_read = None
        self.during_parse = None
        self.read_error: OSError | None = None
        self.sync()

    def mount_id(self, fd: int) -> int:
        if self.visible_id is not None:
            return self.visible_id
        path = Path(os.readlink(f'/proc/self/fd/{fd}'))
        # Ordinary fixtures have one row per mount. Stacks independently
        # specify which ID the file descriptor actually sees.
        root = max((m for m in self.mounts if path.is_relative_to(m)), key=len)
        return list(self.mounts).index(root) + 1

    def sync(self) -> None:
        self.mounts_path.write_bytes(_format_proc_mounts(self.mounts))

    def set_mount(self, mountpoint: str, fstype: str, *, notify: bool = False) -> None:
        self.mounts[mountpoint] = fstype
        self.sync()
        if notify:
            self.change()

    def change(self) -> None:
        self.pending = True

    def poll_changed(self) -> bool | None:
        if not self.watchable:
            storage._close_mounts_watch()
            return None
        if storage._mounts_watch is None:
            storage._mounts_watch = os.open(str(self.mounts_path), os.O_RDONLY | os.O_CLOEXEC)
            self.pending = False
            return True
        pending, self.pending = self.pending, False
        return pending

    def read_fd(self, watch_fd: int) -> bytes:
        self.watched_reads += 1
        if self.read_error is not None:
            raise self.read_error
        raw = _REAL_READ_MOUNTS_FD(watch_fd)
        if self.during_read is not None:
            self.during_read()
        return raw

    def parse(self, raw: bytes) -> Mapping[int, str]:
        entries = _REAL_PARSE_PROC_MOUNTS(raw)
        if self.during_parse is not None:
            self.during_parse()
        return entries


@pytest.fixture
def mount_table(checkouts, monkeypatch, tmp_path):
    import sys
    mounts_file = tmp_path / 'proc_mounts'
    root = str(tmp_path.resolve())
    fallback = _Partitions({root: 'ext4'})
    table = _WatchedMounts(mounts_file, {root: 'ext4'}, fallback)
    storage._close_mounts_watch()
    monkeypatch.setattr(storage, '_fd_mount_id', table.mount_id)
    monkeypatch.setitem(sys.modules, 'psutil', fallback)
    monkeypatch.setattr(storage, '_fs_type_for_path', _REAL_FS_TYPE)
    monkeypatch.setattr(storage, '_FILE_FS_TYPES', {})
    monkeypatch.setattr(storage, '_PROC_MOUNTS_PATH', str(mounts_file))
    monkeypatch.setattr(storage, '_mount_table_changed', table.poll_changed)
    monkeypatch.setattr(storage, '_read_mounts_fd', table.read_fd)
    monkeypatch.setattr(storage, '_parse_proc_mounts', table.parse)
    try:
        yield table
    finally:
        storage._close_mounts_watch()


def test_repeated_lookup_of_unchanged_store_does_not_rescan_mounts(checkouts, mount_table):
    """Defect class: every dictionary lookup pays for a full mount-table scan (#3072)."""
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    expected = storage.StoreBinding('vesum', db, provenance='primary_checkout')
    assert storage.resolve_store('vesum', worker, env={}) == expected
    assert storage.resolve_store('vesum', worker, env={}) == expected
    assert mount_table.watched_reads == 1
    assert mount_table.psutil.calls == 0


def test_changed_store_or_mounts_are_never_served_from_stale_locality(checkouts, mount_table, tmp_path):
    """Defect class: a cached "local" type admits a path, file or mount that is now network storage."""
    primary, worker = checkouts
    local = make_db(primary / 'local.db')
    assert storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(local)}).path == local
    # Another path to the very same file (same inode and mtime) on a network mount.
    share = tmp_path / 'share'
    share.mkdir()
    os.link(local, share / 'linked.db')
    mount_table.set_mount(str(share.resolve()), 'cifs')
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(share / 'linked.db')}),
            'locality_network')
    # The same path after the file changed.
    assert storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(local)}).path == local
    mount_table.set_mount(str(primary.resolve()), 'nfs')
    stamp = local.stat().st_mtime_ns
    os.utime(local, ns=(stamp + 1_000_000, stamp + 1_000_000))
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(local)}), 'locality_network')
    # The same unchanged file after a mount or unmount.
    other = make_db(tmp_path / 'other.db')
    assert storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(other)}).path == other
    mount_table.set_mount(str(tmp_path.resolve()), 'nfs4', notify=True)
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(other)}), 'locality_network')
    assert mount_table.psutil.calls == 0


def test_mount_change_during_a_scan_is_not_remembered(checkouts, mount_table):
    """Defect class: a stale filesystem type seen while the mount table changed is returned or cached.

    A local bind mount covers a network store's directory while the watched fd is read, then
    goes away. The affected lookup must discard the obsolete snapshot, retry, and refuse the
    exposed network store; continuous mount churn must fail closed as unknown.
    """
    primary, worker = checkouts
    make_db(primary / 'data' / 'vesum.db')

    def unmount_bind():
        mount_table.during_read = None
        mount_table.set_mount(str(primary.resolve()), 'nfs', notify=True)

    mount_table.set_mount(str(primary.resolve()), 'ext4')
    mount_table.during_read = unmount_bind
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert mount_table.watched_reads == 2
    assert mount_table.psutil.calls == 0

    # Non-cacheable directory probes also discard obsolete snapshots and retry.
    mount_table.set_mount(str(primary.resolve()), 'ext4', notify=True)
    mount_table.during_read = unmount_bind
    assert storage.store_locality(primary) == 'network'
    assert mount_table.watched_reads == 4

    # Continuous churn across all bounded retry attempts fails closed on every entry point,
    # including is_network_filesystem_path() and resolve_active_sources_db(refuse_network=True).
    sources_db = make_db(primary / 'data' / 'sources.db')
    mount_table.set_mount(str(primary.resolve()), 'nfs4', notify=True)
    mount_table.during_read = mount_table.change
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_unknown')
    assert storage.store_locality(sources_db) == 'unknown'
    assert storage.is_network_filesystem_path(sources_db) is True
    active = storage.resolve_active_sources_db(primary, env={}, refuse_network=True)
    assert active.refused_network is True
    assert active.is_local is False
    mount_table.during_read = None
    assert mount_table.watched_reads == 4 + 4 * storage._MOUNTS_SCAN_MAX_ATTEMPTS
    assert mount_table.psutil.calls == 0


def test_mount_change_seen_by_another_lookup_during_a_scan_is_not_remembered(checkouts, mount_table, tmp_path):
    """Defect class: a concurrent lookup consumes the mount-change signal while a scan runs.

    The other lookup clears the cache; the scan that overlapped the change must discard its
    obsolete result, retry against the settled table, and refuse the exposed network mount.
    """
    primary, worker = checkouts
    make_db(primary / 'data' / 'vesum.db')
    elsewhere = make_db(tmp_path / 'elsewhere.db')

    def unmount_bind_seen_elsewhere():
        mount_table.during_parse = None
        mount_table.set_mount(str(primary.resolve()), 'nfs', notify=True)
        assert storage.resolve_store('lexdata', worker, env={'LU_LEXDATA_DB': str(elsewhere)}).path == elsewhere

    mount_table.set_mount(str(primary.resolve()), 'ext4')
    mount_table.during_parse = unmount_bind_seen_elsewhere
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert mount_table.psutil.calls == 0


def test_ancestor_rename_with_unchanged_mtime_and_quiet_watch_revalidates_cache(
    checkouts, mount_table, monkeypatch,
):
    """Defect class: renaming a mount ancestor preserves path and mtime with a quiet watch, serving a stale cache hit."""
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    # A quiet ancestor cutover can expose another bind mount even on
    # the same device, with the same path and file timestamps.
    mount_table.visible_id = 1
    mount_table.mounts_path.write_bytes(_format_proc_mounts([
        (str(primary.resolve()), 'ext4'), ('/other', 'nfs4'),
    ]))
    assert storage.resolve_store('vesum', worker, env={}).path == db
    # A stable descriptor identity hits even on a mixed-device filesystem.
    assert storage.resolve_store('vesum', worker, env={}).path == db
    assert mount_table.watched_reads == 1

    # Quiet ancestor directory cutover occurs right as _MOUNTS_LOCK is acquired and
    # _mounts_generation_now() runs (same path, preserved mtime_ns, notify=False).
    # Both IDs were present before the rename. Only the reachable one changes.
    orig_poll = mount_table.poll_changed
    cutover_done = False

    def poll_with_quiet_cutover():
        nonlocal cutover_done
        result = orig_poll()
        if not cutover_done:
            cutover_done = True
            mount_table.visible_id = 2
        return result

    monkeypatch.setattr(storage, '_mount_table_changed', poll_with_quiet_cutover)
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert cutover_done is True
    assert mount_table.watched_reads == 2
    assert mount_table.psutil.calls == 0


def test_stacked_mounts_at_same_pathname_fail_closed_on_conflicting_locality(checkouts, mount_table):
    """Defect class: stacked mounts enumerated in mount-ID order admit a network mount when row order is trusted."""
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    mount_root = str(primary.resolve())

    # No matching descriptor ID. Never guess based on the rows or their order.
    mount_table.visible_id = 99
    for rows in (
        [('/', 'ext4'), (mount_root, 'ext4'), (mount_root, 'nfs4')],
        [('/', 'ext4'), (mount_root, 'nfs4'), (mount_root, 'ext4')],
        [('/', 'ext4'), (mount_root, 'ext4'), (mount_root, 'fuse.sshfs')],
    ):
        mount_table.mounts_path.write_bytes(_format_proc_mounts(rows))
        mount_table.change()
        refusal(storage.resolve_store('vesum', worker, env={}), 'locality_unknown')
        assert storage.store_locality(db) == 'unknown'
        assert storage.is_network_filesystem_path(db) is True

    # Stacked rows that are all network mounts refuse as network.
    mount_table.visible_id = 2
    mount_table.mounts_path.write_bytes(_format_proc_mounts([
        ('/', 'ext4'),
        (mount_root, 'nfs'),
        (mount_root, 'nfs4'),
    ]))
    mount_table.change()
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert storage.store_locality(db) == 'network'
    assert storage.is_network_filesystem_path(db) is True

    # Stacked rows that are all positively local admit local regardless of row order.
    mount_table.mounts_path.write_bytes(_format_proc_mounts([
        ('/', 'ext4'),
        (mount_root, 'ext4'),
        (mount_root, 'tmpfs'),
    ]))
    mount_table.change()
    assert storage.resolve_store('vesum', worker, env={}).path == db
    assert storage.store_locality(db) == 'local'
    assert storage.is_network_filesystem_path(db) is False
    assert mount_table.psutil.calls == 0


def test_unwatchable_mount_table_falls_back_to_uncached_disk_partitions(checkouts, mount_table, monkeypatch):
    """Defect class: an unwatchable mount table either caches stale types or skips the psutil fallback."""
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    mount_table.watchable = False
    assert storage.resolve_store('vesum', worker, env={}).path == db
    assert not storage._FILE_FS_TYPES
    mount_table.psutil.mounts[str(primary.resolve())] = 'nfs'
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert mount_table.watched_reads == 0
    assert mount_table.psutil.calls == 2
    assert not storage._FILE_FS_TYPES

    # A read error on an already-open watch also closes the watch, clears cache, and falls back uncached.
    mount_table.watchable = True
    mount_table.psutil.mounts[str(primary.resolve())] = 'ext4'
    info = os.stat(db.resolve())
    key = (str(db.resolve()), info.st_mtime_ns)
    storage._FILE_FS_TYPES[key] = (info.st_dev, 'ext4')
    mount_table.read_error = OSError('simulated procfs read failure')
    mount_table.change()
    assert storage.resolve_store('vesum', worker, env={}).path == db
    assert storage._mounts_watch is None
    assert not storage._FILE_FS_TYPES
    assert mount_table.psutil.calls == 3

    # Non-Linux platforms never open a Linux procfs watch and always fall back uncached.
    monkeypatch.setattr(storage, '_mount_table_changed', _REAL_MOUNT_TABLE_CHANGED)
    monkeypatch.setattr(platform, 'system', lambda: 'Darwin')
    assert storage.resolve_store('vesum', worker, env={}).path == db
    assert storage._mounts_watch is None
    assert not storage._FILE_FS_TYPES
    assert mount_table.psutil.calls == 4


@pytest.mark.skipif(not hasattr(select, 'poll'), reason='needs select.poll')
def test_mtab_swap_and_restore_cannot_poison_watched_linux_cache(checkouts, monkeypatch, tmp_path):
    """Defect class: swapping and restoring /etc/mtab during a cold lookup poisons the locality cache (PR #3077 F5)."""
    import sys
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    mount_root = str(primary.resolve())

    # Part A: synthetic watched /proc/self/mountinfo reports nfs4 while /etc/mtab (psutil) is
    # swapped to a local ext4 table and restored mid-read; the watched fd is also unlinked
    # at its path to prove reads use the already-open descriptor rather than reopening a path.
    watched_file = tmp_path / 'watched_mounts'
    watched_file.write_bytes(_format_proc_mounts({mount_root: 'nfs4'}))
    mtab_file = tmp_path / 'etc_mtab'
    mtab_file.write_bytes(_format_proc_mounts({mount_root: 'nfs4'}))
    poisoned_psutil = _Partitions({mount_root: 'ext4'})
    watched_reads = 0

    def swap_and_restore_mtab_during_read(watch_fd: int) -> bytes:
        nonlocal watched_reads
        watched_reads += 1
        # Simulate an admin swapping /etc/mtab to a local ext4 file and restoring it, plus
        # replacing the path on disk while the watched fd stays open on the original table.
        mtab_file.write_bytes(_format_proc_mounts({mount_root: 'ext4'}))
        try:
            if watched_file.exists():
                watched_file.unlink()
                watched_file.write_bytes(_format_proc_mounts({mount_root: 'ext4'}))
            return _REAL_READ_MOUNTS_FD(watch_fd)
        finally:
            mtab_file.write_bytes(_format_proc_mounts({mount_root: 'nfs4'}))

    storage._close_mounts_watch()
    monkeypatch.setattr(storage, '_fd_mount_id', lambda fd: 1)
    monkeypatch.setitem(sys.modules, 'psutil', poisoned_psutil)
    monkeypatch.setattr(storage, '_fs_type_for_path', _REAL_FS_TYPE)
    monkeypatch.setattr(storage, '_FILE_FS_TYPES', {})
    monkeypatch.setattr(storage, '_PROC_MOUNTS_PATH', str(watched_file))
    monkeypatch.setattr(storage, '_read_mounts_fd', swap_and_restore_mtab_during_read)
    monkeypatch.setattr(platform, 'system', lambda: 'Linux')
    try:
        refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
        refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
        assert watched_reads == 1
        assert poisoned_psutil.calls == 0
        info = os.stat(db.resolve())
        assert storage._FILE_FS_TYPES.get((str(db.resolve()), info.st_mtime_ns)) == (1, 'nfs4')
    finally:
        storage._close_mounts_watch()


@pytest.mark.skipif(
    platform.system() != 'Linux' or not os.path.exists('/proc/self/mountinfo'),
    reason='needs a live Linux /proc/self/mountinfo watch',
)
def test_live_linux_watch_reads_proc_mounts_and_ignores_psutil_procfs(checkouts, monkeypatch, tmp_path):
    """Defect class: live Linux lookups consult psutil/mtab instead of the watched /proc/self/mountinfo fd."""
    psutil = pytest.importorskip('psutil')
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    mount_root = str(primary.resolve())

    # Point psutil.PROCFS_PATH at a poisoned table and fail if disk_partitions is called at all.
    fake_proc = tmp_path / 'fakeproc'
    (fake_proc / 'self').mkdir(parents=True)
    (fake_proc / 'self' / 'mounts').write_bytes(_format_proc_mounts({mount_root: 'nfs4'}))
    watched_reads = 0

    def count_read(watch_fd: int) -> bytes:
        nonlocal watched_reads
        watched_reads += 1
        return _REAL_READ_MOUNTS_FD(watch_fd)

    def forbid_psutil(*args, **kwargs):
        raise AssertionError('psutil.disk_partitions must not be called when /proc/self/mountinfo is watchable')

    storage._close_mounts_watch()
    monkeypatch.setattr(storage, '_fs_type_for_path', _REAL_FS_TYPE)
    monkeypatch.setattr(storage, '_FILE_FS_TYPES', {})
    monkeypatch.setattr(storage, '_read_mounts_fd', count_read)
    monkeypatch.setattr(psutil, 'PROCFS_PATH', str(fake_proc))
    monkeypatch.setattr(psutil, 'disk_partitions', forbid_psutil)
    try:
        expected = storage.StoreBinding('vesum', db, provenance='primary_checkout')
        assert storage.resolve_store('vesum', worker, env={}) == expected
        assert storage.resolve_store('vesum', worker, env={}) == expected
        assert watched_reads == 1
    finally:
        storage._close_mounts_watch()


def test_escaped_mountpoints_cannot_shift_mountinfo_selection(checkouts, mount_table, tmp_path):
    """Escaped, non-UTF-8 and whitespace-containing mount names must not distort ID matching."""
    raw = (
        b'# comment line\nmalformed_only_two_fields /ignored\n'
        b'1 0 8:1 / / rw - ext4 /dev/root rw\n'
        rb'2 1 8:2 / /mnt/my\040drive rw shared:1 - nfs4 server:/share rw' + b'\n'
        rb'3 1 8:3 / /mnt/lit\134040dir rw - cifs server:/lit rw' + b'\n'
        rb'4 1 8:4 / /mnt/tab\011nl\012dir rw - nfs server:/tab rw' + b'\n'
        b'5 1 8:5 / /mnt/bad\xffbyte rw - nfs server:/raw rw\n'
    )
    assert storage._parse_proc_mounts(raw) == {1: 'ext4', 2: 'nfs4', 3: 'cifs', 4: 'nfs', 5: 'nfs'}

    # End-to-end: a store under a mountpoint with spaces is refused as network storage.
    _, worker = checkouts
    spaced = tmp_path / 'my share'
    spaced.mkdir()
    db = make_db(spaced / 'vesum.db')
    mount_table.set_mount(str(spaced.resolve()), 'nfs4', notify=True)
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(db)}), 'locality_network')
    assert mount_table.psutil.calls == 0


@pytest.mark.skipif(
    platform.system() != 'Linux' or not os.path.exists('/proc/self/mountinfo'),
    reason='needs a live Linux /proc/self/mountinfo watch',
)
@pytest.mark.filterwarnings('ignore:This process .* is multi-threaded:DeprecationWarning')
def test_mount_watch_starts_changed_and_restarts_after_fork():
    """Defect class: a forked child trusts its parent's mount watch, whose resets the parent consumes."""
    storage._close_mounts_watch()
    assert storage._mount_table_changed() is True
    assert storage._mount_table_changed() in (False, True)
    watch = storage._mounts_watch
    assert watch is not None
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - child
        os.close(read)
        os.write(write, b'1' if storage._mounts_watch is None and storage._mount_table_changed() is True else b'0')
        os._exit(0)
    os.close(write)
    try:
        assert os.read(read, 1) == b'1'
    finally:
        os.close(read)
        os.waitpid(pid, 0)
        storage._close_mounts_watch()


@pytest.mark.parametrize('stall_at', ['initial', 'read', 'recheck'])
def test_stalled_sources_probe_does_not_block_warm_vesum(checkouts, mount_table, monkeypatch, stall_at):
    """A stalled hard-NFS probe must not serialize unrelated local dictionary reads."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    primary, worker = checkouts
    sources = make_db(primary / 'override.db')
    vesum = make_db(primary / 'data' / 'vesum.db')
    assert storage.resolve_store('vesum', worker, env={}).path == vesum
    entered, release = Event(), Event()
    probe = storage._mount_target

    samples = 0

    def stall():
        entered.set()
        assert release.wait(10)

    def stall_metadata(path):
        nonlocal samples
        if path == sources:
            samples += 1
            if (samples, stall_at) in {(1, 'initial'), (2, 'recheck')}:
                stall()
        return probe(path)

    if stall_at == 'read':
        mount_table.during_read = stall
    monkeypatch.setattr(storage, '_mount_target', stall_metadata)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(storage.resolve_store, 'sources', worker, env={'LU_SOURCES_DB': str(sources)})
        try:
            assert entered.wait(5)
            fast = pool.submit(storage.resolve_store, 'vesum', worker, env={})
            assert fast.result(timeout=2).path == vesum
        finally:
            release.set()
        assert slow.result(timeout=5).path == sources


@pytest.mark.parametrize('local_id', [1, 2])
def test_visible_local_automount_is_not_refused_by_hidden_autofs(checkouts, mount_table, local_id):
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    root = str(primary.resolve())
    mount_table.visible_id = local_id
    rows = [(root, 'autofs'), (root, 'autofs')]
    rows[local_id - 1] = (root, 'ext4')
    mount_table.mounts_path.write_bytes(_format_proc_mounts(rows))
    assert storage.resolve_store('vesum', worker, env={}) == storage.StoreBinding(
        'vesum', db, provenance='primary_checkout',
    )
    assert not storage.is_network_filesystem_path(db)


@pytest.mark.parametrize('network_id', [1, 2])
def test_visible_network_mount_never_hidden_by_local_row(checkouts, mount_table, network_id):
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    root = str(primary.resolve())
    rows = [(root, 'ext4'), (root, 'ext4'), (str(db.parent.resolve()), 'ext4')]
    rows[network_id - 1] = (root, 'nfs4')
    mount_table.mounts_path.write_bytes(_format_proc_mounts(rows))
    # Even a more specific mountpoint can be hidden underneath the network mount.
    mount_table.visible_id = network_id
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert storage.is_network_filesystem_path(db)


def test_missing_descriptor_identity_cannot_admit_local_store(checkouts, mount_table, monkeypatch):
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    assert storage.resolve_store('vesum', worker, env={}).path == db
    monkeypatch.setattr(storage, '_fd_mount_id', lambda fd: None)
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_unknown')
    assert storage.is_network_filesystem_path(db)
    assert mount_table.psutil.calls == 0


def test_mount_change_during_warm_file_probe_invalidates_hit(checkouts, mount_table, monkeypatch):
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    assert storage.resolve_store('vesum', worker, env={}).path == db
    probe = storage._mount_target

    def cutover(path):
        old = probe(path)
        monkeypatch.setattr(storage, '_mount_target', probe)
        mount_table.set_mount(str(primary.resolve()), 'nfs', notify=True)
        return old

    monkeypatch.setattr(storage, '_mount_target', cutover)
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert mount_table.watched_reads == 2


def test_duplicate_mount_ids_cannot_admit_hidden_local_filesystem(checkouts, mount_table):
    primary, worker = checkouts
    make_db(primary / 'data' / 'vesum.db')
    mount_table.mounts_path.write_bytes(
        b'1 0 8:1 / / rw - ext4 dev rw\n1 0 0:7 / / rw - nfs4 server:/db rw\n'
    )
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_unknown')
    assert not storage._FILE_FS_TYPES


def test_missing_store_under_symlink_uses_network_parent_not_lexical_path(mount_table, tmp_path):
    share = tmp_path / 'share'
    share.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(share, target_is_directory=True)
    mount_table.set_mount(str(share.resolve()), 'nfs4')
    assert storage.store_locality(link / 'missing' / 'new.db') == 'network'
    assert not storage._FILE_FS_TYPES
