"""Bounded snapshots taken by the supervisor on the machine that runs the provider."""

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path

from lu_machinery import secret_redactor
from lu_machinery.common import json_depth, repo_root
from lu_machinery.dispatcher import git

_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
LIMIT = 4096


def safe_name(name: str) -> str:
    return secret_redactor.redact_text(re.sub(r"(?:github_pat_|gh[pousr]_|sk-(?:ant-|proj-)?|AIza|AKIA|ASIA|xox[abprs]-|crsr_|key_[0-9A-Fa-f]{16})[A-Za-z0-9_-]{8,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", secret_redactor.REDACTION, re.sub(r"[\r\n\t]+", " ", Path(name).name).encode("utf-8", "replace").decode())) or ""


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _stat(path: Path) -> str:
    try:
        s = path.lstat()
    except FileNotFoundError:
        return "absent"
    return digest([s.st_dev, s.st_ino, s.st_size, s.st_mode, s.st_mtime_ns, s.st_ctime_ns])


def resources() -> dict[str, Path]:
    """Stable settings and published data, never credentials, task stores or transient units."""
    home = Path.home()
    paths = {
        "agent.claude": Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "settings.json",
        "agent.codex": Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml",
        "agent.gemini": home / ".gemini" / "settings.json",
        "agent.mcp": home / ".gemini" / "config" / "mcp_config.json",
        "units.user": home / ".config/systemd/user",
        "units.system": Path("/etc/systemd/system"),
    }
    product = repo_root.configured_product_root()
    if product:
        from lu_machinery.storage.topology import STORE_FILES

        for store, (filename, env) in STORE_FILES.items():
            path = Path(os.environ.get(env) or product / "data" / filename)
            if path.is_absolute():
                paths["product." + store] = path
        paths["checkout.product"] = product
    primary = repo_root.configured_primary_root()
    if primary:
        paths["checkout.primary"] = primary
    return paths


def _git(tree: Path, deadline: float, *args: str) -> bytes:
    if not (tree / ".git").exists():
        raise ValueError("unavailable checkout")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    value: bytes = git.execution_safe_git(list(args), cwd=tree, stat_integrity=True, timeout=min(remaining, 2),
                                  capture_output=True, check=True).stdout
    return value


def _dirty(tree: Path, deadline: float, *, primary: bool = False, gaps: list[str] | None = None) -> dict[str, str]:
    raw = _git(tree, deadline, "status", "--porcelain", "--no-renames", "-z", "--ignore-submodules=none",
               "--untracked-files=no" if primary else "--untracked-files=all")
    names = [os.fsdecode(row[3:]).removesuffix("/") for row in raw.split(b"\0") if row]
    if len(names) > LIMIT:
        if gaps is None:
            raise ValueError("checkout inventory too large")
        gaps.append("checkout_inventory_incomplete")
    rows = {}
    for name in names[:LIMIT]:
        try:
            rows[name] = _stat(tree / name)
        except OSError:
            if gaps is None:
                raise
            gaps.append("checkout_inventory_incomplete")
            rows[name] = "unknown"
    return rows


def fingerprint(key: str, root: Path, deadline: float, entries: dict[str, object] | None = None) -> str:
    if key.startswith("product."):
        if key == "product.sources" and root.is_symlink():
            from lu_machinery.storage.topology import inspect_selector

            target = inspect_selector(root).generation
            if target is None:
                raise ValueError("unavailable selector")
            return digest([_stat(root), _stat(target)])
        return _stat(root)
    if key.startswith("checkout.") and not root.exists():
        return "absent"
    if not root.is_dir() or root.is_symlink():
        return _stat(root)
    rows: dict[str, tuple[int, ...]] = {}
    for folder, dirs, files, fd in os.fwalk(root, follow_symlinks=False, onerror=_raise):
        for name in dirs + files:
            if len(rows) >= LIMIT or time.monotonic() >= deadline:
                raise TimeoutError
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(s.st_mode):
                rows[str(Path(folder) / name)] = (row := (s.st_dev, s.st_ino, s.st_size, s.st_mode, s.st_mtime_ns, s.st_ctime_ns))
                if entries is not None:
                    entries[digest(str(Path(folder, name).relative_to(root)))[:16]] = [safe_name(name), *row]
    return digest(rows)


def _raise(error: OSError) -> None:
    raise error


def _fast_forwarded(root: Path, old: list[str], new: list[str], deadline: float) -> bool:
    """A clean checkout only caught up with origin/main: still on main, descendant commit, already on origin/main."""
    if not old[1:] == new[1:] == ["refs/heads/main"]:
        return False
    try:
        for older, newer in ((old[0], new[0]), (new[0], "refs/remotes/origin/main")):
            _git(root, deadline, "merge-base", "--is-ancestor", older, newer)
    except _ERRORS:
        return False
    return True


def protected_paths() -> dict[str, Path]:
    try:
        return resources()
    except _ERRORS:
        return {}


