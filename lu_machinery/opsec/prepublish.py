"""Prevent accidental disclosure by cooperative agents before public GitHub writes.

Defense in depth, not universal enforcement: absolute gh paths, aliases,
extensions and raw HTTP clients can bypass shell interception. Direct project
publishers must call scripts.publish.github.publish. The private matcher owns all matching logic,
and the private override module beside it owns override authorization and auditing; this module
owns destination admission, blocking policy and masked diagnostics.
"""

from __future__ import annotations

import codecs
import importlib.util
import io
import os
import re
import stat
import struct
import subprocess
import sys
import tarfile
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, wraps
from itertools import pairwise
from pathlib import Path
from typing import IO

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


@cache
def _normalize_tables() -> tuple[dict[int, str | None], dict[int, None]]:
    """Build C-speed str.translate tables matching _map_decimal_digit and _is_ignorable_or_format."""
    strip_table: dict[int, None] = {}
    map_and_strip_table: dict[int, str | None] = {}
    category = unicodedata.category
    decimal = unicodedata.decimal
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        ch = chr(cp)
        if (
            category(ch) == "Cf"
            or cp in (0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x17B4, 0x17B5, 0x2065, 0x2800)
            or 0x180B <= cp <= 0x180F
            or 0xFE00 <= cp <= 0xFE0F
            or 0xFFF0 <= cp <= 0xFFF8
            or 0xE0000 <= cp <= 0xE0FFF
        ):
            strip_table[cp] = None
            map_and_strip_table[cp] = None
        elif cp > 0x7F:
            digit = decimal(ch, -1)
            if digit != -1:
                map_and_strip_table[cp] = str(digit)
    return map_and_strip_table, strip_table


def normalize_for_scan(text: str) -> str:
    """Normalize text: map decimal digits, strip format/ignorable chars, apply NFKC."""
    if not text or text.isascii():
        return text
    if len(text) > 1024:
        map_and_strip_table, strip_table = _normalize_tables()
        stripped = text.translate(map_and_strip_table)
        if unicodedata.is_normalized("NFKC", stripped):
            return stripped
        return unicodedata.normalize("NFKC", stripped).translate(strip_table)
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


def _safe_field_name(name: str | None, fallback_index: int) -> str:
    if name and re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,80}", name):
        return name
    return f"text[{fallback_index + 1}]"


# Chunked scanning keeps peak memory bounded on large release payloads while catching
# matches that cross chunk boundaries.
_STREAM_TEXT_CHUNK_CHARS = 2 * 1024 * 1024  # not-a-parameter: fixed streaming scan window
_STREAM_TEXT_OVERLAP_CHARS = 4096  # not-a-parameter: fixed chunk-boundary overlap window


