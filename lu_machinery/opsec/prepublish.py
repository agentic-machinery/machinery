"""Prevent accidental disclosure by cooperative agents before public GitHub writes.

Defense in depth, not universal enforcement: absolute gh paths, aliases,
extensions and raw HTTP clients can bypass shell interception. Direct project
publishers must call scripts.publish.github.publish. The private matcher owns all matching logic,
and the private override module beside it owns override authorization and auditing; this module
owns destination admission, blocking policy and masked diagnostics.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import unicodedata
from collections.abc import Mapping
from functools import wraps
from itertools import pairwise
from pathlib import Path

# The directory holding the package, put on sys.path so a short ``opsec.prepublish`` import can
# still import ``lu_machinery``; an import bootstrap only, never a root for files or state.
ROOT = Path(__file__).resolve().parents[2]
# The machinery package directory, found from this file as ``repo_root.machinery_root`` finds it:
# minimal workflow checkouts omit ``common/``, so this module does not import repo_root at import.
_PACKAGE = Path(__file__).resolve().parents[1]
# Imported as part of the package, the package already resolves, and the directory must not go ahead
# of the stdlib (it is often the cwd).
if (__package__ or "").partition(".")[0] != _PACKAGE.name and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lu_machinery.common import json_depth

POLICY = Path(__file__).with_name("blocking.json")
# Dropped from every internal environment; only the private override authority may admit with it.
OVERRIDE = "LU_OPSEC_OVERRIDE"


class PublishBlocked(RuntimeError):
    """A safe diagnostic, with no source text or private exception detail.

    indices names the texts of a check_texts refusal that had a blocking finding.
    """

    indices: frozenset[int] = frozenset()


def publication_boundary(error_type):
    """Translate a safe policy refusal to a publisher's established typed failure."""

    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except PublishBlocked as exc:
                raise error_type(f"publish_blocked: {exc}") from None

        return wrapped

    return decorate


def publication_cli(*error_types):
    """Render publishing failures at CLI boundaries without a traceback."""

    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (PublishBlocked, *error_types) as exc:
                print(f"publish_blocked: {exc}", file=sys.stderr)
                return 2

        return wrapped

    return decorate


