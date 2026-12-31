"""Tests for scripts/orchestration/fleet_repos.py (#672 P2.1)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from lu_machinery.common import git_credentials
from lu_machinery.orchestration import fleet_repos
from lu_machinery.orchestration.fleet_repos import (
    SELECTOR_ENV,
    FleetRepo,
    FleetRepoError,
    canonical_repository,
    clear_repository_cache,
    load_fleet_repos,
    repository_slugs,
    resolve_active_fleet_repo,
    resolve_fleet_repo,
    resolve_fleet_repo_by_slug,
    selector_receipt,
    verify_repository_identity,
)
from lu_machinery.orchestration.fleet_repos import (
    main as fleet_repos_main,
)


def transferred_catalog(
    monkeypatch: pytest.MonkeyPatch,
    *,
    github: str = "org/repo",
    alternate: str = "neworg/repo",
    role: str = "public-labs",
) -> FleetRepo:
    """Make the cached fleet catalog one transferred row whose two baked slugs are *github* and *alternate*."""
    row = FleetRepo(
        key="case", github=github, local_name="repo", role=role, default=True,
        repository_id=4242, visibility="public", alternate_github=alternate,
    )
    monkeypatch.setattr(fleet_repos, "_repository_catalog", lambda _path: {"case": row})
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda path=None: {"case": row})
    return row


@pytest.mark.parametrize(
    ("block", "reason"),
    [
        ({"key": "x"}, "invalid_monitor_key"),
        ({"name": "North\nview"}, "invalid_monitor_name"),
        ({"accent": "#abc"}, "invalid_monitor_accent"),
        ({"sources": ["journal", "journal"]}, "invalid_monitor_sources"),
        ({"sources": ["fleet"]}, "invalid_monitor_sources"),
        ({"order": True}, "invalid_monitor_order"),
    ],
)
def test_monitor_declaration_refuses_invalid_presentation_fields(block, reason):
    """Malformed display fields must fail closed instead of changing routing or accepted evidence."""
    valid = {"key": "nv", "name": "North View", "accent": "#41a8cd", "sources": ["journal"]}
    with pytest.raises(fleet_repos.MonitorProjectError, match=reason):
        fleet_repos.parse_monitor_project({**valid, **block}, 4)


def test_monitor_projection_uses_registry_order_and_exact_active_identity(tmp_path, monkeypatch):
    """Ordering and source attribution follow declarations even after a repository identity changes."""
    from lu_machinery.api.config import monitor_projects

    registry = tmp_path / "fleet.yaml"
    block = {"name": "North View", "accent": "#41a8cd", "sources": ["journal", "planning"]}
    repos = {
        "first": {"default": True, "role": "public-content", "local_name": "north",
                  "github": "fixture/old", "alternate_github": "new/north", "visibility": "public",
                  "repository_id": 11, "monitor": {**block, "key": "nv", "order": 2}},
        "second": {"role": "public-labs", "local_name": "two", "github": "fixture/two",
                   "monitor": {**block, "key": "tw", "order": 0}},
        "third": {"role": "public-labs", "local_name": "three", "github": "fixture/three",
                  "monitor": {**block, "key": "th"}},
        "hidden": {"role": "public-labs", "local_name": "do-not-list", "github": "fixture/hidden",
                   "monitor": {"visible": False}},
        "private": {"role": "private-labs", "local_name": "confidential", "github": "fixture/private",
                    "monitor": {**block, "key": "pv"}},
    }
    registry.write_text(yaml.safe_dump({"repos": repos}, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(fleet_repos, "_CONFIG_PATH", registry)
    monkeypatch.setattr(git_credentials, "load_selector",
                        lambda **_: git_credentials.SelectorState({"first": "new/north"}, "d" * 64))
    monitor = monitor_projects()
    assert [row["key"] for row in monitor.catalog()["projects"]] == ["tw", "nv", "th"]
    assert monitor.public_key("first", "NEW/north", "planning") == "nv"
    assert monitor.public_key("first", "fixture/old", "planning") is None
    assert monitor.public_key("second", "new/north", "planning") is None
    assert monitor.public_key("first", "new/north", "milestones") is None
    assert monitor.hidden_slugs == {"fixture/hidden"}
    assert set(load_fleet_repos()) == set(repos)

    duplicate = tmp_path / "duplicate.yaml"
    repos["third"]["monitor"] = {**block, "key": "nv"}
    duplicate.write_text(yaml.safe_dump({"repos": repos}, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(fleet_repos, "_CONFIG_PATH", duplicate)
    assert monitor_projects().catalog() == {
        "status": "configuration_error", "reason": "duplicate_monitor_key", "projects": [],
    }
    assert set(load_fleet_repos()) == set(repos)


BOTH = ("org/repo", "neworg/repo")


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        ("org/repo", BOTH),
        ("neworg/repo", BOTH),
        ("NewOrg/Repo", BOTH),
        ("evil/repo", ("evil/repo",)),
        ("case", ()),
        (" org/repo", ()),
        ("org/repo\n", ()),
        ("org/repo/extra", ()),
        ("https://github.com/org/repo", ()),
        (None, ()),
        (["org/repo"], ()),
    ],
)
def test_repository_slugs_binds_both_baked_slugs_and_nothing_else(monkeypatch, spelling, expected):
    """Defect class: a payload naming the other baked slug of the same repository is refused, or a slug
    with the same repository name under another owner (or a key, URL or padded spelling) is accepted."""
    transferred_catalog(monkeypatch)

    assert repository_slugs(spelling) == expected


def test_resolve_public_uses_primary_root(tmp_path: Path):
    primary = tmp_path / "learn-ukrainian"
    primary.mkdir()
    (primary / ".git").mkdir()
    repo, checkout = resolve_fleet_repo("public", primary_root=primary)
    assert repo.key == "public"
    assert checkout == primary.resolve()


def test_resolve_hramatka_sibling(tmp_path: Path):
    primary = tmp_path / "learn-ukrainian"
    sibling = tmp_path / "hramatka"
    primary.mkdir()
    sibling.mkdir()
    (primary / ".git").mkdir()
    (sibling / ".git").mkdir()
    repo, checkout = resolve_fleet_repo("hramatka", primary_root=primary)
    assert repo.github.endswith("/hramatka")
    assert checkout == sibling.resolve()


def test_padded_and_uppercase_keys_resolve_to_the_catalog_key(tmp_path: Path):
    primary = tmp_path / "learn-ukrainian"
    sibling = tmp_path / "hramatka"
    primary.mkdir()
    sibling.mkdir()
    (primary / ".git").mkdir()
    (sibling / ".git").mkdir()
    for spelling in ("  hramatka  ", "HRAMATKA", "Hramatka"):
        repo, checkout = resolve_fleet_repo(spelling, primary_root=primary)
        assert repo.key == "hramatka"
        assert checkout == sibling.resolve()
        assert str(tmp_path) not in repo.key


def test_empty_repo_key_is_not_the_default(tmp_path: Path):
    primary = tmp_path / "learn-ukrainian"
    primary.mkdir()
    (primary / ".git").mkdir()
    messages = []
    for spelling in ("", "   "):
        with pytest.raises(FleetRepoError) as caught:
            resolve_fleet_repo(spelling, primary_root=primary)
        messages.append(str(caught.value))
        assert str(primary) not in messages[-1]
    assert messages[0] == messages[1]
    assert "unknown --repo" in messages[0]


def test_resolve_unknown_key_fails(tmp_path: Path):
    primary = tmp_path / "learn-ukrainian"
    primary.mkdir()
    (primary / ".git").mkdir()
    with pytest.raises(FleetRepoError, match="unknown --repo"):
        resolve_fleet_repo("not-a-repo", primary_root=primary)


def test_resolve_missing_sibling_fails_closed(tmp_path: Path):
    primary = tmp_path / "learn-ukrainian"
    primary.mkdir()
    (primary / ".git").mkdir()
    with pytest.raises(FleetRepoError, match="expects sibling checkout"):
        resolve_fleet_repo("hramatka", primary_root=primary)


def test_catalog_requires_exactly_one_default(tmp_path: Path):
    path = tmp_path / "fleet_repos.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "repos": {
                    "a": {"github": "o/a", "local_name": "a", "default": True},
                    "b": {"github": "o/b", "local_name": "b", "default": True},
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(FleetRepoError, match="exactly one default"):
        load_fleet_repos(path)


def test_malformed_yaml_and_missing_file_raise_fleet_repo_error(tmp_path: Path):
    """Config-load failures are normalized so every caller's ``except FleetRepoError`` covers them."""
    malformed = tmp_path / "fleet_repos.yaml"
    malformed.write_text("repos: {a: [unclosed\n", encoding="utf-8")
    with pytest.raises(FleetRepoError, match="catalog unreadable"):
        load_fleet_repos(malformed)
    with pytest.raises(FleetRepoError, match="catalog unreadable"):
        load_fleet_repos(tmp_path / "absent.yaml")


