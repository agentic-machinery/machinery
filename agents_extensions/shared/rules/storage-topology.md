# Storage Topology v1

> Binding layout for bulk sources and active SQLite. Full runbook:
> [`docs/runbooks/storage-topology.md`](https://github.com/learn-ukrainian/learn-ukrainian.github.io/blob/main/docs/runbooks/storage-topology.md).

## Where things live

| Kind | Location | Rule |
| --- | --- | --- |
| Active `sources.db` / VESUM / hot DBs | Repository `data/` on the local host | **Local only.** Never open SQLite from SMB or another network filesystem. |
| Bulk raw sources (primary) | Primary bulk storage mirror → `raw-sources/learn-ukrainian-data` | Prefer when mounted and **marker-valid**. |
| Bulk raw sources (fallback) | Cloud storage fallback | Use when primary bulk mirror is absent; on-demand retrieval. |
| Sources MCP | Local `data/sources.db` | An outage of bulk mirrors must **not** break MCP, tests, or ordinary repo work. |

**Marker-valid bulk root:** both `literary_texts/` and `textbook_chunks/` exist
as directories. If roots are missing or ambiguous, treat bulk as **unavailable**
— do not guess paths or invent host-specific mounts in commits.

## Required agent behavior

1. **Status before path invention:**
   ```bash
   .venv/bin/python -m lu_machinery.storage status
   # or absolute primary interpreter from a worktree
   ```
2. **Rebuild / raw JSONL consumers** go through
   `scripts/wiki/config.py` (`GDRIVE_DATA` is the bulk root alias) or
   `resolve_bulk_root` from `lu_machinery.storage.topology` — not a second Drive-only path.
3. **Never** set active DB tooling to a path under an external mount or
   a network share.
4. **Never** delete, move, or auto-evict bulk corpus, Drive objects, or SMB
   payloads unless a separate operator-authorized task says so. For local
   Sources generations use only the backup-verified prune in rule 5 below.
5. **Local cache:** report-only. Use standard operating system or cloud provider tools to free space.
   Do not invent eviction commands.
6. **Bulk mirror maintenance:** only
   `lu_machinery/storage/windows/Copy-BulkSourcesFromDrive.ps1` (`rclone copy`, never
   sync) and `Verify-BulkSources.ps1` (receipt only after successful verify), on
   a verified mirror path via `Get-SmbShare`.

## Env overrides (optional)

| Variable | Meaning |
| --- | --- |
| `LU_BULK_ROOT` | Force bulk root (must be marker-valid; invalid → unavailable) |
| `LU_SMB_BULK_ROOT` | SMB candidate |
| `LU_GDRIVE_DATA` | Force Drive bulk path when SMB is absent (marker-valid). Authoritative over auto/caller Drive candidates; **invalid → fail closed** (no silent Drive fallback). |
| `LU_SOURCES_DB` | Explicit local sources store path; invalid or unknown locality returns a path-free refusal |
| `LU_VESUM_DB` | Explicit local VESUM store path; same refusal semantics |
| `LU_LEXDATA_DB` | Explicit local lexdata store path for readers; same refusal semantics (the writer ignores it) |

Precedence: `LU_BULK_ROOT` → SMB → `LU_GDRIVE_DATA` → auto Drive → unavailable.

## Privacy

Do not commit absolute operator home paths, account emails, hostnames, raw IPs,
credentials, or private corpus bodies. The relative folder `learn-ukrainian-data`
is the public topology label.

## Private lesson sources

The primary product checkout keeps downloaded lesson references in
`data/raw/lesson-sources/`. The nightly offsite job covers the entire
`data/raw/` tree, and the manual backup allowlist keeps this vault.

```bash
python -m lu_machinery.hygiene.lesson_sources --dry-run /absolute/input-folder
python -m lu_machinery.hygiene.lesson_sources /absolute/input-folder
```

Use the product-bound runtime or pass `--project-root` with the absolute
product checkout. The command accepts files from one folder or a folder with
optional paths relative to it. It uses `file` to identify formats from their
bytes and uses `pdftotext` and `djvutxt` when available to check for extractable
text in PDFs and DjVu scans. GeoJSON inputs have a 64 MiB parsing limit.
Output contains only counts of new, known and refused inputs. Exit 1 means
at least one input was refused. Exit 2 means the command could not use the
given arguments or store. The command leaves the input files in place.

An optional `sources.jsonl` in the input folder has one row per citation.
Use `path` relative to the input folder, `url` exactly as cited,
`archive_url` if used, and `pages` as a list of objects with `kind` and `slug`.
When importing a whole folder, a citation row with no matching source counts
as refused. A nested citation manifest also counts as refused.
The private `index.jsonl` records one row per SHA-256 with its byte count, media
type, first import day in UTC, text-layer status and citations with original
paths. It records unavailable values as `"unknown"`. Known copies can add
citations for additional lessons. The vault is owner-only and Git-ignored.

## Logical read-store bindings (#9945)

New callers use `lu_machinery.storage.topology`: `resolve_store("sources")`,
`resolve_store("vesum")` or `resolve_store("lexdata")` at call time; the one
`STORE_FILES` mapping names each store's file and environment override. A `StoreBinding` contains `store`,
`path`, `access_mode="read"`, and `provenance`; pass its path to
`open_readonly` in `lu_machinery.lib.readonly_sqlite`. A `StoreRefusal` contains only
`store` and `reason`, with no path attribute and no silent fallback.

Precedence is an injected test binding, then the explicit store environment
override, then the primary checkout's `data/<store>.db` located by
`main_checkout_root`. Empty, whitespace, relative, URI, nonexistent, directory,
network, and unknown-locality inputs are refused. Symlinks to existing local
files are validated at their resolved target. A linked worktree's own
`data/<store>.db` file or symlink (including a dangling link) is refused.
The resolver creates no files or connections and grants no write access.

### Sources store generations

`data/sources.db` is a selector: a relative symlink to exactly
`sources-generations/sources.<utc>-<sha12>.db` inside the real directory
`data/sources-generations/` (before the one-time bootstrap it is still a regular
file). Generation names are never reused. New published generations are sealed
to SQLite `DELETE` journal mode with no `-wal`/`-shm`/`-journal` sidecars, held
`0444` at rest, proven quiescent via a Linux read lease (`F_SETLEASE`) before
hashing, and paired with a sibling `<generation>.receipt.json`
(`sources-generation.receipt.v1`, `state: "published"`, `sha256`, `size_bytes`)
written before the selector is replaced atomically (`os.replace`) and the data
directory is fsynced (exit 4 / `SelectorSwitchNotDurable` if that fsync fails,
keeping the already-replaced selector and new generation).
Published generations are immutable at rest: `storage hold` and `storage lift`
refuse the store, its generations, and its stages with
`selected_generation_immutable`; the library `hold_database`/`lift_database`
refuse those files too unless the publisher passes `allow_store_file=True`.
`python -m lu_machinery.storage verify-selection [--json]` read-only checks the
selected generation's sha256 against its receipt (exit 1 on mismatch). Legacy `WAL` generations (from `bootstrap` or
backup) remain readable and restorable under the sidecar checks below, but
ordinary staged writes refuse them (`selected_generation_legacy_wal`) until
rebaselined to `DELETE`. Rules:

