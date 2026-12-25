"""Programmatically derived full-stack inventory and intake feed coverage guard."""

from __future__ import annotations

import re
import subprocess
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path, machinery_root
from lu_machinery.config_layer.loader import read_runtime_yaml
from lu_machinery.intake.cli_watch import watch_from_pin
from lu_machinery.intake.http_safe import resolve_safe_executable, run_checked_command
from lu_machinery.intake.models import COVERAGE_SCHEMA_VERSION, ComponentRecord

_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PIN_VERSION_RE = re.compile(r"^([A-Z0-9_]+)_VERSION=(.+)$")
_USES_ACTION_RE = re.compile(r"uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)@([^\s#]+)")

# Known quality-gate, linter, typechecker, test runner, and security/supply-chain scanners
# extracted programmatically when referenced in workflows or pre-commit configs.
KNOWN_WORKFLOW_TOOLS: dict[str, tuple[str, str]] = {
    "ruff": ("linter", "osv:pypi"),
    "ruff-check": ("linter", "osv:pypi"),
    "ruff-ratchet": ("linter", "osv:pypi"),
    "lint-test-dates": ("linter", "internal:local-hook"),
    "lint-test-waits": ("linter", "internal:local-hook"),
    "json-readers": ("linter", "internal:local-hook"),
    "state-path-literals": ("linter", "internal:local-hook"),
    "mypy": ("typechecker", "osv:pypi"),
    "pyright": ("typechecker", "osv:npm"),
    "pytest": ("test-runner", "osv:pypi"),
    "vitest": ("test-runner", "osv:npm"),
    "playwright": ("test-runner", "osv:npm"),
    "axe": ("test-runner", "osv:npm"),
    "eslint": ("linter", "osv:npm"),
    "prettier": ("linter", "osv:npm"),
    "markdownlint": ("linter", "osv:npm"),
    "shellcheck": ("linter", "github-releases:koalaman/shellcheck"),
    "actionlint": ("linter", "github-releases:rhysd/actionlint"),
    "zizmor": ("scanner", "github-releases:zizmorcore/zizmor"),
    "pre-commit": ("linter", "osv:pypi"),
    "semgrep": ("scanner", "osv:pypi"),
    "codeql": ("scanner", "github-releases:github/codeql-action"),
    "bandit": ("scanner", "osv:pypi"),
    "pip-audit": ("scanner", "osv:pypi"),
    "trivy": ("scanner", "github-releases:aquasecurity/trivy"),
    "gitleaks": ("scanner", "github-releases:gitleaks/gitleaks"),
    "trufflehog": ("scanner", "github-releases:trufflesecurity/trufflehog"),
    "scorecard": ("scanner", "github-releases:ossf/scorecard"),
    "dependabot": ("supply-chain", "secnews:github-ci"),
    "renovate": ("supply-chain", "secnews:github-ci"),
    "shfmt": ("linter", "github-releases:mvdan/sh"),
    "bubblewrap": ("os-package", "ubuntu-usn"),
    "uv": ("runtime", "github-releases:astral-sh/uv"),
}

# Legacy pin files and workflow tools have no release_watch declaration.
# A watch declared on the pin takes precedence, including invalid watches.
STACK_PIN_FEEDS: dict[str, str] = {
    "claude-code": "cli-watch:claude",
    "codex": "cli-watch:codex",
    "agy": "cli-watch:agy",
    "t3code": "cli-watch:t3code",
    "codexbar": "cli-health:github:steipete/CodexBar",
    "grok": "cli-health:grok",
    "cursor-agent": "cli-health:cursor-agent",
    "opencode": "cli-health:npm:opencode-ai",
    "gh": "github-releases:cli/cli",
    "uv": "github-releases:astral-sh/uv",
    "python": "ubuntu-usn+secnews:python",
    "node": "secnews:npm-node",
    "sqlite": "ubuntu-usn+secnews:databases",
    "postgresql": "ubuntu-usn+secnews:databases",
    "prometheus": "kubedojo:prometheus+ubuntu-usn",
    "grafana": "secnews:linux-os+ubuntu-usn",
    "alertmanager": "github-releases:prometheus/alertmanager",
    "exporters": "github-releases:prometheus/node_exporter",
    "mcp-servers": "secnews:ai-agents",
    "pinned-model-ids": "secnews:ai-agents",
    "ci-literals": "secnews:github-ci",
    "browser-and-test-runtimes": "secnews:browsers+osv:pypi",
    "deployment-tooling": "secnews:cloudflare+github-ci",
    "backup-restore": "ubuntu-usn+github-releases:restic/restic",
}