def internal_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy for internal lookups and transports, which claim nothing: no override."""
    return {key: value for key, value in (os.environ if source is None else source).items() if key != OVERRIDE}


def _git_primary(cwd: Path | None) -> Path | None:
    environment = internal_environment()
    if cwd is not None:
        # Git's inherited repository context belongs to the push, not a named checkout.
        environment = {key: value for key, value in environment.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    common_dir = Path(result.stdout.removesuffix("\n"))
    return common_dir.parent if result.returncode == 0 and common_dir.is_absolute() else None


def primary_root(cwd: Path | None = None) -> Path:
    """Resolve an explicit checkout, or use the current checkout then the configured primary."""
    try:
        primary = _git_primary(cwd)
        if primary is not None:
            return primary
        if cwd is None:
            # Imported here: minimal workflow checkouts omit common/.
            from lu_machinery.common.repo_root import configured_primary_root

            configured = configured_primary_root()
            if configured is not None:
                primary = _git_primary(configured)
                if primary is not None:
                    return primary
    except (ImportError, OSError, ValueError, subprocess.SubprocessError):
        pass
    raise PublishBlocked(
        "OPSEC: repository context unavailable; set LU_PRIMARY_REPO_ROOT or use an explicit repository."
    ) from None


def _policy_checkout() -> Path:
    """Keep executable policy anchored to the configured primary or the in-tree scanner."""
    try:
        from lu_machinery.common.repo_root import primary_root as configured_or_source_primary
        from lu_machinery.common.repo_root import resolve_path

        return resolve_path(configured_or_source_primary(), strict=True)
    except (ImportError, OSError, ValueError):
        raise PublishBlocked("OPSEC: policy checkout unavailable; set LU_PRIMARY_REPO_ROOT.") from None


# Modules that minimal workflow sparse checkouts omit from ``common/``.
_MINIMAL_CHECKOUT_OMITTED_MODULES = frozenset({
    "lu_machinery",
    "lu_machinery.common",
    "lu_machinery.common.profile",
    "lu_machinery.common.repo_root",
    "lu_machinery.common.safe_open",
    "lu_machinery.common.json_depth",
})
_PROFILE_ROOT_ENVS = (
    "LU_STATE_ROOT",
    "LEARN_UKRAINIAN_STATE_ROOT",
    "LU_PRIMARY_REPO_ROOT",
    "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT",
)


def _minimal_checkout_has_profile() -> bool:
    """Whether the environment names a profile that a minimal checkout cannot validate."""
    if os.environ.get("LU_PROFILE_PATH"):
        return True
    for var in _PROFILE_ROOT_ENVS:
        root = os.environ.get(var)
        if not root:
            continue
        try:
            os.lstat(os.path.join(root, ".lu-machinery", "profile.v1.json"))
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


_PACKAGED_CATALOG_PATH = _PACKAGE / "config" / "fleet_repos.yaml"


def _catalog_path() -> Path:
    """Resolve ``fleet_repos.yaml`` at call time via the active profile, else the packaged copy."""
    default = _PACKAGED_CATALOG_PATH
    try:
        # Imported here: minimal workflow checkouts omit common/profile.py.
        from lu_machinery.common.profile import config_path
    except ModuleNotFoundError as exc:
        if exc.name not in _MINIMAL_CHECKOUT_OMITTED_MODULES or _minimal_checkout_has_profile():
            raise
        return default
    return config_path("fleet_repos", default=default)


def _load_catalog_from_path(path: Path, *, installed: bool = False) -> dict:
    import yaml

    class UniqueLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
        """A repeated key would silently keep its last value, so it makes the allowlist ambiguous (#12031)."""

        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
            if len(set(keys)) != len(keys):
                raise yaml.constructor.ConstructorError(None, None, "duplicate key", node.start_mark)
            return super().construct_mapping(node, deep=deep)

    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
        repos = data["repos"] if isinstance(data, dict) else None
        if (
            not isinstance(repos, dict)
            or not repos
            or not all(isinstance(key, str) and isinstance(row, dict) for key, row in repos.items())
        ):
            raise ValueError
        # Minimal scanner checkouts without contribution settings need only PyYAML.
        if any({"external", "publisher_verbs", "draft_until_approval", "review_risk", "withheld_paths"} & row.keys()
               for row in repos.values()):
            from lu_machinery.common.git_credentials import validated_repository_rows

            repos = validated_repository_rows(repos)
        if not (_PACKAGE / "common/git_credentials.py").is_file():
            return repos  # Minimal workflow checkout, no installed host configuration.
        from lu_machinery.common.git_credentials import with_private_repositories

        return with_private_repositories(repos, installed=installed)
    except Exception:
        raise PublishBlocked("OPSEC: repository allowlist unavailable; write refused.") from None


def _packaged_catalog() -> dict:
    """Load the host-installed packaged ``fleet_repos.yaml``, ignoring caller profile overrides."""
    return _load_catalog_from_path(_PACKAGED_CATALOG_PATH, installed=True)


def catalog() -> dict:
    try:
        path = _catalog_path()
    except Exception:
        raise PublishBlocked("OPSEC: repository allowlist unavailable; write refused.") from None
    return _load_catalog_from_path(path)


def normalize_hostname(value: str) -> str | None:
    """Return a lowercase ASCII hostname, or None for malformed labels."""
    # Check ASCII before lowercasing: Unicode look-alikes must not normalize in.
    label = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    if value.isascii() and re.fullmatch(rf"{label}(?:\.{label})*", value.lower()):
        return value.lower()
    return None


def normalize_repository(value: str, host: str = "github.com") -> str:
    """Return a canonical host/owner/name, or unknown (never private by default)."""
    if not isinstance(value, str) or not value.isascii():
        return "unknown"
    value = value.strip()
    value = value.lower().removesuffix(".git")
    # Callers may normalize before classification; another pass must not change identity.
    if value.endswith(".git"):
        return "unknown"
    value = re.sub(r"^git@([^:]+):", r"\1/", value)
    value = re.sub(r"^https?://", "", value)
    parts = value.split("/")
    if len(parts) == 2:
        parts.insert(0, host)
    if len(parts) != 3:
        return "unknown"
    hostname = normalize_hostname(parts[0])
    if hostname is not None and all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts[1:]):
        return "/".join([hostname, *parts[1:]]).lower()
    return "unknown"


def external_repositories() -> dict[str, dict]:
    """A profile cannot lift a restriction on a packaged destination."""
    packaged = _packaged_catalog()
    rows = {normalize_repository(row["github"]): row for row in packaged.values() if row.get("external")}
    for row in catalog().values():
        if row.get("external"):
            dest = normalize_repository(row["github"])
            if dest in rows and row != rows[dest]:
                raise PublishBlocked("OPSEC: conflicting external repository policies.")
            rows[dest] = row
    return rows


