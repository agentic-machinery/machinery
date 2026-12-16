"""Bounded loopback-only browser verifier for Monitor page facts.

Compares declared source fixtures, actual observed HTTP responses, and rendered
visible DOM cells under finite budgets. Supports opt-in page verification today
and exposes :class:`CoveragePolicy`, :class:`PageFactSpec`, and
:data:`PAGE_TEMPLATES` for Monitor and KubeDojo coverage slices to activate
full-inventory enforcement.

Diagnostics stay safe and closed: receipts record application, canonical page,
row, fact, HTTP status, elapsed seconds, a closed ``reason_code``, and a short
detail string, never raw response bodies or host filesystem paths.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
import os
import re
import selectors
import shutil
import signal
import socket
import string
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from lu_machinery.api.route_contracts import _visible_text
from lu_machinery.common import json_depth

MANIFEST_SCHEMA_VERSION = "verify-pages-manifest.v1"
DEFAULT_PAGES_TOTAL_BUDGET_S = 60.0
DEFAULT_PAGE_BUDGET_S = 15.0
DEFAULT_PAGE_SETTLE_S = 3.0
MAX_BUDGET_S = 3600.0
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_MAX_RESPONSE_BYTES = 2_000_000
DEFAULT_MAX_WS_MESSAGE_BYTES = 8_000_000
BROWSER_BIN_ENV = "LU_VERIFY_BROWSER_BIN"
PROBE_HEADERS = MappingProxyType({"X-LU-Probe": "verify"})
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ALLOWED_VALUE_TYPES = frozenset({"text", "integer", "zero_or_positive", "enum", "freshness"})
_UNKNOWN_TOKENS = frozenset({"unknown", "unavailable", "n/a", "na", "—", "-", "?", "loading...", "loading…"})
_EMPTY_ZERO_TOKENS = frozenset({"", "—", "-", "none", "no data", "empty", "n/a", "na", "unknown", "unavailable"})
_SEGMENT_RE = re.compile(r"^([^.\[\]]+)(?:\[([^\]]+)\])?$")
_MAX_FORMAT_TEMPLATE_LEN = 256
_MAX_FORMAT_WIDTH = 64
_MAX_FORMAT_PRECISION = 32
_MAX_FORMAT_PLACEHOLDERS = 8
_MAX_FORMATTED_LEN = 1024
_FORMAT_SPEC_RE = re.compile(
    r"^(?:(?P<fill>.)?(?P<align>[<>=^]))?"
    r"(?P<sign>[+\- ])?(?P<z>z)?(?P<alt>#)?(?P<zero>0)?"
    r"(?P<width>[0-9]+)?(?P<grouping>[_,])?"
    r"(?:\.(?P<precision>[0-9]+))?"
    r"(?P<type>[bcdeEfFgGnosxX%])?$"
)

REASON_CODES = frozenset(
    {
        "",
        "missing_budget",
        "invalid_budget",
        "unregistered_template",
        "unmapped_enum",
        "expected_product_absent",
        "uncovered_contract_page",
        "missing_source",
        "source_response_mismatch",
        "unexpected_404",
        "unexpected_http_status",
        "non_loopback_navigation",
        "non_loopback_redirect",
        "redirect_limit_exceeded",
        "browser_unavailable",
        "browser_error",
        "browser_startup_timeout",
        "budget_exceeded",
        "page_timeout",
        "missing_row",
        "duplicate_row",
        "missing_cell",
        "hidden_cell",
        "clip_unobservable",
        "blank_cell",
        "known_to_unknown",
        "zero_to_empty",
        "stale_boundary",
        "failed_refresh",
        "stale_response_overwrite",
        "value_mismatch",
        "invalid_manifest",
    }
)


def _is_valid_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _safe_coord(value: Any, *, require_slash: bool = False) -> str | None:
    if not isinstance(value, str) or not value.strip() or not _is_valid_utf8(value):
        return None
    if require_slash and not value.startswith("/"):
        return None
    return value


class PageVerifyError(Exception):
    """Setup or contract failure with a closed ``reason_code`` and safe ``detail``."""

    def __init__(
        self,
        reason_code: str,
        detail: str,
        *,
        application: str | None = None,
        page: str | None = None,
        row: str | None = None,
        fact: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.reason_code = reason_code if reason_code in REASON_CODES else "invalid_manifest"
        self.detail = detail
        self.application = _safe_coord(application)
        self.page = _safe_coord(page, require_slash=True)
        self.row = _safe_coord(row)
        self.fact = _safe_coord(fact)


def _with_coords(
    exc: PageVerifyError,
    *,
    application: str | None = None,
    page: str | None = None,
    row: str | None = None,
    fact: str | None = None,
) -> PageVerifyError:
    return PageVerifyError(
        exc.reason_code,
        exc.detail,
        application=exc.application or _safe_coord(application),
        page=exc.page or _safe_coord(page, require_slash=True),
        row=exc.row or _safe_coord(row),
        fact=exc.fact or _safe_coord(fact),
    )


@dataclass(frozen=True)
class PageTemplate:
    """Registered page template contract that page specs may bind to."""

    name: str
    description: str
    allowed_value_types: frozenset[str] = _ALLOWED_VALUE_TYPES


PAGE_TEMPLATES: Mapping[str, PageTemplate] = MappingProxyType(
    {
        "machinery_home": PageTemplate(
            "machinery_home",
            "Machinery overview home (/machinery): alerts, capacity, projects, disk, working, queue.",
        ),
        "product_home": PageTemplate(
            "product_home",
            "Product overview home (/): headline stat cards, summary rows, and freshness indicator.",
        ),
        "table_rows": PageTemplate(
            "table_rows",
            "Keyed table rows backed by loopback JSON endpoints.",
        ),
        "stat_cards": PageTemplate(
            "stat_cards",
            "Named metric cards backed by loopback JSON endpoints.",
        ),
    }
)


@dataclass(frozen=True)
class PageBudgets:
    """Finite execution bounds required for every page verification run."""

    total_s: float = DEFAULT_PAGES_TOTAL_BUDGET_S
    per_page_s: float = DEFAULT_PAGE_BUDGET_S
    settle_s: float = DEFAULT_PAGE_SETTLE_S
    max_redirects: int = DEFAULT_MAX_REDIRECTS
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    def validate(self) -> PageBudgets:
        for name in ("total_s", "per_page_s", "settle_s"):
            val = getattr(self, name)
            if val is None:
                raise PageVerifyError("missing_budget", f"missing budget field {name}")
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise PageVerifyError("invalid_budget", f"budget {name} must be a finite positive number")
            try:
                fval = float(val)
            except OverflowError as exc:
                raise PageVerifyError("invalid_budget", f"budget {name} out of float range") from exc
            if not math.isfinite(fval) or fval <= 0 or fval > MAX_BUDGET_S:
                raise PageVerifyError(
                    "invalid_budget",
                    f"budget {name} must be a finite positive number <= {MAX_BUDGET_S:g}s",
                )
        for name in ("max_redirects", "max_response_bytes"):
            val = getattr(self, name)
            if val is None:
                raise PageVerifyError("missing_budget", f"missing budget field {name}")
            if isinstance(val, bool) or not isinstance(val, int) or val < (0 if name == "max_redirects" else 1):
                raise PageVerifyError("invalid_budget", f"budget {name} must be a valid integer")
        return PageBudgets(
            total_s=float(self.total_s),
            per_page_s=float(self.per_page_s),
            settle_s=float(self.settle_s),
            max_redirects=int(self.max_redirects),
            max_response_bytes=int(self.max_response_bytes),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_s": self.total_s,
            "per_page_s": self.per_page_s,
            "settle_s": self.settle_s,
            "max_redirects": self.max_redirects,
            "max_response_bytes": self.max_response_bytes,
        }


@dataclass(frozen=True)
class FreshnessSpec:
    """Stale boundary contract comparing source age/flag against visible markers."""

    age_pointer: str
    stale_after_s: float
    stale_flag_pointer: str = ""
    stale_attr: str = "stale"
    stale_markers: tuple[str, ...] = ("stale",)
    fresh_markers: tuple[str, ...] = ("updated", "fresh", "ok")
    inclusive: bool = False


@dataclass(frozen=True)
class RefreshAction:
    """Safe structured trigger for exercising refresh and out-of-order responses."""

    click_selector: str
    repeat_clicks: int = 1
    wait_endpoints: tuple[str, ...] = ()
    ready_selector: str = ""


def _empty_map() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True)
class FactExpectation:
    """One visible fact bound to its canonical row, cell selector, and JSON source."""

    row: str
    fact: str
    source_endpoint: str
    source_pointer: str
    row_selector: str
    cell_selector: str
    value_type: str = "text"
    enum_map: Mapping[str, str] = field(default_factory=_empty_map)
    allow_unknown: bool = False
    freshness: FreshnessSpec | None = None
    format_template: str | None = None
    expected_status: int = 200


@dataclass(frozen=True)
class PageFactSpec:
    """Contract for one canonical Monitor or product page."""

    application: str
    page: str
    template: str
    ready_selector: str
    facts: tuple[FactExpectation, ...]
    budgets: PageBudgets | None = None
    source_fixtures: Mapping[str, Any] = field(default_factory=_empty_map)
    expected_statuses: Mapping[str, int] = field(default_factory=_empty_map)
    refresh: RefreshAction | None = None


@dataclass(frozen=True)
class CoveragePolicy:
    """Coverage activation interface used by Monitor and KubeDojo slices.

    ``mode="opt_in"`` checks only registered/selected specs while still failing
    on missing expected inputs. ``mode="enforce_full_inventory"`` additionally
    requires every page returned by ``joined_contracts()`` (minus explicit
    ``exempt_pages``) to have a registered :class:`PageFactSpec`.
    """

    mode: Literal["opt_in", "enforce_full_inventory"] = "opt_in"
    expect_product: bool = False
    expected_product_application: str = "product"
    expected_product_pages: tuple[str, ...] = ("/",)
    selected_pages: tuple[str, ...] = ()
    exempt_pages: Mapping[str, str] = field(default_factory=_empty_map)


@dataclass(frozen=True)
class ObservedResponse:
    """One HTTP response captured by the browser in real execution."""

    request_id: str
    url: str
    path: str
    status: int | None
    headers: Mapping[str, str]
    body_text: str | None
    start_seq: int
    arrival_seq: int
    failed_reason: str = ""
    phase: Literal["initial", "refresh"] = "initial"


@dataclass(frozen=True)
class BlockedRequest:
    """A browser request or redirect refused by loopback enforcement."""

    reason_code: str
    is_redirect: bool


@dataclass(frozen=True)
class DomCellObservation:
    """Measured DOM state of one expected row/cell inside the live browser."""

    row_count: int
    cell_count: int
    visible: bool
    text: str
    dataset: Mapping[str, str]
    visibility_unknown: bool = False


@dataclass(frozen=True)
class ObservedPage:
    """Complete browser observation of one canonical page under finite budgets."""

    page: str
    final_url: str
    document_status: int | None
    elapsed_s: float
    responses: tuple[ObservedResponse, ...]
    initial_cells: tuple[DomCellObservation, ...]
    refresh_cells: tuple[DomCellObservation, ...] | None = None
    blocked_requests: tuple[BlockedRequest, ...] = ()
    redirect_count: int = 0
    initial_settled: bool = True
    refresh_clicked: bool = False
    refresh_settled: bool = True
    refresh_error: str = ""
    error_code: str = ""
    error_detail: str = ""


class BrowserAdapter(Protocol):
    """Pluggable real-browser execution boundary for page fact verification."""

    def __enter__(self) -> BrowserAdapter: ...
    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...
    def observe_page(
        self,
        base_url: str,
        spec: PageFactSpec,
        *,
        budgets: PageBudgets,
        deadline: float,
    ) -> ObservedPage: ...


def require_loopback_http(url: str) -> tuple[str, int, str]:
    """Validate an ``http`` loopback URL with no credentials."""
    if not isinstance(url, str):
        raise PageVerifyError("non_loopback_navigation", "URL must be an http loopback origin")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or 80
    except ValueError as exc:
        raise PageVerifyError("non_loopback_navigation", "URL must be a valid http loopback origin") from exc
    if parts.scheme != "http" or host not in _LOOPBACK or parts.username or parts.password:
        raise PageVerifyError("non_loopback_navigation", "URL must be an http loopback origin")
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return host, port, path


def _safe_origin(host: str, port: int) -> str:
    formatted_host = f"[{host}]" if ":" in host else host
    return f"http://{formatted_host}:{port}"


def _require_bool(raw: Mapping[str, Any], key: str, *, default: bool, label: str) -> bool:
    if key not in raw:
        return default
    val = raw[key]
    if not isinstance(val, bool):
        raise PageVerifyError("invalid_manifest", f"{label}.{key} must be a boolean")
    return val


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        fval = float(val)
    except OverflowError:
        return None
    return fval if math.isfinite(fval) else None


def _is_allowed_browser_url(url: str) -> bool:
    if url == "about:blank" or url == "data:," or url.startswith("data:image/"):
        return True
    try:
        require_loopback_http(url)
    except PageVerifyError:
        return False
    return True


def _url_path_and_query(url: str) -> tuple[str, str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "", ""
    path = parts.path or "/"
    full = f"{path}?{parts.query}" if parts.query else path
    return path, full


def _parse_budgets(raw: Any, *, required: bool) -> PageBudgets | None:
    if raw is None:
        if required:
            raise PageVerifyError("missing_budget", "page specification is missing budgets")
        return None
    if not isinstance(raw, Mapping):
        raise PageVerifyError("invalid_budget", "budgets must be an object")
    required_keys = ("total_s", "per_page_s", "settle_s", "max_redirects", "max_response_bytes")
    for key in required_keys:
        if key not in raw or raw[key] is None:
            raise PageVerifyError("missing_budget", f"missing budget field {key}")
    return PageBudgets(
        total_s=raw["total_s"],
        per_page_s=raw["per_page_s"],
        settle_s=raw["settle_s"],
        max_redirects=raw["max_redirects"],
        max_response_bytes=raw["max_response_bytes"],
    ).validate()


def _parse_freshness(raw: Any) -> FreshnessSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise PageVerifyError("invalid_manifest", "freshness must be an object")
    age_pointer = raw.get("age_pointer")
    stale_after_s = _finite_float(raw.get("stale_after_s"))
    if not isinstance(age_pointer, str) or not age_pointer:
        raise PageVerifyError("invalid_manifest", "freshness.age_pointer must be a non-empty string")
    if stale_after_s is None or stale_after_s < 0:
        raise PageVerifyError("invalid_manifest", "freshness.stale_after_s must be finite and >= 0")
    raw_stale_markers = raw.get("stale_markers", ["stale"])
    raw_fresh_markers = raw.get("fresh_markers", ["updated", "fresh", "ok"])
    if not isinstance(raw_stale_markers, list) or not all(isinstance(m, str) for m in raw_stale_markers):
        raise PageVerifyError("invalid_manifest", "freshness.stale_markers must be a list of strings")
    if not isinstance(raw_fresh_markers, list) or not all(isinstance(m, str) for m in raw_fresh_markers):
        raise PageVerifyError("invalid_manifest", "freshness.fresh_markers must be a list of strings")
    return FreshnessSpec(
        age_pointer=age_pointer,
        stale_after_s=stale_after_s,
        stale_flag_pointer=str(raw.get("stale_flag_pointer", "")),
        stale_attr=str(raw.get("stale_attr", "stale")),
        stale_markers=tuple(raw_stale_markers),
        fresh_markers=tuple(raw_fresh_markers),
        inclusive=_require_bool(raw, "inclusive", default=False, label="freshness"),
    )


def _parse_refresh(raw: Any) -> RefreshAction | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise PageVerifyError("invalid_manifest", "refresh must be an object")
    selector = raw.get("click_selector")
    if not isinstance(selector, str) or not selector.strip():
        raise PageVerifyError("invalid_manifest", "refresh.click_selector must be a non-empty selector")
    repeat = raw.get("repeat_clicks", 1)
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1 or repeat > 5:
        raise PageVerifyError("invalid_manifest", "refresh.repeat_clicks must be an integer between 1 and 5")
    raw_wait = raw.get("wait_endpoints", [])
    if not isinstance(raw_wait, list) or not all(isinstance(ep, str) and ep.strip() for ep in raw_wait):
        raise PageVerifyError("invalid_manifest", "refresh.wait_endpoints must be a list of non-empty strings")
    raw_ready = raw.get("ready_selector", "")
    if raw_ready is None:
        raw_ready = ""
    if not isinstance(raw_ready, str) or (raw_ready and not raw_ready.strip()):
        raise PageVerifyError("invalid_manifest", "refresh.ready_selector must be a string")
    return RefreshAction(
        click_selector=selector,
        repeat_clicks=repeat,
        wait_endpoints=tuple(raw_wait),
        ready_selector=raw_ready,
    )


_FORMATTER = string.Formatter()


def _validate_format_template_syntax(template: str) -> int:
    if len(template) > _MAX_FORMAT_TEMPLATE_LEN:
        raise PageVerifyError("invalid_manifest", "fact.format_template exceeds maximum length")
    try:
        parsed = list(_FORMATTER.parse(template))
    except ValueError as exc:
        raise PageVerifyError("invalid_manifest", "fact.format_template has invalid format syntax") from exc
    placeholders = 0
    literal_len = 0
    estimated_fields = 0
    for literal, field_name, format_spec, conversion in parsed:
        literal_len += len(literal)
        if field_name is None:
            continue
        placeholders += 1
        if placeholders > _MAX_FORMAT_PLACEHOLDERS:
            raise PageVerifyError("invalid_manifest", "fact.format_template has too many placeholders")
        if field_name != "value":
            raise PageVerifyError("invalid_manifest", "fact.format_template may only reference {value}")
        if conversion not in (None, "s", "r", "a"):
            raise PageVerifyError("invalid_manifest", "fact.format_template uses an unsupported conversion")
        width_val = 0
        prec_val = 0
        if format_spec:
            try:
                nested = list(_FORMATTER.parse(format_spec))
            except ValueError as exc:
                raise PageVerifyError("invalid_manifest", "fact.format_template has invalid format_spec") from exc
            if any(nested_field is not None for _, nested_field, _, _ in nested):
                raise PageVerifyError("invalid_manifest", "fact.format_template must not nest placeholders")
            match = _FORMAT_SPEC_RE.fullmatch(format_spec)
            if match is None:
                raise PageVerifyError("invalid_manifest", "fact.format_template has unsupported format_spec")
            raw_width = match.group("width")
            raw_prec = match.group("precision")
            if raw_width is not None:
                width_val = int(raw_width)
                if width_val > _MAX_FORMAT_WIDTH:
                    raise PageVerifyError("invalid_manifest", "fact.format_template width exceeds maximum bound")
            if raw_prec is not None:
                prec_val = int(raw_prec)
                if prec_val > _MAX_FORMAT_PRECISION:
                    raise PageVerifyError("invalid_manifest", "fact.format_template precision exceeds maximum bound")
        estimated_fields += max(width_val, prec_val + 8, 1)
    if literal_len + estimated_fields > _MAX_FORMATTED_LEN:
        raise PageVerifyError("invalid_manifest", "fact.format_template expansion exceeds maximum bound")
    return placeholders


def _validate_format_template(template: str, value_type: str) -> None:
    _validate_format_template_syntax(template)
    sample: Any = 0 if value_type in ("integer", "zero_or_positive") else "sample"
    try:
        rendered = template.format(value=sample)
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, MemoryError) as exc:
        raise PageVerifyError("invalid_manifest", "fact.format_template is invalid for fact value_type") from exc
    if len(rendered) > _MAX_FORMATTED_LEN:
        raise PageVerifyError("invalid_manifest", "fact.format_template expansion exceeds maximum bound")


def parse_manifest(
    document: Mapping[str, Any],
) -> tuple[tuple[PageFactSpec, ...], PageBudgets, CoveragePolicy]:
    """Parse a ``verify-pages-manifest.v1`` mapping into validated specs, budgets, and policy."""
    if not isinstance(document, Mapping):
        raise PageVerifyError("invalid_manifest", "manifest must be a JSON object")
    if document.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise PageVerifyError("invalid_manifest", f"manifest schema_version must be {MANIFEST_SCHEMA_VERSION}")
    budgets = _parse_budgets(document.get("budgets"), required=True)
    assert budgets is not None
    raw_pages = document.get("pages")
    if not isinstance(raw_pages, list) or not raw_pages:
        raise PageVerifyError("invalid_manifest", "manifest pages must be a non-empty list")
    specs: list[PageFactSpec] = []
    for entry in raw_pages:
        if not isinstance(entry, Mapping):
            raise PageVerifyError("invalid_manifest", "each page entry must be an object")
        app = entry.get("application")
        page = entry.get("page")
        app_coord = _safe_coord(app)
        page_coord = _safe_coord(page, require_slash=True)
        try:
            template = entry.get("template")
            ready = entry.get("ready_selector")
            if not all(isinstance(v, str) and v.strip() and _is_valid_utf8(v) for v in (app, page, template, ready)):
                raise PageVerifyError("invalid_manifest", "page entry requires application, page, template, ready_selector")
            assert isinstance(app, str) and isinstance(page, str) and isinstance(template, str) and isinstance(ready, str)
            if not page.startswith("/"):
                raise PageVerifyError("invalid_manifest", "canonical page must start with /")
            page_budgets = _parse_budgets(entry.get("budgets"), required=False) if "budgets" in entry else None
            raw_facts = entry.get("facts")
            if not isinstance(raw_facts, list) or not raw_facts:
                raise PageVerifyError("invalid_manifest", "page entry requires a non-empty facts list")
            facts: list[FactExpectation] = []
            for rf in raw_facts:
                if not isinstance(rf, Mapping):
                    raise PageVerifyError("invalid_manifest", "each fact must be an object")
                row_coord = _safe_coord(rf.get("row"))
                fact_coord = _safe_coord(rf.get("fact"))
                try:
                    for key in ("row", "fact", "source_endpoint", "source_pointer", "row_selector", "cell_selector"):
                        raw_val = rf.get(key)
                        if not isinstance(raw_val, str) or not raw_val.strip() or not _is_valid_utf8(raw_val):
                            raise PageVerifyError("invalid_manifest", f"fact requires non-empty UTF-8 {key}")
                    vtype = str(rf.get("value_type", "text"))
                    if vtype not in _ALLOWED_VALUE_TYPES:
                        raise PageVerifyError("invalid_manifest", "unsupported fact value_type")
                    raw_enum = rf.get("enum_map", {})
                    if not isinstance(raw_enum, Mapping):
                        raise PageVerifyError("invalid_manifest", "fact.enum_map must be an object")
                    exp_status = rf.get("expected_status", 200)
                    if isinstance(exp_status, bool) or not isinstance(exp_status, int) or exp_status < 100 or exp_status > 599:
                        raise PageVerifyError("invalid_manifest", "fact.expected_status must be an HTTP status integer")
                    fmt = rf.get("format_template")
                    if fmt is not None:
                        if not isinstance(fmt, str) or not _is_valid_utf8(fmt):
                            raise PageVerifyError("invalid_manifest", "fact.format_template must be a valid UTF-8 string")
                        _validate_format_template(fmt, vtype)
                    facts.append(
                        FactExpectation(
                            row=str(rf["row"]),
                            fact=str(rf["fact"]),
                            source_endpoint=str(rf["source_endpoint"]),
                            source_pointer=str(rf["source_pointer"]),
                            row_selector=str(rf["row_selector"]),
                            cell_selector=str(rf["cell_selector"]),
                            value_type=vtype,
                            enum_map=MappingProxyType({str(k): str(v) for k, v in raw_enum.items()}),
                            allow_unknown=_require_bool(rf, "allow_unknown", default=False, label="fact"),
                            freshness=_parse_freshness(rf.get("freshness")),
                            format_template=fmt,
                            expected_status=exp_status,
                        )
                    )
                except PageVerifyError as exc:
                    raise _with_coords(exc, application=app_coord, page=page_coord, row=row_coord, fact=fact_coord) from exc
            raw_fixtures = entry.get("source_fixtures", {})
            if not isinstance(raw_fixtures, Mapping):
                raise PageVerifyError("invalid_manifest", "source_fixtures must be an object")
            raw_statuses = entry.get("expected_statuses", {})
            if not isinstance(raw_statuses, Mapping):
                raise PageVerifyError("invalid_manifest", "expected_statuses must be an object")
            parsed_statuses: dict[str, int] = {}
            for ep, code in raw_statuses.items():
                if not isinstance(ep, str) or isinstance(code, bool) or not isinstance(code, int) or not 100 <= code <= 599:
                    raise PageVerifyError("invalid_manifest", "expected_statuses must map endpoints to HTTP status ints")
                parsed_statuses[ep] = code
            specs.append(
                PageFactSpec(
                    application=app,
                    page=page,
                    template=template,
                    ready_selector=ready,
                    facts=tuple(facts),
                    budgets=page_budgets,
                    source_fixtures=MappingProxyType(dict(raw_fixtures)),
                    expected_statuses=MappingProxyType(parsed_statuses),
                    refresh=_parse_refresh(entry.get("refresh")),
                )
            )
        except PageVerifyError as exc:
            raise _with_coords(exc, application=app_coord, page=page_coord) from exc
    raw_cov = document.get("coverage", {})
    if not isinstance(raw_cov, Mapping):
        raise PageVerifyError("invalid_manifest", "coverage must be an object")
    mode = raw_cov.get("mode", "opt_in")
    if mode not in ("opt_in", "enforce_full_inventory"):
        raise PageVerifyError("invalid_manifest", "coverage.mode must be opt_in or enforce_full_inventory")
    raw_exp_pages = raw_cov.get("expected_product_pages", ["/"])
    raw_sel_pages = raw_cov.get("selected_pages", [])
    raw_exempt = raw_cov.get("exempt_pages", {})
    raw_exp_app = raw_cov.get("expected_product_application", "product")
    if not isinstance(raw_exp_app, str) or not raw_exp_app.strip() or not _is_valid_utf8(raw_exp_app):
        raise PageVerifyError("invalid_manifest", "coverage.expected_product_application must be a valid UTF-8 string")
    if not isinstance(raw_exp_pages, list) or not all(isinstance(p, str) and _is_valid_utf8(p) for p in raw_exp_pages):
        raise PageVerifyError("invalid_manifest", "coverage.expected_product_pages must be a list of UTF-8 strings")
    if not isinstance(raw_sel_pages, list) or not all(isinstance(p, str) and _is_valid_utf8(p) for p in raw_sel_pages):
        raise PageVerifyError("invalid_manifest", "coverage.selected_pages must be a list of UTF-8 strings")
    if not isinstance(raw_exempt, Mapping) or not all(
        isinstance(k, str) and _is_valid_utf8(k) and isinstance(v, str) and _is_valid_utf8(v)
        for k, v in raw_exempt.items()
    ):
        raise PageVerifyError("invalid_manifest", "coverage.exempt_pages must map UTF-8 page paths to UTF-8 strings")
    policy = CoveragePolicy(
        mode=mode,
        expect_product=_require_bool(raw_cov, "expect_product", default=False, label="coverage"),
        expected_product_application=raw_exp_app,
        expected_product_pages=tuple(raw_exp_pages),
        selected_pages=tuple(raw_sel_pages),
        exempt_pages=MappingProxyType(dict(raw_exempt)),
    )
    return tuple(specs), budgets, policy


def load_manifest(path: Path) -> tuple[tuple[PageFactSpec, ...], PageBudgets, CoveragePolicy]:
    """Load and validate a bounded JSON page-fact manifest from disk."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PageVerifyError("invalid_manifest", "page manifest unreadable") from exc
    if len(raw) > DEFAULT_MAX_RESPONSE_BYTES:
        raise PageVerifyError("invalid_manifest", "page manifest exceeds size limit")
    try:
        document = json_depth.loads(raw.decode("utf-8"), max_depth=512)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PageVerifyError("invalid_manifest", "page manifest is not valid JSON") from exc
    return parse_manifest(document)