# Pin-file variable prefixes -> (canonical component name, feed)
PINS_TXT_PREFIX_MAP: dict[str, tuple[str, str]] = {
    "SHFMT_GO": ("go", "secnews:linux-os"),
    "TRUFFLEHOG": ("trufflehog", "github-releases:trufflesecurity/trufflehog"),
    "SEMGREP": ("semgrep", "osv:pypi"),
    "NODE": ("node", "secnews:npm-node"),
    "NPM": ("npm", "secnews:npm-node"),
    "UV": ("uv", "github-releases:astral-sh/uv"),
    "RUFF": ("ruff", "osv:pypi"),
    "MYPY": ("mypy", "osv:pypi"),
    "ZIZMOR": ("zizmor", "github-releases:zizmorcore/zizmor"),
    "TRIVY": ("trivy", "github-releases:aquasecurity/trivy"),
    "ACTIONLINT": ("actionlint", "github-releases:rhysd/actionlint"),
    "SHELLCHECK": ("shellcheck", "github-releases:koalaman/shellcheck"),
    "PIP_AUDIT": ("pip-audit", "osv:pypi"),
}

# Known Ansible / IaC role name prefixes mapped to intake feeds.
IAC_ROLE_FEEDS: dict[str, str] = {
    "prometheus": "kubedojo:prometheus+ubuntu-usn",
    "grafana": "secnews:linux-os+ubuntu-usn",
    "alertmanager": "github-releases:prometheus/alertmanager",
    "postgres": "ubuntu-usn+secnews:databases",
    "postgresql": "ubuntu-usn+secnews:databases",
    "replication": "ubuntu-usn+secnews:databases",
    "runner": "secnews:github-ci",
    "github_runner": "secnews:github-ci",
    "patching": "ubuntu-usn",
    "unattended_upgrades": "ubuntu-usn",
    "hardening": "drift:iac-hardening+ubuntu-usn",
    "fail2ban": "drift:iac-hardening+ubuntu-usn",
    "ufw": "drift:iac-hardening+ubuntu-usn",
    "auditd": "drift:iac-hardening+ubuntu-usn",
    "openssh": "drift:iac-hardening+ubuntu-usn",
    "ssh": "drift:iac-hardening+ubuntu-usn",
    "systemd": "drift:iac-hardening+ubuntu-usn",
    "workspace": "drift:iac-hardening",
    "agent_clis": "cli-watch",
    "clis": "cli-watch",
    "observability": "kubedojo:prometheus+ubuntu-usn",
    "backup": "ubuntu-usn+github-releases:restic/restic",
    "docker": "secnews:docker-containers+ubuntu-usn",
    "nginx": "ubuntu-usn",
    "caddy": "ubuntu-usn",
}