class _ScanSession:
    """Single-publish OPSEC scan accumulating hits across texts and streamed release assets."""

    def __init__(
        self,
        destination: str,
        *,
        environment: dict[str, str] | None = None,
        reason: str | None = None,
        tooling: Path | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.destination = destination
        if reason is None:
            env = os.environ if environment is None else environment
            self.reason = env.pop(OVERRIDE, "")
        else:
            self.reason = reason
        self.log_path = log_path
        self._private = is_private(destination)
        self._tooling = tooling
        self._private_pattern: re.Pattern[str] | None = None
        self._private_checked = False
        self._loaded = None
        self._matcher_loaded = False
        self.private_hits: set[int] = set()
        self.blocks: list[tuple[str, int]] = []
        self.locations: list[str] = []
        self.blocked: set[int] = set()
        self._item_count = 0

    def _ensure_private_pattern(self) -> None:
        if self._private_checked or self._private:
            return
        self._private_checked = True
        if (_PACKAGE / "common/git_credentials.py").is_file():
            from lu_machinery.common.git_credentials import private_name_pattern

            try:
                self._private_pattern = private_name_pattern()
            except ValueError:
                raise PublishBlocked("OPSEC: private registry unavailable; write refused.") from None

    def _ensure_matcher(self) -> None:
        if self._matcher_loaded or self._private:
            return
        self._matcher_loaded = True
        self._tooling = self._tooling or private_tooling()
        self._loaded = _load_matcher(self._tooling)

    def scan_text(self, text: str, *, field_name: str | None = None, index: int | None = None) -> None:
        idx = self._item_count if index is None else index
        self._item_count += 1
        if self._private:
            return
        self._ensure_private_pattern()
        normalized = normalize_for_scan(text)
        if self._private_pattern and self._private_pattern.search(normalized):
            self.private_hits.add(idx)
            return
        self._ensure_matcher()
        self._scan_normalized_chunk(normalized, field_name=field_name, index=idx, line_offset=0)

    def scan_normalized_window(
        self,
        text: str,
        *,
        field_name: str | None,
        index: int,
        line_offset: int,
    ) -> None:
        if self._private:
            return
        self._ensure_private_pattern()
        normalized = normalize_for_scan(text)
        if self._private_pattern and self._private_pattern.search(normalized):
            self.private_hits.add(index)
            return
        self._ensure_matcher()
        self._scan_normalized_chunk(normalized, field_name=field_name, index=index, line_offset=line_offset)

    def _scan_normalized_chunk(
        self,
        normalized: str,
        *,
        field_name: str | None,
        index: int,
        line_offset: int,
    ) -> None:
        loaded = self._loaded
        if loaded is None:
            raise PublishBlocked("OPSEC: private matcher unavailable; write refused.")
        findings = [
            {"rule_id": rule, "class": level, "start": start, "line": line_offset + normalized.count("\n", 0, start) + 1}
            for rule, level, start, _ in _validated_matcher_hits(normalized, loaded)
        ]
        try:
            for match in CREDENTIAL_TOKEN_PATTERN.finditer(normalized):
                start = match.start()
                findings.append(
                    {
                        "rule_id": "5-credential-token",
                        "class": 5,
                        "start": start,
                        "line": line_offset + normalized.count("\n", 0, start) + 1,
                    }
                )
        except (re.error, TypeError, ValueError):
            raise PublishBlocked("OPSEC: private matcher result incompatible; write refused.") from None
        safe_name = _safe_field_name(field_name, index)
        for finding in findings:
            rule, level = finding["rule_id"], finding["class"]
            if level <= 5 or rule in loaded[2]:
                self.blocks.append((rule, level))
                self.blocked.add(index)
                location = f"rule={rule} class={level} field={safe_name} line={finding['line']}"
                if location not in self.locations:
                    self.locations.append(location)

    def reserve_index(self) -> int:
        idx = self._item_count
        self._item_count += 1
        return idx

    def finish(self) -> None:
        if self._private:
            return
        if self.private_hits:
            error = PublishBlocked("OPSEC blocked: public text names a private repository.")
            error.indices = frozenset(self.private_hits)
            raise error
        if not self.blocks:
            return
        message = (
            f"OPSEC blocked: {'; '.join(self.locations)}. Remove the flagged detail; for a false positive, "
            "set LU_OPSEC_OVERRIDE to a reason for this command only."
        )
        if self.reason.strip():
            if self._tooling is not None:
                authority = _load_override(self._tooling)
                if authority is not None and _override_admitted(
                    authority, self.destination, self.blocks, self.reason, self.log_path
                ):
                    return
            message += " The override was not admitted: private override tooling is absent or incompatible."
        error = PublishBlocked(message)
        error.indices = frozenset(self.blocked)
        raise error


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
    session = _ScanSession(destination, reason=reason, tooling=tooling, log_path=log_path)
    # Private repository name checks take precedence over rule matcher hits across all texts,
    # even when the private matcher tooling is unavailable.
    session._ensure_private_pattern()
    if session._private_pattern:
        hits = frozenset(
            i for i, text in enumerate(texts) if session._private_pattern.search(normalize_for_scan(text))
        )
        if hits:
            error = PublishBlocked("OPSEC blocked: public text names a private repository.")
            error.indices = hits
            raise error
    for index, text in enumerate(texts):
        name = field_names[index] if field_names and index < len(field_names) else None
        session.scan_text(text, field_name=name, index=index)
    session.finish()


# Count bytes at every unpacking layer, including the tar stream inside gzip and its members.
# Sized to comfortably pass the largest public release assets (e.g. atlas-tree-runtime.zip:
# ~82 MB compressed, ~438 MB cumulative unpacked across 1,932 members at depth 2) while
# refusing decompression bombs and deep recursion before memory or disk is exhausted.
RELEASE_ARCHIVE_MAX_UNPACKED_BYTES = 1024 * 1024 * 1024  # not-a-parameter: fixed security scan bound (1 GiB)
RELEASE_ARCHIVE_MAX_MEMBERS = 10_000  # not-a-parameter: fixed security scan bound
RELEASE_ARCHIVE_MAX_DEPTH = 4  # not-a-parameter: fixed security scan bound
_ARCHIVE_READ_CHUNK = 1024 * 1024  # not-a-parameter: fixed streaming IO buffer size
_ARCHIVE_PREFIX_BYTES = 512  # not-a-parameter: tar header block size (POSIX ustar)
_GZIP_HEADER_MAX_BYTES = 64 * 1024  # not-a-parameter: fixed RFC 1952 header buffer bound
_MPEG_AUDIO_SYNC_PREFIXES = (b"\xff\xfb", b"\xff\xfa", b"\xff\xf3", b"\xff\xf2", b"\xff\xe3", b"\xff\xe2")
_M4A_BRANDS = frozenset({b"M4A ", b"M4B ", b"isom", b"mp42", b"iso2"})


@dataclass(frozen=True, slots=True)
class BinaryMember:
    """One non-text release member admitted only after checking its magic bytes."""

    path: str
    kind: str


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    """Bounds enforced while unpacking and scanning release assets."""

    max_unpacked_bytes: int = RELEASE_ARCHIVE_MAX_UNPACKED_BYTES
    max_members: int = RELEASE_ARCHIVE_MAX_MEMBERS
    max_depth: int = RELEASE_ARCHIVE_MAX_DEPTH


def _is_mp3_magic(head: bytes) -> bool:
    return head.startswith(b"ID3") or head.startswith(_MPEG_AUDIO_SYNC_PREFIXES)


def _is_m4a_magic(head: bytes) -> bool:
    return len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in _M4A_BRANDS


def _is_riff_magic(brand: bytes) -> Callable[[bytes], bool]:
    def check(head: bytes) -> bool:
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == brand

    return check


def _has_prefix(*prefixes: bytes) -> Callable[[bytes], bool]:
    def check(head: bytes) -> bool:
        return head.startswith(prefixes)

    return check


# Short written allowlist of non-text release content types: extension + leading magic bytes.
_ALLOWED_BINARY_TYPES: tuple[tuple[str, frozenset[str], Callable[[bytes], bool]], ...] = (
    # Pictures
    ("png", frozenset({".png"}), _has_prefix(b"\x89PNG\r\n\x1a\n")),
    ("jpeg", frozenset({".jpg", ".jpeg"}), _has_prefix(b"\xff\xd8\xff")),
    ("gif", frozenset({".gif"}), _has_prefix(b"GIF87a", b"GIF89a")),
    ("webp", frozenset({".webp"}), _is_riff_magic(b"WEBP")),
    ("ico", frozenset({".ico"}), _has_prefix(b"\x00\x00\x01\x00")),
    # Sound
    ("mp3", frozenset({".mp3"}), _is_mp3_magic),
    ("wav", frozenset({".wav"}), _is_riff_magic(b"WAVE")),
    ("ogg", frozenset({".ogg", ".opus"}), _has_prefix(b"OggS")),
    ("flac", frozenset({".flac"}), _has_prefix(b"fLaC")),
    ("m4a", frozenset({".m4a"}), _is_m4a_magic),
    # Fonts
    ("woff2", frozenset({".woff2"}), _has_prefix(b"wOF2")),
    ("woff", frozenset({".woff"}), _has_prefix(b"wOFF")),
    ("ttf", frozenset({".ttf"}), _has_prefix(b"\x00\x01\x00\x00", b"true")),
    ("otf", frozenset({".otf"}), _has_prefix(b"OTTO")),
    # Compiled web modules
    ("wasm", frozenset({".wasm"}), _has_prefix(b"\x00asm\x01\x00\x00\x00")),
)


def _match_allowed_binary(name: str, head: bytes) -> str | None:
    """Return the allowed binary type id iff both extension and magic bytes match."""
    suffix = Path(name).suffix.lower()
    if not suffix:
        return None
    for kind, extensions, matcher in _ALLOWED_BINARY_TYPES:
        if suffix in extensions and matcher(head):
            return kind
    return None


def _validate_archive_member_path(name: str) -> None:
    """Refuse absolute paths, Windows drives/separators, control/bidi chars, or '..' segments."""
    if (
        not isinstance(name, str)
        or not name
        or name.startswith("/")
        or "\\" in name
        or re.match(r"^[A-Za-z]:", name) is not None
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in name)
    ):
        raise PublishBlocked("OPSEC: release archive member path escapes archive root; write refused.")
    if any(part == ".." for part in name.split("/")):
        raise PublishBlocked("OPSEC: release archive member path escapes archive root; write refused.")