def default_machinery_specs() -> tuple[PageFactSpec, ...]:
    """Built-in opt-in machinery home spec (``/machinery``) for live runs without a manifest."""
    return (
        PageFactSpec(
            application="machinery",
            page="/machinery",
            template="machinery_home",
            ready_selector="#chips a.chip[href='#working'] b",
            facts=(
                FactExpectation(
                    row="working",
                    fact="active_agents",
                    source_endpoint="/api/delegate/active?view=monitor",
                    source_pointer="count:tasks",
                    row_selector="#chips a.chip[href='#working']",
                    cell_selector="b",
                    value_type="zero_or_positive",
                ),
            ),
            budgets=PageBudgets(),
        ),
    )


def resolve_pointer(document: Any, pointer: str) -> tuple[bool, Any]:
    """Resolve a dotted/keyed/aggregate pointer against a decoded JSON document."""
    if pointer.startswith("count:"):
        found, target = resolve_pointer(document, pointer[len("count:") :])
        if not found or not isinstance(target, list):
            return False, None
        return True, len(target)
    if pointer.startswith("sum:"):
        expr = pointer[len("sum:") :]
        list_path, sep, field_path = expr.partition(".")
        if not sep or not list_path or not field_path:
            return False, None
        found, items = resolve_pointer(document, list_path)
        if not found or not isinstance(items, list):
            return False, None
        total: int | float = 0
        for item in items:
            item_found, val = resolve_pointer(item, field_path)
            if not item_found or isinstance(val, bool) or not isinstance(val, (int, float)):
                return False, None
            total += val
        return True, total

    current: Any = document
    for part in pointer.split("."):
        match = _SEGMENT_RE.fullmatch(part)
        if match is None:
            return False, None
        key, selector = match.group(1), match.group(2)
        if not isinstance(current, Mapping) or key not in current:
            return False, None
        current = current[key]
        if selector is None:
            continue
        if not isinstance(current, list):
            return False, None
        if "=" in selector:
            fk, fv = selector.split("=", 1)
            matched = [item for item in current if isinstance(item, Mapping) and str(item.get(fk, "")) == fv]
            if len(matched) != 1:
                return False, None
            current = matched[0]
        else:
            try:
                idx = int(selector)
            except ValueError:
                return False, None
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
    return True, current