def resolve_feed(component: str, *, ecosystem: str) -> str:
    """Resolve the mapped intake feed for a component/ecosystem, or '' when unmapped."""
    eco = ecosystem.strip().lower()
    comp = component.strip().lower()
    if not comp:
        return ""
    if eco == "pypi":
        return "osv:pypi"
    if eco == "npm":
        return "osv:npm"
    if eco == "os-package":
        return "ubuntu-usn"
    if eco == "github-action":
        if comp.startswith("./"):
            return "internal:local-action"
        if "/" in comp:
            return f"github-releases:{comp}"
        return ""
    if eco == "stack-pin":
        return STACK_PIN_FEEDS.get(comp, "")
    if eco in {"workflow-tool", "pre-commit-hook", "linter", "typechecker", "test-runner", "scanner", "supply-chain", "runtime"}:
        if comp in KNOWN_WORKFLOW_TOOLS:
            return KNOWN_WORKFLOW_TOOLS[comp][1]
        if comp in STACK_PIN_FEEDS:
            return STACK_PIN_FEEDS[comp]
        return ""
    if eco == "pre-commit-repo":
        parsed = urlsplit(comp)
        host = (parsed.hostname or "").lower()
        if parsed.scheme in {"http", "https"} and host in {"github.com", "www.github.com"}:
            slug = parsed.path.strip("/")
            if slug.endswith(".git"):
                slug = slug[:-4]
            parts = [part for part in slug.split("/") if part]
            if len(parts) == 2:
                return f"github-releases:{parts[0]}/{parts[1]}"
        return ""
    if eco == "ansible-role":
        if comp in IAC_ROLE_FEEDS:
            return IAC_ROLE_FEEDS[comp]
        for key, feed in IAC_ROLE_FEEDS.items():
            if key in comp:
                return feed
        return ""
    return ""


def _record(component: str, source_file: str, version: str, ecosystem: str, *, feed_override: str | None = None) -> ComponentRecord:
    feed = feed_override if feed_override is not None else resolve_feed(component, ecosystem=ecosystem)
    return ComponentRecord(
        component=component,
        source_file=source_file,
        version=version or "unknown",
        ecosystem=ecosystem,
        feed=feed,
        mapped=bool(feed),
    )


def extract_stack_pins(
    repo_root: Path,
    *,
    repo_label: str = "",
    allow_packaged_fallback: bool = False,
) -> list[ComponentRecord]:
    """Extract all components declared in lu_machinery/config/stack_pins.yaml."""
    pins_path = repo_root.resolve() / "lu_machinery" / "config" / "stack_pins.yaml"
    if not pins_path.is_file() and allow_packaged_fallback:
        packaged = machinery_path("config/stack_pins.yaml")
        if packaged.is_file():
            pins_path = packaged
    if not pins_path.is_file():
        return []
    rel = f"{repo_label}lu_machinery/config/stack_pins.yaml"
    data = read_runtime_yaml(pins_path)
    if not isinstance(data, Mapping) or not isinstance(data.get("pins"), list):
        return []
    out: list[ComponentRecord] = []
    for entry in data["pins"]:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        pinned = str(entry.get("pinned") or "unknown").strip()
        try:
            watch = watch_from_pin(entry)
            feed = f"cli-watch:{watch.cli}" if watch else None
        except ValueError:
            feed = ""
        out.append(_record(name, rel, pinned, "stack-pin", feed_override=feed))
    return out


def _extract_pep508_name(spec: str) -> tuple[str, str]:
    match = _PEP508_NAME_RE.match(spec)
    if not match:
        return "", ""
    name = match.group(1)
    rest = spec[match.end() :].strip()
    return name, rest or "unpinned"


def extract_pyproject(repo_root: Path, *, repo_label: str = "") -> list[ComponentRecord]:
    """Extract Python dependencies, optional-dependencies, dependency-groups, and build tools."""
    path = repo_root / "pyproject.toml"
    if not path.is_file():
        return []
    rel = f"{repo_label}pyproject.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    out: list[ComponentRecord] = []

    project = data.get("project")
    if isinstance(project, Mapping):
        req_py = project.get("requires-python")
        if isinstance(req_py, str) and req_py.strip():
            out.append(_record("python", rel, req_py.strip(), "stack-pin"))
        for dep in project.get("dependencies") or ():
            if isinstance(dep, str):
                name, ver = _extract_pep508_name(dep)
                if name:
                    out.append(_record(name, rel, ver, "pypi"))
        opt = project.get("optional-dependencies")
        if isinstance(opt, Mapping):
            for group_deps in opt.values():
                for dep in group_deps or ():
                    if isinstance(dep, str):
                        name, ver = _extract_pep508_name(dep)
                        if name:
                            out.append(_record(name, rel, ver, "pypi"))

    groups = data.get("dependency-groups")
    if isinstance(groups, Mapping):
        for group_deps in groups.values():
            for dep in group_deps or ():
                if isinstance(dep, str):
                    name, ver = _extract_pep508_name(dep)
                    if name:
                        out.append(_record(name, rel, ver, "pypi"))

    build_sys = data.get("build-system")
    if isinstance(build_sys, Mapping):
        for dep in build_sys.get("requires") or ():
            if isinstance(dep, str):
                name, ver = _extract_pep508_name(dep)
                if name:
                    out.append(_record(name, rel, ver, "pypi"))

    tool_uv = (data.get("tool") or {}).get("uv") if isinstance(data.get("tool"), Mapping) else None
    if isinstance(tool_uv, Mapping):
        uv_ver = tool_uv.get("required-version")
        if isinstance(uv_ver, str) and uv_ver.strip():
            out.append(_record("uv", rel, uv_ver.strip(), "stack-pin"))
    return out