def test_every_registered_repository_resolves_to_a_sibling_checkout_path(tmp_path: Path):
    """Every registry row maps to its own distinct sibling directory beside the primary (#12499)."""
    primary = tmp_path / "learn-ukrainian"
    primary.mkdir()
    catalog = load_fleet_repos()
    seen: dict[Path, str] = {}
    for key, row in catalog.items():
        _, checkout = resolve_fleet_repo(key, primary_root=primary, repos=catalog, require_checkout=False)
        expected = primary.resolve() if row.default else (tmp_path / row.local_name).resolve()
        assert checkout == expected, key
        assert checkout not in seen, f"{key} and {seen.get(checkout)} share a checkout"
        assert type(row.security_alerts) is bool, key
        seen[checkout] = key
    assert {"kube-dojo", "kubedojo-labs", "machinery"} <= set(catalog)
    assert catalog["machinery"].repository_id == 1445647449
    assert catalog["machinery"].visibility == "public"
    assert catalog["machinery"].github == "agentic-machinery/machinery"
    assert catalog["machinery"].alternate_github == "learn-ukrainian/machinery"
    assert catalog["machinery"].local_name == "machinery"
    assert catalog["infra-private"].repository_id == 1282510453
    assert catalog["infra-private"].visibility == "private"
    assert catalog["infra-private"].github == "agentic-machinery/machinery-infra"
    assert catalog["infra-private"].alternate_github == "learn-ukrainian/learn-ukrainian-infra-private"
    assert catalog["infra-private"].local_name == "machinery-infra"
    for key in ("machinery", "infra-private"):
        row = catalog[key]
        assert row.transfer_complete
        assert row.transfer_slugs == (row.alternate_github, row.github)
        for slug in row.slugs:
            assert resolve_fleet_repo_by_slug(slug, repos=catalog) == row
            assert canonical_repository(slug) == row.github.casefold()
            assert fleet_repos.repository_identity(slug) == row.repository_id


def _write_readonly_selector(base_dir: Path, payload: object, *, dir_mode: int = 0o500, file_mode: int = 0o400) -> tuple[Path, Path, str]:
    sel_dir = base_dir / "host-selector"
    sel_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    sel_file = sel_dir / "selector.yaml"
    raw = payload if isinstance(payload, bytes) else (payload.encode("utf-8") if isinstance(payload, str) else yaml.safe_dump(payload).encode("utf-8"))
    sel_file.write_bytes(raw)
    sel_file.chmod(file_mode)
    sel_dir.chmod(dir_mode)
    return sel_dir, sel_file, hashlib.sha256(raw).hexdigest()