1. **Write only through a staged session under the store writer lock**
   (`data/.sources-writer.lock`, non-blocking; busy refuses `writer_lock_busy`).
   In Python use `store_writer` from `lu_machinery.storage.generations`; run any
   other writer via `.venv/bin/python -m lu_machinery.storage write -- <command>`.
   Both verify a held `DELETE` selected generation with no sidecars and a valid
   `published` receipt, preallocate and copy it to an exclusive private stage
   (`.sources-staging.<16 hex>.db`) after checking disk headroom
   (`source + free-disk floor + stage growth`), and admit writable opens only on
   that holder's bound stage `(st_dev, st_ino)` (an inherited child receives the
   parent's stage and never publishes). On normal exit (`storage write` runs the
   child in its own session with the lock fd, selector, and stage in the
   environment and kills/reaps its process group on exit or `--timeout`),
   tracked connections close, journal-mode changes are refused
   (`stage_journal_mode_changed`), the stage is sealed to `DELETE` and checked
   for post-growth headroom, and a new generation is published (byte-identical
   no-op writes skip publication); a writer exception, pre-switch publish error,
   non-zero writer exit, or timeout (exit 124) discards the stage and leaves the
   selector unchanged, whereas `SelectorSwitchNotDurable` (CLI exit 4) keeps the
   already-replaced selector and new generation. Writable opens of the selector, any
   generation, or the pre-bootstrap file are refused
   (`selected_generation_immutable`), as is naming a generation or stage
   directly to `store_writer`.