def extract_uv_lock(repo_root: Path, *, repo_label: str = "") -> list[ComponentRecord]:
    """Extract locked PyPI packages from uv.lock."""
    path = repo_root / "uv.lock"
    if not path.is_file():
        return []
    rel = f"{repo_label}uv.lock"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    out: list[ComponentRecord] = []
    for pkg in data.get("package") or ():
        if isinstance(pkg, Mapping) and isinstance(pkg.get("name"), str) and isinstance(pkg.get("version"), str):
            out.append(_record(pkg["name"], rel, pkg["version"], "pypi"))
    return out


def extract_npm_manifests(repo_root: Path, *, repo_label: str = "") -> list[ComponentRecord]:
    """Extract npm packages from package.json and package-lock.json."""
    out: list[ComponentRecord] = []
    pkg_json = repo_root / "package.json"
    if pkg_json.is_file():
        rel = f"{repo_label}package.json"
        data = json_depth.loads(pkg_json.read_text(encoding="utf-8"), max_depth=24)
        if isinstance(data, Mapping):
            engines = data.get("engines")
            if isinstance(engines, Mapping) and isinstance(engines.get("node"), str):
                out.append(_record("node", rel, engines["node"], "stack-pin"))
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                deps = data.get(section)
                if isinstance(deps, Mapping):
                    for name, ver in deps.items():
                        if isinstance(name, str) and isinstance(ver, str):
                            out.append(_record(name, rel, ver, "npm"))

    lock_json = repo_root / "package-lock.json"
    if lock_json.is_file():
        rel = f"{repo_label}package-lock.json"
        data = json_depth.loads(lock_json.read_text(encoding="utf-8"), max_depth=32)
        if isinstance(data, Mapping) and isinstance(data.get("packages"), Mapping):
            for pkg_path, meta in data["packages"].items():
                if not pkg_path or not isinstance(meta, Mapping) or not isinstance(meta.get("version"), str):
                    continue
                name = (
                    meta["name"]
                    if isinstance(meta.get("name"), str) and meta["name"]
                    else str(pkg_path).rsplit("node_modules/", 1)[-1]
                    if "node_modules/" in str(pkg_path)
                    else ""
                )
                if name:
                    out.append(_record(name, rel, meta["version"], "npm"))
    return out