def test_dual_slug_alias_rejects_mismatched_repository_id_or_visibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: alias bound to a different repository id or visibility accepted instead of failing closed before any network call."""
    catalog = load_fleet_repos()
    machinery = catalog["machinery"]
    private = catalog["infra-private"]

    # Both slugs resolve to the exact same registry row before any network call.
    assert resolve_fleet_repo_by_slug("learn-ukrainian/machinery", repos=catalog, expected_repository_id=1445647449, expected_visibility="public") == machinery
    assert resolve_fleet_repo_by_slug("agentic-machinery/machinery", repos=catalog, expected_repository_id=1445647449, expected_visibility="public") == machinery
    assert resolve_fleet_repo_by_slug("learn-ukrainian/learn-ukrainian-infra-private", repos=catalog, expected_repository_id=1282510453, expected_visibility="private") == private
    assert resolve_fleet_repo_by_slug("agentic-machinery/machinery-infra", repos=catalog, expected_repository_id=1282510453, expected_visibility="private") == private

    # Wrong repository_id or visibility is refused before any network call.
    with pytest.raises(FleetRepoError, match="repository id mismatch"):
        resolve_fleet_repo_by_slug("agentic-machinery/machinery", repos=catalog, expected_repository_id=999999)
    with pytest.raises(FleetRepoError, match="repository id mismatch"):
        resolve_fleet_repo_by_slug("agentic-machinery/machinery-infra", repos=catalog, expected_repository_id=1445647449)
    with pytest.raises(FleetRepoError, match="repository visibility mismatch"):
        resolve_fleet_repo_by_slug("agentic-machinery/machinery-infra", repos=catalog, expected_visibility="public")

    # Authenticated payload verification checks id, full_name, and visibility (and private consistency).
    verify_repository_identity(
        machinery,
        {"id": 1445647449, "full_name": "agentic-machinery/machinery", "visibility": "public", "private": False},
        active_github="agentic-machinery/machinery",
    )
    verify_repository_identity(
        private,
        {"id": 1282510453, "full_name": "agentic-machinery/machinery-infra", "visibility": "private", "private": True},
        active_github="agentic-machinery/machinery-infra",
    )
    for bad_payload, expected_msg in (
        ({"id": 999999, "full_name": "agentic-machinery/machinery", "visibility": "public"}, "id mismatch"),
        ({"id": True, "full_name": "agentic-machinery/machinery", "visibility": "public"}, "id mismatch"),
        ({"full_name": "agentic-machinery/machinery", "visibility": "public"}, "id mismatch"),
        ({"id": 1445647449, "full_name": "learn-ukrainian/machinery", "visibility": "public"}, "full_name mismatch"),
        ({"id": 1445647449, "full_name": "agentic-machinery/machinery", "visibility": "private", "private": True}, "visibility mismatch"),
        ({"id": 1445647449, "full_name": "agentic-machinery/machinery", "visibility": "public", "private": True}, "visibility mismatch"),
        ({"id": 1445647449, "full_name": "agentic-machinery/machinery"}, "visibility missing"),
    ):
        with pytest.raises(FleetRepoError, match=expected_msg):
            verify_repository_identity(machinery, bad_payload, active_github="agentic-machinery/machinery")

    # Malformed dual-slug registry rows fail closed (missing id/visibility, role/visibility clash, duplicate id or slug).
    for idx, bad_repos in enumerate(
        (
            {
                "a": {"github": "o/a", "local_name": "a", "role": "public-monorepo", "default": True},
                "m": {"github": "o/m", "alternate_github": "n/m", "visibility": "public", "local_name": "m", "role": "public-machinery", "transport": "https"},
            },
            {
                "a": {"github": "o/a", "local_name": "a", "role": "public-monorepo", "default": True},
                "m": {"github": "o/m", "alternate_github": "n/m", "repository_id": 42, "local_name": "m", "role": "public-machinery", "transport": "https"},
            },
            {
                "a": {"github": "o/a", "local_name": "a", "role": "public-monorepo", "default": True},
                "m": {"github": "o/m", "alternate_github": "n/m", "repository_id": 42, "visibility": "public", "local_name": "m", "role": "private-infra", "transport": "https"},
            },
            {
                "a": {"github": "o/a", "local_name": "a", "role": "public-monorepo", "default": True, "repository_id": 42, "visibility": "public"},
                "m": {"github": "o/m", "alternate_github": "n/m", "repository_id": 42, "visibility": "public", "local_name": "m", "role": "public-machinery", "transport": "https"},
            },
            {
                "a": {"github": "o/a", "local_name": "a", "role": "public-monorepo", "default": True},
                "m": {"github": "o/m", "alternate_github": "o/a", "repository_id": 42, "visibility": "public", "local_name": "m", "role": "public-machinery", "transport": "https"},
            },
        )
    ):
        bad_cfg = tmp_path / f"bad-{idx}.yaml"
        bad_cfg.write_text(yaml.safe_dump({"version": 1, "repos": bad_repos}), encoding="utf-8")
        clear_repository_cache()
        with pytest.raises(FleetRepoError, match="catalog unreadable"):
            load_fleet_repos(bad_cfg)

    # Valid host-owned selector exposes value and sha256 digest without host paths.
    sel_dir, sel_file, expected_digest = _write_readonly_selector(
        tmp_path,
        {
            "version": 1,
            "active_slugs": {
                "machinery": "agentic-machinery/machinery",
                "infra-private": "learn-ukrainian/learn-ukrainian-infra-private",
            },
        },
    )
    try:
        monkeypatch.setattr(git_credentials, "_is_readonly_mount", lambda _fd: True)
        monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        active = resolve_active_fleet_repo("learn-ukrainian/machinery", expected_repository_id=1445647449, expected_visibility="public")
        assert active.repo == machinery
        assert active.active_github == "agentic-machinery/machinery"
        assert active.selector_receipt() == {
            "selector_value": "agentic-machinery/machinery",
            "selector_sha256": expected_digest,
        }
        full_receipt = selector_receipt()
        assert full_receipt == {
            "selector_values": {
                "infra-private": "learn-ukrainian/learn-ukrainian-infra-private",
                "machinery": "agentic-machinery/machinery",
            },
            "selector_sha256": expected_digest,
        }
        assert str(sel_file) not in str(full_receipt)
        assert fleet_repos_main(["selector-check"]) == 0
    finally:
        sel_dir.chmod(0o700)
        sel_file.chmod(0o600)


@pytest.mark.parametrize(
    "case",
    [
        "unset",
        "empty",
        "relative",
        "whitespace",
        "control-char",
        "missing-file",
        "same-uid-rw-file",
        "writable-file",
        "writable-dir",
        "group-writable-file",
        "symlink-file",
        "inside-git-checkout",
        "inside-worktrees-dir",
        "inside-configured-root",
        "configured-root-symlink-loop",
        "unknown-slug",
        "missing-row",
        "extra-row",
        "duplicate-key",
        "bad-version",
    ],
)
def test_selector_missing_unreadable_unknown_or_worker_writable_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
):
    """Defect class: selector missing, unreadable, unknown, inside a worktree, or worker-writable defaults to the old slug instead of failing closed."""
    valid_doc = {
        "version": 1,
        "active_slugs": {
            "machinery": "learn-ukrainian/machinery",
            "infra-private": "learn-ukrainian/learn-ukrainian-infra-private",
        },
    }
    cleanup_dirs: list[Path] = []
    cleanup_files: list[Path] = []
    if case in {"unknown-slug", "missing-row", "extra-row", "duplicate-key", "bad-version"}:
        monkeypatch.setattr(git_credentials, "_is_readonly_mount", lambda _fd: True)
    try:
        if case == "unset":
            monkeypatch.delenv(SELECTOR_ENV, raising=False)
        elif case == "empty":
            monkeypatch.setenv(SELECTOR_ENV, "")
        elif case == "relative":
            monkeypatch.setenv(SELECTOR_ENV, "relative/selector.yaml")
        elif case == "whitespace":
            monkeypatch.setenv(SELECTOR_ENV, f" {tmp_path / 'selector.yaml'} ")
        elif case == "control-char":
            monkeypatch.setenv(SELECTOR_ENV, f"{tmp_path}\u202e/selector.yaml")
        elif case == "missing-file":
            sel_dir = tmp_path / "missing-dir"
            sel_dir.mkdir(mode=0o700)
            sel_dir.chmod(0o500)
            cleanup_dirs.append(sel_dir)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_dir / "absent.yaml"))
        elif case == "same-uid-rw-file":
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, valid_doc, dir_mode=0o500, file_mode=0o400)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "writable-file":
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, valid_doc, dir_mode=0o500, file_mode=0o600)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "writable-dir":
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, valid_doc, dir_mode=0o700, file_mode=0o400)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "group-writable-file":
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, valid_doc, dir_mode=0o500, file_mode=0o460)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "symlink-file":
            target_dir, target_file, _ = _write_readonly_selector(tmp_path / "real", valid_doc)
            cleanup_dirs.append(target_dir)
            cleanup_files.append(target_file)
            link_dir = tmp_path / "link-dir"
            link_dir.mkdir(mode=0o700)
            link_file = link_dir / "selector.yaml"
            link_file.symlink_to(target_file)
            link_dir.chmod(0o500)
            cleanup_dirs.append(link_dir)
            monkeypatch.setenv(SELECTOR_ENV, str(link_file))
        elif case == "inside-git-checkout":
            checkout = tmp_path / "checkout"
            (checkout / ".git").mkdir(parents=True)
            sel_dir, sel_file, _ = _write_readonly_selector(checkout, valid_doc)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "inside-worktrees-dir":
            wt = tmp_path / ".worktrees" / "dispatch" / "agy" / "task"
            wt.mkdir(parents=True)
            sel_dir, sel_file, _ = _write_readonly_selector(wt, valid_doc)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "inside-configured-root":
            root = tmp_path / "configured-root"
            root.mkdir()
            sel_dir, sel_file, _ = _write_readonly_selector(root, valid_doc)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "configured-root-symlink-loop":
            loop_a = tmp_path / "loop-a"
            loop_b = tmp_path / "loop-b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, valid_doc)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setattr(git_credentials, "_is_readonly_mount", lambda _fd: True)
            monkeypatch.setenv("LU_PRODUCT_ROOT", str(loop_a))
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "unknown-slug":
            bad = {
                "version": 1,
                "active_slugs": {
                    "machinery": "attacker-org/machinery",
                    "infra-private": "learn-ukrainian/learn-ukrainian-infra-private",
                },
            }
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, bad)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "missing-row":
            bad = {"version": 1, "active_slugs": {"machinery": "learn-ukrainian/machinery"}}
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, bad)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "extra-row":
            bad = {
                "version": 1,
                "active_slugs": {
                    "machinery": "learn-ukrainian/machinery",
                    "infra-private": "learn-ukrainian/learn-ukrainian-infra-private",
                    "public": "learn-ukrainian/learn-ukrainian.github.io",
                },
            }
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, bad)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "duplicate-key":
            raw = (
                "version: 1\n"
                "active_slugs:\n"
                "  machinery: learn-ukrainian/machinery\n"
                "  machinery: agentic-machinery/machinery\n"
                "  infra-private: learn-ukrainian/learn-ukrainian-infra-private\n"
            )
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, raw)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))
        elif case == "bad-version":
            bad = {**valid_doc, "version": 2}
            sel_dir, sel_file, _ = _write_readonly_selector(tmp_path / case, bad)
            cleanup_dirs.append(sel_dir)
            cleanup_files.append(sel_file)
            monkeypatch.setenv(SELECTOR_ENV, str(sel_file))

        with pytest.raises(FleetRepoError) as exc_info:
            resolve_active_fleet_repo("machinery")
        assert str(tmp_path) not in str(exc_info.value)
        assert fleet_repos_main(["selector-check"]) == 2

        with pytest.raises(git_credentials.SelectorError):
            git_credentials.verification_credentials("https://github.com/learn-ukrainian/machinery.git")
        with pytest.raises(git_credentials.SelectorError):
            git_credentials.verification_credentials("https://github.com/agentic-machinery/machinery.git")
    finally:
        for d in cleanup_dirs:
            d.chmod(0o700)
        for f in cleanup_files:
            if f.exists():
                f.chmod(0o600)


def _selected(monkeypatch: pytest.MonkeyPatch, active: str, *, visibility: str) -> FleetRepo:
    """One transferred row (org/repo, neworg/repo; repository_id 4242) whose host selector chooses *active*."""
    row = FleetRepo(
        key="case", github="org/repo", local_name="repo", role=f"{visibility}-labs",
        repository_id=4242, visibility=visibility, alternate_github="neworg/repo",
    )
    default = FleetRepo(key="home", github="home/repo", local_name="home", role="public-monorepo", default=True)
    monkeypatch.setattr(fleet_repos, "_repository_catalog", lambda _path: {"case": row, "home": default})
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda path=None: {"case": row, "home": default})
    monkeypatch.setattr(
        git_credentials, "load_selector", lambda **_kwargs: git_credentials.SelectorState({"case": active}, "d" * 64),
    )
    return row


@pytest.mark.parametrize("active", BOTH)
def test_opsec_private_exemption_follows_only_the_active_slug(monkeypatch: pytest.MonkeyPatch, active: str):
    """Defect class: the OPSEC private-destination exemption matches only the registry's first slug, so after a
    transfer the active slug of a private repository is scanned as public while its inactive slug stays exempt."""
    from lu_machinery.opsec import prepublish

    _selected(monkeypatch, active, visibility="private")
    monkeypatch.setattr(prepublish, "_packaged_catalog", lambda: {
        "case": {"github": "org/repo", "alternate_github": "neworg/repo", "repository_id": 4242,
                 "visibility": "private", "role": "private-labs", "local_name": "repo"},
        "home": {"github": "home/repo", "role": "public-monorepo", "default": True, "local_name": "home"},
    })
    inactive = next(slug for slug in BOTH if slug != active)
    assert prepublish.is_private(active) and prepublish.is_private(f"https://github.com/{active}.git")
    assert not prepublish.is_private(inactive)
    assert not prepublish.is_private("evil/repo")


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("visibility", ["public", "private"])
@pytest.mark.parametrize("active", BOTH)
def test_sandbox_repository_scope_follows_only_the_active_slug(
    monkeypatch: pytest.MonkeyPatch, active: str, visibility: str, configured: bool,
):
    """Defect class: the AGY sandbox and write boundary scope a repository by the registry's first slug, so after a
    transfer the active slug loses its public or private scope and the inactive slug keeps it, including through the
    default repository's configured GitHub name when that name spells the inactive slug."""
    from lu_machinery.common import repo_root
    from lu_machinery.dispatcher import agy_sandbox

    _selected(monkeypatch, active, visibility=visibility)
    inactive = next(slug for slug in BOTH if slug != active)
    monkeypatch.setattr(repo_root, "configured_github_slug", lambda *_a, **_k: inactive if configured else None)
    assert agy_sandbox.public_repository(active) is (visibility == "public")
    assert agy_sandbox.private_repository(active) is (visibility == "private")
    for refused in (inactive, "evil/repo"):
        assert not agy_sandbox.public_repository(refused)
        assert not agy_sandbox.private_repository(refused)