def _looks_like_tar(prefix: bytes) -> bool:
    """Detect a POSIX ustar or GNU tar header by magic bytes and valid octal checksum."""
    if len(prefix) < tarfile.BLOCKSIZE:
        return False
    if prefix[257:263] not in (b"ustar\x00", b"ustar "):
        return False
    raw_chksum = prefix[148:156].rstrip(b"\x00 ").lstrip(b" ")
    if not raw_chksum:
        return False
    try:
        expected = int(raw_chksum, 8)
    except ValueError:
        return False
    computed = sum(prefix[:148]) + (8 * 32) + sum(prefix[156:512])
    return computed == expected


def _detect_archive_kind(name: str, prefix: bytes) -> str | None:
    """Identify gzip, zip/wheel, or tar from magic bytes and filename extension."""
    lower = name.lower()
    is_gz_magic = prefix.startswith(b"\x1f\x8b")
    is_zip_magic = prefix.startswith((b"PK\x03\x04", b"PK\x05\x06"))
    if lower.endswith((".gz", ".tgz")):
        if not is_gz_magic:
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        return "gzip"
    if lower.endswith((".zip", ".whl")):
        if not is_zip_magic:
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        return "zip"
    if lower.endswith(".tar"):
        return "tar"
    if is_gz_magic:
        return "gzip"
    if is_zip_magic:
        return "zip"
    if _looks_like_tar(prefix):
        return "tar"
    return None


def _gzip_inner_name(name: str) -> str:
    lower = name.lower()
    if lower.endswith(".tgz"):
        return name[:-4] + ".tar"
    if lower.endswith(".gz"):
        return name[:-3] or "content"
    return name


class _ArchiveBudget:
    def __init__(self, limits: ArchiveLimits) -> None:
        self.limits = limits
        self.unpacked_bytes = 0
        self.members = 0
        self.stage_seq = 0

    def charge_bytes(self, count: int) -> None:
        if count <= 0:
            return
        self.unpacked_bytes += count
        if self.unpacked_bytes > self.limits.max_unpacked_bytes:
            raise PublishBlocked(
                f"OPSEC: release archive unpacked size exceeds limit of {self.limits.max_unpacked_bytes} bytes; "
                "write refused."
            )

    def charge_member(self) -> int:
        self.members += 1
        if self.members > self.limits.max_members:
            raise PublishBlocked(
                f"OPSEC: release archive member count exceeds limit of {self.limits.max_members}; write refused."
            )
        return self.members

    def check_depth(self, depth: int) -> None:
        if depth >= self.limits.max_depth:
            raise PublishBlocked(
                f"OPSEC: release archive nesting depth exceeds limit of {self.limits.max_depth}; write refused."
            )