def extract_workflows_and_pins(repo_root: Path, *, repo_label: str = "") -> list[ComponentRecord]:
    """Extract pinned tools, GitHub Actions, and security/quality scanners from .github/workflows/*."""
    wf_dir = repo_root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    out: list[ComponentRecord] = []

    pins_txt = wf_dir / "pins.txt"
    if pins_txt.is_file():
        rel = f"{repo_label}.github/workflows/pins.txt"
        for line in pins_txt.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _PIN_VERSION_RE.match(stripped)
            if not match:
                continue
            prefix, version = match.group(1), match.group(2).strip()
            mapped = PINS_TXT_PREFIX_MAP.get(prefix)
            if mapped is not None:
                comp_name, feed = mapped
                out.append(_record(comp_name, rel, version, "workflow-tool", feed_override=feed))
            else:
                out.append(_record(prefix.lower(), rel, version, "workflow-tool"))

    for wf_path in sorted(wf_dir.iterdir()):
        if not wf_path.is_file() or wf_path.suffix.lower() not in {".yml", ".yaml"}:
            continue
        rel = f"{repo_label}.github/workflows/{wf_path.name}"
        text = wf_path.read_text(encoding="utf-8", errors="ignore")
        seen_actions: set[tuple[str, str]] = set()
        for match in _USES_ACTION_RE.finditer(text):
            action_ref = match.group(1).strip()
            version = match.group(2).strip()
            # Normalize sub-actions like github/codeql-action/init -> github/codeql-action
            parts = action_ref.split("/")
            canonical = "/".join(parts[:2]) if len(parts) >= 2 and not action_ref.startswith(".") else action_ref
            if (canonical, version) not in seen_actions:
                seen_actions.add((canonical, version))
                out.append(_record(canonical, rel, version, "github-action"))

        lower_text = text.lower()
        for tool_name, (eco, _feed) in KNOWN_WORKFLOW_TOOLS.items():
            if re.search(rf"(?<![a-z0-9_-]){re.escape(tool_name)}(?![a-z0-9_-])", lower_text):
                out.append(_record(tool_name, rel, "workflow-ref", eco))
    return out


def extract_pre_commit(repo_root: Path, *, repo_label: str = "") -> list[ComponentRecord]:
    """Extract hooks and repositories declared in .pre-commit-config.yaml when present."""
    path = repo_root / ".pre-commit-config.yaml"
    if not path.is_file():
        return []
    rel = f"{repo_label}.pre-commit-config.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping) or not isinstance(data.get("repos"), list):
        return []
    out: list[ComponentRecord] = []
    for repo_entry in data["repos"]:
        if not isinstance(repo_entry, Mapping):
            continue
        repo_url = str(repo_entry.get("repo") or "").strip()
        rev = str(repo_entry.get("rev") or "local").strip()
        if repo_url and repo_url != "local":
            out.append(_record(repo_url, rel, rev, "pre-commit-repo"))
        for hook in repo_entry.get("hooks") or ():
            if isinstance(hook, Mapping):
                hook_id = str(hook.get("id") or "").strip()
                if hook_id:
                    # Hooks from a mapped remote repo inherit that repo's feed if not in KNOWN_WORKFLOW_TOOLS.
                    direct_feed = resolve_feed(hook_id, ecosystem="pre-commit-hook")
                    repo_feed = resolve_feed(repo_url, ecosystem="pre-commit-repo") if repo_url != "local" else ""
                    out.append(
                        _record(
                            hook_id,
                            rel,
                            rev,
                            "pre-commit-hook",
                            feed_override=direct_feed or repo_feed,
                        )
                    )
    return out