def _find_browser_binary() -> str | None:
    configured = os.environ.get(BROWSER_BIN_ENV, "").strip()
    if configured:
        path = Path(configured)
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    fallback = Path("/opt/google/chrome/chrome")
    return str(fallback) if fallback.is_file() and os.access(fallback, os.X_OK) else None


class _LoopbackWebSocket:
    """Minimal RFC 6455 client restricted to loopback DevTools endpoints."""

    def __init__(self, ws_url: str, *, deadline: float, max_message_bytes: int = DEFAULT_MAX_WS_MESSAGE_BYTES) -> None:
        try:
            parts = urlsplit(ws_url)
            ws_port = parts.port
        except ValueError as exc:
            raise PageVerifyError("browser_error", "DevTools URL is malformed") from exc
        if parts.scheme != "ws" or parts.hostname != "127.0.0.1" or not ws_port:
            raise PageVerifyError("browser_error", "DevTools URL is not loopback")
        self._max_bytes = max_message_bytes
        remaining = min(deadline - time.monotonic(), MAX_BUDGET_S)
        if remaining <= 0:
            raise TimeoutError("deadline expired before DevTools connect")
        self._sock = socket.create_connection(("127.0.0.1", ws_port), timeout=remaining)
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parts.path or "/"
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{ws_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        header = self._read_until(b"\r\n\r\n", deadline=deadline)
        lines = header.decode("latin1").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            self.close()
            raise PageVerifyError("browser_error", "DevTools WebSocket handshake failed")
        # RFC 6455 section 1.3 mandates SHA-1 for the Sec-WebSocket-Accept handshake header (non-cryptographic).
        digest = hashlib.sha1((key + _WS_MAGIC).encode("ascii"), usedforsecurity=False).digest()  # nosemgrep: python.lang.security.insecure-hash-algorithm-sha1
        expected = base64.b64encode(digest).decode("ascii")
        headers = {k.strip().lower(): v.strip() for line in lines[1:] if ":" in line for k, v in [line.split(":", 1)]}
        if headers.get("sec-websocket-accept") != expected:
            self.close()
            raise PageVerifyError("browser_error", "DevTools WebSocket accept mismatch")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()

    def _fill(self, deadline: float) -> None:
        remaining = min(deadline - time.monotonic(), MAX_BUDGET_S)
        if remaining <= 0:
            raise TimeoutError("deadline expired")
        with selectors.DefaultSelector() as selector:
            selector.register(self._sock, selectors.EVENT_READ)
            if not selector.select(remaining):
                raise TimeoutError("deadline expired")
        chunk = self._sock.recv(65536)
        if not chunk:
            raise EOFError("DevTools connection closed")
        self._buf.extend(chunk)

    def _read_exact(self, count: int, *, deadline: float) -> bytes:
        while len(self._buf) < count:
            self._fill(deadline)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def _read_until(self, marker: bytes, *, deadline: float) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                out = bytes(self._buf[:idx])
                del self._buf[: idx + len(marker)]
                return out
            if len(self._buf) > 65536:
                raise PageVerifyError("browser_error", "DevTools handshake header too large")
            self._fill(deadline)

    def _send_frame(self, opcode: int, payload: bytes, *, deadline: float) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        length = len(payload)
        frame = bytearray([0x80 | opcode])
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.extend([0x80 | 126, *struct.pack("!H", length)])
        else:
            frame.extend([0x80 | 127, *struct.pack("!Q", length)])
        frame.extend(mask)
        frame.extend(masked)
        # A browser that stops reading must not hold a write past the caller's phase deadline.
        remaining = min(deadline - time.monotonic(), MAX_BUDGET_S)
        if remaining <= 0:
            raise TimeoutError("deadline expired before DevTools write")
        self._sock.settimeout(remaining)
        self._sock.sendall(frame)

    def send_text(self, text: str, *, deadline: float) -> None:
        self._send_frame(0x1, text.encode("utf-8"), deadline=deadline)

    def recv_text(self, *, deadline: float) -> str:
        fragments: list[bytes] = []
        total = 0
        while True:
            b1, b2 = self._read_exact(2, deadline=deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline=deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline=deadline))[0]
            mask = self._read_exact(4, deadline=deadline) if masked else b""
            if total + length > self._max_bytes:
                raise PageVerifyError("browser_error", "DevTools message exceeded size budget")
            payload = self._read_exact(length, deadline=deadline)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:
                self._send_frame(0xA, payload, deadline=deadline)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise EOFError("DevTools socket closed")
            fragments.append(payload)
            total += len(payload)
            if fin:
                return b"".join(fragments).decode("utf-8")