class _PrefixedBinaryStream(io.RawIOBase):
    """Stream yielding an already-read prefix followed by the remaining underlying stream."""

    def __init__(self, prefix: bytes, rest: IO[bytes]) -> None:
        super().__init__()
        self._prefix = prefix
        self._rest = rest

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self._prefix:
            count = min(len(buffer), len(self._prefix))
            buffer[:count] = self._prefix[:count]
            self._prefix = self._prefix[count:]
            return count
        data = self._rest.read(len(buffer))
        if not data:
            return 0
        buffer[: len(data)] = data
        return len(data)


class _BoundedMemberReader(io.RawIOBase):
    """Wrap an archive member stream, charging decoded bytes and verifying exact length."""

    def __init__(
        self,
        source: IO[bytes],
        budget: _ArchiveBudget,
        *,
        expected_size: int | None = None,
        charge: bool = True,
    ) -> None:
        super().__init__()
        self._source = source
        self._budget = budget
        self._expected_size = expected_size
        self._charge = charge
        self.bytes_read = 0
        self._eof = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self._eof:
            return 0
        try:
            data = self._source.read(len(buffer))
        except PublishBlocked:
            raise
        except (OSError, EOFError, ValueError, RuntimeError, zlib.error, zipfile.BadZipFile, tarfile.TarError):
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.") from None
        if not data:
            self._eof = True
            if self._expected_size is not None and self.bytes_read != self._expected_size:
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
            return 0
        self.bytes_read += len(data)
        if self._charge:
            self._budget.charge_bytes(len(data))
        if self._expected_size is not None and self.bytes_read > self._expected_size:
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        buffer[: len(data)] = data
        return len(data)


def _gzip_text(value: bytes) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("latin-1")


def _check_zip_payload(source: IO[bytes], info: zipfile.ZipInfo) -> None:
    """Verify the exact compressed extent after extraction has enforced the byte budget."""
    refusal = "OPSEC: inconsistent or unsupported ZIP member; write refused."
    if info.compress_type == zipfile.ZIP_STORED:
        if info.compress_size != info.file_size:
            raise PublishBlocked(refusal)
        return
    if info.compress_type != zipfile.ZIP_DEFLATED:
        raise PublishBlocked(refusal)
    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
    remaining = info.compress_size
    expected = info.file_size
    while remaining:
        chunk = source.read(min(remaining, _ARCHIVE_READ_CHUNK))
        if not chunk or decoder.eof:
            raise PublishBlocked(refusal)
        remaining -= len(chunk)
        while chunk:
            decoded = decoder.decompress(chunk, min(expected + 1, _ARCHIVE_READ_CHUNK))
            expected -= len(decoded)
            if expected < 0 or decoder.unused_data:
                raise PublishBlocked(refusal)
            chunk = decoder.unconsumed_tail
    # zlib can consume the last input byte before emitting the last run.
    while not decoder.eof:
        decoded = decoder.decompress(b"", min(expected + 1, _ARCHIVE_READ_CHUNK))
        if not decoded:
            break
        expected -= len(decoded)
        if expected < 0:
            raise PublishBlocked(refusal)
    if expected or not decoder.eof:
        raise PublishBlocked(refusal)


def _check_zip_layout(path: Path, archive: zipfile.ZipFile, scan: Callable[[str], None]) -> None:
    """Require contiguous local records, central records and a single end record.

    zipfile reads by offset and accepts padding. Admit only fields we inspect or
    can reconstruct from the directory, including a writer's local ZIP64 sizes.
    """
    refusal = "OPSEC: unsupported zip layout or extra data; write refused."
    offset = 0
    entries = archive.infolist()
    with path.open("rb") as source:
        # Directory order need not match physical order. Keep the shared fields
        # verbatim so DOS timestamps and version bytes need no second parser.
        shared = {}
        source.seek(archive.start_dir)
        for info in entries:
            central = source.read(46)
            name = info.filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437")
            if (
                len(central) != 46 or central[:4] != b"PK\x01\x02"
                or central[28:34] != struct.pack("<HHH", len(name), 0, len(info.comment))
                or central[42:] != struct.pack("<I", info.header_offset)
                or source.read(len(name)) != name or source.read(len(info.comment)) != info.comment
            ):
                raise PublishBlocked(refusal)
            scan(central.replace(b"\0", b"\n").decode("utf-8", "backslashreplace"))
            shared[info.header_offset] = central[6:16]
        central_size = source.tell() - archive.start_dir
        for info in sorted(entries, key=lambda item: item.header_offset):
            if info.header_offset != offset or info.extra or info.filename != info.orig_filename:
                raise PublishBlocked(refusal)
            if info.is_dir() and (info.file_size or info.compress_size):
                raise PublishBlocked(refusal)
            source.seek(offset)
            header = source.read(30)
            if len(header) != 30 or header[:4] != b"PK\x03\x04":
                raise PublishBlocked(refusal)
            name_len, extra_len = struct.unpack_from("<HH", header, 26)
            streamed = bool(info.flag_bits & 8)
            crc, compressed, size = struct.unpack_from("<III", header, 14)
            if header[4:14] != shared[offset] or (crc != info.CRC and not (streamed and crc == 0)):
                raise PublishBlocked(refusal)
            sizes = (info.compress_size, info.file_size)
            if extra_len:
                sizes = (0xFFFFFFFF, 0xFFFFFFFF)
            if (compressed, size) != sizes and not (streamed and compressed == size == 0):
                raise PublishBlocked(refusal)
            name = info.filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437")
            if name_len != len(name) or source.read(name_len) != name:
                raise PublishBlocked(refusal)
            if extra_len:
                extra = source.read(extra_len)
                if extra != struct.pack("<HHQQ", 1, 16, info.file_size, info.compress_size) and not (
                    streamed and extra == struct.pack("<HHQQ", 1, 16, 0, 0)
                ):
                    raise PublishBlocked(refusal)
            offset = source.tell() + info.compress_size
            _check_zip_payload(source, info)
            if streamed:  # Size and CRC follow streamed member data.
                source.seek(offset)
                descriptor = struct.pack("<IQQ" if extra_len else "<III", info.CRC, info.compress_size, info.file_size)
                first = source.read(4)
                if first == b"PK\x07\x08":
                    first = b""
                if first + source.read(len(descriptor) - len(first)) != descriptor:
                    raise PublishBlocked(refusal)
                offset = source.tell()
        if offset != archive.start_dir:
            raise PublishBlocked(refusal)
        source.seek(offset + central_size)
        end = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, len(entries), len(entries), central_size, offset,
                          len(archive.comment))
        if source.read(len(end)) != end or source.read(len(archive.comment) + 1) != archive.comment:
            raise PublishBlocked(refusal)