2. **Change the selection only under the writer lock through the generation
   publishers** — staged `store_writer` / `storage write`, `publish_generation`
   (`publish`, `bootstrap`, `restore`), or `rebaseline_generation` (`storage
   rebaseline`) — verifying the selected generation is unchanged and held. Owner
   lock acquisition recovers interrupted transient staging, link, and temp
   receipt files, verifies and promotes a matching legacy `staged` receipt on
   the selected generation, renames an ordinary `.<name>.pruning` left by an
   interrupted `prune --apply` (regular, one link, no sidecars of its own) back
   to its vacant name, and logs unselected orphans without deleting them.
   Never rename, copy, or link over `data/sources.db` or a generation by hand.
3. **Rebaseline a legacy `WAL` or receipt-drifted source in a maintenance
   window** with `.venv/bin/python -m lu_machinery.storage rebaseline
   --maintenance-window --expect-sha256 <sha256> --gate-command <cmd> [--source
   <file>]` (`rebaseline_generation`; default source is the currently selected
   generation, or `--source` including with no selector yet). Under the writer
   lock, it refuses `-journal` or non-empty `-wal`, verifies the source digest
   against `--expect-sha256` during the stage copy, seals the stage to `DELETE`,
   runs full `PRAGMA integrity_check`, runs `--gate-command` with
   `LU_SOURCES_CANDIDATE` pointing at the held stage (without writer-lock env
   vars), re-verifies stage immutability and quiescence after the gate, and
   publishes only on gate exit 0 (recording `previous_receipt_verified: false`
   and `source_sha256`).
4. **Restore an existing generation under its own name** in
   `data/sources-generations/` with `.venv/bin/python -m lu_machinery.storage
   restore-generation [--expect-sha256 <sha256>] <generation>`
   (`publish_generation(..., mode="restore")`), with an existing selector or no
   selector yet, checking the restore metadata margin. Under the writer lock, it
   validates SQLite read state (refusing `-journal`, non-empty `-wal`, any
   sidecars on `DELETE`, and live `WAL` restores without held `-shm` and held
   empty `-wal`, which must convert via `rebaseline --source`), holds the file
   `0444`, keeps a matching `published` receipt byte-identical, promotes a
   matching legacy `staged` receipt, refuses a mismatched or malformed receipt
   unless `--expect-sha256` matches the held digest (re-attesting with
   `reattested_from_sha256`), and on a receiptless live restore verifies the
   filename's 12-hex digest suffix before writing a `published` receipt.