@pytest.mark.parametrize("active", BOTH)
def test_dispatch_receipt_names_the_selector_a_dual_slug_row_was_resolved_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active: str):
    """Defect class: a task record dispatched to a transferred repository keeps no trace of the host selector (value
    and sha256) that chose its active slug, so a review or audit cannot tell which slug the dispatch relied on; the
    stored repository identity stays the registry slug the lineage readers match."""
    from lu_machinery.dispatcher import store
    from lu_machinery.dispatcher.types import TaskSpec

    _selected(monkeypatch, active, visibility="public")
    (tmp_path / "p").write_text("prompt")
    spec = TaskSpec("task", "codex", "gpt-6.2-sol", "high", "read-only", tmp_path, tmp_path / "p", tmp_path / "r")
    entry = {"key": "case", "github": "org/repo", "alternate_github": "neworg/repo", "repository_id": 4242,
             "visibility": "public"}
    record = store.new_record(spec, entry, "codex/task", "a" * 40, {"research_owned_path": []})
    assert record["fleet_repo_selector"] == {"selector_value": active, "selector_sha256": "d" * 64}
    assert record["repository"] == "org/repo"
    single = store.new_record(spec, {"key": "home", "github": "home/repo"}, "codex/task", "a" * 40, {"research_owned_path": []})
    assert "fleet_repo_selector" not in single


