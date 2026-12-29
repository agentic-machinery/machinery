import json
from pathlib import Path

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.docs.store_census import backup_fact
from lu_machinery.hygiene.lesson_sources import VAULT_RELATIVE


def test_stored_sources_and_index_are_in_both_backup_selections():
    # The active offsite job captures the entire data/raw tree. The separate
    # manual restic command selects files via the packaged keep/drop manifest.
    offsite_root = Path("data/raw")
    allowlist = json.loads(machinery_path("config/backup-allowlist.json").read_text())
    for path in (VAULT_RELATIVE / "index.jsonl", VAULT_RELATIVE / ("a" * 64 + ".pdf")):
        assert offsite_root in path.parents
        assert backup_fact(path.as_posix(), allowlist) == "keep"