def _parse_gzip_header_metadata(buf: bytes) -> tuple[bool, str | None, str | None]:
    """Parse RFC 1952 gzip header to extract FNAME and FCOMMENT without consuming bytes.

    Returns ``(complete, fname, fcomment)``. Raises ``PublishBlocked`` on malformed header.
    """
    if len(buf) < 10:
        return False, None, None
    if buf[0] != 0x1F or buf[1] != 0x8B or buf[2] != 0x08:
        raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
    flg = buf[3]
    if flg & 0xE0:
        raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
    pos = 10
    if flg & 0x04:  # Opaque FEXTRA subfields have no common text encoding.
        raise PublishBlocked("OPSEC: unsupported gzip extra field; write refused.")
    fname: str | None = None
    if flg & 0x08:  # FNAME
        end = buf.find(b"\x00", pos)
        if end < 0:
            return False, None, None
        fname = _gzip_text(buf[pos:end])
        pos = end + 1
    fcomment: str | None = None
    if flg & 0x10:  # FCOMMENT
        end = buf.find(b"\x00", pos)
        if end < 0:
            return False, None, None
        fcomment = _gzip_text(buf[pos:end])
        pos = end + 1
    if flg & 0x02 and len(buf) < pos + 2:  # FHCRC
        return False, None, None
    return True, fname, fcomment


class _BoundedGzipReader(io.RawIOBase):
    """Stream-decompress one or more concatenated gzip members with strict bounds and integrity checks."""

    def __init__(
        self,
        source: IO[bytes],
        budget: _ArchiveBudget,
        *,
        on_member_header: Callable[[int, str | None, str | None], None],
    ) -> None:
        super().__init__()
        self._source = source
        self._budget = budget
        self._on_member_header = on_member_header
        self._input = b""
        self._source_done = False
        self._decoder: zlib._Decompress | None = None
        self._between = True
        self._members_started = 0

    def readable(self) -> bool:
        return True

    def _read_more(self) -> bool:
        if self._source_done:
            return False
        raw = self._source.read(_ARCHIVE_READ_CHUNK)
        if not raw:
            self._source_done = True
            return False
        self._input += raw
        return True

    def _start_member(self) -> bool:
        while len(self._input) < 10 and self._read_more():
            pass
        if not self._input:
            if self._members_started == 0:
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
            return False
        if not self._input.startswith(b"\x1f\x8b"):
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        while True:
            complete, fname, fcomment = _parse_gzip_header_metadata(self._input)
            if complete:
                break
            if len(self._input) >= _GZIP_HEADER_MAX_BYTES or not self._read_more():
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        member_num = self._budget.charge_member()
        self._members_started += 1
        self._on_member_header(member_num, fname, fcomment)
        self._decoder = zlib.decompressobj(31)
        self._between = False
        return True

    def readinto(self, buffer) -> int:
        size = len(buffer)
        if not size:
            return 0
        while True:
            if self._between and not self._start_member():
                return 0
            decoder = self._decoder
            if decoder is None:
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
            try:
                out = decoder.decompress(self._input, size)
            except zlib.error:
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.") from None
            if decoder.eof:
                self._input = decoder.unused_data
                self._between = True
            else:
                self._input = decoder.unconsumed_tail
            if out:
                self._budget.charge_bytes(len(out))
                buffer[: len(out)] = out
                return len(out)
            if self._between:
                continue
            if self._input:
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
            if not self._read_more():
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")