@pytest.mark.parametrize("active", ["org/kit", "neworg/kit"])
def test_review_checkout_origin_must_be_the_active_ascii_slug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active: str):
    """Defect class: review target resolution keeps a checkout whose origin is a transferred repository's inactive slug
    (a PR target inferred without --repo) or a non-ASCII look-alike that casefolds onto the active slug."""
    import subprocess

    from lu_machinery.review import target_resolution

    row = FleetRepo(key="case", github="org/kit", local_name="kit", role="public-labs", default=True,
                    repository_id=4242, visibility="public", alternate_github="neworg/kit")
    for module in (fleet_repos, target_resolution):
        monkeypatch.setattr(module, "load_fleet_repos", lambda path=None: {"case": row})
    monkeypatch.setattr(
        git_credentials, "load_selector", lambda **_kwargs: git_credentials.SelectorState({"case": active}, "d" * 64),
    )
    inactive = next(slug for slug in ("org/kit", "neworg/kit") if slug != active)

    def checkout(name: str, origin: str) -> Path:
        root = tmp_path / name
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", f"https://github.com/{origin}.git"],
                       check=True, capture_output=True, timeout=30)
        return root

    good, stale = checkout("good", active), checkout("stale", inactive)
    look_alike = checkout("look-alike", active.replace("k", "\u212a"))
    assert target_resolution.resolve_review_repository(good, None, mode="pr") == good
    assert target_resolution.resolve_review_repository(good, "case", mode="pr") == good
    with pytest.raises(target_resolution.TargetResolutionError, match="not its repository's active slug"):
        target_resolution.resolve_review_repository(stale, None, mode="pr")
    with pytest.raises(target_resolution.TargetResolutionError, match="not an exact owner/name"):
        target_resolution.resolve_review_repository(look_alike, None, mode="pr")
    for root in (stale, look_alike):
        with pytest.raises(target_resolution.TargetResolutionError):
            target_resolution.resolve_review_repository(root, "case", mode="pr", commit="a" * 40)


def test_non_ascii_slug_key_and_credentials_refused_before_fold_or_strip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: non-ASCII look-alikes (U+212A), whitespace (U+00A0), or Unicode digits alias repo slugs or keys."""
    assert fleet_repos.ascii_repo_slug("Learn-Ukrainian/Machinery") == "learn-ukrainian/machinery"
    assert fleet_repos.ascii_repo_slug("learn-u\u212arainian/machinery") is None
    assert fleet_repos.ascii_repo_slug("\u00a0learn-ukrainian/machinery") is None
    assert fleet_repos.ascii_repo_slug("owner/repo.git") is None
    assert fleet_repos.parse_ascii_positive_int("42") == 42
    assert fleet_repos.parse_ascii_positive_int("\u0664\u0662") is None
    assert fleet_repos.parse_ascii_positive_int("4\u0662") is None
    assert fleet_repos.parse_ascii_positive_int(True) is None
    assert fleet_repos.parse_ascii_positive_int("0") is None
    assert fleet_repos.parse_ascii_positive_int("9" * 4301) is None

    catalog = {
        "kit": FleetRepo(key="kit", github="org/kit", local_name="kit", role="public-labs", default=True),
    }
    assert fleet_repos.canonical_repo_key(" KIT ", repos=catalog) == "kit"
    with pytest.raises(fleet_repos.FleetRepoError):
        fleet_repos.canonical_repo_key("\u212ait", repos=catalog)
    with pytest.raises(fleet_repos.FleetRepoError):
        fleet_repos.canonical_repo_key("\u00a0kit", repos=catalog)

    bad_key_catalog = {
        "\u212ait": FleetRepo(key="\u212ait", github="org/kit", local_name="kit", role="public-labs", default=True),
    }
    with pytest.raises(fleet_repos.FleetRepoError, match="ASCII"):
        fleet_repos.canonical_repo_key("kit", repos=bad_key_catalog)

    bad_slug_catalog = {
        "kit": FleetRepo(key="kit", github="org/\u212ait", local_name="kit", role="public-labs", default=True),
    }
    with pytest.raises(fleet_repos.FleetRepoError, match="ASCII"):
        fleet_repos.resolve_fleet_repo_by_slug("org/kit", repos=bad_slug_catalog)

    cfg = tmp_path / "fleet_repos.yaml"
    cfg.write_text(
        "repos:\n  kit:\n    default: true\n    local_name: kit\n    github: org/\u212ait\n    role: public-labs\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid fleet repository registry"):
        git_credentials.repository_registry(cfg)

    bad_key_cfg = tmp_path / "bad_key_fleet_repos.yaml"
    bad_key_cfg.write_text(
        "repos:\n  \u212ait:\n    default: true\n    local_name: kit\n    github: org/kit\n    role: public-labs\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid fleet repository registry"):
        git_credentials.repository_registry(bad_key_cfg)

    valid_cfg = tmp_path / "valid_fleet_repos.yaml"
    valid_cfg.write_text(
        "repos:\n  kit:\n    default: true\n    local_name: kit\n    github: org/kit\n    role: public-labs\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(git_credentials, "default_config_path", lambda **_kw: valid_cfg)
    assert git_credentials.verification_credentials("https://github.com/org/\u212ait.git") == []


def test_research_observability_refuses_non_ascii_report_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: Kelvin-sign look-alike repository slug in cached membership report matches active profile via casefold."""
    from lu_machinery.research import observability

    monkeypatch.setattr(observability, "github_slug", lambda: "learn-ukrainian/machinery")
    monkeypatch.setattr(observability.isa, "load_registry", lambda *_a, **_kw: {})
    assert (
        observability._membership_report_matches_active_profile(
            {"repository": "learn-ukrainian/machinery", "streams": {}},
            tmp_path / "streams.yaml",
        )
        is True
    )
    assert (
        observability._membership_report_matches_active_profile(
            {"repository": "learn-u\u212arainian/machinery", "streams": {}},
            tmp_path / "streams.yaml",
        )
        is False
    )


def test_parse_ascii_positive_int_refuses_values_longer_than_19_digits():
    """Defect class: parse_ascii_positive_int reaches unbounded int() on >19-digit strings or accepts >19-digit ints."""
    import sys

    prev_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        assert fleet_repos.parse_ascii_positive_int("9" * 19) == 9_999_999_999_999_999_999
        assert fleet_repos.parse_ascii_positive_int("  " + "9" * 19 + "  ", strip=True) == 9_999_999_999_999_999_999
        assert fleet_repos.parse_ascii_positive_int(9_999_999_999_999_999_999) == 9_999_999_999_999_999_999
        assert fleet_repos.parse_ascii_positive_int("1" + "0" * 19) is None
        assert fleet_repos.parse_ascii_positive_int("  " + "1" + "0" * 19 + "  ", strip=True) is None
        assert fleet_repos.parse_ascii_positive_int("9" * 5000) is None
        assert fleet_repos.parse_ascii_positive_int(10**19) is None
        assert fleet_repos.parse_ascii_positive_int("42\n") is None
    finally:
        sys.set_int_max_str_digits(prev_limit)