5. **Keep the selection and remove older generations after verified backup.**
   The default (`--keep-newest 1`) protects the selection even after restoring
   an older name. The last switch's displaced generation follows the same
   backup and safety checks as every other unselected generation. Rollback
   uses a restore from backup (rule 4). Inspect the selector, pins and
   tombstones with `.venv/bin/python -m lu_machinery.storage generations --json`.
   - After each publish the backup caller must complete a backup, then run
     the dry run and apply below while serialized against backup retention.
     The publisher itself never deletes files. The offsite backup caller
     runs prune after recording a complete run, in its backup environment
     with `RESTIC_REPOSITORY` and restic available. An oversized stream,
     30 seconds without progress or a one-hour dump limit stops readback
     and keeps the generation unless another verified snapshot matches.
   - Both passes require a `COMPLETE` receipt with a covered entry for the
     exact generation path in a database snapshot from that run. Its stored
     database manifest must agree on run, path, successful integrity check,
     byte count and full digest. Prune streams the snapshot's file through
     SHA-256 without staging another copy. Its size and full digest must match
     the local file and its publication receipt. A successful job, an online
     SQLite copy with changed bytes, or a backup of a different generation
     cannot authorize removal. Keep any generation skipped between backups
     until its own exact bytes have been verified.
   - Dry run (read-only apart from momentary write-lease probes):
     `.venv/bin/python -m lu_machinery.storage prune [--keep-newest N] --json`
     prints one row for every generation and every `.<name>.pruning`
     quarantine, `keep` or `remove`, each with reason codes, the bytes the
     remove rows free, and the `plan_sha256` of the whole plan (every row,
     reason, file identity, digest, the selection, `--keep-newest` and the
     resolved last switch). It classifies each name together with its
     quarantine, by the table below. Removal rows bind both snapshot IDs.
     Explicit N above 1 additionally protects the N newest names. Values
     below 1 refuse `invalid_keep_newest`.
   - The last switch: every selector switch first writes
     `sources-generations/.last-switch.json`, naming the generation it
     displaces and the new selector link by device, inode and mtime, with the
     previously committed answer as `prior` (so a crash between the record and
     the switch still resolves). The plan refuses `last_switch_unresolved` (exit
     3) when no record names the live link: a store whose selection predates
     records, or a switch made by hand or by another tool. A receipt's
     `previous` never stands in; the next publish or restore records it.
   - Apply only the authorized plan by quoting its hash with
     `prune --apply --expect-plan <plan_sha256> --json`. It takes the writer
     lock (whose recovery may rename a pending quarantine back, which changes
     the plan), re-derives the plan, refuses `prune_plan_changed` (exit 3)
     unless the hash matches, then runs only the remove rows in plan order.
     A generation: re-check selector, pin, identity, sidecar identities and
     digest; take write leases on it and its sidecars and hold them; write a
     `pruned` tombstone receipt (keeping `sha256` for a later restore with
     `--expect-sha256`); rename it to `.<name>.pruning` so no open by name
     reaches it; re-check the leases and sidecars (a change renames it back
     with its published receipt, `kept_now_busy`); unlink the sidecars and the
     file. A duplicate quarantine: re-check its identity, digest, that the
     generation at its name is still the same receipt-verified byte-identical
     file, and that no sidecar exists at either name, then unlink it under a
     write lease; the replacement's receipt is never touched. A generation whose
     quarantine row did not return `removed` is skipped
     (`kept_quarantine_present`). Results per row are `removed`,
     `unlinked_not_durable` (the directory sync failed), `kept_*` or
     `failed:*`, with the bytes each unlinked; exit 1 when any row was not
     `removed` (run a fresh dry run). Inspect the keep rows for outstanding
     backups or other safety holds even when apply succeeds.
   - Quarantine paths are private to the storage tool (the cooperative
     pathname model): no reader opens `.<name>.pruning` by name, so a lease
     checked just before the unlink is the last reader check.
   - Generation rows (an occupied name). Reasons accumulate in this order:
     `selected`, `newest`, `pinned` (a `<name>.pin.json` of any
     content), `quarantine_present` (its quarantine is kept), then
     `not_regular_file`, `receipt_unverified` (no `published`/`pruned` receipt
     naming it with its size), `sidecar_not_regular_file`, `other_links` (the
     file or a sidecar has another link). Only with none of those is it
     probed: `open_reader` (the kernel refuses a write lease: some process has
     it open), `lease_unprovable` (any other lease failure, or metadata that
     cannot be read), then hashed: `receipt_unverified` when the bytes do not
     hash to the receipt. A nonempty WAL or rollback journal gives
     `sidecar_data_present`. Missing, unreadable, incomplete or mismatched
     backup evidence gives `backup_unverified`. Otherwise `remove` with
     `eligible_for_prune`.
   - Quarantine rows. Beside a vacant name it is never removed: `keep` with
     any `pinned` mark of its name, then `lease_unprovable`,
     `not_regular_file`, `other_links`, `quarantine_sidecars_present` (a
     sidecar at its own name), `sidecar_not_regular_file`, or
     `quarantine_recovery_pending` (the next writer lock renames it back).
     Beside an occupied name: the same structural reasons, or
     `quarantine_sidecars_present` for any sidecar at either name, then
     `open_reader` or `lease_unprovable`, then `restored_copy_unverified`
     unless the generation's receipt and both files' bytes agree; otherwise
     `remove` with `verified_quarantine_duplicate`, listed before the
     generation at its name. A receipt, pin or switch record with neither file
     present gives no row.
   - **Pin any generation that code, a receipt or a running build names by
     path:** `.venv/bin/python -m lu_machinery.storage pin <name> --reason "<who
     needs it and why>"` writes `<name>.pin.json` under the writer lock; `unpin
     <name>` removes it. Before the first prune of a store, pin the baseline
     generation its tracked code and receipts name (on the product store today,
     `sources.20261030T191244Z-485bfef02834.db`); machinery cannot see those
     names, so the pin is the product's duty.