_TAR_EOF_HEADER_ERROR: type[BaseException] = getattr(tarfile, "EOFHeaderError", tarfile.HeaderError)
_TAR_HEADER_OFFSETS = (0, 100, 108, 116, 124, 136, 148, 156, 157, 257, 263, 265, 297, 329, 337, 345, 500, 512)


class _TarRecordReader(_BoundedMemberReader):
    """Check physical records before tarfile merges extension headers or skips padding."""

    def __init__(self, stream: IO[bytes], budget: _ArchiveBudget, scan: Callable[[str], None]) -> None:
        super().__init__(stream, budget, charge=False)
        self._scan = scan
        self._pending = bytearray()
        self._remaining = 0
        self.physical_size = 0
        self._metadata: bytearray | None = None

    def readinto(self, buffer) -> int:
        count = super().readinto(buffer)
        self._pending.extend(buffer[:count])
        end = len(self._pending) // tarfile.BLOCKSIZE * tarfile.BLOCKSIZE
        for start in range(0, end, tarfile.BLOCKSIZE):
            self._check_block(bytes(self._pending[start:start + tarfile.BLOCKSIZE]))
        del self._pending[:end]
        if not count and (self._remaining or any(self._pending)):
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        return count

    def _check_block(self, block: bytes) -> None:
        if self._remaining:
            used = min(self._remaining, len(block))
            self._remaining -= used
            if any(block[used:]):
                raise PublishBlocked("OPSEC: nonzero tar padding; write refused.")
            if self._metadata is not None:
                self._metadata.extend(block[:used])
                if not self._remaining:
                    self._scan(self._metadata.rstrip(b"\0").decode("utf-8"))
                    self._metadata = None
            return
        if not any(block):
            return
        try:
            header = tarfile.TarInfo.frombuf(block, "utf-8", "strict")
        except (tarfile.HeaderError, ValueError):
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.") from None
        if header.linkname or header.size < 0 or (header.isdir() and header.size):
            raise PublishBlocked("OPSEC: unsupported tar record; write refused.")
        # Include extension headers, superseded fields and bytes beyond NULs.
        # Scan both the whole header block and each fixed field by itself.
        # GNU numeric fields may use base-256 even with UTF-8 names.
        self._scan(block.replace(b"\0", b"\n").decode("utf-8", "replace"))
        self._scan(
            b"\n".join(block[start:end] for start, end in pairwise(_TAR_HEADER_OFFSETS))
            .replace(b"\0", b"\n")
            .decode("utf-8", "replace")
        )
        self.physical_size = self._remaining = header.size
        if header.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE, tarfile.GNUTYPE_LONGNAME):
            if not 0 < header.size <= _ARCHIVE_READ_CHUNK:
                raise PublishBlocked("OPSEC: unsupported tar metadata size; write refused.")
            self._metadata = bytearray()
        elif header.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            raise PublishBlocked("OPSEC: unsupported tar record; write refused.")


class _StrictTarInfo(tarfile.TarInfo):
    """Keep malformed tar headers from becoming tarfile's silent iteration end."""

    @classmethod
    def fromtarfile(cls, archive: tarfile.TarFile) -> _StrictTarInfo:
        try:
            member = super().fromtarfile(archive)
        except _TAR_EOF_HEADER_ERROR:
            raise
        except tarfile.HeaderError as exc:
            raise tarfile.ReadError(f"invalid tar header: {exc}") from exc
        if member.size < 0:
            raise tarfile.ReadError("negative size in tar header")
        return member