@pytest.fixture
def invented_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A consumer profile whose fleet registry holds invented repositories and trackers; returns its writer."""
    rows = {
        "public": {"github": "invented-org/site", "default": True, "trackers": {"hramatka_epic": 71}},
        "infra-private": {"github": "invented-org/board", "trackers": {"hramatka_board": 72}},
        "machinery": {"github": "invented-org/tools", "trackers": {"drift": 73}},
        "kube-dojo": {"github": "invented-org/dojo"},
    }

    def write() -> None:
        registry = {"repos": {key: {"local_name": key, "role": "public-labs", **row} for key, row in rows.items()}}
        (tmp_path / "repos.yaml").write_text(json.dumps(registry), encoding="utf-8")
        clear_repository_cache()

    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({
        "schema": "lu-machinery.profile", "version": 1, "profile_id": "invented", "github_slug": "invented-org/site",
        "config": {"fleet_repos": "repos.yaml"},
    }), encoding="utf-8")
    monkeypatch.setenv("LU_PROFILE_PATH", str(profile))
    write()
    yield rows, write
    clear_repository_cache()


def _drift():
    from lu_machinery.intake.drift import collect_drift

    commands: list[list[str]] = []
    result = collect_drift(
        monitor_reader=lambda: None, alerts_reader=lambda: None, journal_reader=lambda _since: None,
        gh_runner=lambda command: commands.append(list(command)) or [],
    )
    return result, " ".join(word for command in commands for word in command)


def test_repositories_and_trackers_follow_the_registry_of_the_plane(invented_registry, monkeypatch):
    """Defect class: code keeps its own copy of a slug or issue number after the registry changes."""
    from lu_machinery.ci import ci_timings
    from lu_machinery.fleet import hramatka_hygiene_check, hramatka_scope_gate
    from lu_machinery.fleet_comms import github_pr_metrics
    from lu_machinery.orchestration import merge_queue_keeper

    rows, write = invented_registry
    scope = hramatka_scope_gate._default_scope_gate()
    assert (scope.public_repository, scope.public_epic, scope.private_board.display()) == (
        "invented-org/site", 71, "invented-org/board#72")

    reads: list[tuple[str, int]] = []

    def reader(repo: str, number: int) -> dict[str, object]:
        reads.append((repo, number))
        raise hramatka_hygiene_check.GhUnavailable("stop after the first read")

    here = Path(__file__).parent
    paths = {"disk_path": here, "repo_root": here, "dispatch_worktrees_root": here}
    hramatka_hygiene_check.hygiene_check(reader=reader, **paths)
    assert reads == [("invented-org/site", 71)]

    result, commands = _drift()
    assert {item.link for item in result.items} == {"https://github.com/invented-org/tools/issues/73"}
    assert all(f"invented-org/{name}" in commands for name in ("site", "tools", "dojo"))

    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.setattr(ci_timings.subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no git")))
    assert ci_timings.resolve_repository(None) == "invented-org/site"
    assert merge_queue_keeper.build_parser().parse_args([]).repo == "invented-org/site"
    calls: list[list[str]] = []
    monkeypatch.setattr(github_pr_metrics.github_client, "run",
                        lambda command, **_kw: calls.append(command) or subprocess.CompletedProcess(command, 0, "[]", ""))
    github_pr_metrics.collect_github_pr_metrics()
    assert "invented-org/site" in calls[0]

    del rows["machinery"]["trackers"], rows["infra-private"]["trackers"], rows["kube-dojo"]
    write()
    with pytest.raises(FleetRepoError, match=r"repos\.infra-private\.trackers\.hramatka_board is missing"):
        hramatka_scope_gate._default_scope_gate()
    receipt = hramatka_hygiene_check.hygiene_check(reader=reader, **paths)
    assert receipt["status"] == "unknown" and "hramatka_board is missing" in receipt["reasons"][0]
    with pytest.raises(FleetRepoError, match=r"repos\.kube-dojo is missing"):
        _drift()


def test_the_pinned_product_identity_follows_only_the_installed_registry(invented_registry, tmp_path, monkeypatch):
    """Defect class: a profile repoints the privacy, deletion or review rules of Learn Ukrainian at another repository."""
    from lu_machinery.work.sources_public import public_repository_id

    installed = yaml.safe_load(fleet_repos._PACKAGED_CONFIG_PATH.read_text(encoding="utf-8"))["repos"]["public"]["github"]
    assert public_repository_id() == fleet_repos.learn_ukrainian_slug() == installed != "invented-org/site"

    rows, write = invented_registry
    monkeypatch.setattr(fleet_repos, "_PACKAGED_CONFIG_PATH", tmp_path / "repos.yaml")
    assert public_repository_id() == "invented-org/site"
    with pytest.raises(FleetRepoError, match="sources_server is required for Learn Ukrainian"):
        load_fleet_repos(tmp_path / "repos.yaml")
    del rows["public"]
    write()
    with pytest.raises(FleetRepoError, match=r"repos\.public\.github is unavailable"):
        public_repository_id()


def test_a_registry_change_moves_no_keeper_history(invented_registry, tmp_path, monkeypatch):
    """Defect class: a registry edit hides a repository's queue history, or hands it to another repository."""
    from lu_machinery.orchestration.merge_queue_keeper import default_keeper_paths

    written = tmp_path / "state/batch_state/merge_queue_keeper.json"
    written.parent.mkdir(parents=True)
    written.write_text("history of the previous keeper", encoding="utf-8")
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path / "state"))
    rows, write = invented_registry
    del rows["public"]["default"]
    rows["machinery"]["default"] = True
    write()
    for owner in (fleet_repos.learn_ukrainian_slug(), "invented-org/site"):
        assert default_keeper_paths(tmp_path, owner)[0].read_text(encoding="utf-8") == "history of the previous keeper"
    new_default = default_keeper_paths(tmp_path, fleet_repos.registered_repo().github)
    assert not set(new_default) & set(default_keeper_paths(tmp_path))


def test_orient_reads_only_the_installed_public_repository(invented_registry, monkeypatch):
    """Defect class: the Orient sections follow a profile instead of the installed public repository."""
    from lu_machinery.api import main

    read: list[str] = []
    for name in ("list_open_issues", "list_open_prs"):
        monkeypatch.setattr(main.github_rest, name, lambda repo, **_kw: read.append(repo) or [])
    main._collect_issues_orient_data()
    main._collect_idle_prs_orient_data()
    assert read == [fleet_repos.learn_ukrainian_slug()] * 2


@pytest.mark.parametrize("trackers", [[7], {"epic": 0}, {"epic": True}, {"epic": "7"}, {" ": 7}])
def test_invalid_trackers_are_refused_by_the_loader_and_the_schema(tmp_path, trackers):
    """Defect class: a malformed issue number passes validation and is read as another issue."""
    from lu_machinery.config_layer import ConfigOverrideError, validate_config

    data = {"version": 1, "repos": {"one": {
        "github": "invented-org/one", "local_name": "one", "role": "public-labs", "default": True, "trackers": trackers}}}
    path = tmp_path / "fleet_repos.yaml"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(FleetRepoError, match="trackers must map names to positive issue numbers"):
        load_fleet_repos(path)
    with pytest.raises(ConfigOverrideError, match="trackers"):
        validate_config("fleet_repos.yaml", data, path)