def is_private(destination: str) -> bool:
    """Grant the exemption only to a normalized, configured private repository at its active slug.

    Reads the host-installed packaged ``fleet_repos.yaml`` independently of the caller's profile.
    A row is private by its declared ``visibility``, else by its ``private-`` role.
    A dual-slug row (``alternate_github``)
    is matched only at the slug the host selector makes active; its inactive slug, and a dual-slug
    row whose selector is missing or untrusted, are not private.
    """
    destination = normalize_repository(destination)
    if destination == "unknown":
        return False
    for key, row in _packaged_catalog().items():
        visibility = row.get("visibility") or ("private" if str(row.get("role", "")).startswith("private-") else None)
        if visibility != "private" or row.get("default") or row.get("external"):
            continue
        slug = row.get("github")
        if not isinstance(slug, str):
            continue
        if row.get("alternate_github") is not None:
            try:
                # Imported here: git_credentials imports this module. SelectorError is a ValueError.
                from lu_machinery.common.git_credentials import active_slug

                slug, _ = active_slug(row, key=key, registry_path=_PACKAGED_CATALOG_PATH)
            except (ImportError, ValueError, OSError):
                continue
        if normalize_repository(slug) == destination:
            return True
    return False


def private_tooling() -> Path:
    return _policy_checkout().parent / _packaged_catalog()["infra-private"]["local_name"] / "tools/public_opsec_scan"


