"""One smoke command for the Monitor API, Sources server, pinned host units, and page facts.

``api`` GETs every ``all_page_contracts()`` URL and every parameter-free GET
covered by an HTTP route contract. Each must answer within the bounded API
budget (default ``DEFAULT_API_BUDGET_S``) with no 5xx and valid OpenAPI shape;
passing routes at or above ``DEFAULT_SLOW_THRESHOLD_S`` are reported as latency
data in ``slow`` rather than failing the gate. ``sources`` checks the Sources
server over loopback (``/health`` and one ``verify_word``) and verifies the
active store selection. ``host`` requires every unit named by ``Requires=`` in
the packaged ``lu_machinery/packaging/systemd/learn-ukrainian-loopback.target``
to report ``active``, and every checkout on this server whose repository declares
a worktree registry to have a readable one. ``pages`` runs an opt-in, bounded, loopback-only browser
check that compares declared source fixtures, actual observed HTTP responses,
and rendered visible DOM cells (see ``lu_machinery.ops.verify_pages``).

The JSON document on stdout is the receipt. It records status, elapsed time,
and a short detail. It does not record response bodies.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import importlib.util
import json
import logging
import math
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.storage import generations

_MACHINERY = Path(os.path.abspath(__file__)).parents[1].name
AREAS = ("api", "sources", "host", "pages")
DEFAULT_MONITOR = "http://127.0.0.1:8765"
DEFAULT_SOURCES = "http://127.0.0.1:8766"
DEFAULT_WORD = "мова"
DEFAULT_BUDGET_S = 1.0
# Monitor runs one worker on a shared host where healthy GETs routinely take
# 1-2s under normal worker load. A 10s per-request ceiling absorbs load jitter
# without abandoning in-flight work on that worker, while still failing hung
# routes; passing routes at or above DEFAULT_SLOW_THRESHOLD_S stay visible as
# latency data.
DEFAULT_API_BUDGET_S = 10.0
DEFAULT_SLOW_THRESHOLD_S = 1.0
# A cold verify_word on the live server takes several seconds. DEFAULT_BUDGET_S
# is for Sources /health and store selection. The tool call has its own ceiling.
TOOL_TIMEOUT_S = 20.0
JSON_LIMIT = 2_000_000
TOOL_LIMIT = 65_536
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_UNIT = re.compile(r"^[a-zA-Z0-9@_.-]+\.service$")
_UNIT_STATES = frozenset(
    {"active", "inactive", "failed", "activating", "deactivating", "reloading"}
)
_LOOPBACK_RELATIVE = "packaging/systemd/learn-ukrainian-loopback.target"


class VerifyFailure(Exception):
    """One check could not be set up. ``detail`` is safe to put in the receipt.

    ``check`` is the measured check when the failure is itself a request, so the
    receipt keeps that target, status, and elapsed time.
    """

    def __init__(self, detail: str, *, check: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.check = check


def select_api_targets(
    page_urls: Sequence[str], contracts: Sequence[Any], get_paths: Sequence[str]
) -> list[str]:
    """Page URLs, each concrete HTTP contract path, and parameter-free GETs it covers.

    A contract whose pattern contains ``{`` is not a URL we can request. Prefix
    contracts still contribute the parameter-free GET paths OpenAPI lists under
    them, which is how ``/api/dashboard/pipeline`` is checked.
    """
    concrete = [
        contract
        for contract in contracts
        if getattr(contract, "kind", None) == "http"
        and "{" not in str(getattr(contract, "pattern", ""))
    ]
    chosen: set[str] = set()
    for url in page_urls:
        if isinstance(url, str) and url.startswith("/") and "{" not in url:
            chosen.add(url)
    for contract in concrete:
        pattern = str(contract.pattern)
        if pattern.startswith("/") and pattern != "/{path:path}":
            chosen.add(pattern)
    for path in get_paths:
        if not isinstance(path, str) or not path.startswith("/") or "{" in path:
            continue
        if any(contract.matches(path, "http") for contract in concrete):
            chosen.add(path)
    return sorted(chosen)


def _product_route_file() -> Path | None:
    """The product route-contract module, when this host has the product checkout."""
    from lu_machinery.common.repo_root import (
        PRIMARY_ROOT_ENV,
        PRODUCT_ROOT_ENV,
        ProductRootError,
        product_root,
    )

    candidates: list[Path] = []
    configured = os.environ.get(PRODUCT_ROOT_ENV, "")
    if configured:
        candidates.append(Path(configured))
    with contextlib.suppress(ProductRootError):
        candidates.append(product_root())
    primary = os.environ.get(PRIMARY_ROOT_ENV, "")
    if primary:
        candidates.append(Path(primary))
    seen: set[Path] = set()
    for root in candidates:
        if root in seen:
            continue
        seen.add(root)
        path = root / "scripts" / "project_api" / "route_contracts.py"
        if path.is_file():
            return path
    return None


def _load_product_routes() -> Any | None:
    path = _product_route_file()
    if path is None:
        return None
    spec = importlib.util.spec_from_file_location("_verify_run_product_routes", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "ROUTE_CONTRACTS") or not hasattr(module, "PAGE_CONTRACTS"):
        return None
    return module


def joined_contracts() -> tuple[list[str], list[Any], bool]:
    """Machinery contracts plus the product's, and whether the product module loaded."""
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.api.route_contracts import all_page_contracts, all_route_contracts

    module = _load_product_routes()
    if module is None:
        product = ProductContribution()
        loaded = False
    else:
        product = ProductContribution(
            route_contracts=tuple(module.ROUTE_CONTRACTS),
            page_contracts=tuple(module.PAGE_CONTRACTS),
        )
        loaded = True
    pages = [page.url for page in all_page_contracts(product)]
    return pages, list(all_route_contracts(product)), loaded


def _require_loopback(url: str) -> tuple[str, int, str]:
    parts = urlsplit(url)
    host = parts.hostname
    if (
        parts.scheme != "http"
        or host not in _LOOPBACK
        or parts.username
        or parts.password
    ):
        raise VerifyFailure("URL must be an http loopback origin")
    port = parts.port or 80
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return host, port, path


# Marks every request as our own probe. The Monitor API still records its slow
# requests but logs them at INFO with source=verify (``lu_machinery.api.resilience``
# PROBE_HEADER/PROBE_VERIFY), so a sweep is not a production warning.
PROBE_HEADERS = {"X-LU-Probe": "verify"}


def _exchange(
    url: str,
    *,
    method: str,
    timeout: float,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    read_limit: int = 0,
    guarded: bool = False,
) -> tuple[int | None, bytes, float, str]:
    """Return status, a capped body, elapsed seconds, and a closed detail.

    Guarded exchanges enforce one wall deadline and distinguish a lost connection
    before the first response byte. Never include a path, body or exception string.
    """
    host, port, path = _require_loopback(url)
    started = time.monotonic()
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    watchdog = None
    status = None
    before_answer = False
    try:
        if guarded:
            before_answer = True
            connection.connect()
            before_answer = False  # a failed send can race an early HTTP refusal
            sock = connection.sock
            if sock is None:
                raise ConnectionError

            def abort() -> None:
                # Socket timeouts alone reset on every byte, including partial headers.
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

            watchdog = threading.Timer(max(0, timeout - (time.monotonic() - started)), abort)
            watchdog.daemon = True
            watchdog.start()
        connection.request(method, path, body=body, headers={**(headers or {}), **PROBE_HEADERS})
        if guarded:
            # getresponse() can lose even a partial status line on reset. Peek first.
            before_answer = True
            if not sock.recv(1, socket.MSG_PEEK):
                raise ConnectionResetError
            before_answer = False
        response = connection.getresponse()
        status = response.status
        if guarded and status not in (200, 202, 204):
            return status, b"", time.monotonic() - started, ""
        payload = response.read(read_limit + 1) if read_limit else b""
        if read_limit and len(payload) > read_limit:
            return status, b"", time.monotonic() - started, "response too large"
        if guarded and read_limit and response.length not in (None, 0):
            return status, b"", time.monotonic() - started, "incomplete response"
        return status, payload, time.monotonic() - started, ""
    except TimeoutError:
        return status if guarded else None, b"", time.monotonic() - started, "timed out"
    except (OSError, http.client.HTTPException):
        elapsed = time.monotonic() - started
        detail = "timed out" if elapsed >= timeout else "connection failed"
        if before_answer and elapsed < timeout:
            detail = "no response bytes"
        return status if guarded else None, b"", elapsed, detail
    finally:
        if watchdog is not None:
            watchdog.cancel()
        connection.close()


def _judge(
    status: int | None, elapsed: float, detail: str, *, budget: float
) -> tuple[bool, str]:
    if status is None:
        return False, detail or "connection failed"
    if detail == "response too large":
        return False, detail
    if status >= 500:
        return False, f"HTTP {status}"
    if elapsed >= budget:
        return False, f"slower than {budget:g}s"
    return True, ""


def _check(
    target: str, *, ok: bool, status: int | None, elapsed: float, detail: str
) -> dict[str, Any]:
    return {
        "target": target,
        "ok": ok,
        "status": status,
        "elapsed_s": round(elapsed, 3),
        "detail": detail,
    }


def _validate_budget(budget: float) -> float:
    if (
        isinstance(budget, bool)
        or not isinstance(budget, (int, float))
        or not math.isfinite(budget)
        or budget <= 0
    ):
        raise VerifyFailure("budget must be a finite positive number")
    return float(budget)


def check_get(
    base_url: str, path: str, *, budget: float = DEFAULT_API_BUDGET_S
) -> dict[str, Any]:
    budget = _validate_budget(budget)
    url = base_url.rstrip("/") + path
    headers = {"Connection": "close", "Accept": "application/json, text/html;q=0.9"}
    status, _payload, elapsed, detail = _exchange(
        url, method="GET", timeout=budget, headers=headers
    )
    ok, detail = _judge(status, elapsed, detail, budget=budget)
    return _check(path, ok=ok, status=status, elapsed=elapsed, detail=detail)


def discover_api_paths(
    base_url: str, *, budget: float = DEFAULT_API_BUDGET_S
) -> tuple[list[str], bool]:
    """Return the GET targets and whether the product route contracts were loaded."""
    budget = _validate_budget(budget)
    pages, contracts, loaded = joined_contracts()
    status, payload, elapsed, detail = _exchange(
        base_url.rstrip("/") + "/openapi.json",
        method="GET",
        timeout=budget,
        headers={"Connection": "close", "Accept": "application/json"},
        read_limit=JSON_LIMIT,
    )
    ok, detail = _judge(status, elapsed, detail, budget=budget)
    if not ok or status != 200:
        reason = detail or "openapi.json did not answer"
        raise VerifyFailure(reason, check=_openapi_check(status, elapsed, reason))
    try:
        document = json_depth.loads(payload.decode("utf-8"), max_depth=512)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerifyFailure(
            "openapi.json was not JSON",
            check=_openapi_check(status, elapsed, "openapi.json was not JSON"),
        ) from exc
    paths = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(paths, dict):
        raise VerifyFailure(
            "openapi.json has no paths",
            check=_openapi_check(status, elapsed, "openapi.json has no paths"),
        )
    gets = [
        path for path, item in paths.items() if isinstance(item, dict) and "get" in item
    ]
    targets = select_api_targets(pages, contracts, gets)
    if not targets:
        raise VerifyFailure("no routes to check")
    return targets, loaded


def _wait_for_worker(base_url: str, *, budget: float) -> bool:
    """Wait until ``/`` answers inside the budget.

    Monitor runs one worker. A GET that the client abandons at the budget keeps
    running on that worker, so the next route would be timed while it is only
    queued. This wait is not a check. It returns False immediately on a refused
    connection or when the worker never frees within the bounded wait cap.
    """
    wait_cap = min(15.0, budget * 2.0)
    deadline = time.monotonic() + wait_cap
    for _ in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        status, _payload, elapsed, detail = _exchange(
            base_url.rstrip("/") + "/",
            method="GET",
            timeout=min(budget, remaining),
            headers={"Connection": "close", "Accept": "text/html"},
        )
        if status is not None and elapsed < budget:
            return True
        if status is None and detail == "connection failed":
            return False
    return False


def run_api(
    base_url: str,
    paths: Sequence[str],
    *,
    budget: float = DEFAULT_API_BUDGET_S,
    product_contracts: bool,
    slow_threshold: float = DEFAULT_SLOW_THRESHOLD_S,
) -> dict[str, Any]:
    budget = _validate_budget(budget)
    slow_threshold = _validate_budget(slow_threshold)
    checks: list[dict[str, Any]] = []
    for index, path in enumerate(paths):
        item = check_get(base_url, path, budget=budget)
        checks.append(item)
        if item["status"] is not None or index + 1 >= len(paths):
            continue
        if _wait_for_worker(base_url, budget=budget):
            continue
        for rest in paths[index + 1 :]:
            checks.append(
                _check(
                    rest,
                    ok=False,
                    status=None,
                    elapsed=0.0,
                    detail="not checked; server did not recover",
                )
            )
        break
    slow = [
        item["target"]
        for item in checks
        if item["ok"] and item["elapsed_s"] >= slow_threshold
    ]
    return _area(
        "api",
        checks,
        base_url=base_url,
        budget_s=budget,
        slow_threshold_s=slow_threshold,
        slow=slow,
        product_contracts=product_contracts,
    )


def _json_object(payload: bytes | str) -> dict[str, Any]:
    try:
        document = json_depth.loads(payload, max_depth=512)
    except (ValueError, RecursionError):
        return {}
    return document if isinstance(document, dict) else {}


def _sources_tool(
    base_url: str, name: str, arguments: dict[str, str], *, timeout: float, peer: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}
    status, payload, elapsed, detail = _exchange(
        base_url.rstrip("/") + "/mcp", method="POST", timeout=timeout,
        body=json.dumps(request).encode(), read_limit=TOOL_LIMIT, guarded=peer,
        headers={"Connection": "close", "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
    )
    document = _json_object(payload)
    result = document.get("result")
    if not detail and elapsed >= timeout:
        detail = f"slower than {timeout:g}s"
    if not detail and status != 200:
        detail = f"HTTP {status}" if status is not None else "connection failed"
    if not detail and (
        "error" in document or not isinstance(result, dict) or result.get("isError", False) is not False
        or (peer and (document.get("jsonrpc") != "2.0" or document.get("id") != request["id"]))
    ):
        detail = f"{name} failed"
    check = _check(name, ok=not detail, status=status, elapsed=elapsed, detail=detail)
    return check, result if not detail and isinstance(result, dict) else {}


def _tool_text(result: dict[str, Any]) -> str:
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return ""
    text = content[0].get("text")
    return text if isinstance(text, str) else ""


def _peer_identity(base_url: str, budget: float) -> tuple[dict[str, Any], str | None]:
    """Ask the primary for the metadata identity of the store it resolves, without hashing the whole DB."""
    check, result = _sources_tool(base_url, "mcp_server_identity", {}, timeout=budget, peer=True)
    check["target"] = "store_selection"
    data = _json_object(_tool_text(result))
    identity = data.get("sources_db_meta_identity")
    size = data.get("sources_db_bytes")
    if (isinstance(identity, dict) and identity.get("scheme") == "file-meta-v1"
            and isinstance(digest := identity.get("sha256"), str) and re.fullmatch("[0-9a-f]{64}", digest)
            and type(size) is int and size > 0):
        return check, digest
    check.update(ok=False, detail=check["detail"] or "invalid primary store identity")
    return check, None


def _check_sources_selection(budget: float) -> dict[str, Any]:
    started = time.monotonic()
    detail = ""
    try:
        generations.verify_selection()
    except generations.GenerationError as exc:
        detail = exc.reason
    elapsed = time.monotonic() - started
    if not detail and elapsed >= budget:
        detail = f"slower than {budget:g}s"
    return _check("store_selection", ok=not detail, status=None, elapsed=elapsed, detail=detail)


def run_sources(
    base_url: str, word: str, *, budget: float = DEFAULT_BUDGET_S
) -> dict[str, Any]:
    """Probe the running Sources server and verify its store selection."""
    budget = _validate_budget(budget)
    peer = bool(os.environ.get("LU_PLACED_LAUNCH"))
    health_url = base_url.rstrip("/") + "/health"
    status, payload, elapsed, detail = _exchange(
        health_url,
        method="GET",
        timeout=budget,
        headers={"Connection": "close", "Accept": "application/json"},
        read_limit=4096, guarded=peer,
    )
    health = _json_object(payload)
    ok = status == 200 and not detail and elapsed < budget and health.get("status") == "ok"
    checks = [_check("/health", ok=ok, status=status, elapsed=elapsed,
                     detail="" if ok else detail or "health not ok")]
    before = None
    if not peer:
        selection = _check_sources_selection(budget)
    elif (not ok or "LU_SOURCES_DB" in os.environ or not isinstance(path := health.get("db_path"), str)
          or not Path(path).is_absolute() or ".." in Path(path).parts or not path.endswith("/data/sources.db")):
        selection = _check("store_selection", ok=False, status=None, elapsed=0.0, detail="primary selector unavailable")
    else:
        selection, before = _peer_identity(base_url, budget)
    checks.append(selection)
    if status is None:
        checks.append(_check("verify_word", ok=False, status=None, elapsed=0.0,
                             detail="skipped because /health did not answer"))
        return _area("sources", checks, base_url=base_url, budget_s=budget, word=word)

    lookup, result = _sources_tool(base_url, "verify_word", {"word": word}, timeout=TOOL_TIMEOUT_S, peer=peer)
    match = "matches in VESUM" in _tool_text(result)
    if peer:
        evidence = result.get("structuredContent")
        match = (match and isinstance(evidence, dict) and evidence.get("tool") == "verify_word"
                 and evidence.get("status") == "ok" and evidence.get("success") is True
                 and isinstance(query := evidence.get("query"), dict) and query.get("word") == word
                 and type(count := evidence.get("match_count")) is int and count > 0)
    if lookup["ok"] and not match:
        lookup.update(ok=False, detail="verify_word failed")
    checks.append(lookup)
    extra = {}
    if before is not None:
        # The lookup and the two attestations are separate requests. Refuse a switch across the probe.
        after_check, after = _peer_identity(base_url, budget)
        selection["elapsed_s"] = round(selection["elapsed_s"] + after_check["elapsed_s"], 3)
        if after != before:
            selection.update(ok=False, status=after_check["status"],
                             detail=after_check["detail"] or "primary store changed")
        else:
            extra["sources_db_meta_identity"] = {"scheme": "file-meta-v1", "sha256": before}
    return _area("sources", checks, base_url=base_url, budget_s=budget, word=word, **extra)


def pinned_units(text: str) -> list[str]:
    """Service names in ``Requires=`` of the loopback target. That line is the pin."""
    names: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("Requires="):
            continue
        for part in line.split("=", 1)[1].split():
            if _UNIT.fullmatch(part) and part not in names:
                names.append(part)
    if not names:
        raise VerifyFailure("loopback target names no units")
    return names


def _loopback_text() -> str:
    path = machinery_path(_LOOPBACK_RELATIVE)
    if not path.is_file():
        raise VerifyFailure("loopback target unreadable")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise VerifyFailure("loopback target unreadable") from exc
    if len(text) > 65_536:
        raise VerifyFailure("loopback target unreadable")
    return text


def _registry_checks() -> list[dict[str, Any]]:
    """One check per checkout here whose repository declares a worktree registry: ``absent`` or ``damaged`` fails (#3323).

    What cannot be looked up is a failed check too, so the unit checks and the receipt never depend on it."""
    from lu_machinery.common.git_credentials import repository_registry
    from lu_machinery.dispatcher import git

    def check(target: str, detail: str) -> dict[str, Any]:
        return _check(target, ok=not detail, status=None, elapsed=0.0, detail=detail)

    try:
        repositories = repository_registry(git._fleet_repos_path())
    except (OSError, ValueError):
        return [check("worktree_registry", "the fleet catalog cannot be read")]
    checks = []
    for key, repository in repositories.items():
        if not repository.get("worktree_registry"):
            continue
        try:
            checkout, info = git.resolve_repo(key)
            registry = git.registry_path(checkout, info)
            if registry is None or not (checkout / ".git").exists():
                continue  # this server has no checkout of that repository
        except (OSError, ValueError):
            checks.append(check(f"worktree_registry:{key}", "the checkout cannot be resolved; check LU_REPOS_ROOT"))
            continue
        detail = "" if os.path.lexists(registry) else "absent"
        try:
            git.read_registry(registry)
        except (OSError, ValueError, RecursionError):
            detail = "damaged"
        checks.append(check(f"worktree_registry:{key}", detail))
    return checks


def run_host() -> dict[str, Any]:
    from lu_machinery.orchestration.dispatch_isolation import resolve_user_bus

    units = pinned_units(_loopback_text())
    registries = _registry_checks()
    bus = resolve_user_bus(os.environ)
    if bus.unavailable is not None and "XDG_RUNTIME_DIR" not in os.environ:
        checks = [
            _check(
                unit, ok=False, status=None, elapsed=0.0, detail="user bus unavailable"
            )
            for unit in units
        ]
        return _area("host", [*checks, *registries])
    checks = []
    for unit in units:
        started = time.monotonic()
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                env=bus.env,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            checks.append(
                _check(
                    unit,
                    ok=False,
                    status=None,
                    elapsed=time.monotonic() - started,
                    detail="not active",
                )
            )
            continue
        state = result.stdout.strip()
        elapsed = time.monotonic() - started
        if result.returncode == 0 and state == "active":
            checks.append(_check(unit, ok=True, status=0, elapsed=elapsed, detail=""))
        else:
            detail = state if state in _UNIT_STATES else "not active"
            checks.append(
                _check(
                    unit,
                    ok=False,
                    status=result.returncode,
                    elapsed=elapsed,
                    detail=detail,
                )
            )
    return _area("host", [*checks, *registries])


def _area(name: str, checks: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    failed = [item["target"] for item in checks if not item["ok"]]
    body: dict[str, Any] = {
        "area": name,
        "ok": not failed,
        "passed": len(checks) - len(failed),
        "failed": failed,
        "checks": checks,
    }
    body.update(extra)
    return body


def _openapi_check(status: int | None, elapsed: float, detail: str) -> dict[str, Any]:
    return _check("/openapi.json", ok=False, status=status, elapsed=elapsed, detail=detail)


def _failed_area(
    name: str, detail: str, *, check: dict[str, Any] | None = None, **extra: Any
) -> dict[str, Any]:
    item = check or _check(name, ok=False, status=None, elapsed=0.0, detail=detail)
    return _area(name, [item], **extra)


def build_receipt(areas: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "verify-run.v1",
        "ok": all(area["ok"] for area in areas),
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "areas": areas,
    }


def run(
    areas: Sequence[str],
    *,
    base_url: str = DEFAULT_MONITOR,
    sources_url: str = DEFAULT_SOURCES,
    word: str = DEFAULT_WORD,
    budget: float | None = None,
    api_paths: Sequence[str] | None = None,
    product_contracts: bool | None = None,
    pages_manifest: Path | None = None,
    pages_specs: Sequence[Any] | None = None,
    pages_budgets: Any | None = None,
    pages_policy: Any | None = None,
    pages_expect_product: bool | None = None,
    pages_enforce_full_inventory: bool | None = None,
    pages_selected: Sequence[str] | None = None,
    page_budget_s: float | None = None,
    pages_total_budget_s: float | None = None,
    pages_adapter_factory: Any | None = None,
) -> dict[str, Any]:
    """Run the named areas and return the receipt. The first setup error fails that area only."""
    unknown = [area for area in areas if area not in AREAS]
    if unknown or not areas:
        raise VerifyFailure("area must be api, sources, host, or pages")
    if budget is not None:
        budget = _validate_budget(budget)
    api_budget = DEFAULT_API_BUDGET_S if budget is None else budget
    sources_budget = DEFAULT_BUDGET_S if budget is None else budget
    results: list[dict[str, Any]] = []
    for area in areas:
        if area == "api":
            try:
                if api_paths is None:
                    paths, loaded = discover_api_paths(base_url, budget=api_budget)
                else:
                    paths, loaded = list(api_paths), bool(product_contracts)
                results.append(
                    run_api(
                        base_url,
                        paths,
                        budget=api_budget,
                        product_contracts=loaded,
                    )
                )
            except VerifyFailure as exc:
                results.append(
                    _failed_area(
                        "api",
                        exc.detail,
                        check=exc.check,
                        base_url=base_url,
                        budget_s=api_budget,
                    )
                )
        elif area == "sources":
            try:
                results.append(run_sources(sources_url, word, budget=sources_budget))
            except VerifyFailure as exc:
                results.append(
                    _failed_area("sources", exc.detail, base_url=sources_url)
                )
        elif area == "pages":
            from lu_machinery.ops import verify_pages

            results.append(
                verify_pages.run_pages(
                    base_url,
                    specs=pages_specs,
                    manifest_path=pages_manifest,
                    budgets=pages_budgets,
                    policy=pages_policy,
                    expect_product=pages_expect_product,
                    enforce_full_inventory=pages_enforce_full_inventory,
                    selected_pages=pages_selected,
                    page_budget_s=page_budget_s if page_budget_s is not None else budget,
                    total_budget_s=pages_total_budget_s,
                    adapter_factory=pages_adapter_factory,
                    contracts_loader=joined_contracts,
                )
            )
        else:
            try:
                results.append(run_host())
            except VerifyFailure as exc:
                results.append(_failed_area("host", exc.detail))
    return build_receipt(results)


def _run_checkout(budget: float | None) -> dict[str, Any]:
    from lu_machinery.api.monitor_context import production_context
    from lu_machinery.api.snapshot_store import SNAPSHOT_DB_ENV, snapshot_db_path

    if Path(__file__).resolve().parents[2] != Path.cwd() or not Path(".git").exists():
        raise VerifyFailure("Run --checkout from the root of a machinery Git checkout using its own code.")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "--no-optional-locks", *args], text=True, stderr=subprocess.DEVNULL, timeout=DEFAULT_API_BUDGET_S,
        ).strip()

    try:
        identity = {"commit": git("rev-parse", "HEAD"), "clean": not git("status", "--porcelain", "-uall")}
    except (OSError, subprocess.SubprocessError) as exc:
        raise VerifyFailure("Cannot read the checkout commit and status.") from exc

    tempfile.gettempdir()  # Resolve the writable temp root before disabling writes during imports.
    with (
        tempfile.TemporaryDirectory(dir=os.getenv("LU_TASK_SCRATCH")) as directory,
        socket.create_server((_require_loopback(DEFAULT_MONITOR)[0], 0)) as sock,
    ):
        # A live read also signals demand through the store's .reads FIFO. Copy committed WAL data only.
        copy = Path(directory) / "snapshots.sqlite3"
        try:
            ctx = production_context()
            store = snapshot_db_path(ctx).resolve()
            source = store.as_uri() + "?mode=ro"
            if not store.with_name(store.name + "-wal").exists():
                source += "&immutable=1"
            with (
                contextlib.closing(sqlite3.connect(source, uri=True)) as live,
                contextlib.closing(sqlite3.connect(copy)) as dest,
            ):
                live.backup(dest)
                dest.execute("SELECT key FROM snapshots LIMIT 1")
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise VerifyFailure("Checkout verification needs a readable Monitor snapshot store on this server.") from exc

        address = sock.getsockname()
        # Some GETs try to refresh caches even without a lifespan. Keep detached workers
        # offline until CLI exit, including while the main thread writes the receipt.
        active = True

        def offline(event: str, args: tuple[Any, ...]) -> None:
            if not active and (__name__ != "__main__" or threading.current_thread() is threading.main_thread()):
                return
            if (
                event in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.remove", "os.rename",
                          "os.chmod", "os.mkdir", "socket.sendto"}
                or (event == "socket.connect" and args[1] != address)
                or (event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
                or (event == "sqlite3.connect" and args[0] != ":memory:" and "mode=ro" not in str(args[0]))
            ):
                raise PermissionError("offline Monitor verification")

        sys.addaudithook(offline)
        old = os.environ.get(SNAPSHOT_DB_ENV)
        os.environ[SNAPSHOT_DB_ENV] = str(copy)
        try:
            import uvicorn

            from lu_machinery.api.main import create_app

            app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
            server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="critical", access_log=False))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                receipt = run(["api"], base_url=f"http://{address[0]}:{address[1]}", budget=budget)
                return {**receipt, "checkout": identity}
            finally:
                server.should_exit = True
                thread.join(timeout=DEFAULT_API_BUDGET_S)
        except ImportError as exc:
            raise VerifyFailure("Checkout verification needs the Monitor API dependencies installed.") from exc
        finally:
            active = False
            if old is None:
                os.environ.pop(SNAPSHOT_DB_ENV, None)
            else:
                os.environ[SNAPSHOT_DB_ENV] = old