class _ReleaseAssetInspector:
    """Recursively inspect release assets, scanning text and gating non-text binaries."""

    def __init__(
        self,
        session: _ScanSession,
        budget: _ArchiveBudget,
        stage_dir: Path,
    ) -> None:
        self.session = session
        self.budget = budget
        self.stage_dir = stage_dir
        self.binary_members: list[BinaryMember] = []

    def inspect_top_level(self, asset_index: int, public_name: str, frozen_path: Path) -> None:
        with frozen_path.open("rb") as handle:
            self._inspect_stream(
                handle,
                asset_index=asset_index,
                logical_name=public_name,
                display_path=public_name,
                field_base=f"asset[{asset_index}].content",
                depth=0,
                seekable_path=frozen_path,
            )

    def _inspect_stream(
        self,
        stream: IO[bytes],
        *,
        asset_index: int,
        logical_name: str,
        display_path: str,
        field_base: str,
        depth: int,
        seekable_path: Path | None = None,
    ) -> None:
        prefix = self._read_exact_prefix(stream, _ARCHIVE_PREFIX_BYTES)
        kind = _detect_archive_kind(logical_name, prefix)
        if kind is not None:
            self.budget.check_depth(depth)
            if kind == "gzip":
                self._inspect_gzip(
                    io.BufferedReader(_PrefixedBinaryStream(prefix, stream)),
                    asset_index=asset_index,
                    logical_name=logical_name,
                    display_path=display_path,
                    depth=depth,
                )
            elif kind == "zip":
                self._inspect_zip(
                    prefix,
                    stream,
                    asset_index=asset_index,
                    display_path=display_path,
                    depth=depth,
                    seekable_path=seekable_path,
                )
            else:
                self._inspect_tar(
                    io.BufferedReader(_PrefixedBinaryStream(prefix, stream)),
                    asset_index=asset_index,
                    display_path=display_path,
                    depth=depth,
                )
            return
        self._inspect_leaf(
            prefix,
            stream,
            logical_name=logical_name,
            display_path=display_path,
            field_base=field_base,
        )

    @staticmethod
    def _read_exact_prefix(stream: IO[bytes], size: int) -> bytes:
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _inspect_gzip(
        self,
        stream: IO[bytes],
        *,
        asset_index: int,
        logical_name: str,
        display_path: str,
        depth: int,
    ) -> None:
        first_member = 0

        def on_header(member_num: int, fname: str | None, fcomment: str | None) -> None:
            nonlocal first_member
            if first_member == 0:
                first_member = member_num
            if fname:
                _validate_archive_member_path(fname)
                self.session.scan_text(fname, field_name=f"asset[{asset_index}].member[{member_num}].name")
            if fcomment:
                self.session.scan_text(fcomment, field_name=f"asset[{asset_index}].member[{member_num}].meta")

        reader = _BoundedGzipReader(stream, self.budget, on_member_header=on_header)
        inner_name = _gzip_inner_name(logical_name)
        self._inspect_stream(
            io.BufferedReader(reader),
            asset_index=asset_index,
            logical_name=inner_name,
            display_path=display_path,
            field_base=f"asset[{asset_index}].member[{first_member or self.budget.members + 1}].content",
            depth=depth + 1,
        )

    def _inspect_zip(
        self,
        prefix: bytes,
        rest: IO[bytes],
        *,
        asset_index: int,
        display_path: str,
        depth: int,
        seekable_path: Path | None,
    ) -> None:
        if seekable_path is not None:
            zip_path = seekable_path
        else:
            self.budget.stage_seq += 1
            zip_path = self.stage_dir / f"stage-{self.budget.stage_seq}.zip"
        try:
            if seekable_path is None:
                with zip_path.open("wb") as staged:
                    staged.write(prefix)
                    while chunk := rest.read(_ARCHIVE_READ_CHUNK):
                        staged.write(chunk)
            with zipfile.ZipFile(zip_path, "r") as archive:
                if archive.comment:
                    try:
                        comment_text = archive.comment.decode("utf-8")
                    except UnicodeError:
                        raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.") from None
                    self.session.scan_text(comment_text, field_name=f"asset[{asset_index}].meta")
                for info in archive.infolist():
                    member_num = self.budget.charge_member()
                    _validate_archive_member_path(info.filename)
                    self.session.scan_text(
                        info.filename, field_name=f"asset[{asset_index}].member[{member_num}].name"
                    )
                    if info.comment:
                        try:
                            entry_comment = info.comment.decode("utf-8")
                        except UnicodeError:
                            raise PublishBlocked(
                                "OPSEC: release archive is damaged or unreadable; write refused."
                            ) from None
                        self.session.scan_text(
                            entry_comment, field_name=f"asset[{asset_index}].member[{member_num}].meta"
                        )
                    if info.flag_bits & 0x1:
                        raise PublishBlocked(
                            "OPSEC: release archive contains encrypted or unsupported member; write refused."
                        )
                    unix_mode = stat.S_IFMT(info.external_attr >> 16)
                    if unix_mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise PublishBlocked(
                            "OPSEC: release archive contains unsupported or unsafe member type; write refused."
                        )
                    if info.is_dir():
                        continue
                    with archive.open(info, "r") as raw_member:
                        bounded = _BoundedMemberReader(
                            raw_member, self.budget, expected_size=info.file_size, charge=True
                        )
                        self._inspect_stream(
                            io.BufferedReader(bounded),
                            asset_index=asset_index,
                            logical_name=info.filename,
                            display_path=f"{display_path}!{info.filename}",
                            field_base=f"asset[{asset_index}].member[{member_num}].content",
                            depth=depth + 1,
                        )
                _check_zip_layout(
                    zip_path, archive, lambda text: self.session.scan_text(text, field_name=f"asset[{asset_index}].meta")
                )
        except PublishBlocked:
            raise
        except (OSError, EOFError, ValueError, RuntimeError, NotImplementedError, struct.error, zlib.error, zipfile.BadZipFile):
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.") from None
        finally:
            if seekable_path is None:
                zip_path.unlink(missing_ok=True)

    def _inspect_tar(
        self,
        stream: IO[bytes],
        *,
        asset_index: int,
        display_path: str,
        depth: int,
    ) -> None:
        # bufsize=BLOCKSIZE ensures tarfile reads one 512-byte header/data block at a time so
        # no trailing non-zero bytes hide inside tarfile's internal record buffer.
        counted = _TarRecordReader(
            stream, self.budget, lambda text: self.session.scan_text(text, field_name=f"asset[{asset_index}].meta")
        )
        try:
            with tarfile.open(
                fileobj=counted, mode="r|", tarinfo=_StrictTarInfo, bufsize=tarfile.BLOCKSIZE
            ) as archive:
                for member in archive:
                    if member.sparse is not None or member.size != counted.physical_size:
                        raise PublishBlocked("OPSEC: sparse or resized tar member; write refused.")
                    member_num = self.budget.charge_member()
                    _validate_archive_member_path(member.name)
                    self.session.scan_text(
                        member.name, field_name=f"asset[{asset_index}].member[{member_num}].name"
                    )
                    for key, value in member.pax_headers.items():
                        field = f"asset[{asset_index}].member[{member_num}].meta"
                        self.session.scan_text(key, field_name=field)
                        self.session.scan_text(value, field_name=field)
                    for meta_value in (member.uname, member.gname):
                        if meta_value:
                            self.session.scan_text(
                                meta_value, field_name=f"asset[{asset_index}].member[{member_num}].meta"
                            )
                    if member.isdir():
                        continue
                    if not member.isreg():
                        raise PublishBlocked(
                            "OPSEC: release archive contains unsupported or unsafe member type; write refused."
                        )
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
                    with extracted:
                        bounded = _BoundedMemberReader(
                            extracted, self.budget, expected_size=member.size, charge=True
                        )
                        self._inspect_stream(
                            io.BufferedReader(bounded),
                            asset_index=asset_index,
                            logical_name=member.name,
                            display_path=f"{display_path}!{member.name}",
                            field_base=f"asset[{asset_index}].member[{member_num}].content",
                            depth=depth + 1,
                        )
                for key, value in archive.pax_headers.items():
                    self.session.scan_text(key, field_name=f"asset[{asset_index}].meta")
                    self.session.scan_text(value, field_name=f"asset[{asset_index}].meta")
        except PublishBlocked:
            raise
        except (OSError, EOFError, ValueError, tarfile.TarError):
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.") from None
        if counted.bytes_read < tarfile.BLOCKSIZE:
            raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")
        while trailing := counted.read(_ARCHIVE_READ_CHUNK):
            if any(trailing):
                raise PublishBlocked("OPSEC: release archive is damaged or unreadable; write refused.")

    def _inspect_leaf(
        self,
        prefix: bytes,
        rest: IO[bytes],
        *,
        logical_name: str,
        display_path: str,
        field_base: str,
    ) -> None:
        binary_kind = _match_allowed_binary(logical_name, prefix)
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        text_index = self.session.reserve_index()
        pending_text = ""
        line_offset = 0

        def drain_as_binary() -> None:
            if binary_kind is None:
                raise PublishBlocked("OPSEC: release asset contains disallowed non-text content; write refused.")
            while rest.read(_ARCHIVE_READ_CHUNK):
                pass
            self.binary_members.append(BinaryMember(path=display_path, kind=binary_kind))

        def feed_bytes(chunk: bytes, *, final: bool) -> bool:
            nonlocal pending_text, line_offset
            if b"\x00" in chunk:
                return False
            try:
                decoded = decoder.decode(chunk, final)
            except UnicodeError:
                return False
            if decoded:
                pending_text += decoded
            while len(pending_text) >= _STREAM_TEXT_CHUNK_CHARS:
                window = pending_text[:_STREAM_TEXT_CHUNK_CHARS]
                self.session.scan_normalized_window(
                    window, field_name=field_base, index=text_index, line_offset=line_offset
                )
                advance = _STREAM_TEXT_CHUNK_CHARS - _STREAM_TEXT_OVERLAP_CHARS
                line_offset += pending_text[:advance].count("\n")
                pending_text = pending_text[advance:]
            if final and pending_text:
                self.session.scan_normalized_window(
                    pending_text, field_name=field_base, index=text_index, line_offset=line_offset
                )
                pending_text = ""
            return True

        if not feed_bytes(prefix, final=False):
            drain_as_binary()
            return
        while chunk := rest.read(_ARCHIVE_READ_CHUNK):
            if not feed_bytes(chunk, final=False):
                drain_as_binary()
                return
        if not feed_bytes(b"", final=True):
            drain_as_binary()