def snapshot(tree: Path, paths: dict[str, Path] | None = None) -> dict:
    deadline = time.monotonic() + 5
    gaps: list[str] = []
    state: dict = {"protected": {}, "protected_entries": {}, "clean_checkouts": {}, "dirty": {}, "gaps": gaps, "at": int(time.time())}
    try:
        state["head"] = _git(tree, deadline, "rev-parse", "HEAD").decode().strip()
        state["dirty"] = _dirty(tree, deadline, gaps=gaps)
    except _ERRORS:
        gaps.append("checkout_status")
    if paths is None:
        paths = protected_paths()
    if not paths:
        gaps.append("protected_resources")
    if not any(k.startswith("product.") for k in paths):
        gaps.append("product_unavailable")
    for key, path in paths.items():
        try:
            if key.startswith("checkout.") and path.exists():
                # Commit, then branch ("HEAD" when detached).
                position = _git(path, deadline, "rev-parse", "HEAD", "--symbolic-full-name", "HEAD").decode().split()
                dirty = _dirty(path, deadline, primary=True)
                state["protected"][key], state["protected_entries"][key] = digest([position, dirty]), {digest(n)[:16]: [safe_name(n), v] for n, v in dirty.items()}
                if not dirty:
                    state["clean_checkouts"][key] = position
            else:
                state["protected"][key] = fingerprint(key, path, deadline, state["protected_entries"].setdefault(key, {}))
        except _ERRORS:
            gaps.append(key.replace(".", "_"))
    return state


def observe(tree: Path, before: dict, start: str | None = None, *, committed: list[str] | None = None) -> dict:
    paths = protected_paths()
    after = snapshot(tree, paths)
    gaps = set(before.get("gaps", [])) | set(after["gaps"])
    files = {path for path, value in after["dirty"].items() if before.get("dirty", {}).get(path) != value}
    if "checkout_status" not in after["gaps"]:
        files.update(before.get("dirty", {}).keys() - after["dirty"].keys())
    dirty = sorted(files)
    base = start or before.get("head")
    head = after.get("head")
    if not base or not head:
        gaps.add("checkout_base")
    elif committed is not None:
        files.update(committed)
    elif head != base:
        deadline = time.monotonic() + 5
        try:
            names = _git(tree, deadline, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z",
                         base, head, "--").split(b"\0")
            files.update(os.fsdecode(name) for name in names if name)
        except _ERRORS:
            gaps.add("checkout_diff")
    old, new = before.get("protected", {}), after["protected"]
    deadline = time.monotonic() + 5
    clean = before.get("clean_checkouts", {})
    forwarded = sorted(key for key, position in after["clean_checkouts"].items()
                       if clean.get(key, position) != position and _fast_forwarded(paths[key], clean[key], position, deadline))
    drift: dict[str, dict[str, object]] = {}
    for k in sorted(k for k in old.keys() & new.keys() if old[k] and new[k] and old[k] != new[k] and k not in forwarded):
        b_ent, a_ent = before.get("protected_entries", {}).get(k), after["protected_entries"].get(k)
        changed = [n for n in b_ent.keys() | a_ent.keys() if b_ent.get(n) != a_ent.get(n)] if (isinstance(b_ent, dict) and isinstance(a_ent, dict) and (b_ent or a_ent)) else []
        drift[k] = {"span": [min(m), max(m)] if (m := [v[5] // 10**9 for n in changed if isinstance(v := a_ent.get(n), list) and len(v) >= 6 and type(v[5]) is int]) else [before.get("at"), after.get("at")], **({"files": (dn := sorted(str((a_ent.get(n) or b_ent.get(n))[0]) for n in changed))[:10], "total": len(dn)} if changed else {"files": [safe_name(paths[k].name)], "total": 1} if k in paths and not k.startswith("checkout.") else {})}
    return {"head": head, "files": sorted(files), "dirty": dirty, "fingerprints": {k: [old.get(k), new.get(k)] for k in old.keys() | new.keys()},
            "fast_forwarded": forwarded, "drift": drift, "gaps": sorted(gaps)}


def bound_peer(capture: dict, limit: int) -> None:
    """Preserve independent evidence when a checkout inventory exceeds the seal budget."""
    if len(json.dumps(capture)) <= limit:
        return
    capture["gaps"].append("peer_capture_too_large")
    for field in ("files", "dirty", "outside"):
        while capture.get(field) and len(json.dumps(capture)) > limit:
            capture[field] = capture[field][:len(capture[field]) // 2]


def outside_id(path: str) -> str:
    return "outside:" + hashlib.sha256(os.fsencode(path)).hexdigest()[:24]


def tool_writes(agent: str, stream: str, tree: Path) -> set[str]:
    """Only completed edits, never shell arguments, proposals or failed calls."""
    pending = {}
    writes = set()

    def add(path: object) -> None:
        if isinstance(path, str) and path and "\x00" not in path:
            target = Path(os.path.abspath(tree / path))
            if not target.is_relative_to(tree):
                writes.add(outside_id(str(target)))

    for line in stream.splitlines():
        try:
            event = json_depth.loads(line, max_depth=512)
            if not isinstance(event, dict):
                continue
            if agent == "codex" and event.get("type") == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "file_change" and item.get("status") == "completed":
                    for change in item["changes"]:
                        add(change["path"])
            elif agent == "claude":
                for part in event["message"]["content"]:
                    if part.get("type") == "tool_use" and part.get("name") in {"Edit", "Write", "MultiEdit"}:
                        pending[part["id"]] = part["input"]["file_path"]
                    elif part.get("type") == "tool_result" and not part.get("is_error"):
                        add(pending.pop(part["tool_use_id"], None))
        except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
            continue
    return writes


def record_tools(record: dict, stream: str, tree: Path) -> None:
    seen = set(record.get("audit_tool_writes", []))
    record["audit_tool_writes"] = sorted(seen | tool_writes(record.get("agent", ""), stream, tree))