_DOM_MEASURE_JS = """(facts) => {
  function isOverflowClipping(cs) {
    const ov = [cs.overflow, cs.overflowX, cs.overflowY];
    return ov.some(v => v === "hidden" || v === "clip" || v === "scroll" || v === "auto");
  }
  function parseClipLen(raw, refPx) {
    const s = String(raw || "").trim();
    if (s === "0") return 0;
    if (s.endsWith("px")) {
      const v = Number(s.slice(0, -2));
      return Number.isFinite(v) ? v : null;
    }
    if (s.endsWith("%")) {
      const v = Number(s.slice(0, -1));
      return Number.isFinite(v) ? (v / 100) * refPx : null;
    }
    return null;
  }
  function evalClipPath(cpRaw, box) {
    const cp = String(cpRaw || "none").trim();
    if (!cp || cp === "none") return {kind: "none"};
    const insetMatch = cp.match(/^inset\\(\\s*([^)]+?)(?:\\s+round\\s+[^)]+)?\\s*\\)$/i);
    if (insetMatch) {
      const parts = insetMatch[1].trim().split(/\\s+/);
      if (parts.length < 1 || parts.length > 4) return {kind: "unknown"};
      const topS = parts[0];
      const rightS = parts.length >= 2 ? parts[1] : parts[0];
      const bottomS = parts.length >= 3 ? parts[2] : parts[0];
      const leftS = parts.length === 4 ? parts[3] : rightS;
      const t = parseClipLen(topS, box.height);
      const r = parseClipLen(rightS, box.width);
      const b = parseClipLen(bottomS, box.height);
      const l = parseClipLen(leftS, box.width);
      if (t === null || r === null || b === null || l === null) return {kind: "unknown"};
      const left = box.left + l;
      const right = box.right - r;
      const top = box.top + t;
      const bottom = box.bottom - b;
      if (right <= left || bottom <= top) return {kind: "empty"};
      return {kind: "rect", left, right, top, bottom};
    }
    if (/^(?:circle|ellipse)\\(\\s*0(?:px|%|em|rem|vw|vh)?(?:\\s+0(?:px|%|em|rem|vw|vh)?)?(?:\\s+at\\s+[^)]+)?\\s*\\)$/i.test(cp)) {
      return {kind: "empty"};
    }
    return {kind: "unknown"};
  }
  function evalLegacyClip(clipRaw, pos, box) {
    const c = String(clipRaw || "auto").trim();
    if (!c || c === "auto") return {kind: "none"};
    if (pos !== "absolute" && pos !== "fixed") return {kind: "none"};
    const m = c.match(/^rect\\(\\s*([^,]+),\\s*([^,]+),\\s*([^,]+),\\s*([^)]+)\\s*\\)$/i);
    if (!m) return {kind: "unknown"};
    const t = m[1].trim() === "auto" ? 0 : parseClipLen(m[1], box.height);
    const r = m[2].trim() === "auto" ? box.width : parseClipLen(m[2], box.width);
    const b = m[3].trim() === "auto" ? box.height : parseClipLen(m[3], box.height);
    const l = m[4].trim() === "auto" ? 0 : parseClipLen(m[4], box.width);
    if (t === null || r === null || b === null || l === null) return {kind: "unknown"};
    const left = box.left + l;
    const right = box.left + r;
    const top = box.top + t;
    const bottom = box.top + b;
    if (right <= left || bottom <= top) return {kind: "empty"};
    return {kind: "rect", left, right, top, bottom};
  }
  function measureVisibility(el, rawText) {
    if (!el || !el.isConnected) return {visible: false, visibility_unknown: false};
    const rect = el.getBoundingClientRect();
    let visLeft = rect.left;
    let visRight = rect.right;
    let visTop = rect.top;
    let visBottom = rect.bottom;
    let indeterminate = false;
    const hasText = rawText.trim().length > 0;
    let node = el;
    while (node && node.nodeType === 1) {
      if (node.hidden) return {visible: false, visibility_unknown: false};
      if (node.getAttribute("aria-hidden") === "true") return {visible: false, visibility_unknown: false};
      if (node.tagName === "DETAILS" && !node.open && !el.closest("summary")) return {visible: false, visibility_unknown: false};
      const cs = window.getComputedStyle(node);
      if (!cs || cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse") {
        return {visible: false, visibility_unknown: false};
      }
      if (parseFloat(cs.opacity) === 0) return {visible: false, visibility_unknown: false};
      const aRect = node.getBoundingClientRect();
      if (node !== el && isOverflowClipping(cs)) {
        if (aRect.width <= 0 || aRect.height <= 0) return {visible: false, visibility_unknown: false};
        visLeft = Math.max(visLeft, aRect.left);
        visRight = Math.min(visRight, aRect.right);
        visTop = Math.max(visTop, aRect.top);
        visBottom = Math.min(visBottom, aRect.bottom);
        if (hasText && (visRight <= visLeft || visBottom <= visTop)) {
          return {visible: false, visibility_unknown: false};
        }
      }
      for (const res of [evalClipPath(cs.clipPath, aRect), evalLegacyClip(cs.clip, cs.position, aRect)]) {
        if (res.kind === "empty") return {visible: false, visibility_unknown: false};
        if (res.kind === "unknown") {
          indeterminate = true;
        } else if (res.kind === "rect") {
          visLeft = Math.max(visLeft, res.left);
          visRight = Math.min(visRight, res.right);
          visTop = Math.max(visTop, res.top);
          visBottom = Math.min(visBottom, res.bottom);
          if (hasText && (visRight <= visLeft || visBottom <= visTop)) {
            return {visible: false, visibility_unknown: false};
          }
        }
      }
      node = node.parentElement;
    }
    const cs = window.getComputedStyle(el);
    if (rect.width <= 1 && rect.height <= 1 && (isOverflowClipping(cs) || (cs.clip && cs.clip !== "auto") || (cs.clipPath && cs.clipPath !== "none"))) {
      return {visible: false, visibility_unknown: false};
    }
    if (hasText) {
      if (rect.width <= 0 || rect.height <= 0) return {visible: false, visibility_unknown: false};
      if (visRight <= visLeft || visBottom <= visTop) return {visible: false, visibility_unknown: false};
      if (visRight <= 0 || visBottom <= 0) return {visible: false, visibility_unknown: false};
    }
    if (indeterminate) return {visible: false, visibility_unknown: true};
    return {visible: true, visibility_unknown: false};
  }
  return facts.map((item) => {
    const rows = Array.from(document.querySelectorAll(item.row_selector));
    if (rows.length !== 1) {
      return {row_count: rows.length, cell_count: 0, visible: false, visibility_unknown: false, text: "", dataset: {}};
    }
    const row = rows[0];
    const cells = item.cell_selector === ":self"
      ? [row]
      : Array.from(row.querySelectorAll(item.cell_selector));
    if (cells.length !== 1) {
      return {row_count: 1, cell_count: cells.length, visible: false, visibility_unknown: false, text: "", dataset: {}};
    }
    const cell = cells[0];
    const ds = {};
    if (cell.dataset) {
      for (const [k, v] of Object.entries(cell.dataset)) ds[k] = String(v);
    }
    const rawText = String(cell.innerText ?? cell.textContent ?? "");
    const vis = measureVisibility(cell, rawText);
    return {
      row_count: 1,
      cell_count: 1,
      visible: vis.visible,
      visibility_unknown: vis.visibility_unknown,
      text: rawText,
      dataset: ds,
    };
  });
}"""


def _drain_stream(stream: Any) -> None:
    try:
        while stream.read(4096):
            pass
    except OSError:
        pass


_PROXY_ENV_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"})
_TEARDOWN_GRACE_S = 0.5


