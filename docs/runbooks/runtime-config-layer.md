# Runtime Config Override Layer

Card: `agentic-machinery/machinery#2358`.

Operational configuration shipped in `lu_machinery/config/` can be adjusted at runtime through an operator-owned override directory outside the installed package, without a rebuild, release, or restart. When no override directory or override file exists, packaged defaults apply unchanged.

## Directory Resolution

`lu_machinery.config_layer.resolve_override_dir()` checks, in order:

1. `LU_CONFIG_DIR` environment variable (must be an absolute normalized path to an existing, trusted directory outside every Git work tree; fails closed if invalid or missing).
2. Optional `config_dir` field in `machinery.host.v1` (`lu_machinery/host_context.py`).
3. `<host-binding-dir>/config` beside the default host binding, when present. If absent, packaged defaults apply with no overrides.

## Trust and Worker Write-Boundary Rules

- Default override directories and files must be owned by `root`, not group- or world-writable (`mode & 0o022 == 0`), regular files (no symlinks; opened with `O_NOFOLLOW`), outside every Git checkout, and at most 256 KiB.
- Explicit `LU_CONFIG_DIR` overrides accept `{root, current euid}` ownership with the same non-group/world-writable, no-symlink, non-Git checks (used by tests and operator staging).
- `lu_machinery/dispatcher/write_boundary.py` refuses any declared writable output that overlaps the override directory, restores masked override directories read-only (`--ro-bind`), and adds a canary `EROFS` write probe.
- `lu_machinery/dispatcher/agy_sandbox.py` projects root-owned override files read-only inside the user namespace.
- No worker CLI mutates the override directory.

## Merge and Replace Semantics

- **YAML and JSON mappings (default `merge_mode: merge`):** nested mappings deep-merge over the packaged file in `lu_machinery/config/`; scalars and lists replace; explicit `null` clears optional keys.
- **Full-file replacement:** include top-level `merge_mode: replace` in a YAML/JSON override (stripped before schema validation), or place a TSV/text override file (e.g. `launcher_stream_aliases.tsv`).
- **Loud validation:** every merged document is validated against its schema before use. Malformed syntax, duplicate keys, non-finite numbers, wrong types, out-of-range values, or unknown keys raise `ConfigOverrideError` naming the exact file and dotted key path. Malformed overrides never silently fall back to defaults.
- **Live reads:** files are read fresh from disk on each call so edits take effect immediately.

## Inspection CLI

```bash
.venv/bin/python -m lu_machinery.config_layer list
.venv/bin/python -m lu_machinery.config_layer show pool_pace.yaml
.venv/bin/python -m lu_machinery.config_layer show --overrides-only --json
.venv/bin/python -m lu_machinery.config_layer check
```

Exit codes: `0` valid, `1` invalid override or trust error, `2` CLI syntax error.