def test_the_packaged_hramatka_tracker_is_an_epic_of_its_stream():
    """Defect class: the tracker and the stream registry name different epics, so the scope gate misroutes."""
    config = fleet_repos._PACKAGED_CONFIG_PATH.parent
    epics = yaml.safe_load((config / "issue_streams.yaml").read_text(encoding="utf-8"))["streams"]["hramatka"]["epics"]
    assert load_fleet_repos(config / "fleet_repos.yaml")["public"].tracker("hramatka_epic") in epics


def _init_checkout(path: Path, origin: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True, timeout=30)
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", origin],
        check=True, capture_output=True, timeout=30,
    )
    return path


def test_fleet_repo_for_checkout_allows_mount_above_and_refuses_mount_at_or_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Defect class: a mount above the checkout (e.g. /home on XFS) breaks checkout identification,
    or relaxing the mount check admits a mount AT/inside the checkout or a superproject above the mount."""
    from lu_machinery.orchestration import execution_safe_git

    shm = Path("/dev/shm")
    if not shm.is_dir() or os.stat(shm).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("/dev/shm is not a distinct mount")

    # 1. Real mount above the checkout (/dev/shm) without elevated privileges.
    with tempfile.TemporaryDirectory(prefix="fleet-repo-shm-", dir=shm) as shm_dir:
        checkout = _init_checkout(Path(shm_dir) / "machinery", "https://github.com/agentic-machinery/machinery.git")
        found = fleet_repos.fleet_repo_for_checkout(checkout)
        assert found is not None and found.key == "machinery"

        resolved = checkout.resolve()
        real_table = fleet_repos._read_mount_table()
        assert real_table is not None

        # Mount AT the checkout is still refused.
        with monkeypatch.context() as mp:
            mp.setattr(fleet_repos, "_read_mount_table", lambda: {**real_table, 999991: str(resolved)})
            assert fleet_repos.fleet_repo_for_checkout(checkout) is None

        # Mount INSIDE the checkout (.git or subdir) is still refused.
        for inner in (resolved / ".git", resolved / "curriculum"):
            with monkeypatch.context() as mp:
                mp.setattr(fleet_repos, "_read_mount_table", lambda _p=str(inner): {**real_table, 999992: _p})
                assert fleet_repos.fleet_repo_for_checkout(checkout) is None

        # Sibling path sharing the checkout's name prefix is NOT falsely refused.
        with monkeypatch.context() as mp:
            mp.setattr(fleet_repos, "_read_mount_table", lambda: {**real_table, 999993: f"{resolved}-sibling"})
            sibling_ok = fleet_repos.fleet_repo_for_checkout(checkout)
            assert sibling_ok is not None and sibling_ok.key == "machinery"

        # Same-filesystem bind mount AT checkout (mnt_id mismatch with parent) is still refused.
        checkout_st = os.lstat(resolved)
        real_fd_mount_id = fleet_repos._read_fd_mount_id

        def fake_bind_at_checkout(fd: int) -> int | None:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) == (checkout_st.st_dev, checkout_st.st_ino):
                return 999994
            return real_fd_mount_id(fd)

        with monkeypatch.context() as mp:
            mp.setattr(fleet_repos, "_read_fd_mount_id", fake_bind_at_checkout)
            assert fleet_repos.fleet_repo_for_checkout(checkout) is None

    # 2. Enclosing Git superproject ABOVE a mount point is still refused.
    superproject = _init_checkout(
        tmp_path / "learn-ukrainian", "https://github.com/learn-ukrainian/learn-ukrainian.github.io.git"
    )
    mounted_dir = superproject / "mounted"
    nested = _init_checkout(mounted_dir / "machinery", "https://github.com/agentic-machinery/machinery.git")
    resolved_super = superproject.resolve()
    resolved_mounted = mounted_dir.resolve()
    real_run_git = execution_safe_git.run_git
    real_table = fleet_repos._read_mount_table()
    assert real_table is not None

    def stop_at_superproject(args: list[str], *, cwd: Path, **kwargs: object):
        if Path(cwd).resolve() == resolved_mounted and "--show-toplevel" in args:
            return subprocess.CompletedProcess(
                args,
                128,
                b"",
                f"fatal: not a git repository (or any parent up to mount point {resolved_super})\n"
                "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n".encode(),
            )
        return real_run_git(args, cwd=cwd, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(fleet_repos, "_read_mount_table", lambda: {**real_table, 999995: str(resolved_mounted)})
        mp.setattr(fleet_repos, "_read_fd_mount_id", lambda _fd: 999995)
        mp.setattr(execution_safe_git, "run_git", stop_at_superproject)
        assert fleet_repos.fleet_repo_for_checkout(nested) is None

    # 3. Mount above (simulated /home on XFS over / on ext4) succeeds when no repo encloses it,
    #    while a mount-stop naming a non-mount ancestor is refused.
    from lu_machinery.common import task_scratch

    home_mount = tmp_path / "fake-home"
    clone = _init_checkout(home_mount / "ops" / "machinery", "https://github.com/agentic-machinery/machinery.git")
    resolved_home = home_mount.resolve()
    resolved_home_parent = resolved_home.parent
    resolved_clone_parent = clone.resolve().parent
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    tmp_fd = os.open(tmp_path.resolve(), flags)
    try:
        tmp_mid = fleet_repos._read_fd_mount_id(tmp_fd)
    finally:
        os.close(tmp_fd)
    assert tmp_mid is not None
    fake_home_mi = tmp_path / "mountinfo-home"
    fake_home_mi.write_bytes(
        task_scratch._MOUNTINFO_PATH.read_bytes()
        + f"999996 {tmp_mid} 259:1 / {resolved_home} rw - xfs /dev/nvme1n1 rw\n".encode()
    )

    def stop_at(target: Path):
        def _runner(args: list[str], *, cwd: Path, **kwargs: object):
            if Path(cwd).resolve() == resolved_clone_parent and "--show-toplevel" in args:
                return subprocess.CompletedProcess(
                    args,
                    128,
                    b"",
                    f"fatal: not a git repository (or any parent up to mount point {target})\n"
                    "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n".encode(),
                )
            return real_run_git(args, cwd=cwd, **kwargs)
        return _runner

    real_fd_mount_id_home = fleet_repos._read_fd_mount_id

    def fake_home_mount_id(fd: int) -> int | None:
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if target == resolved_home or target.is_relative_to(resolved_home):
            return 999996
        return real_fd_mount_id_home(fd)

    with monkeypatch.context() as mp:
        mp.setattr(task_scratch, "_MOUNTINFO_PATH", fake_home_mi)
        mp.setattr(fleet_repos, "_read_fd_mount_id", fake_home_mount_id)
        mp.setattr(execution_safe_git, "run_git", stop_at(resolved_home_parent))
        found_home = fleet_repos.fleet_repo_for_checkout(clone)
        assert found_home is not None and found_home.key == "machinery"

        # Stop naming an ancestor whose child is NOT in the mount table must fail closed.
        mp.setattr(execution_safe_git, "run_git", stop_at(resolved_home))
        assert fleet_repos.fleet_repo_for_checkout(clone) is None


def test_fleet_repo_for_checkout_verifies_bind_mount_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: a bind-mounted folder from inside a Learn Ukrainian checkout hides its enclosing
    repository from visible-path discovery, or checking mountinfo ``root`` rejects plain bind mounts
    from an XFS ``/home`` partition."""
    from lu_machinery.common import task_scratch
    from lu_machinery.orchestration import execution_safe_git

    real_mi = task_scratch._MOUNTINFO_PATH.read_bytes()
    real_fd_mount_id = fleet_repos._read_fd_mount_id
    real_lstat = os.lstat
    real_run_git = execution_safe_git.run_git

    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    tmp_fd = os.open(tmp_path.resolve(), flags)
    try:
        base_mid = real_fd_mount_id(tmp_fd)
    finally:
        os.close(tmp_fd)
    assert base_mid is not None

    # Layout: xfs_home is the root (root=/) of an XFS partition (259:1); plain folders inside it
    # are bind-mounted at var_tmp and runs_mp, while a folder inside learn-ukrainian is bind-mounted
    # at escaped_mp (outside any visible enclosing Git repo).
    xfs_home = (tmp_path / "home").resolve()
    plain_runs_src = xfs_home / "hands-runs"
    plain_tmp_src = xfs_home / "var-tmp"
    plain_runs_src.mkdir(parents=True)
    plain_tmp_src.mkdir(parents=True)
    lu_repo = _init_checkout(
        xfs_home / "ops" / "learn-ukrainian", "https://github.com/learn-ukrainian/learn-ukrainian.github.io.git"
    )
    lu_sub_src = lu_repo / "sub"
    lu_sub_src.mkdir()

    runs_mp = (tmp_path / "var" / "lib" / "machinery" / "hands" / "runs").resolve()
    var_tmp_mp = (tmp_path / "var" / "tmp").resolve()
    escaped_mp = (tmp_path / "mnt" / "escaped").resolve()
    orphan_mp = (tmp_path / "mnt" / "orphan").resolve()

    runs_clone = _init_checkout(runs_mp / "run1" / "machinery", "https://github.com/agentic-machinery/machinery.git")
    tmp_clone = _init_checkout(var_tmp_mp / "work" / "machinery", "https://github.com/agentic-machinery/machinery.git")
    escaped_clone = _init_checkout(escaped_mp / "machinery", "https://github.com/agentic-machinery/machinery.git")
    orphan_clone = _init_checkout(orphan_mp / "machinery", "https://github.com/agentic-machinery/machinery.git")

    home_mid, runs_mid, tmp_mid, escaped_mid, orphan_mid = 999100, 999101, 999102, 999103, 999104
    fake_mi = tmp_path / "mountinfo-bind"
    fake_mi.write_bytes(
        real_mi
        + f"{home_mid} {base_mid} 259:1 / {xfs_home} rw - xfs /dev/nvme1n1 rw\n".encode()
        + f"{runs_mid} {base_mid} 259:1 /hands-runs {runs_mp} rw - xfs /dev/nvme1n1 rw\n".encode()
        + f"{tmp_mid} {base_mid} 259:1 /var-tmp {var_tmp_mp} rw - xfs /dev/nvme1n1 rw\n".encode()
        + f"{escaped_mid} {base_mid} 259:1 /ops/learn-ukrainian/sub {escaped_mp} rw - xfs /dev/nvme1n1 rw\n".encode()
        + f"{orphan_mid} {base_mid} 259:9 /ops/learn-ukrainian/sub {orphan_mp} rw - xfs /dev/nvme2n1 rw\n".encode()
    )

    mount_map = (
        (runs_mp, runs_mid),
        (var_tmp_mp, tmp_mid),
        (escaped_mp, escaped_mid),
        (orphan_mp, orphan_mid),
        (xfs_home, home_mid),
    )
    bind_aliases = {
        runs_mp: plain_runs_src,
        var_tmp_mp: plain_tmp_src,
        escaped_mp: lu_sub_src,
    }

    def fake_fd_mount_id(fd: int) -> int | None:
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        for mp, mid in mount_map:
            if target == mp or target.is_relative_to(mp):
                return mid
        return real_fd_mount_id(fd)

    def fake_lstat(path, *args, **kwargs):
        resolved_p = Path(path)
        if resolved_p in bind_aliases:
            return real_lstat(bind_aliases[resolved_p], *args, **kwargs)
        return real_lstat(path, *args, **kwargs)

    stop_targets = {
        runs_mp: runs_mp.parent,
        var_tmp_mp: var_tmp_mp.parent,
        escaped_mp: escaped_mp.parent,
        orphan_mp: orphan_mp.parent,
        xfs_home: xfs_home.parent,
    }

    def fake_run_git(args: list[str], *, cwd: Path, **kwargs: object):
        if "--show-toplevel" in args:
            resolved_cwd = Path(cwd).resolve()
            # Only simulate XFS->ext4 boundary stops when cwd has no enclosing repo inside that mount.
            for mp, parent in stop_targets.items():
                if resolved_cwd == mp or resolved_cwd.is_relative_to(mp):
                    result = real_run_git(args, cwd=cwd, **kwargs)
                    if result.returncode == 0:
                        return result
                    return subprocess.CompletedProcess(
                        args,
                        128,
                        b"",
                        f"fatal: not a git repository (or any parent up to mount point {parent})\n"
                        "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n".encode(),
                    )
        return real_run_git(args, cwd=cwd, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(task_scratch, "_MOUNTINFO_PATH", fake_mi)
        mp.setattr(fleet_repos, "_read_fd_mount_id", fake_fd_mount_id)
        mp.setattr(os, "lstat", fake_lstat)
        mp.setattr(execution_safe_git, "run_git", fake_run_git)

        # Our own two-disk layout: bind mounts of plain folders inside /home succeed.
        found_runs = fleet_repos.fleet_repo_for_checkout(runs_clone)
        assert found_runs is not None and found_runs.key == "machinery"
        found_tmp = fleet_repos.fleet_repo_for_checkout(tmp_clone)
        assert found_tmp is not None and found_tmp.key == "machinery"

        # Bind mount of a folder inside Learn Ukrainian is refused even though the visible path has no repo.
        assert fleet_repos.fleet_repo_for_checkout(escaped_clone) is None

        # Bind mount whose filesystem root (/) is not mounted anywhere fails closed.
        assert fleet_repos.fleet_repo_for_checkout(orphan_clone) is None

        # Bind source that no longer matches the mount point's inode (e.g. overmounted/replaced) fails closed.
        mp.setattr(os, "lstat", real_lstat)
        assert fleet_repos.fleet_repo_for_checkout(runs_clone) is None