class ChromeCdpAdapter:
    """Real sandboxed headless Chrome CDP driver with process-wide loopback egress restriction.

    Enforces loopback-only traffic across all targets/workers via Chrome's
    host-resolver rules, blackhole proxy for non-loopback destinations, scrubbed
    proxy environment, and CDP ``Fetch.enable`` + ``Target.setAutoAttach``.
    Startup (launch, DevTools announcement, WebSocket handshake) is bounded only
    by the run's total ``deadline``, the one declared limit for the whole run;
    expiry there is ``browser_startup_timeout``. Process teardown uses a bounded
    ``_TEARDOWN_GRACE_S`` SIGTERM/SIGKILL grace window.
    """

    def __init__(self, *, deadline: float, browser_bin: str | None = None) -> None:
        self._browser_bin = browser_bin or _find_browser_binary()
        self._deadline = deadline
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._ws: _LoopbackWebSocket | None = None
        self._next_id = 0
        self._pending_events: list[dict[str, Any]] = []

    def __enter__(self) -> ChromeCdpAdapter:
        if not self._browser_bin:
            raise PageVerifyError("browser_unavailable", "headless browser binary not found")
        deadline = self._deadline
        if deadline <= time.monotonic():
            raise PageVerifyError("budget_exceeded", "total budget exhausted before browser startup")
        tmp_base = "/tmp" if Path("/tmp").is_dir() and len(tempfile.gettempdir()) > 40 else None
        self._tmp = tempfile.TemporaryDirectory(dir=tmp_base, prefix="lu_vp_")
        udir = Path(self._tmp.name) / "u"
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in _PROXY_ENV_KEYS
        }
        env.update(
            {
                "TMPDIR": self._tmp.name,
                "XDG_CONFIG_HOME": self._tmp.name,
                "XDG_CACHE_HOME": self._tmp.name,
            }
        )
        try:
            self._proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                [
                    self._browser_bin,
                    "--headless=new",
                    "--disable-gpu",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost , EXCLUDE ::1",
                    "--proxy-server=http://127.0.0.1:0",
                    "--proxy-bypass-list=127.0.0.1;localhost;[::1]",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--disable-quic",
                    f"--user-data-dir={udir}",
                    "--remote-debugging-port=0",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            self.__exit__(None, None, None)
            raise PageVerifyError("browser_unavailable", "failed to launch sandboxed headless browser") from exc

        ws_url = self._read_devtools_url(deadline)
        if self._proc.stderr is not None:
            threading.Thread(target=_drain_stream, args=(self._proc.stderr,), daemon=True).start()
        try:
            self._ws = _LoopbackWebSocket(ws_url, deadline=deadline)
        except TimeoutError as exc:
            self.__exit__(None, None, None)
            raise PageVerifyError(
                "browser_startup_timeout", "total budget expired during the browser DevTools handshake"
            ) from exc
        except (OSError, EOFError) as exc:
            self.__exit__(None, None, None)
            raise PageVerifyError("browser_error", "DevTools connection failed during browser startup") from exc
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def _read_devtools_url(self, deadline: float) -> str:
        assert self._proc is not None and self._proc.stderr is not None
        fd = self._proc.stderr.fileno()
        buf = b""
        pattern = re.compile(rb"DevTools listening on (ws://127\.0\.0\.1:\d+/devtools/browser/\S+)")
        timed_out = False
        while True:
            remaining = min(deadline - time.monotonic(), MAX_BUDGET_S)
            if remaining <= 0:
                timed_out = True
                break
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                if not selector.select(remaining):
                    timed_out = True
                    break
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf += chunk
            match = pattern.search(buf)
            if match:
                return match.group(1).decode("ascii")
        self.__exit__(None, None, None)
        if timed_out:
            raise PageVerifyError(
                "browser_startup_timeout", "total budget expired waiting for the browser DevTools announcement"
            )
        raise PageVerifyError("browser_unavailable", "sandboxed headless browser exited before exposing DevTools")

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None
        if self._proc is not None:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
                self._proc.wait(timeout=_TEARDOWN_GRACE_S)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                    self._proc.wait(timeout=_TEARDOWN_GRACE_S)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._proc = None
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def _send(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        deadline: float,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        assert self._ws is not None
        self._next_id += 1
        call_id = self._next_id
        payload: dict[str, Any] = {"id": call_id, "method": method}
        if params is not None:
            payload["params"] = dict(params)
        if session_id is not None:
            payload["sessionId"] = session_id
        self._ws.send_text(json.dumps(payload), deadline=deadline)
        while True:
            raw = self._ws.recv_text(deadline=deadline)
            try:
                msg = json_depth.loads(raw, max_depth=512)
            except (ValueError, RecursionError) as exc:
                raise PageVerifyError("browser_error", "DevTools frame was not valid JSON") from exc
            if not isinstance(msg, dict):
                raise PageVerifyError("browser_error", "DevTools frame was not a JSON object")
            if msg.get("id") == call_id:
                if "error" in msg:
                    raise PageVerifyError("browser_error", f"CDP {method} failed")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}
            if "method" in msg or "id" in msg:
                if on_event is not None:
                    on_event(msg)
                else:
                    self._pending_events.append(msg)

    def _pump_once(self, *, deadline: float, on_event: Callable[[dict[str, Any]], None]) -> bool:
        assert self._ws is not None
        if self._pending_events:
            on_event(self._pending_events.pop(0))
            return True
        try:
            raw = self._ws.recv_text(deadline=deadline)
        except TimeoutError:
            return False
        try:
            msg = json_depth.loads(raw, max_depth=512)
        except (ValueError, RecursionError) as exc:
            raise PageVerifyError("browser_error", "DevTools event was not valid JSON") from exc
        if isinstance(msg, dict) and ("method" in msg or "id" in msg):
            on_event(msg)
        return True

    def observe_page(
        self,
        base_url: str,
        spec: PageFactSpec,
        *,
        budgets: PageBudgets,
        deadline: float,
    ) -> ObservedPage:
        started = time.monotonic()
        require_loopback_http(base_url)
        if not spec.page.startswith("/") or spec.page.startswith("//"):
            raise PageVerifyError("non_loopback_navigation", "canonical page must be an origin-relative path")
        target_url = base_url.rstrip("/") + spec.page
        require_loopback_http(target_url)
        if spec.refresh is not None and not (1 <= spec.refresh.repeat_clicks <= 5):
            raise PageVerifyError("invalid_manifest", "refresh.repeat_clicks must be between 1 and 5")
        page_deadline = min(deadline, started + budgets.per_page_s)
        if page_deadline <= time.monotonic():
            return ObservedPage(
                page=spec.page,
                final_url=base_url.rstrip("/") + spec.page,
                document_status=None,
                elapsed_s=0.0,
                responses=(),
                initial_cells=(),
                error_code="budget_exceeded",
                error_detail="total budget exhausted before page navigation",
            )

        target_id: str | None = None
        session_id: str | None = None
        child_sessions: set[str] = set()
        pending_child_init: dict[str, set[int]] = {}
        child_init_cmds: dict[int, tuple[str, str]] = {}
        child_setup_error = ""
        blocked: list[BlockedRequest] = []
        seen_network_ids: set[str] = set()
        redirect_roots: dict[str, str] = {}
        redirect_counts: dict[str, int] = {}
        total_redirects = 0
        start_seq = 0
        arrival_seq = 0
        req_meta: dict[str, dict[str, Any]] = {}
        in_flight: set[str] = set()
        finished_ids: list[str] = []
        responses_by_id: dict[str, ObservedResponse] = {}
        load_fired = False
        nav_failed = False
        document_request_id: str | None = None
        document_status: int | None = None
        final_url = base_url.rstrip("/") + spec.page
        current_phase: Literal["initial", "refresh"] = "initial"

        def ordered_responses() -> tuple[ObservedResponse, ...]:
            return tuple(sorted(responses_by_id.values(), key=lambda r: (r.arrival_seq, r.start_seq)))

        def handle_event(msg: dict[str, Any]) -> None:
            nonlocal total_redirects, start_seq, arrival_seq, load_fired, nav_failed
            nonlocal document_request_id, document_status, final_url, child_setup_error
            if "method" not in msg:
                resp_id = msg.get("id")
                if isinstance(resp_id, int) and resp_id in child_init_cmds:
                    sid, init_method = child_init_cmds.pop(resp_id)
                    if "error" in msg:
                        # The child's controls are not installed: never resume it.
                        pending_child_init.pop(sid, None)
                        child_setup_error = child_setup_error or f"CDP {init_method} failed on a child target"
                        return
                    waiting = pending_child_init.get(sid)
                    if waiting is not None:
                        waiting.discard(resp_id)
                        if not waiting:
                            pending_child_init.pop(sid, None)
                            self._send_async("Runtime.runIfWaitingForDebugger", {}, sid, deadline=page_deadline)
                return
            msg_sid = msg.get("sessionId")
            method = msg.get("method")
            params = msg.get("params") or {}
            if method == "Target.attachedToTarget":
                child_sid = params.get("sessionId")
                if isinstance(child_sid, str) and child_sid and child_sid != session_id and child_sid not in child_sessions:
                    child_sessions.add(child_sid)
                    setup: list[tuple[str, dict[str, Any]]] = [
                        ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True})
                    ]
                    # Chrome has no Fetch domain on a dedicated worker; its requests pause in the parent's Fetch.
                    if (params.get("targetInfo") or {}).get("type") != "worker":
                        setup.append(("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}))
                    for name, cmd_params in setup:
                        cid = self._send_async(name, cmd_params, child_sid, deadline=page_deadline)
                        if cid is not None:
                            pending_child_init.setdefault(child_sid, set()).add(cid)
                            child_init_cmds[cid] = (child_sid, name)
                return
            if method == "Fetch.requestPaused":
                if msg_sid != session_id and msg_sid not in child_sessions:
                    return
                active_sid = msg_sid if isinstance(msg_sid, str) else session_id
                fetch_id = str(params.get("requestId", ""))
                req = params.get("request") or {}
                url = str(req.get("url", ""))
                net_id = str(params.get("networkId", ""))
                prev_id = str(params.get("redirectedRequestId", ""))
                seen_before = bool(net_id and net_id in seen_network_ids)
                if net_id:
                    seen_network_ids.add(net_id)
                sid_prefix = active_sid or ""
                if net_id:
                    chain_key = f"{sid_prefix}:net:{net_id}"
                elif prev_id:
                    chain_key = redirect_roots.get(f"{sid_prefix}:req:{prev_id}", f"{sid_prefix}:req:{prev_id}")
                else:
                    chain_key = f"{sid_prefix}:req:{fetch_id}"
                if fetch_id:
                    redirect_roots[f"{sid_prefix}:req:{fetch_id}"] = chain_key
                is_redirect = bool(seen_before or prev_id or params.get("responseStatusCode"))
                if not _is_allowed_browser_url(url):
                    reason = "non_loopback_redirect" if is_redirect else "non_loopback_navigation"
                    blocked.append(BlockedRequest(reason_code=reason, is_redirect=is_redirect))
                    self._send_async(
                        "Fetch.failRequest",
                        {"requestId": fetch_id, "errorReason": "BlockedByClient"},
                        active_sid,
                        deadline=page_deadline,
                    )
                    return
                if is_redirect:
                    redirect_counts[chain_key] = redirect_counts.get(chain_key, 0) + 1
                    total_redirects += 1
                    if redirect_counts[chain_key] > budgets.max_redirects:
                        blocked.append(BlockedRequest(reason_code="redirect_limit_exceeded", is_redirect=True))
                        self._send_async(
                            "Fetch.failRequest",
                            {"requestId": fetch_id, "errorReason": "BlockedByClient"},
                            active_sid,
                            deadline=page_deadline,
                        )
                        return
                self._send_async("Fetch.continueRequest", {"requestId": fetch_id}, active_sid, deadline=page_deadline)
                return
            if session_id is not None and msg_sid != session_id:
                return
            elif method == "Network.requestWillBeSent":
                req_id = str(params.get("requestId", ""))
                req = params.get("request") or {}
                url = str(req.get("url", ""))
                if document_request_id is None and params.get("type") == "Document":
                    document_request_id = req_id
                if req_id == document_request_id:
                    final_url = url
                start_seq += 1
                req_meta[req_id] = {
                    "url": url,
                    "start_seq": start_seq,
                    "phase": current_phase,
                    "status": None,
                    "headers": {},
                    "arrival_seq": 0,
                }
                if url.startswith("http://"):
                    in_flight.add(req_id)
            elif method == "Network.responseReceived":
                req_id = str(params.get("requestId", ""))
                resp = params.get("response") or {}
                status = resp.get("status")
                raw_headers = resp.get("headers") or {}
                headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
                arrival_seq += 1
                meta = req_meta.setdefault(
                    req_id,
                    {"url": str(resp.get("url", "")), "start_seq": start_seq, "phase": current_phase},
                )
                meta["url"] = str(resp.get("url", meta["url"]))
                meta["status"] = int(status) if isinstance(status, int) else None
                meta["headers"] = headers
                meta["arrival_seq"] = arrival_seq
                if req_id == document_request_id and isinstance(status, int):
                    document_status = status
                    final_url = meta["url"]
                path, _full = _url_path_and_query(meta["url"])
                responses_by_id[req_id] = ObservedResponse(
                    request_id=req_id,
                    url=meta["url"],
                    path=path,
                    status=meta["status"],
                    headers=MappingProxyType(dict(headers)),
                    body_text=None,
                    start_seq=int(meta["start_seq"]),
                    arrival_seq=arrival_seq,
                    phase=meta["phase"],
                )
                # Unconsumed 4xx/5xx fetch bodies may never emit loadingFinished; unblock settle immediately.
                if isinstance(status, int) and status >= 400 and req_id != document_request_id:
                    in_flight.discard(req_id)
            elif method == "Network.loadingFinished":
                req_id = str(params.get("requestId", ""))
                in_flight.discard(req_id)
                fin_meta = req_meta.get(req_id)
                if fin_meta is not None:
                    fin_meta["encoded_bytes"] = int(params.get("encodedDataLength", 0) or 0)
                    finished_ids.append(req_id)
            elif method == "Network.loadingFailed":
                req_id = str(params.get("requestId", ""))
                in_flight.discard(req_id)
                if req_id == document_request_id:
                    nav_failed = True
                fail_meta = req_meta.get(req_id)
                if fail_meta is not None:
                    arrival_seq += 1
                    path, _full = _url_path_and_query(fail_meta["url"])
                    responses_by_id[req_id] = ObservedResponse(
                        request_id=req_id,
                        url=fail_meta["url"],
                        path=path,
                        status=fail_meta.get("status"),
                        headers=MappingProxyType(dict(fail_meta.get("headers", {}))),
                        body_text=None,
                        start_seq=int(fail_meta["start_seq"]),
                        arrival_seq=int(fail_meta.get("arrival_seq") or arrival_seq),
                        failed_reason=str(params.get("errorText", "loading_failed")),
                        phase=fail_meta["phase"],
                    )
            elif method == "Page.loadEventFired":
                load_fired = True

        def harvest_finished(*, harvest_deadline: float) -> None:
            assert session_id is not None
            while finished_ids:
                req_id = finished_ids.pop(0)
                meta = req_meta.get(req_id)
                if meta is None:
                    continue
                url = str(meta["url"])
                path, _full = _url_path_and_query(url)
                body_text: str | None = None
                encoded_bytes = int(meta.get("encoded_bytes", 0))
                if encoded_bytes <= budgets.max_response_bytes and _is_allowed_browser_url(url) and url.startswith("http://"):
                    try:
                        body_res = self._send(
                            "Network.getResponseBody",
                            {"requestId": req_id},
                            session_id=session_id,
                            deadline=harvest_deadline,
                            on_event=handle_event,
                        )
                        raw_body = str(body_res.get("body", ""))
                        if body_res.get("base64Encoded"):
                            raw_bytes = base64.b64decode(raw_body)
                            if len(raw_bytes) <= budgets.max_response_bytes:
                                body_text = raw_bytes.decode("utf-8", errors="replace")
                        elif len(raw_body.encode("utf-8")) <= budgets.max_response_bytes:
                            body_text = raw_body
                    except PageVerifyError:
                        body_text = None
                responses_by_id[req_id] = ObservedResponse(
                    request_id=req_id,
                    url=url,
                    path=path,
                    status=meta.get("status"),
                    headers=MappingProxyType(dict(meta.get("headers", {}))),
                    body_text=body_text,
                    start_seq=int(meta["start_seq"]),
                    arrival_seq=int(meta.get("arrival_seq") or 0),
                    phase=meta["phase"],
                )

        def eval_js(expression: str, *, eval_deadline: float) -> Any:
            assert session_id is not None
            res = self._send(
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True, "awaitPromise": True},
                session_id=session_id,
                deadline=eval_deadline,
                on_event=handle_event,
            )
            if "exceptionDetails" in res:
                raise PageVerifyError("browser_error", "page evaluation threw an exception")
            return (res.get("result") or {}).get("value")

        def measure_facts(*, measure_deadline: float) -> tuple[DomCellObservation, ...]:
            descriptors = [{"row_selector": f.row_selector, "cell_selector": f.cell_selector} for f in spec.facts]
            raw_list = eval_js(f"({_DOM_MEASURE_JS})({json.dumps(descriptors)})", eval_deadline=measure_deadline)
            if not isinstance(raw_list, list) or len(raw_list) != len(spec.facts):
                raise PageVerifyError("browser_error", "DOM measurement returned unexpected shape")
            out: list[DomCellObservation] = []
            for item in raw_list:
                if not isinstance(item, dict):
                    raise PageVerifyError("browser_error", "DOM measurement entry was not an object")
                raw_ds = item.get("dataset")
                ds = {str(k): str(v) for k, v in raw_ds.items()} if isinstance(raw_ds, dict) else {}
                out.append(
                    DomCellObservation(
                        row_count=int(item.get("row_count", 0)),
                        cell_count=int(item.get("cell_count", 0)),
                        visible=bool(item.get("visible", False)),
                        text=str(item.get("text", "")),
                        dataset=MappingProxyType(ds),
                        visibility_unknown=bool(item.get("visibility_unknown", False)),
                    )
                )
            return tuple(out)

        def wait_settled(*, settle_deadline: float, required_endpoints: set[str]) -> bool:
            ready_expr = f"Boolean(document.querySelector({json.dumps(spec.ready_selector)}))"
            while time.monotonic() < settle_deadline:
                if blocked or nav_failed or child_setup_error:
                    return True
                harvest_finished(harvest_deadline=settle_deadline)
                if load_fired and document_status is not None and document_status >= 400 and not in_flight:
                    return True
                if load_fired and not in_flight:
                    observed_list = list(responses_by_id.values())
                    if (
                        all(_matching_responses(observed_list, ep) for ep in required_endpoints)
                        and eval_js(ready_expr, eval_deadline=settle_deadline)
                    ):
                        return True
                slice_deadline = min(settle_deadline, time.monotonic() + 0.05)
                self._pump_once(deadline=slice_deadline, on_event=handle_event)
            harvest_finished(harvest_deadline=min(page_deadline, time.monotonic() + 0.5))
            return False

        try:
            created = self._send("Target.createTarget", {"url": "about:blank"}, deadline=page_deadline)
            raw_tid = created.get("targetId")
            if not isinstance(raw_tid, str) or not raw_tid:
                raise PageVerifyError("browser_error", "Target.createTarget returned no targetId")
            target_id = raw_tid
            attached = self._send(
                "Target.attachToTarget", {"targetId": target_id, "flatten": True}, deadline=page_deadline
            )
            raw_sid = attached.get("sessionId")
            if not isinstance(raw_sid, str) or not raw_sid:
                raise PageVerifyError("browser_error", "Target.attachToTarget returned no sessionId")
            session_id = raw_sid
            self._send("Page.enable", session_id=session_id, deadline=page_deadline, on_event=handle_event)
            self._send(
                "Network.enable",
                {"maxResourceBufferSize": budgets.max_response_bytes},
                session_id=session_id,
                deadline=page_deadline,
                on_event=handle_event,
            )
            self._send(
                "Network.setExtraHTTPHeaders",
                {"headers": dict(PROBE_HEADERS)},
                session_id=session_id,
                deadline=page_deadline,
                on_event=handle_event,
            )
            self._send(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                session_id=session_id,
                deadline=page_deadline,
                on_event=handle_event,
            )
            self._send(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                session_id=session_id,
                deadline=page_deadline,
                on_event=handle_event,
            )
            self._send(
                "Page.navigate",
                {"url": target_url},
                session_id=session_id,
                deadline=page_deadline,
                on_event=handle_event,
            )

            required_endpoints = {f.source_endpoint for f in spec.facts}
            initial_settle_deadline = min(page_deadline, time.monotonic() + budgets.settle_s)
            initial_settled = wait_settled(settle_deadline=initial_settle_deadline, required_endpoints=required_endpoints)
            if blocked:
                return ObservedPage(
                    page=spec.page,
                    final_url=final_url,
                    document_status=document_status,
                    elapsed_s=time.monotonic() - started,
                    responses=ordered_responses(),
                    initial_cells=(),
                    blocked_requests=tuple(blocked),
                    redirect_count=total_redirects,
                    initial_settled=initial_settled,
                )
            if child_setup_error or (nav_failed and document_status is None):
                return ObservedPage(
                    page=spec.page,
                    final_url=final_url,
                    document_status=document_status,
                    elapsed_s=time.monotonic() - started,
                    responses=ordered_responses(),
                    initial_cells=(),
                    blocked_requests=tuple(blocked),
                    redirect_count=total_redirects,
                    initial_settled=initial_settled,
                    error_code="browser_error",
                    error_detail=child_setup_error or "page navigation failed",
                )
            initial_cells = measure_facts(measure_deadline=page_deadline)

            refresh_cells: tuple[DomCellObservation, ...] | None = None
            refresh_clicked = False
            refresh_settled = True
            refresh_error = ""
            if spec.refresh is not None and not blocked and (document_status or 0) < 400:
                current_phase = "refresh"
                try:
                    click_expr = (
                        f"(() => {{ const el = document.querySelector({json.dumps(spec.refresh.click_selector)});"
                        f" if (!el) return false; for (let i = 0; i < {spec.refresh.repeat_clicks}; i++) el.click(); return true; }})()"
                    )
                    refresh_clicked = bool(eval_js(click_expr, eval_deadline=page_deadline))
                    if refresh_clicked:
                        wait_eps = set(spec.refresh.wait_endpoints) or required_endpoints
                        refresh_ready_expr = (
                            f"Boolean(document.querySelector({json.dumps(spec.refresh.ready_selector)}))"
                            if spec.refresh.ready_selector
                            else None
                        )
                        refresh_deadline = min(page_deadline, time.monotonic() + budgets.settle_s)
                        refresh_settled = False
                        while time.monotonic() < refresh_deadline:
                            if blocked or child_setup_error:
                                break
                            harvest_finished(harvest_deadline=refresh_deadline)
                            post = [r for r in responses_by_id.values() if r.phase == "refresh"]
                            done_counts = {ep: len(_matching_responses(post, ep)) for ep in wait_eps}
                            if (
                                not in_flight
                                and all(c >= spec.refresh.repeat_clicks for c in done_counts.values())
                                and (refresh_ready_expr is None or eval_js(refresh_ready_expr, eval_deadline=refresh_deadline))
                            ):
                                refresh_settled = True
                                break
                            self._pump_once(
                                deadline=min(refresh_deadline, time.monotonic() + 0.05),
                                on_event=handle_event,
                            )
                        harvest_finished(harvest_deadline=min(page_deadline, time.monotonic() + 0.5))
                        # Yield a macrotask turn inside the browser so resolved fetch handlers finish updating the DOM.
                        eval_js(
                            "new Promise(r => { const c = new MessageChannel(); c.port1.onmessage = () => r(true); c.port2.postMessage(0); })",
                            eval_deadline=page_deadline,
                        )
                        refresh_cells = measure_facts(measure_deadline=page_deadline)
                    else:
                        refresh_settled = False
                except TimeoutError:
                    refresh_settled = False
                    refresh_error = "page_timeout"

            return ObservedPage(
                page=spec.page,
                final_url=final_url,
                document_status=document_status,
                elapsed_s=time.monotonic() - started,
                responses=ordered_responses(),
                initial_cells=initial_cells,
                refresh_cells=refresh_cells,
                blocked_requests=tuple(blocked),
                redirect_count=total_redirects,
                initial_settled=initial_settled,
                refresh_clicked=refresh_clicked,
                refresh_settled=refresh_settled,
                refresh_error=refresh_error,
                error_code="browser_error" if child_setup_error else "",
                error_detail=child_setup_error,
            )
        except TimeoutError:
            return ObservedPage(
                page=spec.page,
                final_url=final_url,
                document_status=document_status,
                elapsed_s=time.monotonic() - started,
                responses=ordered_responses(),
                initial_cells=(),
                blocked_requests=tuple(blocked),
                redirect_count=total_redirects,
                error_code="page_timeout",
                error_detail="page exceeded budget",
            )
        except (OSError, EOFError):
            return ObservedPage(
                page=spec.page,
                final_url=final_url,
                document_status=document_status,
                elapsed_s=time.monotonic() - started,
                responses=ordered_responses(),
                initial_cells=(),
                blocked_requests=tuple(blocked),
                redirect_count=total_redirects,
                error_code="browser_error",
                error_detail="DevTools connection lost during page observation",
            )
        finally:
            if target_id is not None and self._ws is not None:
                close_deadline = min(deadline, time.monotonic() + _TEARDOWN_GRACE_S)
                if close_deadline > time.monotonic():
                    with contextlib.suppress(Exception):
                        self._send("Target.closeTarget", {"targetId": target_id}, deadline=close_deadline)

    def _send_async(
        self, method: str, params: Mapping[str, Any], session_id: str | None, *, deadline: float
    ) -> int | None:
        if self._ws is None:
            return None
        self._next_id += 1
        call_id = self._next_id
        payload: dict[str, Any] = {"id": call_id, "method": method, "params": dict(params)}
        if session_id is not None:
            payload["sessionId"] = session_id
        self._ws.send_text(json.dumps(payload), deadline=deadline)
        return call_id


def _page_check(
    *,
    application: str,
    page: str,
    row: str,
    fact: str,
    outcome: Literal["passed", "failed", "unobserved"],
    status: int | None,
    elapsed_s: float,
    reason_code: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "target": f"{application}:{page}:{row}:{fact}",
        "application": application,
        "page": page,
        "row": row,
        "fact": fact,
        "outcome": outcome,
        "ok": outcome == "passed",
        "status": status,
        "elapsed_s": round(elapsed_s, 3),
        "reason_code": reason_code,
        "detail": detail,
    }


def _decode_json_body(body: str | None) -> tuple[bool, Any]:
    if body is None:
        return False, None
    try:
        return True, json_depth.loads(body, max_depth=512)
    except (ValueError, RecursionError):
        return False, None


def _looks_unknown(shown: str, dataset: Mapping[str, str]) -> bool:
    if dataset.get("state", "").casefold() == "unknown":
        return True
    low = shown.casefold()
    return low in _UNKNOWN_TOKENS or low.startswith("unknown") or low.startswith("unavailable")


def _apply_format_template(template: str | None, value: Any) -> tuple[str | None, str]:
    if not template:
        return str(value), ""
    try:
        placeholders = _validate_format_template_syntax(template)
        if isinstance(value, bool):
            val_len = 5
        elif isinstance(value, int):
            if value.bit_length() > 1024:
                return None, "invalid_manifest"
            val_len = max(1, value.bit_length())
        elif isinstance(value, float):
            if not math.isfinite(value):
                return None, "invalid_manifest"
            mag = int(math.log10(abs(value))) + 1 if abs(value) >= 1.0 else 1
            val_len = max(len(str(value)), mag + _MAX_FORMAT_PRECISION + 3)
        elif isinstance(value, str):
            val_len = len(value)
        else:
            val_len = len(str(value))
        if val_len > _MAX_FORMATTED_LEN or placeholders * val_len > _MAX_FORMATTED_LEN:
            return None, "invalid_manifest"
        rendered = template.format(value=value)
        if len(rendered) > _MAX_FORMATTED_LEN:
            return None, "invalid_manifest"
        return rendered, ""
    except (PageVerifyError, KeyError, ValueError, TypeError, IndexError, AttributeError, MemoryError):
        return None, "invalid_manifest"


def _format_expected(fact: FactExpectation, value: Any) -> tuple[str | None, str]:
    """Return ``(expected_text, error_code)`` for a non-freshness fact value."""
    if fact.value_type == "enum":
        key = str(value)
        if key not in fact.enum_map:
            return None, "unmapped_enum"
        return _visible_text(fact.enum_map[key]), ""
    if fact.value_type in ("integer", "zero_or_positive"):
        fval = _finite_float(value)
        if fval is None:
            return None, "missing_source"
        numeric: int | float = int(value) if isinstance(value, int) or fval.is_integer() else fval
        rendered, err = _apply_format_template(fact.format_template, numeric)
        if err or rendered is None:
            return None, err or "invalid_manifest"
        return _visible_text(rendered), ""
    if value is None:
        return "", ""
    rendered, err = _apply_format_template(fact.format_template, value)
    if err or rendered is None:
        return None, err or "invalid_manifest"
    return _visible_text(rendered), ""


def _endpoints_overlap(endpoint_a: str, endpoint_b: str) -> bool:
    return (
        endpoint_a == endpoint_b
        or ("?" not in endpoint_b and endpoint_a.split("?", 1)[0] == endpoint_b)
        or ("?" not in endpoint_a and endpoint_b.split("?", 1)[0] == endpoint_a)
    )


def _matching_responses(responses: Sequence[ObservedResponse], endpoint: str) -> list[ObservedResponse]:
    has_query = "?" in endpoint
    matched: list[ObservedResponse] = []
    for resp in responses:
        path, full = _url_path_and_query(resp.url)
        if (full == endpoint) if has_query else (path == endpoint):
            matched.append(resp)
    return matched


def _evaluate_freshness(
    fact: FactExpectation,
    doc: Any,
    dom: DomCellObservation,
    shown: str,
) -> tuple[Literal["passed", "failed", "unobserved"], str, str]:
    spec = fact.freshness
    if spec is None:
        return "unobserved", "missing_source", "freshness fact is missing FreshnessSpec"
    stale_after = _finite_float(spec.stale_after_s)
    if stale_after is None or stale_after < 0:
        return "failed", "invalid_budget", "freshness stale_after_s must be finite and >= 0"
    age_found, raw_age = resolve_pointer(doc, spec.age_pointer)
    flag_found, raw_flag = (
        resolve_pointer(doc, spec.stale_flag_pointer) if spec.stale_flag_pointer else (False, False)
    )
    if not age_found and not flag_found:
        return "unobserved", "missing_source", "freshness source pointer not found"
    age_s = _finite_float(raw_age)
    stale_flag = raw_flag is True if flag_found else False
    if age_s is None:
        expected_stale = True
    elif spec.inclusive:
        expected_stale = stale_flag or age_s >= stale_after
    else:
        expected_stale = stale_flag or age_s > stale_after
    if not shown:
        return "failed", "blank_cell", "freshness cell is blank"
    low = shown.casefold()
    attr_val = dom.dataset.get(spec.stale_attr)
    attr_stale = attr_val.casefold() == "true" if isinstance(attr_val, str) else None
    text_stale = any(marker.casefold() in low for marker in spec.stale_markers)
    text_fresh = any(marker.casefold() in low for marker in spec.fresh_markers)
    if expected_stale:
        if attr_stale is False or not text_stale:
            return "failed", "stale_boundary", "stale source did not render stale indicator"
        return "passed", "", ""
    if attr_stale is True or text_stale or (spec.fresh_markers and not text_fresh):
        return "failed", "stale_boundary", "fresh source rendered as stale"
    return "passed", "", ""


def _expected_status_for_fact(spec: PageFactSpec, fact: FactExpectation) -> int:
    return spec.expected_statuses.get(fact.source_endpoint, fact.expected_status)


def _expected_statuses_for_wait_endpoint(
    spec: PageFactSpec, wait_ep: str, resp: ObservedResponse
) -> set[int]:
    exact_facts = [f for f in spec.facts if _matching_responses((resp,), f.source_endpoint)]
    if exact_facts:
        return {_expected_status_for_fact(spec, f) for f in exact_facts}
    _, resp_full = _url_path_and_query(resp.url)
    if resp_full in spec.expected_statuses:
        return {spec.expected_statuses[resp_full]}
    return {spec.expected_statuses.get(wait_ep, 200)}


def evaluate_page(spec: PageFactSpec, obs: ObservedPage) -> list[dict[str, Any]]:
    """Compare source fixture, observed browser responses, and visible DOM cells."""

    def emit(
        row: str,
        fact_name: str,
        outcome: Literal["passed", "failed", "unobserved"],
        reason: str = "",
        detail: str = "",
        status: int | None = None,
        elapsed: float | None = None,
    ) -> dict[str, Any]:
        return _page_check(
            application=spec.application,
            page=spec.page,
            row=row,
            fact=fact_name,
            outcome=outcome,
            status=status,
            elapsed_s=obs.elapsed_s if elapsed is None else elapsed,
            reason_code=reason,
            detail=detail,
        )

    if spec.template not in PAGE_TEMPLATES:
        return [emit("_page", "_template", "failed", "unregistered_template", "page template is not registered", elapsed=0.0)]
    if obs.blocked_requests:
        first = obs.blocked_requests[0]
        return [
            emit("_page", "_navigation", "failed", first.reason_code, "blocked non-loopback or excessive redirect", obs.document_status),
            *(
                emit(f.row, f.fact, "unobserved", first.reason_code, "not observed because navigation was blocked", obs.document_status)
                for f in spec.facts
            ),
        ]
    if obs.error_code:
        return [emit(f.row, f.fact, "unobserved", obs.error_code, obs.error_detail or obs.error_code, obs.document_status) for f in spec.facts]
    if obs.document_status == 404:
        return [emit(f.row, f.fact, "failed", "unexpected_404", "page returned HTTP 404", 404) for f in spec.facts]
    if obs.document_status is None or obs.document_status >= 400:
        msg = f"page returned HTTP {obs.document_status}" if obs.document_status else "page status missing"
        return [emit(f.row, f.fact, "failed", "unexpected_http_status", msg, obs.document_status) for f in spec.facts]

    def eval_single_fact(
        fact: FactExpectation,
        dom: DomCellObservation | None,
        ep_responses: Sequence[ObservedResponse],
        *,
        check_fixtures: bool,
        settled: bool,
        phase_label: Literal["initial", "refresh"],
    ) -> dict[str, Any]:
        if not ep_responses:
            if phase_label == "refresh":
                return emit(fact.row, fact.fact, "failed", "failed_refresh", "refresh did not issue expected source request")
            return emit(fact.row, fact.fact, "unobserved", "missing_source", "source endpoint was not observed")

        expected_status = _expected_status_for_fact(spec, fact)
        if phase_label == "refresh":
            failed_refresh = [
                r for r in ep_responses if r.status is None or r.status != expected_status or r.failed_reason
            ]
            if failed_refresh:
                bad = failed_refresh[-1]
                detail = f"refresh returned HTTP {bad.status}" if bad.status is not None else "refresh failed"
                return emit(fact.row, fact.fact, "failed", "failed_refresh", detail, bad.status)

        newest = max(ep_responses, key=lambda r: r.start_seq)
        if newest.status == 404 and expected_status != 404:
            return emit(fact.row, fact.fact, "failed", "unexpected_404", "source endpoint returned HTTP 404", 404)
        if newest.status != expected_status or newest.failed_reason:
            detail = f"source endpoint returned HTTP {newest.status}" if newest.status else "source request failed"
            return emit(fact.row, fact.fact, "failed", "unexpected_http_status", detail, newest.status)
        if not settled:
            detail = (
                "refresh did not settle within budget"
                if phase_label == "refresh"
                else "page did not reach ready_selector within settle budget"
            )
            return emit(fact.row, fact.fact, "unobserved", "page_timeout", detail, newest.status)

        decoded_ok, doc = _decode_json_body(newest.body_text)
        if not decoded_ok:
            return emit(fact.row, fact.fact, "unobserved", "missing_source", "source response was not JSON", newest.status)

        if check_fixtures and fact.source_endpoint in spec.source_fixtures:
            fixture_doc = spec.source_fixtures[fact.source_endpoint]
            if fixture_doc is None:
                return emit(fact.row, fact.fact, "unobserved", "missing_source", "declared source fixture is missing", newest.status)
            if fact.value_type == "freshness" and fact.freshness is not None:
                ptrs = [fact.freshness.age_pointer, *([fact.freshness.stale_flag_pointer] if fact.freshness.stale_flag_pointer else [])]
                if any(resolve_pointer(fixture_doc, p) != resolve_pointer(doc, p) for p in ptrs):
                    return emit(fact.row, fact.fact, "failed", "source_response_mismatch", "observed HTTP response disagreed with source fixture", newest.status)
            elif fact.value_type != "freshness":
                fix_found, fix_val = resolve_pointer(fixture_doc, fact.source_pointer)
                obs_found, obs_val = resolve_pointer(doc, fact.source_pointer)
                if not fix_found or not obs_found:
                    return emit(fact.row, fact.fact, "unobserved", "missing_source", "source pointer absent from fixture or response", newest.status)
                if fix_val != obs_val:
                    return emit(fact.row, fact.fact, "failed", "source_response_mismatch", "observed HTTP response disagreed with source fixture", newest.status)

        is_zero = False
        expected_text: str | None = None
        if fact.value_type != "freshness":
            obs_found, obs_val = resolve_pointer(doc, fact.source_pointer)
            if not obs_found:
                return emit(fact.row, fact.fact, "unobserved", "missing_source", "source pointer not found in observed response", newest.status)
            expected_text, fmt_err = _format_expected(fact, obs_val)
            if fmt_err:
                outcome_err: Literal["failed", "unobserved"] = (
                    "failed" if fmt_err in ("unmapped_enum", "invalid_manifest") else "unobserved"
                )
                detail_err = (
                    "source enum value is unmapped"
                    if fmt_err == "unmapped_enum"
                    else (
                        "fact format_template could not format observed value"
                        if fmt_err == "invalid_manifest"
                        else "source value missing"
                    )
                )
                return emit(fact.row, fact.fact, outcome_err, fmt_err, detail_err, newest.status)
            fval = _finite_float(obs_val)
            is_zero = fact.value_type in ("integer", "zero_or_positive") and fval is not None and fval == 0

        if dom is None or dom.row_count == 0:
            return emit(fact.row, fact.fact, "failed" if is_zero else "unobserved", "zero_to_empty" if is_zero else "missing_row", "valid zero omitted from page" if is_zero else "row not found in DOM", newest.status)
        if dom.row_count > 1:
            return emit(fact.row, fact.fact, "failed", "duplicate_row", f"matched {dom.row_count} rows (expected 1)", newest.status)
        if dom.cell_count != 1:
            return emit(fact.row, fact.fact, "failed", "zero_to_empty" if is_zero else "missing_cell", "valid zero cell omitted" if is_zero else "cell not found in row", newest.status)
        if dom.visibility_unknown:
            return emit(
                fact.row,
                fact.fact,
                "unobserved",
                "clip_unobservable",
                "cell clip-path shape could not be evaluated",
                newest.status,
            )
        if not dom.visible:
            return emit(fact.row, fact.fact, "failed", "hidden_cell", "cell is hidden", newest.status)

        shown = _visible_text(dom.text)
        if fact.value_type == "freshness":
            outcome, code, detail = _evaluate_freshness(fact, doc, dom, shown)
            return emit(fact.row, fact.fact, outcome, code, detail, newest.status)

        assert expected_text is not None
        if shown == expected_text:
            return emit(fact.row, fact.fact, "passed", status=newest.status)

        overwrote = False
        for old_resp in ep_responses:
            if not (old_resp.start_seq < newest.start_seq and old_resp.arrival_seq > newest.arrival_seq and old_resp.status == expected_status):
                continue
            ok_old, old_doc = _decode_json_body(old_resp.body_text)
            if not ok_old:
                continue
            found_old, old_val = resolve_pointer(old_doc, fact.source_pointer)
            if not found_old:
                continue
            old_text, old_err = _format_expected(fact, old_val)
            if not old_err and old_text is not None and shown == old_text:
                overwrote = True
                break
        if overwrote:
            return emit(fact.row, fact.fact, "failed", "stale_response_overwrite", "older response overwrote a newer response", newest.status)

        if is_zero and shown.casefold() in _EMPTY_ZERO_TOKENS:
            reason, detail = "zero_to_empty", "valid zero rendered as empty or placeholder"
        elif not shown:
            reason, detail = "blank_cell", "visible cell is blank"
        elif not fact.allow_unknown and _looks_unknown(shown, dom.dataset):
            reason, detail = "known_to_unknown", "known source value rendered as unknown"
        else:
            reason, detail = "value_mismatch", "visible cell disagreed with source"
        return emit(fact.row, fact.fact, "failed", reason, detail, newest.status)

    refresh_wait_eps = (
        set(spec.refresh.wait_endpoints) or {f.source_endpoint for f in spec.facts}
        if spec.refresh is not None
        else set()
    )
    checks: list[dict[str, Any]] = []
    refresh_failure_reported = False
    for index, fact in enumerate(spec.facts):
        init_dom = obs.initial_cells[index] if index < len(obs.initial_cells) else None
        ep_all = _matching_responses(obs.responses, fact.source_endpoint)
        ep_initial = [r for r in ep_all if r.phase == "initial"]
        initial_result = eval_single_fact(
            fact,
            init_dom,
            ep_initial,
            check_fixtures=True,
            settled=obs.initial_settled,
            phase_label="initial",
        )
        if spec.refresh is None or not initial_result["ok"]:
            checks.append(initial_result)
            continue

        ref_dom = obs.refresh_cells[index] if obs.refresh_cells is not None and index < len(obs.refresh_cells) else None
        if any(_endpoints_overlap(fact.source_endpoint, ep) for ep in refresh_wait_eps):
            if not obs.refresh_clicked:
                refresh_failure_reported = True
                checks.append(emit(fact.row, fact.fact, "failed", "failed_refresh", "refresh control was not found"))
                continue
            if obs.refresh_error:
                refresh_failure_reported = True
                checks.append(emit(fact.row, fact.fact, "failed", "failed_refresh", "refresh timed out before completing"))
                continue
            ep_refresh = [r for r in ep_all if r.phase == "refresh"]
            if len(ep_refresh) < spec.refresh.repeat_clicks:
                refresh_failure_reported = True
                failed_r = [r for r in ep_refresh if r.status is None or r.status != _expected_status_for_fact(spec, fact) or r.failed_reason]
                if failed_r:
                    bad = failed_r[-1]
                    detail = f"refresh returned HTTP {bad.status}" if bad.status is not None else "refresh failed"
                    checks.append(emit(fact.row, fact.fact, "failed", "failed_refresh", detail, bad.status))
                else:
                    checks.append(emit(fact.row, fact.fact, "failed", "failed_refresh", "refresh did not issue expected source requests"))
                continue
            if not obs.refresh_settled:
                refresh_failure_reported = True
                checks.append(emit(fact.row, fact.fact, "failed", "failed_refresh", "refresh did not settle before budget expired"))
                continue
            ref_res = eval_single_fact(
                fact,
                ref_dom,
                ep_refresh,
                check_fixtures=False,
                settled=obs.refresh_settled,
                phase_label="refresh",
            )
            if ref_res["reason_code"] == "failed_refresh":
                refresh_failure_reported = True
            checks.append(ref_res)
        elif ref_dom is not None:
            checks.append(
                eval_single_fact(
                    fact,
                    ref_dom,
                    ep_initial,
                    check_fixtures=False,
                    settled=obs.initial_settled,
                    phase_label="initial",
                )
            )
        else:
            checks.append(initial_result)

    if spec.refresh is not None and not refresh_failure_reported:
        page_refresh_err: tuple[str, int | None] | None = None
        if not obs.refresh_clicked:
            page_refresh_err = ("refresh control was not found", None)
        elif obs.refresh_error:
            page_refresh_err = ("refresh timed out before completing", None)
        else:
            for wait_ep in sorted(refresh_wait_eps):
                ep_ref = [r for r in _matching_responses(obs.responses, wait_ep) if r.phase == "refresh"]
                bad_ref = [
                    r
                    for r in ep_ref
                    if r.status is None
                    or r.status not in _expected_statuses_for_wait_endpoint(spec, wait_ep, r)
                    or r.failed_reason
                ]
                if bad_ref:
                    bad = bad_ref[-1]
                    detail = f"refresh returned HTTP {bad.status}" if bad.status is not None else "refresh failed"
                    page_refresh_err = (detail, bad.status)
                    break
                if len(ep_ref) < spec.refresh.repeat_clicks:
                    page_refresh_err = ("refresh did not issue expected source requests", None)
                    break
            if page_refresh_err is None and not obs.refresh_settled:
                page_refresh_err = ("refresh did not settle before budget expired", None)
        if page_refresh_err is not None:
            checks.append(emit("_refresh", "_refresh", "failed", "failed_refresh", page_refresh_err[0], page_refresh_err[1]))
    return checks


def _build_pages_area(
    checks: list[dict[str, Any]],
    *,
    base_url: str | None,
    product_contracts: bool,
    coverage_mode: str,
    budgets: PageBudgets | None,
    pages_summary: list[dict[str, Any]],
) -> dict[str, Any]:
    checked = sum(1 for item in checks if item["outcome"] in ("passed", "failed"))
    passed = sum(1 for item in checks if item["outcome"] == "passed")
    failed_count = sum(1 for item in checks if item["outcome"] == "failed")
    unobserved = sum(1 for item in checks if item["outcome"] == "unobserved")
    expected = len(checks)
    failed_targets = [item["target"] for item in checks if not item["ok"]]
    return {
        "area": "pages",
        "ok": failed_count == 0 and unobserved == 0 and expected > 0,
        "passed": passed,
        "failed": failed_targets,
        "counts": {
            "expected": expected,
            "checked": checked,
            "failed": failed_count,
            "unobserved": unobserved,
        },
        "checks": checks,
        "pages": pages_summary,
        "base_url": base_url,
        "product_contracts": product_contracts,
        "coverage_mode": coverage_mode,
        "budgets": budgets.to_dict() if budgets is not None else None,
    }


def run_pages(
    base_url: str,
    *,
    specs: Sequence[PageFactSpec] | None = None,
    manifest_path: Path | None = None,
    budgets: PageBudgets | None = None,
    policy: CoveragePolicy | None = None,
    expect_product: bool | None = None,
    enforce_full_inventory: bool | None = None,
    selected_pages: Sequence[str] | None = None,
    page_budget_s: float | None = None,
    total_budget_s: float | None = None,
    adapter_factory: Callable[[], BrowserAdapter] | None = None,
    contracts_loader: Callable[[], tuple[list[str], list[Any], bool]] | None = None,
) -> dict[str, Any]:
    """Run bounded loopback page-fact checks and return the ``pages`` area receipt."""
    if contracts_loader is None:
        from lu_machinery.ops.verify_run import joined_contracts

        contracts_loader = joined_contracts

    run_started = time.monotonic()
    active_policy = policy or CoveragePolicy()
    active_budgets = budgets
    active_specs: tuple[PageFactSpec, ...]
    contract_pages, _route_contracts, product_loaded = contracts_loader()
    sanitized_base: str | None = None

    try:
        host, port, _path = require_loopback_http(base_url)
        sanitized_base = _safe_origin(host, port)
        if manifest_path is not None:
            m_specs, m_budgets, m_policy = load_manifest(manifest_path)
            active_specs = m_specs if specs is None else tuple(specs)
            if active_budgets is None:
                active_budgets = m_budgets
            if policy is None:
                active_policy = m_policy
        else:
            active_specs = tuple(specs) if specs is not None else default_machinery_specs()
            if active_budgets is None:
                if any(s.budgets is None for s in active_specs):
                    raise PageVerifyError("missing_budget", "page specification is missing budgets")
                active_budgets = active_specs[0].budgets if active_specs else None
        if active_budgets is None:
            raise PageVerifyError("missing_budget", "pages verification requires finite budgets")
        if page_budget_s is not None or total_budget_s is not None:
            active_budgets = PageBudgets(
                total_s=active_budgets.total_s if total_budget_s is None else total_budget_s,
                per_page_s=active_budgets.per_page_s if page_budget_s is None else page_budget_s,
                settle_s=min(active_budgets.settle_s, active_budgets.per_page_s if page_budget_s is None else page_budget_s),
                max_redirects=active_budgets.max_redirects,
                max_response_bytes=active_budgets.max_response_bytes,
            )
        active_budgets = active_budgets.validate()
        for spec in active_specs:
            if spec.budgets is not None:
                spec.budgets.validate()
        if expect_product is not None or enforce_full_inventory is not None or selected_pages:
            active_policy = CoveragePolicy(
                mode="enforce_full_inventory" if enforce_full_inventory else active_policy.mode,
                expect_product=active_policy.expect_product if expect_product is None else expect_product,
                expected_product_application=active_policy.expected_product_application,
                expected_product_pages=active_policy.expected_product_pages,
                selected_pages=tuple(selected_pages) if selected_pages else active_policy.selected_pages,
                exempt_pages=active_policy.exempt_pages,
            )
    except PageVerifyError as exc:
        gap = _page_check(
            application=exc.application or "pages",
            page=exc.page or "/",
            row=exc.row or "_setup",
            fact=exc.fact or "_contract",
            outcome="unobserved" if exc.reason_code == "missing_budget" else "failed",
            status=None,
            elapsed_s=0.0,
            reason_code=exc.reason_code,
            detail=exc.detail,
        )
        return _build_pages_area(
            [gap],
            base_url=sanitized_base,
            product_contracts=product_loaded,
            coverage_mode=active_policy.mode,
            budgets=None,
            pages_summary=[],
        )

    contract_set = set(contract_pages)
    checks: list[dict[str, Any]] = []
    pages_summary: list[dict[str, Any]] = []
    accounted_pages: set[str] = set()

    selected_filter = set(active_policy.selected_pages)
    spec_pages = {s.page for s in active_specs if not selected_filter or s.page in selected_filter}
    if active_policy.expect_product:
        missing_prod_pages = [p for p in active_policy.expected_product_pages if p not in contract_set]
        if not product_loaded or missing_prod_pages:
            target_pages = missing_prod_pages or list(active_policy.expected_product_pages) or ["/"]
            for missing_page in target_pages:
                if missing_page in spec_pages and missing_page not in contract_set:
                    continue
                accounted_pages.add(missing_page)
                checks.append(
                    _page_check(
                        application=active_policy.expected_product_application,
                        page=missing_page,
                        row="_contract",
                        fact="product_contracts",
                        outcome="unobserved",
                        status=None,
                        elapsed_s=0.0,
                        reason_code="expected_product_absent",
                        detail="expected product page contract is absent",
                    )
                )

    runnable_specs: list[PageFactSpec] = []
    covered_pages: set[str] = set()
    for spec in active_specs:
        if selected_filter and spec.page not in selected_filter:
            continue
        covered_pages.add(spec.page)
        if spec.page not in contract_set:
            if active_policy.expect_product or selected_filter or spec.application == "machinery":
                accounted_pages.add(spec.page)
                for fact in spec.facts:
                    checks.append(
                        _page_check(
                            application=spec.application,
                            page=spec.page,
                            row=fact.row,
                            fact=fact.fact,
                            outcome="unobserved",
                            status=None,
                            elapsed_s=0.0,
                            reason_code=(
                                "expected_product_absent"
                                if spec.application != "machinery" and not product_loaded
                                else "missing_source"
                            ),
                            detail="canonical page is absent from joined_contracts",
                        )
                    )
            continue
        accounted_pages.add(spec.page)
        runnable_specs.append(spec)

    # Surface every explicitly selected page that matched neither a runnable spec nor a page-specific gap.
    for req_page in active_policy.selected_pages:
        if req_page not in accounted_pages:
            accounted_pages.add(req_page)
            checks.append(
                _page_check(
                    application="pages",
                    page=req_page,
                    row="_coverage",
                    fact="selected_page",
                    outcome="unobserved",
                    status=None,
                    elapsed_s=0.0,
                    reason_code="missing_source",
                    detail="selected page has no matching contract or fact specification",
                )
            )

    if active_policy.mode == "enforce_full_inventory":
        for page_url in sorted(contract_set):
            if selected_filter and page_url not in selected_filter:
                continue
            if page_url in covered_pages or page_url in active_policy.exempt_pages:
                continue
            checks.append(
                _page_check(
                    application="inventory",
                    page=page_url,
                    row="_coverage",
                    fact="page_spec",
                    outcome="unobserved",
                    status=None,
                    elapsed_s=0.0,
                    reason_code="uncovered_contract_page",
                    detail="contract page has no registered page fact specification",
                )
            )

    invalid_template_specs = [s for s in runnable_specs if s.template not in PAGE_TEMPLATES]
    valid_specs = [s for s in runnable_specs if s.template in PAGE_TEMPLATES]
    for bad_spec in invalid_template_specs:
        bad_checks = evaluate_page(
            bad_spec,
            ObservedPage(
                page=bad_spec.page,
                final_url=base_url.rstrip("/") + bad_spec.page,
                document_status=None,
                elapsed_s=0.0,
                responses=(),
                initial_cells=(),
            ),
        )
        checks.extend(bad_checks)
        pages_summary.append(
            {
                "application": bad_spec.application,
                "page": bad_spec.page,
                "template": bad_spec.template,
                "status": None,
                "elapsed_s": 0.0,
                "ok": False,
                "counts": {"expected": len(bad_checks), "checked": len(bad_checks), "failed": len(bad_checks), "unobserved": 0},
            }
        )

    total_deadline = run_started + active_budgets.total_s

    def effective_page_budget(spec: PageFactSpec) -> PageBudgets:
        base_b = spec.budgets or active_budgets
        assert base_b is not None and active_budgets is not None
        # Explicit CLI overrides take precedence over manifest per-page budgets.
        eff_total = active_budgets.total_s if total_budget_s is not None else min(base_b.total_s, active_budgets.total_s)
        eff_per_page = active_budgets.per_page_s if page_budget_s is not None else base_b.per_page_s
        eff_settle = min(base_b.settle_s, eff_per_page)
        return PageBudgets(
            total_s=eff_total,
            per_page_s=eff_per_page,
            settle_s=eff_settle,
            max_redirects=base_b.max_redirects,
            max_response_bytes=base_b.max_response_bytes,
        )

    if valid_specs:
        factory: Callable[[], BrowserAdapter] = (
            adapter_factory
            if adapter_factory is not None
            else (lambda: ChromeCdpAdapter(deadline=total_deadline))
        )
        try:
            with factory() as browser:
                for spec in valid_specs:
                    page_budget = effective_page_budget(spec)
                    if time.monotonic() >= total_deadline:
                        obs = ObservedPage(
                            page=spec.page,
                            final_url=base_url.rstrip("/") + spec.page,
                            document_status=None,
                            elapsed_s=0.0,
                            responses=(),
                            initial_cells=(),
                            error_code="budget_exceeded",
                            error_detail="total budget exhausted before checking page",
                        )
                    else:
                        obs = browser.observe_page(base_url, spec, budgets=page_budget, deadline=total_deadline)
                    page_checks = evaluate_page(spec, obs)
                    checks.extend(page_checks)
                    p_checked = sum(1 for c in page_checks if c["outcome"] in ("passed", "failed"))
                    p_failed = sum(1 for c in page_checks if c["outcome"] == "failed")
                    p_unobs = sum(1 for c in page_checks if c["outcome"] == "unobserved")
                    pages_summary.append(
                        {
                            "application": spec.application,
                            "page": spec.page,
                            "template": spec.template,
                            "status": obs.document_status,
                            "elapsed_s": round(obs.elapsed_s, 3),
                            "budget_s": page_budget.per_page_s,
                            "ok": p_failed == 0 and p_unobs == 0 and len(page_checks) > 0,
                            "counts": {
                                "expected": len(page_checks),
                                "checked": p_checked,
                                "failed": p_failed,
                                "unobserved": p_unobs,
                            },
                        }
                    )
        except PageVerifyError as exc:
            failed_after_s = time.monotonic() - run_started
            for spec in valid_specs:
                if any(s["page"] == spec.page and s["application"] == spec.application for s in pages_summary):
                    continue
                for fact in spec.facts:
                    checks.append(
                        _page_check(
                            application=spec.application,
                            page=spec.page,
                            row=fact.row,
                            fact=fact.fact,
                            outcome="unobserved",
                            status=None,
                            elapsed_s=failed_after_s,
                            reason_code=exc.reason_code,
                            detail=exc.detail,
                        )
                    )

    if not checks:
        checks.append(
            _page_check(
                application="pages",
                page="/",
                row="_coverage",
                fact="page_selection",
                outcome="unobserved",
                status=None,
                elapsed_s=0.0,
                reason_code="missing_source",
                detail="no page specifications matched joined_contracts",
            )
        )

    return _build_pages_area(
        checks,
        base_url=sanitized_base,
        product_contracts=product_loaded,
        coverage_mode=active_policy.mode,
        budgets=active_budgets,
        pages_summary=pages_summary,
    )
