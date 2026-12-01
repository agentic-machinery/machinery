"""Writer boundary rejects unsafe locations before any caller can mutate them."""

import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from lu_machinery.lib import readonly_sqlite
from lu_machinery.storage import generations as g
from lu_machinery.storage import topology as t
from lu_machinery.storage.wal_permissions import hold_database


def _make_delete_generation(directory: Path, stamp: str, value: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory.parent / f".seed-{stamp}.db"
    conn = sqlite3.connect(tmp)
    try:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (value,))
        conn.commit()
    finally:
        conn.close()
    digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
    gen = directory / f"sources.{stamp}-{digest[:12]}.db"
    tmp.rename(gen)
    hold_database(gen)
    g.receipt_path(gen).write_text(
        json.dumps(
            {
                "schema": g.RECEIPT_SCHEMA,
                "generation": gen.name,
                "previous": None,
                "sha256": digest,
                "size_bytes": gen.stat().st_size,
                "published_at": "2026-11-30T00:00:00Z",
                "mode": "publish",
                "state": "published",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return gen


@pytest.fixture
def stores(tmp_path, monkeypatch):
    root = tmp_path / "primary"
    (root / ".git" / "worktrees" / "worker").mkdir(parents=True)
    data = root / "data"
    data.mkdir()
    (data / "vesum.db").touch()
    gen = _make_delete_generation(data / t.GENERATIONS_DIRNAME, "20261031T000000Z", "seed")
    (data / "sources.db").symlink_to(gen.relative_to(data))
    monkeypatch.setattr(t, "_store_locality", lambda path: "local")
    monkeypatch.setattr(t, "live_store_path", lambda: data / "sources.db")
    monkeypatch.setenv(g.FREE_DISK_FLOOR_ENV, "0")
    monkeypatch.setenv(g.STAGE_GROWTH_ENV, "0")
    return root


def test_active_creation_never_bootstraps_either_store(stores):
    for store in ("sources", "vesum"):
        result = t.resolve_store_for_write(store, stores, intent="create", env={})
        assert result == t.StoreRefusal(store, f"active_{store}_create_forbidden")


@pytest.mark.parametrize("store,operation,reason", [
    ("sources", "replace", "sources_replace_forbidden"),
    ("lexdata", "sqlite", "unsupported_write_store"),
])
def test_store_operation_admission_precedes_filesystem(store, operation, reason, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("refused store accessed the filesystem")
    monkeypatch.setattr(t, "default_repository_root", forbidden)
    result = t.resolve_store_for_write(store, intent="update", operation=operation)
    assert result == t.StoreRefusal(store, reason)


@pytest.mark.parametrize("raw,reason", [
    ("", "empty_override"), ("file:/private/db", "uri_override"),
    ("relative.db", "relative_override"),
])
def test_invalid_override_never_falls_back(stores, raw, reason):
    assert t.resolve_store_for_write("vesum", stores, intent="update", env={t.ENV_VESUM_DB: raw}) == t.StoreRefusal("vesum", reason)


@pytest.mark.parametrize("locality", ["network", "unknown"])
def test_locality_refusal_has_no_path(stores, monkeypatch, locality):
    monkeypatch.setattr(t, "_store_locality", lambda path: locality)
    result = t.resolve_store_for_write("vesum", stores, intent="update", env={})
    assert result == t.StoreRefusal("vesum", "locality_" + locality)
    assert str(stores) not in repr(result)


@pytest.mark.parametrize("role", ["active", "staging", "shadow"])
def test_absent_worktree_slot_cannot_be_created(stores, tmp_path, role):
    worker = tmp_path / "worker"
    worker.mkdir()
    (worker / ".git").write_text(f"gitdir: {stores}/.git/worktrees/worker\n")
    (worker / "data").mkdir()
    target = t.ExplicitStoreWriteTarget(worker / "data" / "sources.db", role)
    result = t.resolve_store_for_write("sources", worker, intent="create", target=target, env={})
    assert result == t.StoreRefusal("sources", "worktree_local_store")
    assert not Path(target.location).exists()


def test_staging_aliases_live_store_by_inode_or_symlink(stores, tmp_path):
    live = stores / "data" / "vesum.db"
    for name, make in (("hard.db", lambda p: p.hardlink_to(live)), ("link.db", lambda p: p.symlink_to(live))):
        alias = tmp_path / name
        make(alias)
        result = t.resolve_store_for_write("vesum", stores, intent="create", target=t.ExplicitStoreWriteTarget(alias, "staging"), env={})
        assert result == t.StoreRefusal("vesum", "target_is_active_store")


@pytest.mark.parametrize("configured", ["primary", "configured", "generation"])
@pytest.mark.parametrize("role", ["staging", "shadow"])
@pytest.mark.parametrize("intent", ["update", "create"])
def test_output_hardlink_to_historical_sources_generation_is_refused(stores, tmp_path, configured, role, intent):
    """A differently named inode alias must not mutate a non-selected generation."""
    data = stores / "data" if configured == "primary" else tmp_path / "configured"
    data.mkdir(exist_ok=True)
    directory = data / t.GENERATIONS_DIRNAME
    directory.mkdir(exist_ok=True)
    selected = directory / "sources.20261031T010000Z-111111111111.db"
    selected.write_bytes(b"selected fixture")
    historical = directory / "sources.20261031T000000Z-222222222222.db"
    historical.write_bytes(b"historical fixture")
    selector = data / "sources.db"
    if configured == "primary":
        selector.unlink()
    selector.symlink_to(selected.relative_to(data))
    alias = tmp_path / "output.db"
    alias.hardlink_to(historical)
    environment = {} if configured == "primary" else {
        t.ENV_SOURCES_DB: str(selected if configured == "generation" else selector),
    }

    result = t.resolve_store_for_write(
        "sources", stores, intent=intent,
        target=t.ExplicitStoreWriteTarget(alias, role), env=environment,
    )

    assert result == t.StoreRefusal("sources", "target_is_active_store")
    assert historical.read_bytes() == b"historical fixture"
    assert selected.read_bytes() == b"selected fixture"


def test_write_alias_refused_when_primary_selector_resolves_outside_generations_dir(stores, tmp_path):
    directory = stores / "data" / t.GENERATIONS_DIRNAME
    directory.mkdir(exist_ok=True)
    historical = directory / "sources.20261031T000000Z-222222222222.db"
    historical.write_bytes(b"historical fixture")
    selected = tmp_path / "sources.20261031T010000Z-111111111111.db"
    selected.write_bytes(b"selected fixture")
    selector = stores / "data" / "sources.db"
    selector.unlink()
    selector.symlink_to(selected)
    alias = tmp_path / "output.db"
    alias.hardlink_to(historical)

    assert t.inspect_selector(selector).reason == "selector_target_outside_generations"
    for role in ("staging", "shadow"):
        for intent in ("update", "create"):
            result = t.resolve_store_for_write(
                "sources", stores, intent=intent,
                target=t.ExplicitStoreWriteTarget(alias, role), env={},
            )
            assert result == t.StoreRefusal("sources", "target_is_active_store")
    assert historical.read_bytes() == b"historical fixture"
    assert selected.read_bytes() == b"selected fixture"


def test_shadow_replacement_is_distinct_from_staging(stores, tmp_path):
    path = tmp_path / "shadow.db"
    target = t.ExplicitStoreWriteTarget(path, "shadow")
    result = t.resolve_store_for_write("vesum", stores, intent="create", operation="replace", target=target, env={})
    assert isinstance(result, t.WriteStoreBinding)
    assert result.path == path and result.sqlite_uri is None
    assert not path.exists()
    assert t.resolve_store_for_write("vesum", stores, intent="create", operation="replace", target=t.ExplicitStoreWriteTarget(path, "staging"), env={}) == t.StoreRefusal("vesum", "invalid_target")


@pytest.mark.parametrize("name", ["a%b.db", "a?b.db", "a#b.db", "a b.db", "словник.db"])
def test_sqlite_uri_encodes_filename_without_query_injection(stores, tmp_path, name):
    import sqlite3

    from lu_machinery.lib.readonly_sqlite import open_readonly

    path = tmp_path / name
    result = t.resolve_store_for_write("vesum", stores, intent="create", target=t.ExplicitStoreWriteTarget(path, "staging"), env={})
    assert isinstance(result, t.WriteStoreBinding)
    assert result.sqlite_uri == path.as_uri() + "?mode=rwc"
    conn = sqlite3.connect(result.sqlite_uri, uri=True)
    try:
        conn.execute("CREATE TABLE proof(value TEXT)")
        conn.execute("INSERT INTO proof VALUES ('preserved')")
        conn.commit()
    finally:
        conn.close()
    with open_readonly(path) as reader:
        assert reader.execute("SELECT value FROM proof").fetchone()[0] == "preserved"


def test_placeholder_and_read_bindings_never_become_write_targets(stores):
    assert t.resolve_store_for_write("vesum", stores, intent="update", target=t.StoreBinding("vesum", stores / "data" / "vesum.db"), env={}) == t.StoreRefusal("vesum", "invalid_binding")
    assert t.resolve_store_for_write("vesum", stores, intent="update", target=t.ExplicitStoreWriteTarget(t.unavailable_store_path("vesum")), env={}) == t.StoreRefusal("vesum", "store_missing")


def test_in_tree_product_writer_requires_product_declaration(tmp_path, monkeypatch):
    """Defect class: in-tree package rows authorizing a product writer (machinery #338).

    In the in-tree source copy the package directory is the product's tree, so a
    writer there is authorized by the product's declaration alone: a missing or
    revoked declaration refuses, a valid one allows. No database is opened.
    """
    checkout = tmp_path / "product"
    writer = checkout / "scripts" / "vocab" / "vocab_init.py"
    writer.parent.mkdir(parents=True)
    writer.write_text(
        "from lu_machinery.lib.readonly_sqlite import refuse_writable_corpus_database\n\n\n"
        "def ingest(path):\n"
        "    refuse_writable_corpus_database(path)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(readonly_sqlite, "in_tree_source", lambda: True)
    monkeypatch.setattr(readonly_sqlite, "machinery_root", lambda: checkout / "scripts")
    monkeypatch.setattr(readonly_sqlite, "machinery_path", lambda relative: checkout / "scripts" / relative)
    monkeypatch.setattr(readonly_sqlite, "_declared_writer_paths", readonly_sqlite._declared_writer_paths.__wrapped__)
    machinery_declaration = checkout / "scripts/hygiene/sqlite_reference_allowlist.json"
    machinery_declaration.parent.mkdir(parents=True)
    machinery_declaration.write_text(json.dumps([{"path": "scripts/vocab/vocab_init.py", "kind": "writer"}]))
    assert "scripts/vocab/vocab_init.py" in readonly_sqlite._declared_writer_paths()
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(checkout))
    spec = importlib.util.spec_from_file_location("in_tree_vocab_init", writer)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    database = str(tmp_path / "data" / "vesum.db")
    declaration = checkout / readonly_sqlite.PRODUCT_WRITER_DECLARATION

    with pytest.raises(readonly_sqlite.ProductWriterDeclarationRefused) as missing:
        module.ingest(database)
    assert missing.value.reason == "product_declaration_missing"

    declaration.parent.mkdir(parents=True)
    declaration.write_text(json.dumps([{"path": "scripts/vocab/vocab_init.py", "kind": "writer"}]), encoding="utf-8")
    module.ingest(database)

    declaration.write_text(json.dumps([{"path": "scripts/vocab/other.py", "kind": "writer"}]), encoding="utf-8")
    with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match=r"vesum\.db"):
        module.ingest(database)
    assert not (tmp_path / "data").exists()
