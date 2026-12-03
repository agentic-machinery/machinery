"""Writer boundary rejects unsafe locations before any caller can mutate them."""

import hashlib
import importlib.util
import json
import sqlite3
import stat
from pathlib import Path

import pytest

from lu_machinery.lib import readonly_sqlite
from lu_machinery.storage import generations as g
from lu_machinery.storage import topology as t
from lu_machinery.storage.wal_permissions import StorePermissionRefused, hold_database, lift_database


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
    hold_database(gen, allow_store_file=True)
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


def _tree_state(data: Path) -> dict[str, object]:
    """Names, link texts, modes and bytes of every file under a store's data directory."""
    state: dict[str, object] = {}
    for path in sorted(data.rglob("*")):
        info = path.lstat()
        key = str(path.relative_to(data))
        if path.is_symlink():
            state[key] = ("link", str(path.readlink()))
        elif path.is_file():
            state[key] = ("file", oct(info.st_mode & 0o7777), hashlib.sha256(path.read_bytes()).hexdigest())
    return state


def test_hard_link_alias_of_published_generation_is_never_a_writable_target(stores, tmp_path, monkeypatch, capsys):
    """Defect class: a same-inode alias of a published generation accepted as a writable target (#1735).

    A hard link is another name of the generation, so a name check misses it.
    Every alias, of a selected or unselected generation in the primary store or
    in another store, must be refused by each write boundary before any
    writable open or permission change: the storage lift/hold/bootstrap verbs, the guard,
    ``store_writer`` and the typed write resolver in the order the dictionary
    ingest uses them, and the resolver of the other store id (vesum). Both
    stores keep their bytes, names, modes, selectors and receipts.
    """
    from lu_machinery.storage import cli

    monkeypatch.delenv(t.ENV_SOURCES_DB, raising=False)
    primary = stores / "data"
    primary_selected = (primary / "sources.db").resolve()
    primary_old = _make_delete_generation(primary / t.GENERATIONS_DIRNAME, "20261030T000000Z", "old")
    foreign = tmp_path / "foreign" / "data"
    foreign_old = _make_delete_generation(foreign / t.GENERATIONS_DIRNAME, "20261030T000000Z", "foreign old")
    foreign_selected = _make_delete_generation(foreign / t.GENERATIONS_DIRNAME, "20261031T000000Z", "foreign")
    (foreign / "sources.db").symlink_to(foreign_selected.relative_to(foreign))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    expected: list[tuple[Path, t.StoreRef]] = []
    for index, generation in enumerate((primary_selected, primary_old, foreign_selected, foreign_old)):
        data = generation.parent.parent
        beside = data / f"alias-{index}.db"
        expected.append((beside, t.StoreRef("generation", None, data)))
        for name in (f"alias-{index}.db", "vesum.db", "sources.db"):
            directory = elsewhere / str(index)
            directory.mkdir(exist_ok=True)
            known = data == primary
            expected.append((directory / name, t.StoreRef("generation", None, data) if known else t.StoreRef("alias")))
        for alias, _ in expected[-4:]:
            alias.hardlink_to(generation)
    before = {data: _tree_state(data) for data in (primary, foreign)}
    monkeypatch.setattr(readonly_sqlite, "_stack_refusal", lambda _factory: None)

    for alias, ref in expected:
        assert t.store_kind(alias) == ref, alias
        assert readonly_sqlite.corpus_database_name(alias) == "sources.db"
        reason = readonly_sqlite.writable_store_refusal(alias)
        assert reason == ("store_alias" if ref.kind == "alias" else "selected_generation_immutable")
        with pytest.raises(readonly_sqlite.CorpusDatabaseWriteRefused, match=reason):
            readonly_sqlite.refuse_writable_corpus_database(str(alias))
        for command, operation in (("lift", lift_database), ("hold", hold_database)):
            with pytest.raises(StorePermissionRefused) as helper_refused:
                operation(alias)
            assert helper_refused.value.reason == reason
            assert cli.main([command, str(alias)]) == 3
            assert f"{command} refused: {reason}" in capsys.readouterr().err
        target = t.ExplicitStoreWriteTarget(alias, "active")
        prepared = t._prepare_store_write_target("sources", stores, intent="update", target=target, env={})
        assert isinstance(prepared, t.ExplicitStoreWriteTarget)
        with pytest.raises(g.GenerationError) as refused, g.store_writer(prepared.location):
            pytest.fail("store_writer yielded a hard-link alias of a published generation")
        assert refused.value.reason == ("store_alias" if ref.kind == "alias" else "generation_named_directly")
        resolved = t.resolve_store_for_write("sources", stores, intent="update", target=target, env={})
        assert resolved == t.StoreRefusal(
            "sources", "store_alias" if ref.kind == "alias" else "generation_named_directly",
        )
        # Another store's resolver must not hand out a writable URI for the same inode either.
        as_vesum = t.resolve_store_for_write("vesum", stores, intent="update", target=target, env={})
        assert as_vesum == t.StoreRefusal(
            "vesum", "store_alias" if ref.kind == "alias" else "target_is_active_store",
        )

    # A store before its bootstrap whose regular sources.db is another name of a generation.
    preboot = tmp_path / "preboot" / "data"
    preboot.mkdir(parents=True)
    (preboot / "sources.db").hardlink_to(foreign_selected)
    assert cli.main(["bootstrap", "--store", str(preboot / "sources.db"), "--maintenance-window"]) == 3
    assert "bootstrap refused: store_alias" in capsys.readouterr().err
    assert stat.S_IMODE(foreign_selected.lstat().st_mode) == 0o444

    assert {data: _tree_state(data) for data in (primary, foreign)} == before
