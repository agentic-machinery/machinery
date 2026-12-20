"""Fail-closed logical store bindings; all data is synthetic and local."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.storage import topology as storage

STORES = ['sources', 'vesum', 'lexdata']
_REAL_FS_TYPE = storage._fs_type_for_path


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
    monkeypatch.setitem(sys.modules, 'psutil', None)
    refusal(storage.resolve_store('sources', worker, env={'LU_SOURCES_DB': str(db)}), 'locality_unknown')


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



class _Partitions:
    """A fake ``psutil`` whose mount table the test edits and whose scans it counts."""

    def __init__(self, mounts):
        self.mounts = mounts
        self.calls = 0

    def disk_partitions(self, all=False):
        from types import SimpleNamespace
        self.calls += 1
        return [SimpleNamespace(mountpoint=mount, fstype=fs) for mount, fs in self.mounts.items()]


@pytest.fixture
def mount_table(checkouts, monkeypatch, tmp_path):
    import sys
    table = _Partitions({str(tmp_path.resolve()): 'ext4'})
    monkeypatch.setitem(sys.modules, 'psutil', table)
    monkeypatch.setattr(storage, '_fs_type_for_path', _REAL_FS_TYPE)
    monkeypatch.setattr(storage, '_FILE_FS_TYPES', {})
    return table


def test_repeated_lookup_of_unchanged_store_does_not_rescan_mounts(checkouts, mount_table):
    """Defect class: every dictionary lookup pays for a full mount-table scan (#3072)."""
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    expected = storage.StoreBinding('vesum', db, provenance='primary_checkout')
    assert storage.resolve_store('vesum', worker, env={}) == expected
    assert storage.resolve_store('vesum', worker, env={}) == expected
    assert mount_table.calls == 1


def test_changed_store_is_never_served_from_stale_locality(checkouts, mount_table, tmp_path):
    """Defect class: a cached "local" verdict admits a path or file that is now on network storage."""
    primary, worker = checkouts
    local = make_db(primary / 'local.db')
    share = tmp_path / 'share'
    share.mkdir()
    remote = make_db(share / 'remote.db')
    assert storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(local)}).path == local
    mount_table.mounts[str(share.resolve())] = 'cifs'
    # A different path.
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(remote)}), 'locality_network')
    # The same path, now under a network mount after the file changed.
    mount_table.mounts[str(primary.resolve())] = 'nfs'
    stamp = local.stat().st_mtime_ns
    os.utime(local, ns=(stamp + 1_000_000, stamp + 1_000_000))
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(local)}), 'locality_network')
    # The same path and modification time, but another file (a new inode).
    del mount_table.mounts[str(primary.resolve())]
    other = make_db(primary / 'other.db')
    replacement = make_db(primary / 'replacement.db')
    assert storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(other)}).path == other
    mount_table.mounts[str(primary.resolve())] = 'nfs'
    stamp = other.stat().st_mtime_ns
    os.utime(replacement, ns=(stamp, stamp))
    os.replace(replacement, other)
    refusal(storage.resolve_store('vesum', worker, env={'LU_VESUM_DB': str(other)}), 'locality_network')


def test_mount_changed_during_lookup_is_not_remembered(checkouts, mount_table, monkeypatch):
    """Defect class: a mount seen during one scan is cached for a file on another device.

    A local bind mount covers a network store's directory between the file's stat and the
    mount scan, then goes away. The file is unchanged, so only the device check stops the
    local type from being remembered for it.
    """
    primary, worker = checkouts
    db = make_db(primary / 'data' / 'vesum.db')
    real_device = storage._device_of
    monkeypatch.setattr(storage, '_device_of', lambda mount: real_device(mount) + 1)
    assert storage.resolve_store('vesum', worker, env={}).path == db
    monkeypatch.setattr(storage, '_device_of', real_device)
    mount_table.mounts[str(primary.resolve())] = 'nfs'
    refusal(storage.resolve_store('vesum', worker, env={}), 'locality_network')
    assert mount_table.calls == 2