CREDENTIAL_TOKEN_PATTERN = re.compile(
    r"("
    r"ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"gh[ours]_[A-Za-z0-9]{20,}|"
    r"(?:AKIA|ABIA|ACCA|ASIA)[0-9A-Z]{16}"
    r")|"
    r"(?<!-)xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"(?<!-)(?:sk-(?:ant-|proj-)[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{20,})|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def _is_ignorable_or_format(ch: str) -> bool:
    cp = ord(ch)
    if unicodedata.category(ch) == "Cf":
        return True
    if cp == 0x034F:  # Combining Grapheme Joiner (Mn)
        return True
    if 0x115F <= cp <= 0x1160 or cp == 0x3164 or cp == 0xFFA0:  # Hangul Fillers (Lo)
        return True
    if 0x17B4 <= cp <= 0x17B5:  # Khmer Vowel Inherent Aq / Aa (Mn)
        return True
    if 0x180B <= cp <= 0x180F:  # Mongolian Free Variation Selectors (Mn)
        return True
    if cp == 0x2065:  # Unassigned in General Punctuation / controls (Cn)
        return True
    if cp == 0x2800:  # Braille Pattern Blank (So)
        return True
    if 0xFE00 <= cp <= 0xFE0F:  # Variation Selectors 1..16 (Mn)
        return True
    if 0xFFF0 <= cp <= 0xFFF8:  # Specials unassigned (Cn)
        return True
    return 0xE0000 <= cp <= 0xE0FFF  # Tags, Variation Selectors, and Plane 14 ignorables


def _map_decimal_digit(ch: str) -> str:
    try:
        return str(unicodedata.decimal(ch))
    except (ValueError, TypeError):
        return ch


def normalize_for_scan(text: str) -> str:
    """Normalize text: map decimal digits, strip format/ignorable chars, apply NFKC."""
    if not text or text.isascii():
        return text
    mapped_digits = "".join(_map_decimal_digit(ch) for ch in text)
    stripped = "".join(ch for ch in mapped_digits if not _is_ignorable_or_format(ch))
    normalized = unicodedata.normalize("NFKC", stripped)
    return "".join(ch for ch in normalized if not _is_ignorable_or_format(ch))


def _load_matcher(tooling: Path):
    """Load the class scanner and validate public policy before scanning any text."""
    import contextlib
    import io

    try:
        rules = json_depth.loads((tooling / "rules.json").read_bytes(), max_depth=512)
        policy = json_depth.loads(POLICY.read_bytes(), max_depth=512)
        identities = {}
        for level, group in rules.items():
            for row in group["patterns"]:
                regex = row.get("regex", "")
                if normalize_for_scan(regex) != regex:
                    raise PublishBlocked(f"OPSEC: rule {row.get('id')} contains unnormalized characters; load refused.")
                identities[row["id"]] = int(level)
        blocked = set(policy["class6_block_ids"])
        if not blocked <= {rule for rule, level in identities.items() if level == 6}:
            raise PublishBlocked("OPSEC: configured policy IDs absent from class-6 rules; load refused.")
        spec = importlib.util.spec_from_file_location("_lu_private_opsec_matcher", tooling / "matcher.py")
        if spec is None or spec.loader is None:
            raise ValueError
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            source = (tooling / "matcher.py").read_bytes()
            exec(compile(source, "<private-opsec-matcher>", "exec"), module.__dict__)
            matcher = module.Matcher(rules)
        return matcher, identities, blocked
    except PublishBlocked:
        raise
    except Exception:
        raise PublishBlocked("OPSEC: private matcher or rules unavailable/incompatible; write refused.") from None


def _validated_matcher_hits(text: str, loaded) -> list[tuple[str, int, int, int]]:
    """Validate matcher identities and half-open offsets without exposing text."""
    import contextlib
    import io

    matcher, identities, _ = loaded
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            hits = list(matcher.scan(text))
        validated = []
        for hit in hits:
            rule, level, (start, end) = hit.rule_id, hit.class_id, hit.span
            if (
                not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", rule)
                or identities.get(rule) != level
                or type(level) is not int
                or level not in range(1, 7)
                or type(start) is not int
                or type(end) is not int
                or not 0 <= start < end <= len(text)
            ):
                raise ValueError
            validated.append((rule, level, start, end))
        return validated
    except Exception:
        raise PublishBlocked("OPSEC: private matcher result incompatible; write refused.") from None


def absolute_path_spans(text: str, *, tooling: Path | None = None) -> list[tuple[int, int]]:
    """Return validated absolute-path spans in normalized text; never tokenize locally."""
    loaded = _load_matcher(tooling or private_tooling())
    if loaded[1].get("3-absolute-path") != 3:
        raise PublishBlocked("OPSEC: absolute-path rule unavailable/incompatible; write refused.")
    spans = sorted(
        (start, end)
        for rule, _, start, end in _validated_matcher_hits(normalize_for_scan(text), loaded)
        if rule == "3-absolute-path"
    )
    if any(left[1] > right[0] for left, right in pairwise(spans)):
        raise PublishBlocked("OPSEC: private matcher result incompatible; write refused.")
    return spans


def _scan(text: str, loaded) -> list[dict]:
    text = normalize_for_scan(text)
    findings = [
        {"rule_id": rule, "class": level, "start": start, "line": text.count("\n", 0, start) + 1}
        for rule, level, start, _ in _validated_matcher_hits(text, loaded)
    ]
    try:
        for match in CREDENTIAL_TOKEN_PATTERN.finditer(text):
            start = match.start()
            findings.append(
                {
                    "rule_id": "5-credential-token",
                    "class": 5,
                    "start": start,
                    "line": text.count("\n", 0, start) + 1,
                }
            )
        return findings
    except Exception:
        raise PublishBlocked("OPSEC: private matcher result incompatible; write refused.") from None


def _matches(text: str, tooling: Path) -> list[dict]:
    return _scan(text, _load_matcher(tooling))


def check_texts(
    destination: str,
    texts: list[str],
    *,
    environment: dict[str, str] | None = None,
    tooling: Path | None = None,
    log_path: Path | None = None,
    field_names: list[str] | None = None,
) -> None:
    """Scan final fields; an override permits policy hits only when the private authority admits it.

    The override is dropped from environment on every call but offered to the
    private override module only when a scan blocks, so a clean, empty or
    private publish leaves it for the one flagged publish it was set for.
    That module (beside the private tooling) decides whether the reason is
    admitted and audits it durably first; without it no override is possible.
    """
    environment = os.environ if environment is None else environment
    reason = environment.pop(OVERRIDE, "")
    if not texts or is_private(destination):
        return
    if (_PACKAGE / "common/git_credentials.py").is_file():
        from lu_machinery.common.git_credentials import private_name_pattern

        try:
            pattern = private_name_pattern()
        except ValueError:
            raise PublishBlocked("OPSEC: private registry unavailable; write refused.") from None
        if pattern:
            hits = frozenset(i for i, text in enumerate(texts) if pattern.search(normalize_for_scan(text)))
            if hits:
                error = PublishBlocked("OPSEC blocked: public text names a private repository.")
                error.indices = hits
                raise error
    tooling = tooling or private_tooling()
    loaded = _load_matcher(tooling)
    blocks = []
    locations = []
    blocked = set()
    for index, text in enumerate(texts):
        for finding in _scan(text, loaded):
            rule, level = finding["rule_id"], finding["class"]
            if level <= 5 or rule in loaded[2]:
                blocks.append((rule, level))
                blocked.add(index)
                # Names come from option/JSON keys, never from field values.
                name = field_names[index] if field_names and index < len(field_names) else f"text[{index + 1}]"
                if not re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,80}", name):
                    name = f"text[{index + 1}]"
                line = finding["line"]
                location = f"rule={rule} class={level} field={name} line={line}"
                if location not in locations:
                    locations.append(location)
    if not blocks:
        return
    message = (
        f"OPSEC blocked: {'; '.join(locations)}. Remove the flagged detail; for a false positive, "
        "set LU_OPSEC_OVERRIDE to a reason for this command only."
    )
    if reason.strip():
        authority = _load_override(tooling)
        if authority is not None and _override_admitted(authority, destination, blocks, reason, log_path):
            return
        message += " The override was not admitted: private override tooling is absent or incompatible."
    error = PublishBlocked(message)
    error.indices = frozenset(blocked)
    raise error


def _load_override(tooling: Path):
    """The private override module beside the private tooling, or None when absent or incompatible.

    It is loaded as the matcher is, from private_tooling().parent; private
    output is suppressed and every load failure means no override, never a
    permission. Scanning does not depend on it.
    """
    import contextlib
    import io

    try:
        path = tooling.parent / "opsec_override" / "override.py"
        spec = importlib.util.spec_from_file_location("_lu_private_opsec_override", path)
        if spec is None or spec.loader is None:
            raise ValueError
        module = importlib.util.module_from_spec(spec)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            source = path.read_bytes()
            exec(compile(source, "<private-opsec-override>", "exec"), module.__dict__)
        refusal = module.OverrideBlocked
        if module.OVERRIDE != OVERRIDE or not (isinstance(refusal, type) and issubclass(refusal, Exception)):
            raise ValueError
        if not callable(module.authorize):
            raise ValueError
        return module
    except Exception:
        return None


def _override_admitted(
    authority,
    destination: str,
    blocks: list[tuple[str, int]],
    reason: str,
    log_path: Path | None,
) -> bool:
    """Whether the private authority admits these policy hits; its refusal becomes PublishBlocked.

    The audit path is under the durable state root, shared by every
    worktree and publisher, unless the caller names one. Only a literal True admits;
    any other failure, resolving that path included, admits nothing.
    """
    import contextlib
    import io

    try:
        from lu_machinery import state_paths
        from lu_machinery.common.repo_root import state_root

        target = log_path or state_paths.opsec_overrides_path(state_root())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            admitted = authority.authorize(destination, list(blocks), reason, target)
    except authority.OverrideBlocked as exc:
        raise PublishBlocked(str(exc)) from None
    except Exception:
        return False
    return admitted is True


def real_gh(environment: Mapping[str, str]) -> str:
    """Pin an absolute executable excluding every copy of the agent shim.

    A copy is any ``agent_runtime/shims/gh`` under any package name: the product repository keeps its own
    shim under ``scripts``, and its launchers put that directory on PATH before this package runs.
    """
    pinned = environment.get("AGENT_REAL_GH")
    candidates = (
        [pinned]
        if pinned
        else [
            str(Path(entry) / "gh")
            for entry in environment.get("AGENT_ORIGINAL_PATH", environment.get("PATH", "")).split(os.pathsep)
            if entry
        ]
    )
    for item in candidates:
        if not item:
            continue
        path = Path(item).resolve()
        if (
            path.is_absolute()
            and path.is_file()
            and os.access(path, os.X_OK)
            and path != (_PACKAGE / "agent_runtime" / "shims" / "gh").resolve()
            and path.parts[-3:] != ("agent_runtime", "shims", "gh")
        ):
            return str(path)
    raise PublishBlocked("OPSEC: real gh executable unavailable; write refused.")


def publish_environment(source: Mapping[str, str]) -> dict[str, str]:
    """Keep the package's publishing shim first without propagating command-scoped overrides."""
    env = internal_environment(source)
    from lu_machinery.common.repo_root import project_interpreter

    # source may already be sanitized; the process owns interpreter configuration.
    env["LEARN_UKRAINIAN_PYTHON"] = str(project_interpreter())
    shim = str(_PACKAGE / "agent_runtime" / "shims")
    env["PATH"] = os.pathsep.join([shim, *[p for p in env.get("PATH", "").split(os.pathsep) if p and p != shim]])
    try:
        env["AGENT_REAL_GH"] = real_gh(source)
    except PublishBlocked:
        env.pop("AGENT_REAL_GH", None)
    return env


def checked_run(args, *, runner=None, **kwargs):
    """Raw transport: closed read grammar or positively verified private write."""
    runner = runner or subprocess.run
    if not args or Path(str(args[0])).name != "gh":
        return runner(args, **kwargs)
    from lu_machinery.opsec.gh_snapshot import admit

    environment = internal_environment(kwargs.get("env", os.environ))
    frozen = admit(list(args[1:]), cwd=Path(kwargs.get("cwd") or Path.cwd()), environment=environment, reader=runner)
    kwargs["env"] = environment
    from lu_machinery.common.github_client import command

    return command([args[0], *frozen.argv], runner=runner if runner is not subprocess.run else None, **kwargs)