def check_release_publish(
    destination: str,
    texts: Sequence[str],
    assets: Sequence[tuple[int, str, Path]],
    *,
    stage_dir: Path,
    environment: dict[str, str] | None = None,
    tooling: Path | None = None,
    log_path: Path | None = None,
    field_names: Sequence[str] | None = None,
    limits: ArchiveLimits | None = None,
) -> tuple[BinaryMember, ...]:
    """Scan release text fields and frozen release assets in one combined OPSEC session.

    Unpacks gzip, zip, wheel and tar archives (including nested archives) within fixed
    limits, refuses damaged archives, path traversal, unsafe member types and disallowed
    binaries, and returns every non-text member allowed by magic bytes.
    Archive structure, size and binary restrictions apply to private destinations
    too. Only the text matching policy depends on destination visibility.
    """
    session = _ScanSession(destination, environment=environment, tooling=tooling, log_path=log_path)
    effective_limits = limits or ArchiveLimits(
        max_unpacked_bytes=RELEASE_ARCHIVE_MAX_UNPACKED_BYTES,
        max_members=RELEASE_ARCHIVE_MAX_MEMBERS,
        max_depth=RELEASE_ARCHIVE_MAX_DEPTH,
    )
    budget = _ArchiveBudget(effective_limits)
    inspector = _ReleaseAssetInspector(session, budget, stage_dir)
    for index, text in enumerate(texts):
        name = field_names[index] if field_names and index < len(field_names) else None
        session.scan_text(text, field_name=name, index=index)
    for asset_index, public_name, frozen_path in assets:
        inspector.inspect_top_level(asset_index, public_name, frozen_path)
    session.finish()
    return tuple(inspector.binary_members)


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
