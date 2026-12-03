"""CLI entrypoint for ``python -m lu_machinery.review.planted_defects``."""

from __future__ import annotations

from .runner import main

if __name__ == "__main__":
    raise SystemExit(main())