def _parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog=f"{_MACHINERY}.ops.verify_run",
        description=(
            "Check that Monitor pages and GET routes, Sources, pinned host units, or visible page facts hold.\n"
            "Run it before commit and before enqueue when a change touches that area, or opt into --area pages.\n"
            "Do not use it as a load test, and do not point it at anything but loopback."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.verify_run --area api --checkout\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.verify_run --area api\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.verify_run --area sources\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.verify_run --area host --area sources\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.verify_run --area pages --base-url http://127.0.0.1:8765\n"
            "\n"
            "Outputs:\n"
            "  A JSON receipt on stdout (schema_version verify-run.v1). "
            "--receipt also writes that same document.\n"
            "  The receipt has status, elapsed time, and a short detail. It has no response bodies.\n"
            "  --area pages adds separate expected, checked, failed, and unobserved counts and exact page/row/fact.\n"
            "\n"
            "Exit codes:\n"
            "  0  every requested check passed.\n"
            "  1  a check failed, timed out, had unobserved gaps, or could not be set up.\n"
            "  2  the arguments are wrong.\n"
            "\n"
            "Related:\n"
            "  agents_extensions/shared/skills/verify/SKILL.md maps each area to this command.\n"
            "  Page and route contracts: lu_machinery/api/route_contracts.py "
            "(all_page_contracts, all_route_contracts).\n"
            "  Page fact verifier and coverage activation interface: lu_machinery/ops/verify_pages.py.\n"
            "  Pinned units: Requires= in lu_machinery/packaging/systemd/learn-ukrainian-loopback.target.\n"
            "  Sources: loopback /health, /mcp verify_word, and read-only store selection.\n"
            "  Placed launches check mcp_server_identity around the lookup through loopback.\n"
            "  LU_SOURCES_DB selects an explicit local path. LU_PRODUCT_ROOT binds the default product checkout. "
            "LU_VERIFY_BROWSER_BIN selects the headless browser binary."
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    parser.add_argument(
        "--area",
        action="append",
        required=True,
        choices=AREAS,
        metavar="AREA",
        help="Area to check: api, sources, host, or pages. Repeat the flag to check more than one. Example: --area api",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--checkout", action="store_true", help="Check this checkout on a private port (--area api only).")
    target.add_argument(
        "--base-url",
        default=DEFAULT_MONITOR,
        help=f"Loopback Monitor origin for --area api and --area pages (default: {DEFAULT_MONITOR}). Example: http://127.0.0.1:8765",
    )
    parser.add_argument(
        "--sources-url",
        default=DEFAULT_SOURCES,
        help=f"Loopback Sources origin for --area sources (default: {DEFAULT_SOURCES}). Example: http://127.0.0.1:8766",
    )
    parser.add_argument(
        "--word",
        default=DEFAULT_WORD,
        help=f"Ukrainian form passed to one verify_word call (default: {DEFAULT_WORD}). Example: мова",
    )
    parser.add_argument(
        "--budget-seconds",
        type=float,
        default=None,
        help=(
            "Seconds each API GET, Sources /health, and store selection check must finish within "
            f"(defaults: {DEFAULT_API_BUDGET_S:g}s for api, {DEFAULT_BUDGET_S:g}s for sources; "
            f"passing api routes at or above {DEFAULT_SLOW_THRESHOLD_S:g}s are reported in slow). "
            f"The verify_word call allows {TOOL_TIMEOUT_S:g}s."
        ),
    )
    parser.add_argument(
        "--pages-manifest",
        type=Path,
        default=None,
        help=(
            "JSON manifest (verify-pages-manifest.v1) for --area pages. "
            "Default: built-in opt-in machinery home spec. Example: tests/ops/fixtures/verify_pages/manifest.json"
        ),
    )
    parser.add_argument(
        "--page",
        action="append",
        default=None,
        metavar="PATH",
        help="Canonical page path filter for --area pages (repeatable). Default: all selected specs. Example: --page /machinery",
    )
    parser.add_argument(
        "--expect-product",
        action="store_true",
        default=False,
        help="For --area pages, fail closed when joined_contracts() loads no product contracts or expected product page. Default: false.",
    )
    parser.add_argument(
        "--enforce-full-inventory",
        action="store_true",
        default=False,
        help="For --area pages, require a registered PageFactSpec for every joined_contracts() page. Default: false.",
    )
    parser.add_argument(
        "--page-budget-seconds",
        type=float,
        default=None,
        help="Per-page finite timeout in seconds for --area pages. Default: manifest budget or 15s. Example: 10",
    )
    parser.add_argument(
        "--pages-total-budget-seconds",
        type=float,
        default=None,
        help=(
            "Total finite timeout in seconds for --area pages, browser startup included. "
            "Default: manifest budget or 60s. Example: 30"
        ),
    )
    parser.add_argument(
        "--receipt",
        type=Path,
        default=None,
        help="Also write the JSON receipt to this path. Stdout always receives it. Default: stdout only.",
    )
    args = parser.parse_args(argv)
    if args.checkout and __name__ == "__main__":
        signal.signal(signal.SIGTERM, lambda sig, frame: sys.exit(128 + sig))
        logging.disable(logging.ERROR)  # Expected offline cache refresh errors can include host paths.
    if args.checkout and args.area != ["api"]:
        parser.error("--checkout requires --area api alone")
    for flag_name, value in (
        ("--budget-seconds", args.budget_seconds),
        ("--page-budget-seconds", args.page_budget_seconds),
        ("--pages-total-budget-seconds", args.pages_total_budget_seconds),
    ):
        if value is not None and (not math.isfinite(value) or value <= 0):
            parser.error(f"{flag_name} must be a finite positive number")
    for flag_name, value in (
        ("--page-budget-seconds", args.page_budget_seconds),
        ("--pages-total-budget-seconds", args.pages_total_budget_seconds),
    ):
        if value is not None and value > 3600.0:
            parser.error(f"{flag_name} must be <= 3600 seconds")
    if "pages" in args.area and args.budget_seconds is not None and args.budget_seconds > 3600.0:
        parser.error("--budget-seconds for --area pages must be <= 3600 seconds")
    if not args.word.strip():
        parser.error("--word must be non-empty")
    try:
        receipt = _run_checkout(args.budget_seconds) if args.checkout else run(
            args.area,
            base_url=args.base_url,
            sources_url=args.sources_url,
            word=args.word,
            budget=args.budget_seconds,
            pages_manifest=args.pages_manifest,
            pages_expect_product=True if args.expect_product else None,
            pages_enforce_full_inventory=True if args.enforce_full_inventory else None,
            pages_selected=args.page,
            page_budget_s=args.page_budget_seconds,
            pages_total_budget_s=args.pages_total_budget_seconds,
        )
    except VerifyFailure as exc:
        print(f"REFUSED: {exc.detail}", file=sys.stderr)
        return 1
    text = json.dumps(receipt, indent=2, ensure_ascii=False) + "\n"
    sys.stdout.write(text)
    if args.receipt is not None:
        args.receipt.write_text(text, encoding="utf-8")
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