6. **Bootstrap** (`.venv/bin/python -m lu_machinery.storage bootstrap
   --maintenance-window`) is a one-time operator maintenance-window step that
   requires a held pre-bootstrap regular `WAL` file, folds its WAL (refusing
   active connections or remaining sidecars), and links it into
   `data/sources-generations/` as the first (legacy `WAL`) generation; follow
   the runbook's "Sources store generations" section.
7. **A hard link of a store file is refused.** It is another name of the same
   inode, so a name check cannot see it. `store_kind` gives a multiply linked
   regular file the kind of the store file sharing its inode in a known store
   (its own directory, the primary store, the `LU_SOURCES_DB` directory); with no
   peer found, or unreadable link data, the kind is `alias`, which no write
   boundary accepts. Reasons by boundary, for an `alias` and for a link of a known
   generation: `store_writer` gives `store_alias` and `generation_named_directly`;
   `storage lift`/`hold` and the writable-open guard (`writable_store_refusal`)
   give `store_alias` and `selected_generation_immutable`; the guard raises
   `CorpusDatabaseWriteRefused` (`refusing writable open of the Sources store:
   <reason>` for a declared writer, else `refusing writable open of corpus
   database sources.db`). `resolve_store_for_write` with the `active` role gives
   `store_alias` for an alias and, for a link of a known generation,
   `generation_named_directly` (Sources) or `target_is_active_store` (vesum); with
   a `staging` or `shadow` role a target that is another name of an active store
   file is refused earlier as `target_is_active_store`; lexdata has no write resolver
   (`unsupported_write_store`). `storage bootstrap` separately refuses a
   pre-bootstrap `sources.db` with more than one link as `store_alias`, whatever
   the peer. The storage CLI prints `<command> refused: <reason>` and exits 3.
8. **Another store's database is refused as a publish candidate.**
   `publish_generation(mode="publish")` raises `candidate_is_store_file` before
   opening a Sources file under any name, a file named `sources.db`, `vesum.db`
   or `lexdata.db`, or the inode `LU_SOURCES_DB`, `LU_VESUM_DB` or `LU_LEXDATA_DB`
   names; publishing it would take the file from its store. A candidate is a
   private single-link file.

### Derived lexical store (`lexdata`)

`data/lexdata.db` is a derived store (L1 staging, L2 crosswalk, L3 card
inputs); it is never the only copy of anything, and it never writes
`sources.db` or `vesum.db`. Readers follow the rules above and open it through
`scripts.lexdata.generation.open_generation`, which also refuses an
unpublished or digest-mismatched generation. Its only writer is
`.venv/bin/python -m scripts.lexdata build`, run from the primary checkout:
`build_store.writer_target` refuses a linked worktree, a network or unknown
filesystem and symlinked `data`/`data/lexdata` paths. One build holds an
exclusive lock on `data/lexdata/.build.lock`, writes a new generation file,
verifies it and swaps it in atomically; L0 stores are attached `mode=ro`.

The legacy `resolve_active_sources_db` and `require_local_active_sources_db`
retain their existing behavior pending caller migration. In particular, the
legacy resolution object can carry a fallback path on network refusal; it is
not the supported contract for new readers.

The store-access ratchet covers `scripts/` and `tests/`. Reproduce its frozen
baseline with the project interpreter:

```bash
<primary-checkout>/.venv/bin/python -m lu_machinery.hygiene.lint_source_db_writable_connects --census <base-commit>
```

It reads tracked commit
blobs, including sparse paths, and excludes untracked and ignored files from
that census. Baseline identities use path, class, enclosing scope, normalized
AST fingerprint, and occurrence; line movement does not grandfather new code.
Resolved migrations remove their corresponding baseline entries; stale entries
fail lint. Once the initial census lands, `base_commit` and `file_counts` remain
frozen while `entries` shrink; do not regenerate counts during caller migration.
Before that first landing, a corrected census must reproduce the same base
commit exactly. Shallow checkouts without that base classify every current
file rather than using the base-blob shortcut. Joins onto a store filename from
an unresolved anchor and helpers taking `data` plus a store filename are also
findings, except paths with test-fixture provenance. Only declared resolver
functions may build new repository store paths.

## Declared write locations (#9977)

The 88 selected caller identities and frozen additional consumers use declared
store contracts. Policy identities, the legacy Sources resolver, the mirror
publisher and the nine explicit-input ingest writers retain their recorded
#9937 dispositions; this slice does not claim a universal writer migration.

Readers resolve `StoreBinding` at call time with `resolve_store` and open it
through `open_readonly`. `WriteStoreBinding` is a separate type. Writers call
`resolve_store_for_write` with explicit intent (`update` or `create`), operation
(`sqlite` or `replace`) and, for explicit inputs, `ExplicitStoreWriteTarget`.
An explicit target takes precedence over the environment and primary checkout.
Invalid inputs never fall back. Resolution opens no connection and creates no
file, directory, backup or link. Refusals contain only store and reason.

`active` defaults to update and never allows create for Sources or VESUM.
`staging` admits a separate SQLite target and explicit creation. `shadow` also
admits whole-file VESUM replacement. Both output roles refuse canonical slots,
configured active locations, Sources generation history and their aliases by
resolved path or inode. VESUM rollback copies retain their #9937 disposition.
All roles refuse conventional store slots in non-primary Git checkouts, even
absent slots.
Relative staging/shadow inputs are anchored to the calling checkout; active and
environment inputs must be absolute. Parent traversal, network and unknown
locality are refused. Replacement refuses leaf symlinks. SQLite URIs use only
`Path.as_uri()` and `mode=rw` or `mode=rwc`.

The connection owner freezes `_prepare_store_write_target` before acquiring
`generations.store_writer(request.location)`. It resolves the final Sources
binding inside that context, keeps the lock through commit/rollback and explicit
connection closure, and never caches a binding beyond that lifetime. The private
helper selects the unresolved request only. Invalid declarations, slots,
locality and staging aliases are refused before a live lock is entered.
Generation selection and validation occur under the lock. Primary and selector
requests require selector/legacy-live classification and a registered or
inherited holder for the exact selector and lock directory. Classification
errors refuse; they cannot fall back to fixture behaviour. Plain fixtures and
staged copies retain lockless operation. Inherited locks are reused without
nested acquisition. The existing lock registry is process-wide, including
threads; bindings are location validation, not OS capabilities.

Sources create with active role returns `active_sources_create_forbidden`;
VESUM returns `active_vesum_create_forbidden`. Sources replacement returns
`sources_replace_forbidden`; selection changes only through the Sources
generation publishers (`store_writer` / `storage write`, `publish_generation`, or
`rebaseline_generation`).
`lexdata` returns `unsupported_write_store` before target or environment access.
Bootstrap and publication require their existing operator maintenance authority.

Dispatchers provision no Sources or VESUM worktree entries. AGY requires an
empty worktree store slot and one primary trust anchor agreed by Git common-dir
and `main_checkout_root`. It presents only the selected generation, its existing
WAL/SHM sidecars read-only, and the exact relative selector symlink, or the
supported legacy regular file. It exposes no history or receipts. It creates no
private or writable sidecars and never uses `immutable=1`. The positive canary
resolves, opens read-only and queries inside the sandbox. If read-only WAL
access cannot work without sidecars it returns a typed refusal; the Sources
relay remains available. Existing write-denial, secret and network probes bind.
