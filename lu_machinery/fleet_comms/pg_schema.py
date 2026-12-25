"""Compatibility module for the canonical Fleet Postgres schema, ``lu_machinery.pg_schema``.

It stays a module of its own and forwards every attribute it does not define to the
canonical implementation. Patch the implementation module, never this one: a value set
here is not seen there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lu_machinery import pg_schema as _implementation

if TYPE_CHECKING:
    from lu_machinery.pg_schema import MIGRATIONS as MIGRATIONS
    from lu_machinery.pg_schema import PG_BLOB_TABLE as PG_BLOB_TABLE
    from lu_machinery.pg_schema import PG_MIGRATION_TABLE as PG_MIGRATION_TABLE
    from lu_machinery.pg_schema import PG_SCHEMA_MIGRATION_LOCK_KEY as PG_SCHEMA_MIGRATION_LOCK_KEY
    from lu_machinery.pg_schema import PG_SCHEMA_STATEMENTS as PG_SCHEMA_STATEMENTS
    from lu_machinery.pg_schema import PgMigration as PgMigration
    from lu_machinery.pg_schema import PgSchemaError as PgSchemaError
    from lu_machinery.pg_schema import apply_pg_schema as apply_pg_schema
    from lu_machinery.pg_schema import verify_pg_schema as verify_pg_schema
else:
    # Forward attributes dynamically at runtime so patching the implementation module
    # stays visible through this compatibility shim.

    def __getattr__(name: str) -> Any:
        return getattr(_implementation, name)

    def __dir__() -> list[str]:
        return sorted({*globals(), *dir(_implementation)})