def extract_iac_roles(infra_repo: Path, *, repo_label: str = "machinery-infra/") -> list[ComponentRecord]:
    """Extract Ansible role directories and hardening daemons from an IaC checkout."""
    roles_dir = infra_repo / "roles"
    if not roles_dir.is_dir():
        roles_dir = infra_repo / "ansible" / "roles"
    if not roles_dir.is_dir():
        return []
    out: list[ComponentRecord] = []
    for child in sorted(roles_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        rel = f"{repo_label}{child.relative_to(infra_repo).as_posix()}"
        out.append(_record(child.name, rel, "iac-role", "ansible-role"))
    return out


def extract_dpkg_inventory(*, dpkg_query_bin: str | None = None) -> list[ComponentRecord]:
    """Extract installed OS packages via dpkg-query on Linux."""
    binary = resolve_safe_executable(dpkg_query_bin if dpkg_query_bin is not None else "dpkg-query")
    if not binary:
        return []
    try:
        proc = run_checked_command(
            binary,
            ["-W", "-f=${source:Package}\t${Package}\t${source:Version}\t${Version}\n"],
            timeout=15.0,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    seen: set[tuple[str, str]] = set()
    out: list[ComponentRecord] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        name = (parts[0].strip() or parts[1].strip())
        ver = (parts[2].strip() or parts[3].strip())
        if name and ver and (name, ver) not in seen:
            seen.add((name, ver))
            out.append(_record(name, "dpkg-query", ver, "os-package"))
    return out


def _default_repo_root() -> Path:
    """Resolve the machinery repository checkout root containing pyproject.toml and .github/."""
    source_root = Path(__file__).resolve().parents[2]
    if (source_root / "pyproject.toml").is_file():
        return source_root
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "pyproject.toml").is_file() and (
            (candidate / "lu_machinery").is_dir() or (candidate / ".github" / "workflows").is_dir()
        ):
            return candidate
    return machinery_root().parent


def collect_stack_inventory(
    *,
    repo_root: Path | None = None,
    sibling_repos: Mapping[str, Path] | None = None,
    include_siblings: bool = False,
    include_dpkg: bool = False,
    dpkg_query_bin: str | None = None,
) -> list[ComponentRecord]:
    """Programmatically derive the full-stack watch list across manifests, workflows, IaC, and OS."""
    default_root = _default_repo_root()
    root = repo_root if repo_root is not None else default_root
    use_packaged_pins = (
        repo_root is None
        or root.resolve() == default_root.resolve()
        or ((root / "pyproject.toml").is_file() and (root / ".github" / "workflows").is_dir() and not (root / "lu_machinery").exists())
    )
    records: list[ComponentRecord] = []
    records.extend(extract_stack_pins(root, allow_packaged_fallback=use_packaged_pins))
    records.extend(extract_pyproject(root))
    records.extend(extract_uv_lock(root))
    records.extend(extract_npm_manifests(root))
    records.extend(extract_workflows_and_pins(root))
    records.extend(extract_pre_commit(root))

    resolved_siblings: dict[str, Path] = {}
    if sibling_repos is not None:
        resolved_siblings.update(sibling_repos)
    elif include_siblings:
        parent = root.parent
        for name in ("machinery-infra", "learn-ukrainian", "kube-dojo"):
            candidate = parent / name
            if candidate.is_dir():
                resolved_siblings[name] = candidate

    for sib_name, sib_path in sorted(resolved_siblings.items()):
        if not sib_path.is_dir():
            continue
        label = f"{sib_name}/"
        records.extend(extract_stack_pins(sib_path, repo_label=label))
        records.extend(extract_pyproject(sib_path, repo_label=label))
        records.extend(extract_uv_lock(sib_path, repo_label=label))
        records.extend(extract_npm_manifests(sib_path, repo_label=label))
        records.extend(extract_workflows_and_pins(sib_path, repo_label=label))
        records.extend(extract_pre_commit(sib_path, repo_label=label))
        records.extend(extract_iac_roles(sib_path, repo_label=label))

    if include_dpkg:
        records.extend(extract_dpkg_inventory(dpkg_query_bin=dpkg_query_bin))

    # Deduplicate by (component, source_file, version, ecosystem) preserving deterministic order.
    deduped: dict[tuple[str, str, str, str], ComponentRecord] = {}
    for rec in records:
        key = (rec.component, rec.source_file, rec.version, rec.ecosystem)
        if key not in deduped:
            deduped[key] = rec
    return sorted(deduped.values(), key=lambda r: (r.source_file, r.ecosystem, r.component, r.version))


def build_coverage_report(
    *,
    repo_root: Path | None = None,
    sibling_repos: Mapping[str, Path] | None = None,
    include_siblings: bool = False,
    include_dpkg: bool = False,
    dpkg_query_bin: str | None = None,
) -> dict[str, Any]:
    """Build the structured intake-coverage.v1 JSON report."""
    entries = collect_stack_inventory(
        repo_root=repo_root,
        sibling_repos=sibling_repos,
        include_siblings=include_siblings,
        include_dpkg=include_dpkg,
        dpkg_query_bin=dpkg_query_bin,
    )
    unmapped = [e for e in entries if not e.mapped]
    return {
        "schema": COVERAGE_SCHEMA_VERSION,
        "total": len(entries),
        "mapped": len(entries) - len(unmapped),
        "unmapped": len(unmapped),
        "unmapped_components": [e.to_dict() for e in unmapped],
        "entries": [e.to_dict() for e in entries],
    }
