"""Command-line entry point for the minimal dispatcher."""

import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lu_machinery.dispatcher.primary import exec_primary


def main() -> int:
    # Imported here so a linked worktree's stale dispatcher modules never load before the re-exec.
    from lu_machinery.dispatcher.cli import main as cli_main

    # The executable entry owns this process, so it initializes the validated roots once (#2067).
    return cli_main(initialize_process=True)


if __name__ == "__main__":
    exec_primary(sys.argv[1:])
    raise SystemExit(main())
