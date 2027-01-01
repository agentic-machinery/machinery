"""Prove the readings behind one publication from page history, dispatcher files and GitHub."""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from collections import Counter, deque
from compression import zstd
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from html.parser import HTMLParser
from itertools import groupby, pairwise
from pathlib import Path
from time import monotonic
from typing import Any, NamedTuple
from urllib.parse import unquote, urljoin, urlsplit

import yaml

from lu_machinery.api import page_history, page_life
from lu_machinery.api.page_life import _sha256_bytes as digest
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import product_root, project_interpreter
from lu_machinery.guardrails.worktree_containment import resolve_main_root_without_git
from lu_machinery.intake import http_safe
from lu_machinery.maintenance import task_folder_pack
from lu_machinery.ops import page_state
from lu_machinery.orchestration import integration_sweep
from lu_machinery.orchestration import task_record_store as store
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from lu_machinery.review import closeout_cli
from lu_machinery.review.model_catalog import canonical_model_id, load_model_catalog
from lu_machinery.review.second_seat import concrete_family
from lu_machinery.state_paths import batch_state_dir
from lu_machinery.telemetry import emit

SITE = load_fleet_repos()["public"].github
UNKNOWN = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, LookupError, TypeError, AttributeError)
RECORD = "plans/teacher-reads/{kind}/{slug}.json"
BEFORE_CHECK = "plans/teacher-reads/before-check.json"
SOURCES = "site/src/data/source-checks/{kind}/{slug}.json"
LINK_REPAIRS = "plans/link-repairs/{kind}/{slug}.json"
LINK_REPAIRS_SCHEMA = "link-repairs.v1"
TEXT_REPAIRS = "plans/text-repairs/{kind}/{slug}.json"
TEXT_REPAIRS_SCHEMA = "text-repairs.v1"
_MAX_REPAIRED_SENTENCES = 10  # not-a-parameter: part of the text repair rule
_MAX_ADDED_SENTENCES = 2  # not-a-parameter: part of the text repair rule
_MAX_LINK_URL_CHARS = 2048  # not-a-parameter: structural URL length guard
_MAX_LINK_REASON_CHARS = 300  # not-a-parameter: structural receipt reason length guard
_LINK_PROBE_TIMEOUT_S = 10.0  # not-a-parameter: bounded network probe timeout for replacement links
_LINK_PROBE_MAX_REDIRECTS = 5  # not-a-parameter: bounded redirect hop cap for replacement link probes
_LINK_PROBE_MAX_BYTES = 1024  # not-a-parameter: bounded preview read when falling back from HEAD to GET
_LINK_BUILD_TIMEOUT_S = 180.0  # not-a-parameter: bounded single-page Astro build timeout for link comparison
_VOID_HTML_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
})
_REDIRECT_META_RE = re.compile(r'http-equiv\s*=\s*["\']?refresh', re.IGNORECASE)
_ARCHIVE_WAYBACK_RE = re.compile(r"^/web/[0-9]{4,14}(?:[a-z]{2}_)?/https?://\S+$")
_ARCHIVE_ITEM_RE = re.compile(r"^/(?:details|download|stream)/[^/]+(?:/.*)?$")
_ARCHIVE_TODAY_HOSTS = frozenset({
    "archive.today", "archive.ph", "archive.is", "archive.md", "archive.vn", "archive.li", "archive.fo",
})
_ARCHIVE_TODAY_PATH_RE = re.compile(r"^/(?:[0-9]{4}\.[0-9]{2}\.[0-9]{2}-[0-9]{6}/https?://\S+|[A-Za-z0-9]{4,16}/?)$")
_ARCHIVE_TODAY_NON_SNAPSHOT = frozenset({"submit", "newest", "oldest", "faq", "about"})
_PERMA_PATH_RE = re.compile(r"^/[A-Z0-9]{4}-[A-Z0-9]{4}(?:/.*)?$")
_TEACHER_EXTRACT_CODE = (
    "import json, sys; from pathlib import Path; "
    "from lu_machinery.ops.product_entry import load_configured_module; "
    "t = load_configured_module('scripts.review.teacher_read', product_root=Path.cwd()); "
    "page = sys.argv[1]; "
    "out = [list(t._extract_html_main(t.built_html_path(page, Path(d)), Path(d), "
    "normalize_a1_index=(page == 'a1/index'), force_dom=True)) for d in sys.argv[2:4]]; "
    "print(json.dumps(out, ensure_ascii=False))"
)
_SINGLE_PAGE_ASTRO_CONFIG = (
    "import { fileURLToPath } from 'node:url';\n"
    "import { realpathSync } from 'node:fs';\n"
    "import { defineConfig } from 'astro/config';\n"
    "import mdx from '@astrojs/mdx';\n"
    "import react from '@astrojs/react';\n"
    "import { siteMarkdown } from './plugins/mdx-compile-cache.mjs';\n"
    "const root = fileURLToPath(new URL('.', import.meta.url));\n"
    "const nm = realpathSync(fileURLToPath(new URL('./node_modules', import.meta.url)));\n"
    "export default defineConfig({\n"
    "  site: 'https://learn-ukrainian.github.io',\n"
    "  trailingSlash: 'always',\n"
    "  markdown: { processor: siteMarkdown() },\n"
    "  vite: { server: { fs: { allow: [root, nm] } }, resolve: { alias: { '@site': root, "
    "'@astrojs/starlight/components': fileURLToPath(new URL('./src/starlight-compat/index.ts', import.meta.url)) }, "
    "dedupe: ['react', 'react-dom'] } },\n"
    "  integrations: [mdx(), react()],\n"
    "});\n"
)
NEW_WORKFLOWS = frozenset({"a1", "bio", "hist"})
# Lives and lessons with a "published" switch. The lesson site builds nothing from one that says false.
SWITCH = {"bio": "site/src/data/bio/entries/{}/entry.json", "hist": "site/src/data/history/lessons/{}/lesson.json"}
HIDDEN = "hidden, not checked"
# not-a-parameter: together far below the 100 requests that GitHub serves one account at a time
PAGES_AT_ONCE, FILES_AT_ONCE = 8, 4
RENEWAL_TIMEOUT_S = 60.0  # not-a-parameter: one minute of the publisher's ten for all optional proofs
_RENEWAL_DEADLINE: ContextVar[float | None] = ContextVar("renewal_deadline", default=None)
# Same set as WRITING_STEPS in learn-ukrainian's scripts/review/teacher_read.py: steps that one commit may hold together.
WRITING_STEPS = frozenset({"sources", "scenes", "draft", "fact_check", "edit", "additions", "render", "hidden_page"})
TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
SHA = re.compile(r"[a-f0-9]{40}")
FINGERPRINT = re.compile(r"sha256-(?:v2-)?b64:[\w-]{43}|[a-f0-9]{64}", re.ASCII)
FRONTMATTER = re.compile(r"^\ufeff?---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.DOTALL)
# Same exercise-form normalization as learn-ukrainian's scripts/review/teacher_read.py (_exercise_forms).
_UI_LANGUAGE = r"(?: isUkrainian=\{(?P<%s>true|false)\})?"
_EXERCISE_RE = re.compile(
    r"^<MarkTheWords client:only='react'" + _UI_LANGUAGE % "frozen_ui" + r">\n"
    r"  <MarkTheWordsActivity(?P<words> instruction=\"(?P<instruction>[^\"\n]*)\" text=\"(?P<text>[^\"\n]*)\")"
    r" correctWords=\{JSON\.parse\(`(?P<answers>[^`\n]*)`\)\} />\n</MarkTheWords>$"
    r"|^<MarkTheWords client:only='react'" + _UI_LANGUAGE % "mark_ui" + r"(?P<mark> instruction=.*) />$"
    r"|^<Unjumble client:only='react'(?P<order> .*?)" + _UI_LANGUAGE % "order_ui" + r" />$",
    re.MULTILINE,
)
_FROZEN_IMPORT = "import { MarkTheWordsActivity } from '@site/src/components/MarkTheWords';\n"
_LEADING_IMPORTS = re.compile(r"^(?:[ \t]*\n|import [^\n]+;\n)+")
_FROZEN_IMPORT_LINE = re.compile(rf"(?m)^{re.escape(_FROZEN_IMPORT)}")
# The lesson site's `source:order` prints these lines and nobody else does.
ORDER_PAGE = re.compile(r"(?m)^## The page: (\S+)$")
ORDER_SENTENCE = re.compile(r"(?m)^- \[([0-9a-f]{8})\] ")
# One line of such an order: the number of a sentence that needs an answer, its place on the page and its text.
ORDER_LINE = re.compile(r"(?:- )?(?:\[([0-9a-f]{8})\] )?(?:\(([a-z][A-Za-z0-9 .-]*)\) )?(.+)")
ANSWER_KEY = re.compile(r"""["'](?:must|verdict)["']\s*:""")
# Permanent copies of the attached orders, as <sha256>.md in the batch state. The CTO seat keeps them.
PACKETS = "page-proof-packets"
NAMED_DIGEST = re.compile(r"(?<![\w/-])[0-9a-f]{64}(?![\w/-])")
_HEX_ONLY = bytes(byte if byte in b"0123456789abcdef" else 32 for byte in range(256))


@dataclass
class Step:
    page: str
    step: str
    code: int
    reason: str
    run: dict[str, Any] | None = None
    approved_at: str | None = None
    span: tuple[datetime, datetime] | None = None
    answer_count: int = 0
    additional_text: str = ""
    faults: tuple[str, ...] = ()

    @property
    def outcome(self):
        return ("proved", "missing", "unknown")[self.code]

    def __str__(self):
        if self.step == HIDDEN:
            return f"{self.page}  {HIDDEN}"
        note = ""
        if self.additional_text:
            note = "  additional text: " + json.dumps(self.additional_text, ensure_ascii=False)[1:-1]
        return f"{self.page}  {self.step}  {self.outcome}  {self.reason}{note}"


class Comparison(NamedTuple):
    """One finished run that compared sentences of the page with their sources."""

    model: str
    start: datetime
    end: datetime
    asked: list[str]
    answered: set[str]
    run: dict[str, Any]
    faults: dict[str, set[tuple[str, str]]]  # What the run found wrong with a sentence: verdict and reason.


def run_name(run):
    return run["task_id"] if emit.record_visibility(run) == emit.PUBLIC else "private run"


def wrong_time(page, step, claim, spans):
    """A typed time must be that of one of these runs. Nothing typed is nothing claimed.

    Authors note the time when the answer reaches them, on the first 21 pages up to four minutes after the end.
    """
    arrival = timedelta(minutes=10)  # not-a-parameter: part of what a recorded reading time means
    at = page_life._parse_utc_ts(claim)
    if not claim or (at and any(start <= at <= end + arrival for start, end in spans)):
        return []
    ended = f", which ended {max(end for _, end in spans):%Y-%m-%dT%H:%M:%SZ}" if spans else ""
    return [Step(page, step, 1, f"{claim} is not the time of its run{ended}")]


def mentions(text, token):
    return re.search(rf"(?<![\w/-]){re.escape(token)}(?![\w/-])", text) is not None


def read_run(path):
    data = page_state.strict_json(store.read_regular_bytes(path), max_depth=page_life._MAX_JSON_DEPTH)
    if not isinstance(data, dict):
        raise ValueError("unreadable run")
    return store.classify_task_object(path, data)


def teacher_reply(result: bytes, expected: list[bytes]) -> tuple[int, str, list[tuple[int, str]], str | None]:
    """Consume one complete reply in order. Never print an unrecorded answer in a refusal."""
    count, notes = 0, []
    missing: list[tuple[int, str]] = []
    for number, line in enumerate(result.decode().split("\n"), 1):
        if not line.strip():
            continue
        try:
            page_state.decode(line, max_depth=page_life._MAX_JSON_DEPTH)
        except page_state.Invalid:
            if line.lstrip().startswith(("{", "[", '"')):
                return count, "", missing, f"unreadable JSON on reply line {number}"
            notes.append(line)
            continue
        raw = line.encode()
        if count < len(expected) and raw == expected[count]:
            count += 1
        else:
            missing.append((number, digest(raw)))
    return count, "\n".join(notes), missing, None


def _valid_point(point: Any) -> bool:
    return bool(point.strip()) if isinstance(point, str) else (
        isinstance(point, dict) and all(isinstance(point.get(k), str) and point[k].strip() for k in ("place", "issue"))
    )


def _point_matches(point: Any, item: Any) -> bool:
    return isinstance(item, dict) and (
        item.get("issue") == point if isinstance(point, str)
        else item.get("place") == point["place"] and item.get("issue") == point["issue"]
    )


class Asked(NamedTuple):
    """One run and the sentences that it was asked to compare, for each page."""

    result: Path
    run: dict[str, Any] | None  # None when the record is unreadable.
    written: dict[str, list[str]]  # In the prompt.
    attached: list[dict[str, list[str]]]  # In files that the run was given and its prompt names by SHA-256.


def named_digests(raw):
    """Every SHA-256 that a prompt names. Few of thousands of prompts have one, and this first look is three times faster."""
    if not [word for word in raw.translate(_HEX_ONLY).split() if len(word) >= 64]:
        return frozenset()
    return frozenset(NAMED_DIGEST.findall(raw.decode(errors="replace")))


def questions(raw):
    """The sentences of each page in an order. One brief can hold the orders of several pages."""
    pages: dict[str, list[str]] = {}
    if b"## The page: " in raw:
        parts = ORDER_PAGE.split(raw.decode(errors="replace"))
        for page, order in zip(parts[1::2], parts[2::2], strict=True):
            pages.setdefault(page, []).extend(ORDER_SENTENCE.findall(order))
    return pages


class TaskFiles:
    """The task store as one check sees it. Its pages share what was read, and the next check reads anew."""

    def __init__(self, state=None):
        self._state = state  # By default the configured one, looked up only when a page needs a run.
        self._lock = threading.RLock()
        self._kept = {}

    def _once(self, key, make):
        with self._lock:  # Pages are judged side by side. The second one waits instead of reading the same again.
            if key not in self._kept:
                self._kept[key] = make()
            return self._kept[key]

    @property
    def root(self):
        return self._once("root", lambda: (self._state or batch_state_dir()) / "tasks")

    @property
    def names(self):
        def make():  # Keys keep the order of the listing and are found at once among more than 100,000 names.
            names = {self.root: dict.fromkeys(os.listdir(self.root))}
            archive = self.root / store.ARCHIVE_DIR_NAME
            with suppress(FileNotFoundError):
                names[archive] = dict.fromkeys(os.listdir(archive))
            return names

        return self._once("names", make)

    @property
    def results(self):
        def make():
            sizes = {}
            for root, names in self.names.items():
                for file in names:
                    if file.endswith(".result"):
                        path = root / file
                        sizes.setdefault(path.lstat().st_size, []).append(path)
            return sizes

        return self._once("results", make)

    @property
    def attachments(self):
        def make():
            sizes = {}
            for folder in ("*.inputs", "*.artifacts"):
                is_artifacts = folder == "*.artifacts"
                for folder_path in self.root.glob(folder):
                    if not folder_path.is_dir():
                        continue
                    packed = task_folder_pack.read_packed_manifest(folder_path) if is_artifacts else {}
                    with suppress(OSError):
                        for path in folder_path.iterdir():
                            with suppress(OSError):  # A file that went away is no copy.
                                sizes.setdefault(path.stat().st_size, []).append(path)
                                if is_artifacts and path.name.endswith(".zst"):
                                    orig_name = path.name[:-4]
                                    raw_path = path.with_name(orig_name)
                                    if orig_name and not raw_path.exists():
                                        orig_size = (
                                            packed[orig_name][0]
                                            if orig_name in packed
                                            else _zst_frame_unpacked_size(path)
                                        )
                                        if orig_size is not None and orig_size >= 0:
                                            sizes.setdefault(orig_size, []).append(raw_path)
                    for rel_name, (orig_size, _) in packed.items():
                        if "/" in rel_name and not rel_name.startswith("/") and ".." not in Path(rel_name).parts:
                            raw_path = folder_path / rel_name
                            with suppress(OSError):
                                if not raw_path.exists() and raw_path.with_name(f"{raw_path.name}.zst").is_file():
                                    sizes.setdefault(orig_size, []).append(raw_path)
            return sizes

        return self._once("attachments", make)

    def asked(self, days):
        """The runs whose prompts were written on these days, if a prompt holds an order or names a file by hash."""
        def by_day():
            found = {}
            for file in self.names[self.root]:
                if file.endswith(".prompt"):
                    path = self.root / file
                    found.setdefault(datetime.fromtimestamp(path.lstat().st_mtime, UTC).date(), []).append(path)
            return found

        def on(day):
            found = []
            for path in self._once("days", by_day).get(day, ()):
                raw = store.read_regular_bytes(path)
                written, named = questions(raw), named_digests(raw)
                if not written and not named:
                    continue
                for root, names in self.names.items():
                    if f"{path.stem}.json" not in names:
                        continue
                    try:
                        run = read_run(root / f"{path.stem}.json") or {}
                    except UNKNOWN:
                        run = None
                    if run is None or digest(raw) == run.get("prompt_sha256"):
                        found.append(Asked(root / f"{path.stem}.result", run, written, list(self.packets(run, named))))
            return found

        for day in sorted(days):
            yield from self._once(("asked", day), lambda day=day: on(day))

    def packets(self, run, named, read=questions):
        """Orders that the run was given and that its prompt names by hash. One that is lost or changed is not there."""
        try:
            given = {item["sha256"] for item in run["write_boundary"]["inputs"]}
            attached = [(item["sha256"], int(item["bytes"]), Path(item["path"]))
                        for item in page_state.decode(run["options"]["inputs"], max_depth=page_life._MAX_JSON_DEPTH)
                        if item["sha256"] in given and item["sha256"] in named]
        except UNKNOWN:
            return
        for item in attached:
            yield self._once(("packet", read, *item), lambda item=item: self._packet(*item, read))

    def _packet(self, sha, size, path, read):
        def copies():
            yield self.root.parent / PACKETS / f"{sha}.md"
            yield path
            yield from self.attachments.get(size, ())

        for copy in copies():
            with suppress(OSError, ValueError, zstd.ZstdError, EOFError):  # Another copy may still be there.
                raw = task_folder_pack.read_artifact_bytes(copy, max_bytes=size)
                if digest(raw) == sha:
                    return read(raw)
        return read(b"")


def _zst_frame_unpacked_size(path: Path) -> int | None:
    """Read the Zstandard frame header's declared unpacked size without decompressing, if present."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        head = os.read(fd, 32)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        return zstd.get_frame_info(head).decompressed_size
    except (zstd.ZstdError, ValueError):
        return None


class Runs:
    """History supplies candidates, never a verdict. Read only the matching run's prompt and final answer."""

    def __init__(self, state, page, files=None):
        self.files = files or TaskFiles(state)
        self.root, self.names = self.files.root, self.files.names
        self.page, self.history = page, page_history.read(state, page)
        self.used = set()
        self._by_fp = {}

    def prompt_matches(self, fp):
        if fp not in self._by_fp:
            needle, found = fp.encode(), []
            for file in sorted(self.names[self.root]):
                if file.endswith(".prompt"):
                    with suppress(FileNotFoundError):
                        if needle in store.read_regular_bytes(self.root / file):
                            stem = file[:-7]
                            found.extend(root / f"{stem}.json" for root, names in self.names.items() if f"{stem}.json" in names)
            self._by_fp[fp] = found
        return self._by_fp[fp]

    def candidates(self, name, answer, *, teacher_model=None, fp=None):
        # A supplied name is binding, even if a different task has an identical answer.
        if name is not None:
            if isinstance(name, str) and TASK.fullmatch(name) and ".." not in name:
                yield store.task_record_path(self.root, name)
                for root, names in self.names.items():
                    for file in store.candidate_task_record_names(name, names):
                        yield root / file
            return
        # Without a task ID, a run may cover any prefix of this version's remaining
        # answers. Hash each byte once, also allowing the dispatcher's final newline.
        hashes, sizes = set(), set()
        prefix = hashlib.sha256()
        length = 0
        for line in answer if isinstance(answer, list) else [answer]:
            prefix.update(line)
            length += len(line)
            hashes.add(prefix.hexdigest())
            prefix.update(b"\n")
            length += 1
            hashes.add(prefix.hexdigest())
            sizes.update((length - 1, length))
        for row in self.history["tasks"]:
            if row.get("result_sha256") in hashes and row.get("task_id"):
                yield from self.candidates(row["task_id"], answer)
        # Older unlabelled readings predate the page index. Filter by byte count before hashing.
        for size in sorted(sizes):
            for path in self.files.results.get(size, []):
                if digest(store.read_regular_bytes(path)) in hashes:
                    yield path.with_suffix(".json")
        # Private history deliberately omits the model and hash. An ID is only a locator.
        if teacher_model:
            for row in self.history["tasks"]:
                if not row.get("task_id") or row.get("status") != "done":
                    continue
                if row.get("private") or (row.get("result_sha256") and row["result_sha256"] not in hashes
                                          and canonical_model_id(row.get("model")) == canonical_model_id(teacher_model)):
                    yield from self.candidates(row["task_id"], answer)
            if fp:
                yield from self.prompt_matches(fp)

    def finished(self, run):
        """Start and end of a successful run for this page, or the reason why it proves nothing."""
        start = page_life._parse_utc_ts(run.get("running_at") or run.get("started_at"))
        end = page_life._parse_utc_ts(run.get("finished_at"))
        if run.get("status") != "done" or not start or not end or start > end or end > datetime.now(UTC):
            return None, "run did not finish successfully"
        if run.get("page") not in (None, self.page) or run.get("repo") != "public":
            return None, "different page or repository"
        return (start.replace(microsecond=0), end), None

    def comparisons(self, days):
        """The order names its page and sentences, so a run without a page label counts as well.

        The order stands in the prompt, or in an attached file that the prompt names by its SHA-256.
        """
        for path, run, written, attached in self.files.asked(days):
            asked = written.get(self.page)
            if run is None:
                if asked:
                    raise ValueError("unreadable run")
                continue  # Nothing says that this run is about the page.
            times, _ = self.finished(run)
            asked = asked or [i for order in attached for i in order.get(self.page, ())]
            model = canonical_model_id(run.get("resolved_model") or run.get("model")) if times and asked else None
            if not model:
                continue
            result = store.read_regular_bytes(path)
            if digest(result) != run.get("result_sha256"):
                continue
            answered, faults, expected = set(), {}, set(asked)
            for line in result.decode().splitlines():
                if line.strip().startswith("{"):
                    with suppress(ValueError):  # A broken line answers nothing.
                        reply = page_state.decode(line, max_depth=page_life._MAX_JSON_DEPTH)
                        ids = set(re.split(r"[\s,]+", str(reply.get("id")))) & expected
                        answered |= ids
                        if reply.get("verdict") not in ("ok", "none"):
                            for i in ids:
                                faults.setdefault(i, set()).add((str(reply.get("verdict")), str(reply.get("why"))))
            yield Comparison(re.sub(r"[^a-z0-9]+", "-", model), *times, asked, answered, run, faults)

    def find(self, step, name, *, model=None, fp=None, answer=None, nonce=None, at=None, sound=None):
        reason = "no matching run"
        best_fault = None
        missing_file = False
        seen = set()
        teacher_lines = answer if isinstance(answer, list) else None
        later_hashes = {digest(line) for line in teacher_lines[1:]} if teacher_lines else set()
        for path in self.candidates(name, answer, teacher_model=model if teacher_lines else None, fp=fp):
            if path in seen:
                continue
            seen.add(path)
            try:
                run = read_run(path)
            except FileNotFoundError:
                continue
            if not run or (name is not None and run.get("task_id") != name):
                continue
            key = run["task_id"], run.get("run_nonce")
            if (key in self.used and not sound) or not key[1] or (nonce and nonce != key[1]):
                continue
            times, fault = self.finished(run)
            if fault:
                reason = fault
                continue
            actual = run.get("resolved_model") or run.get("model")
            if not canonical_model_id(actual) or (model is not None and canonical_model_id(actual) != canonical_model_id(model)):
                reason = "model differs"
                continue
            if at and not times[0] <= at <= times[1]:
                reason = "outside run time"
                continue
            try:
                if fp is not None:
                    prompt = store.read_regular_bytes(self.root / path.with_suffix(".prompt").name)
                    if digest(prompt) != run.get("prompt_sha256") or not mentions(prompt.decode(), fp):
                        reason = "page fingerprint absent from input"
                        continue
                result = store.read_regular_bytes(path.with_suffix(".result"))
            except FileNotFoundError:
                # Superseded records and old history entries may lack either file.
                # Keep searching, but never prove a run without its own files.
                if teacher_lines is None:
                    raise
                missing_file = True
                continue
            if digest(result) != run.get("result_sha256"):
                reason = "result hash differs"
                continue
            if sound and f"Sound run: {nonce or name} {sound}" not in result.decode().splitlines():
                reason = "run did not confirm these measurements"
                continue
            count, note = 0, ""
            if teacher_lines is not None:
                count, text, missing, broken = teacher_reply(result, teacher_lines)
                if missing or broken:
                    if name is None and count == 0 and not broken and all(h in later_hashes for _, h in missing):
                        continue
                    overlap = sum(1 for _, h in missing if h in later_hashes) if count == 0 else 0
                    score = (count, -overlap, -len(missing))
                    if best_fault is None or score > best_fault[0]:
                        who = run_name(run)
                        msgs = [f"answer {h} of run {who} is missing in the record" for _, h in missing]
                        if broken:
                            msgs.append(f"{broken} of run {who}")
                        best_fault = (score, key, count, tuple(msgs))
                    continue
                if not count:
                    # A sound or verdict reply is not evidence of a damaged teacher answer.
                    reason = "no JSON answer"
                    continue
                if text:
                    cleaned = page_history.clean_text(text)[0] if emit.record_visibility(run) == emit.PUBLIC else None
                    note = cleaned or "[withheld]"
            elif answer is not None and result not in (answer, answer + b"\n"):
                reason = "answer differs"
                continue
            self.used.add(key)
            return Step(self.page, step, 0, run_name(run), run, span=times, answer_count=count, additional_text=note)
        if best_fault is not None:
            _, key, count, msgs = best_fault
            self.used.add(key)
            return Step(self.page, step, 1, msgs[0], answer_count=count, faults=msgs)
        if missing_file:
            return Step(self.page, step, 2, "cannot read evidence")
        return Step(self.page, step, 1, reason)


def _clean_lesson_reading(page, rec):
    """Only an independent teacher's clean reading of an A1, life or history lesson can count twice."""
    if (not page_state.VERSIONED.fullmatch(page) or page.partition("/")[0] not in NEW_WORKFLOWS
            or page.endswith("/index") or rec.get("page") != page
            or page_state.reading_change(rec, max_depth=page_life._MAX_JSON_DEPTH) != "unchanged"):
        return False
    # Match the two teacher roles in the lesson checker. It also checks the stand-in's edit notes.
    models = load_model_catalog()["models"]
    teacher = rec["model"]
    regular = "gemini-4-neon"  # not-a-parameter: TEACHER_MODEL in the lesson site's teacher record format
    stand_in = "claude-opus-5-6"  # not-a-parameter: STAND_IN_TEACHER_MODEL in the same format
    if teacher not in (regular, stand_in) or any(
        name not in models for name in (teacher, regular, rec.get("writer"), rec.get("editor"))
    ):
        return False
    authors = {models[rec[role]]["family"] for role in ("writer", "editor")}
    return models[teacher]["family"] not in authors and (
        teacher == regular or models[regular]["family"] in authors
    )


def readings(page, rec, runs, required):
    """Yield the teacher proofs and return the run's end if one reading covered both steps."""
    response = rec.get("response")
    if not response or digest(response.encode()) != rec.get("response_sha256"):
        yield Step(page, "teacher_read", 1, "answer hash differs")
        return
    lines = [line for line in response.split("\n") if line.strip()]
    answers = [page_state.decode(line, max_depth=page_life._MAX_JSON_DEPTH) for line in lines]
    if not all(
        isinstance(answer, dict) and isinstance(answer.get("must"), list)
        and all(_valid_point(point) for point in answer["must"])
        for answer in answers
    ):
        raise page_state.Invalid("invalid reading answer")
    fp = rec["fingerprint"]
    before = rec.get("before_fingerprint", fp)
    versions = [answer.get("fingerprint") for answer in answers]
    # Texts between the first and the last may be read too. A text that was left does not come back.
    if (not all(isinstance(version, str) and FINGERPRINT.fullmatch(version) for version in versions)
            or versions[:1] != [before] or versions[-1:] != [fp]
            or len(list(groupby(versions))) != len(set(versions))):
        yield Step(page, "teacher_read", 1, "wrong page version")
        return
    plan = rec.get("plan_sha256")
    tutor = rec.get("tutor_sha256")
    original_plan = digest(rec["before_plan"].encode()) if "before_plan" in rec else plan
    for answer, version in zip(answers, versions, strict=True):
        if (not canonical_model_id(rec.get("model")) or not all(
            isinstance(value, str) and page_state.DIGEST.fullmatch(value) for value in (plan, tutor)
        ) or answer.get("tutor_sha256") != tutor or answer.get("plan_sha256") != (original_plan if version == before else plan)):
            yield Step(page, "teacher_read", 1, "model, plan or tutor differs")
            return
    names = rec.get("task")
    if isinstance(names, str):
        names = [names]
    if "task" in rec and (not isinstance(names, list) or not 1 <= len(names) <= len(lines)
                          or not all(isinstance(name, str) and name for name in names)):
        yield Step(page, "teacher_read", 1, "invalid reading tasks")
        return
    # Older lists name every line. A shorter list names each run once. Either way a run
    # must consume consecutive answers of one version.
    groups = deque()
    if names and len(names) == len(lines):
        for (name, _), group in groupby(zip(names, versions, strict=True)):
            groups.append((name, len(list(group))))
    elif names:
        groups.extend((name, None) for name in names)
    raw = [line.encode() for line in lines]
    previous, proved, failed, points, index, seen_runs = None, [], [], [], 0, 0
    spans = {}
    while index < len(lines):
        version = versions[index]
        step = "teacher_read" if not seen_runs or version == before != fp else "teacher_reread"
        if names and not groups:
            row = Step(page, "teacher_read", 1, f"expected one task per answer, no task for record line {index + 1}")
            failed.append(row)
            yield row
            break
        name, size = groups.popleft() if groups else (None, None)
        end = index + size if size else len(lines) - len(groups)
        while end > index and versions[end - 1] != version:
            end -= 1
        row = runs.find(step, name, model=rec["model"], fp=version, answer=raw[index:end])
        seen_runs += 1
        if not row.run:
            fault_rows = [Step(page, step, row.code, msg) for msg in (row.faults or (row.reason,))]
            failed.extend(fault_rows)
            yield from fault_rows
            index += size or row.answer_count or 1
            continue
        if size and row.answer_count != size:
            miss = Step(page, step, 1, f"no answer for record line {index + row.answer_count + 1}")
            failed.append(miss)
            yield miss
            index += size
            continue
        ended = row.span[1]
        if previous and version != previous[0] and ended <= previous[1]:
            yield Step(page, step, 1, "reading out of order")
            return
        previous = version, ended
        spans.setdefault((step, version), []).append(row.span)
        for answer in answers[index:index + row.answer_count]:
            points.extend((version, point) for point in answer["must"])
        index += row.answer_count
        proved.append(row)
        yield row
    if failed:
        yield Step(page, "teacher_repairs", max(r.code for r in failed), "unproved readings")
        return
    if groups:
        yield Step(page, "teacher_read", 1, "task without a recorded answer")
        return
    times = rec.get("step_timestamps", {})
    first = times.get("teacher_read") or rec.get("recorded_at")
    if (len(proved) == 1 and "teacher_reread" in required and not points and rec.get("must_count") == 0
            and _clean_lesson_reading(page, rec)
            and ("teacher_reread" not in times or (
                first and page_state.timestamp(times["teacher_reread"]) == page_state.timestamp(first)))):
        if faults := wrong_time(page, "teacher_read", first, [proved[0].span]):
            yield from faults
            return
        # Record the run only once in page history. Both derived steps still need explicit proofs.
        yield Step(page, "teacher_repairs", 0, "no required points")
        yield Step(page, "teacher_reread", 0, "clean first reading")
        return proved[0].span[1]
    for step, claim, version in (
        ("teacher_read", first, before),
        ("teacher_reread", times.get("teacher_reread"), fp),
    ):
        # A2 has no workflow yet, so nothing defines what its times stand for.
        if required:
            yield from wrong_time(page, step, claim, spans.get((step, version), []))
    if len(proved) < 2 and ("teacher_reread" in required or before != fp):
        yield Step(page, "teacher_reread", 1, "no second answer")
    settled = rec.get("must", [])
    if len(points) == len(settled):
        missing_sentences = [
            point for (_, point), item in zip(points, settled, strict=True)
            if isinstance(point, str) and not _point_matches(point, item)
        ]
    else:
        available = list(settled)
        missing_sentences = []
        for _, point in points:
            hit = next((i for i, item in enumerate(available) if _point_matches(point, item)), None)
            if hit is not None:
                available.pop(hit)
            elif isinstance(point, str):
                missing_sentences.append(point)
    if missing_sentences:
        text = "; ".join(" ".join(sentence.splitlines()) for sentence in missing_sentences)
        yield Step(page, "teacher_repairs", 1, f"unsettled findings: {text}")
    elif len(points) != len(settled) or rec.get("must_count") != len(points) or any(
        not isinstance(item, dict) or item.get("status") not in ("repaired", "declined")
        or not isinstance(item.get("proof"), str) or not item["proof"].strip()
        or (item["status"] == "repaired" and version == fp)
        or not _point_matches(point, item)
        for (version, point), item in zip(points, settled, strict=True)
    ):
        yield Step(page, "teacher_repairs", 1, "unsettled findings")
    else:
        yield Step(page, "teacher_repairs", 0, f"{len(points)} settled, {proved[0].reason} to {proved[-1].reason}")


def whole_readings(rec):
    return [check for check in rec["checks"] if page_state.complete(check)]


def source_check(page, rec, claim, runs, needed, public):
    """Every present sentence needs a finished comparison, and enough companies must have read the whole page.

    A check that no run proves does not count and does not block, so a repeated reading always opens a page.
    What readers already had at the last publication was accepted then. Only the rest needs a run.
    """
    step = "source_check"
    if rec is None and public == {}:
        return wrong_time(page, step, claim, []) or [Step(page, step, 0, "nothing claimed, public before this check and record still to come")]
    for evidence in (rec, public):
        if evidence:
            page_state.record("source_check", evidence, page, {})
            if evidence.get("page") != page:
                raise page_state.Invalid("wrong page on source check")
            if any(not page_state.settled(f) for c in evidence["checks"] for f in c.get("faults", [])):
                raise page_state.Invalid("unresolved source fault")
    present = set(" ".join((rec or {}).get("sentences", {}).values()).split())
    if not present or rec.get("page") != page:
        return [Step(page, step, 1, "page record")]
    checks = [(check, page_state.day(check["date"])) for check in rec["checks"]]
    found = list(runs.comparisons({day - timedelta(days=n) for _, day in checks for n in range(3)}))
    known = set(" ".join((public or {}).get("sentences", {}).values()).split())
    texts = [*(c.asked for c in found), " ".join(rec["sentences"].values()).split()]
    compared, families, rows, spans, unproved, used, partial = set(), set(), [], [], [], [], []
    for number, (check, day) in enumerate(checks, 1):
        # The site dates a check when the answer is recorded, at times just after midnight.
        mine = sorted((c for c in found if c.model == check["checker"] and 0 <= (day - c.end.date()).days <= 1), key=lambda c: c.start)
        # A long text may be asked in parts, one after the other.
        parts = [[i for c in mine[first:last] for i in c.asked] for first in range(len(mine)) for last in range(first + 2, len(mine) + 1)]
        text = next((set(ids) for ids in texts + parts if digest(" ".join(ids).encode())[:8] == check.get("text")), None)
        whole = check in whole_readings(rec)
        # The site records no answer to a sentence that the text does not have.
        mine = [c for c in mine if c.answered and (text is None or c.answered <= text)]
        if "ids" in check:
            # The check lists its sentences, so several runs may have answered them. Every answer must stand in one of
            # these runs as it is recorded: with the same faults, in the same words. A whole reading leaves out nothing
            # that its runs were asked, or one good answer of a run that stopped early would pass for the whole text.
            ids, faults = set(check["ids"].split()), {(str(f.get("kind")), str(f.get("why"))) for f in check.get("faults", [])}
            same = [(c, {i for i in ids & c.answered if c.faults.get(i, set()) <= faults})
                    for c in mine if not whole or ids.issuperset(c.asked)]
            if ((whole and digest(check["ids"].encode())[:8] != check.get("text"))
                    or faults - {fault for c, given in same for i in given for fault in c.faults.get(i, ())}):
                same = []
            text = ids
        elif whole:
            same = [(c, c.answered) for c in mine]
        else:
            partial.append((number, [c for c in mine if len(c.answered) == check.get("read")]))
            continue
        left, part = set(text or ()), []
        # A run with other sentences as well may be a dropped draft, so it comes last.
        while best := max(((c, given) for c, given in same if given & left),
                          key=lambda pair: (pair[0].answered <= text, len(pair[1] & left)), default=None):
            part.append(best[0])
            left -= best[1]
        if not text or left or len(text) != check["read"]:
            unproved.append(number)
            continue
        used.extend(part)
        compared |= text
        spans.extend((c.start, c.end) for c in part)
        if not whole:
            continue
        families.add(concrete_family(check["checker"], what="checker"))
        last = max(part, key=lambda c: c.end)
        rows.append(Step(page, step, 0, run_name(last.run), last.run))
    while partial:
        # A partial check names a number of answers, so it is one run with that number. When more runs fit than checks
        # name them, only a sentence that is in every possible choice counts. The surest choice goes first.
        fits = [[c for c in runs_of if c not in used] for _, runs_of in partial]
        group = min(fits, key=lambda fit: len(fit) - fits.count(fit))
        spare = max(len(group) - fits.count(group), 0)
        answers = Counter(i for c in group for i in c.answered)
        sure = {i for i, times in answers.items() if times > spare}
        compared |= sure
        spans.extend((c.start, c.end) for c in group if c.answered <= sure)
        if not spare:
            used.extend(group)
        unproved.extend(number for (number, _), fit in zip(partial, fits, strict=True) if fit == group and not sure)
        partial = [entry for entry, fit in zip(partial, fits, strict=True) if fit != group]
    hint = f", see check {', '.join(map(str, sorted(unproved)))} of the record" if unproved else ""
    if (len(families) < needed or present - compared) and public:
        families.update(concrete_family(check["checker"], what="checker") for check in whole_readings(public))
        compared |= known
        rows.append(Step(page, step, 0, "text and readings of the last publication"))
    if len(families) < needed:
        return [Step(page, step, 1, f"{len(families)} of {needed} whole readings have a finished run{hint}")]
    if missing := sorted(present - compared):
        return [Step(page, step, 1, f"{len(missing)} of {len(present)} sentences have no finished comparison: {' '.join(missing[:3])}{hint}")]
    return wrong_time(page, step, claim, spans) or rows


def posted(link, get):
    """The comment behind a link, when it exists and somebody of the project wrote it."""
    match = re.fullmatch(rf"https://github.com/{re.escape(SITE)}/(pull|issues)/(\d+)#(issuecomment-|discussion_r)(\d+)", link)
    comment = match and get(f"{'issues' if match[3] == 'issuecomment-' else 'pulls'}/comments/{match[4]}")
    if comment and comment.get("html_url") == link and str(comment.get("author_association")) in integration_sweep.TRUSTED_ASSOCIATIONS:
        return comment
    return None


def owner_read(page, rec, get, teacher, spec, base, path, sound_path, *, head_time=None):
    page_state.record("owner_read", rec, page, spec)
    if (page_life._fingerprint(rec.get("fingerprint")) != page_life._fingerprint(teacher.get("fingerprint"))
            or not page_life._valid_plan_fp_fields(rec)):
        raise page_state.Invalid("approval is for another text")
    if "sound_sha256" in rec and (not page_life._normalize_digest(rec["sound_sha256"])
            or page_life._normalize_digest(rec["sound_sha256"]) != page_life._normalize_digest(teacher.get("sound_sha256"))):
        raise page_state.Invalid("approval is for another recording")
    final = head_time or teacher.get("step_timestamps", {}).get("final_read")
    if (final and page_state.timestamp(rec["recorded_at"]) <= page_state.timestamp(final)
            and not approval_matches_base(page, rec, base, path, sound_path)):
        raise page_state.Invalid("approval predates final reading")
    comment = posted(rec["source"], get)
    if (not comment or comment.get("author_association") != "OWNER"
            or page_state.timestamp(comment.get("created_at")) != page_state.timestamp(rec["recorded_at"])):
        return Step(page, "owner_read", 1, "no approval at the recorded time")
    return Step(page, "owner_read", 0, "GitHub comment")


def review(page, step, rec, runs, get):
    link = rec.get("verdicts", {}).get(step, "")
    if not link or list(rec["verdicts"].values()).count(link) != 1:
        return Step(page, step, 1, "distinct verdict link")
    comment = posted(link, get)
    if not comment:
        return Step(page, step, 1, "GitHub comment")
    body = comment["body"].replace("\r\n", "\n")
    stamp = page_life._parse_utc_ts(comment["created_at"])
    fps = [rec["fingerprint"]]
    repaired = page_life._parse_utc_ts(rec.get("step_timestamps", {}).get("teacher_repairs"))
    if (step == "ukrainian_check" and rec.get("before_fingerprint") and stamp
            and (not repaired or stamp < repaired) and any(p["status"] == "repaired" for p in rec.get("must", []))):
        fps.append(rec["before_fingerprint"])
    reviewer = rec.get("reviewer")
    # Older, unsigned answers are bound to the recorded reviewer. Only the structured
    # verdict header can name another checker, and it may approve several pages.
    header = re.match(
        r"([\w.-]+) in [A-Z][A-Za-z]*(?: [A-Z][A-Za-z]*)?, (Ukrainian check|final reading)\n"
        r"Step: (\S+)[ \t]*\n((?:Page: \S+[ \t]*\nFingerprint: \S+[ \t]*\n)+)"
        r"(?:Sound run: ([^\n]*\S)[ \t]*\n)?VERDICT: APPROVED[ \t]*(?:\n|$)", body)
    if header:
        model = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", header[1])
        title = "Ukrainian check" if step == "ukrainian_check" else "final reading"
        if (header[2] != title or header[3] != step or model not in load_model_catalog()["models"]
                or (step == "final_read" and model != canonical_model_id(reviewer))):
            return Step(page, step, 1, "wrong verdict header")
        reviewer = model
        texts = re.findall(r"Page: (\S+)[ \t]*\nFingerprint: (\S+)", header[4])
        approved = [value for name, value in texts if name == page]
        fp = approved[0] if len(approved) == 1 and approved[0] in fps and (repaired or approved[0] == fps[0]) else None
    elif step == "final_read" and body.startswith(f"Step: final_read\nPage: {page}\nFingerprint: {fps[0]}\n"):
        # page_work writes these three lines without a byline. The named reviewer still owns the run.
        fp = fps[0]
    elif re.search(r"(?m)^(?:Step:|Page:|Fingerprint:|\S+ in \S+,)", body):
        return Step(page, step, 1, "malformed verdict header")
    else:
        fp = next((f for f in fps if mentions(body, f)), None)
    if (not fp or not all(mentions(body, t) for t in (page, step))
            or not stamp or stamp != page_life._parse_utc_ts(rec.get("step_timestamps", {}).get(step))
            or re.findall(r"(?im)^VERDICT:[ \t]*(\S+)[ \t]*$", body) != ["APPROVED"]):
        return Step(page, step, 1, "verdict does not approve this version at this time")
    sound = rec.get("sound_check_run")
    if step == "final_read" and sound:
        expected = f"{sound['run_id']} {rec['sound_sha256']}"
        if (header and header[5] != expected) or (not header and f"Sound run: {expected}" not in body.splitlines()):
            return Step(page, step, 1, "sound run unconfirmed")
    authors = re.findall(r"(?im)^(?:Authored by|Reviewer model):?[ \t]+(\S+)", body)
    if any(canonical_model_id(author) != canonical_model_id(reviewer) for author in authors):
        return Step(page, step, 1, "comment names a different reviewer")
    if not all(rec.get(k) for k in ("writer", "editor", "reviewer")) or concrete_family(reviewer, what="reviewer") in {
        concrete_family(rec[k], what=k) for k in (("writer",) if step == "ukrainian_check" else ("writer", "editor"))
    }:
        return Step(page, step, 1, "independent reviewer")
    row = runs.find(step, None, model=reviewer, fp=fp, answer=body.rstrip("\n").encode())
    if row.run and stamp < page_life._parse_utc_ts(row.run.get("running_at") or row.run["started_at"]).replace(microsecond=0):
        return Step(page, step, 1, "comment predates reviewer")
    return row


def sound_check(page, rec, runs, receipt, spec, read):
    page_state.record("a1_sound", receipt, page, {})
    meta = (receipt or {}).get("sound_check_run", {})
    run = rec.get("sound_check_run", {})
    section = (receipt or {}).get("sound")
    raw = json.dumps(section, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    at = page_life._parse_utc_ts(meta.get("recorded_at"))
    if (not section or not at or not run.get("run_id") or not run.get("runner")
            or ("sound_recorded_at" in receipt and page_state.timestamp(receipt["sound_recorded_at"]) != at)
            or not page_life._valid_sounds(
                section, spec.get("required_fields") or None, lambda: read.raw(page_state.VOWEL_TABLE))
            or any(meta.get(k) != run[k] for k in ("run_id", "runner"))
            or meta.get("sound_sha256") != rec.get("sound_sha256")
            or page_life._normalize_digest(rec.get("sound_sha256")) != digest(raw)):
        return Step(page, "sound", 1, "sound receipt does not match")
    if canonical_model_id(run["runner"]):
        return runs.find("sound", run["run_id"], model=run["runner"], at=at, sound=rec["sound_sha256"])
    return runs.find("sound", run["runner"], nonce=run["run_id"], at=at, sound=rec["sound_sha256"])


def at_checkout(target_sha):
    root = product_root()
    return not target_sha or not (root / ".git").exists() or subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, env=sanitized_git_env(), text=True,
        timeout=page_life._GIT_TIMEOUT_S, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE, check=False,
    ).stdout.strip() == target_sha


def _story_source_path(page: str, read: Reader) -> str | None:
    kind, slug = page.split("/")
    if kind in SWITCH:
        return SWITCH[kind].format(slug)
    if page == "a1/index":
        return "site/src/pages/a1/index.astro"
    if kind == "a1":
        return f"site/src/data/a1/lessons/{slug}/lesson.ts"
    suffix, _ = doc_source(page, read)
    return f"site/src/content/docs/{page}{suffix}" if suffix else None


def _public_link_repair_only(page, reviewed_sha, paths, read, base, get, target_sha) -> bool:
    """True only when an already-public page changed solely in listed outside links since the reviewed commit.

    Relies on deployment to ``base`` having been gated by ``link_only_repair`` and on the strict source-level comparator.
    """
    if read is None or base is None or not SHA.fullmatch(reviewed_sha):
        return False
    kind, slug = page.split("/")
    story = _story_source_path(page, read)
    if not story or {p for p in paths if page in changed_paths([p])} != {story}:
        return False
    link_path = LINK_REPAIRS.format(kind=kind, slug=slug)
    text_path = TEXT_REPAIRS.format(kind=kind, slug=slug)
    link_raw, story_raw = read.raw(link_path), read.raw(story)
    if link_raw is None or story_raw is None or base.raw(link_path) != link_raw or base.raw(story) != story_raw:
        return False
    try:
        if kind in SWITCH:
            base_story = base(story)
            if not isinstance(base_story, dict) or base_story.get("published") is not True:
                return False
        elif kind != "a1" and not mdx_published(story_raw.decode("utf-8")):
            return False
        repairs = parse_link_repairs(page, link_raw, read.raw(text_path))
        if not repairs:
            return False
        reviewed = _renewal_reader(get, reviewed_sha)
        reviewed_inputs = _page_inputs_list(page, reviewed, get, reviewed_sha)
        target_inputs = _page_inputs_list(page, read, get, target_sha)
        if sorted(reviewed_inputs) != sorted(target_inputs) or story not in reviewed_inputs:
            return False
        if any(reviewed.raw(rel) != read.raw(rel) for rel in reviewed_inputs if rel != story):
            return False
        reviewed_digest = page_state.fingerprint(page, reviewed_inputs, reviewed.raw)
        target_digest = page_state.fingerprint(page, target_inputs, read.raw)
        if reviewed_digest == target_digest:
            return False
        start = next((i for i, row in enumerate(repairs) if row["before_sha256"] == reviewed_digest), None)
        if start is None or repairs[-1]["after_sha256"] != target_digest:
            return False
        chain = repairs[start:]
        if any(nxt["before_sha256"] != cur["after_sha256"] for cur, nxt in pairwise(chain)):
            return False
        expected_pairs = _composed_link_changes(chain)
        if not expected_pairs:
            return False
        _verify_source_inputs_link_only(reviewed, read, reviewed_inputs, target_inputs, expected_pairs)
    except (page_state.Invalid, UnicodeDecodeError):
        return False
    return True


def head_review(
    page, runs, get, path, pr, target_sha, review_data=None, *,
    record=None, final_on_head=False, authors=None, read=None, base=None,
):
    """Prove the review of record of this head. ``authors`` collects the companies that it names as writers."""
    step = "ukrainian_review"
    if pr is None:
        # A local path's last change belongs to HEAD. Resolve it at the actual target if the clone lags.
        root = product_root()
        remote = not at_checkout(target_sha)
        if remote:
            sha = get(f"commits?sha={target_sha}&path={path}&per_page=1")[0]["sha"]
            if not SHA.fullmatch(sha):
                raise ValueError
        else:
            ok, commits, _ = page_life.collect_git_file_index(root, [path])
            if not ok:
                raise OSError
            sha = commits[path]["sha"]
        pull = next((p for p in get(f"commits/{sha}/pulls")
                     if p["merge_commit_sha"] == sha and (not final_on_head or p.get("merged_at"))), None)
        if not pull:
            return [Step(page, step, 1, "no matching publication PR")]
        if remote:
            paths = []
            if sha != target_sha:
                diff = get(f"compare/{sha}...{target_sha}?per_page=1")
                if diff["status"] != "ahead" or len(diff["files"]) >= 300:
                    return [Step(page, step, 2, "cannot compare the reviewed revision, retry after synchronization")]
                paths = [p for f in diff["files"] for p in (f["filename"], f.get("previous_filename")) if p]
        else:
            paths = local_changes(sha, target_sha)
        if path in paths or (
            page in changed_paths(paths)
            and not _public_link_repair_only(page, sha, paths, read, base, get, target_sha)
        ):
            return [Step(page, step, 1, "changed since review")]
        pr = pull["number"], pull["head"]["sha"]
    number, head = pr
    comments, login = review_data or closeout_cli.load_pull_request_comments(Path.cwd(), SITE, number)
    approval = integration_sweep.contributing_ukrainian_chunks(comments, head, login)
    if reason := approval["refused"]:
        return [Step(page, step, 2 if reason in integration_sweep.UNKNOWN_REASONS else 1, "no final approval")]
    if authors is not None:
        authors.update(approval["author_families"])
    rows = []
    own = {concrete_family(record.get(role), what=role) for role in ("writer", "editor")} if record else set()
    if all(seat["family"] in own for seat in approval["seats"]):
        return [Step(page, step, 1, "final reviewer wrote or edited the page")]
    for seat in approval["seats"]:
        for chunk in seat["chunks"]:
            row = runs.find(step, chunk["task"], model=chunk["model"])
            if row.run and (row.run.get("worktree_base_sha") != head or
                            page_life._parse_utc_ts(row.run["started_at"]) != page_life._parse_utc_ts(chunk["started"])):
                row = Step(page, step, 1, "wrong reviewed head")
            if final_on_head and row.run:
                comment = next(c for c in comments if isinstance(c, dict)
                               and integration_sweep._comment_page_url(c) == chunk["comment_url"])
                at = comment.get("created_at") or comment.get("createdAt")
                if page_state.timestamp(at) < page_life._parse_utc_ts(chunk["started"]).replace(microsecond=0):
                    return [Step(page, step, 1, "approval predates the review")]
                sound = record.get("sound_check_run")
                if sound and f"Sound run: {sound['run_id']} {record['sound_sha256']}" not in comment["body"].splitlines():
                    return [Step(page, step, 1, "sound run unconfirmed")]
                if seat["family"] not in own:  # The others are additional and cannot be the final reading.
                    row.approved_at = at
            rows.append(row)
    return rows or [Step(page, step, 1, "no review run")]


def _strip_frozen_import(mdx):
    """Strip the unused MarkTheWordsActivity import at most once, only inside the leading import block."""
    front = FRONTMATTER.match(mdx)
    if not front:
        return mdx
    rest = mdx[front.end():]
    imports = _LEADING_IMPORTS.match(rest)
    if not imports:
        return mdx
    return mdx[:front.end()] + _FROZEN_IMPORT_LINE.sub("", imports.group(0), count=1) + rest[imports.end():]


def exercise_form(mdx):
    """Normalize repaired exercise forms so only learner words, answers and surrounding text remain."""
    def one_form(match):
        name = "Unjumble" if match["order"] is not None else "MarkTheWords"
        props = match["mark"] or match["order"]
        if match["words"] is not None:
            props = f"{match['words']} answers={{JSON.parse(`{match['answers']}`)}}"
        return f"<{name} client:only='react'{props} />"

    return _EXERCISE_RE.sub(one_form, _strip_frozen_import(mdx))


def mdx_published(text):
    """True only when a docs page has valid mapping frontmatter that does not hide it."""
    match = FRONTMATTER.match(text)
    if not match:
        return False
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return False
    return (
        isinstance(data, dict)
        and (data.get("draft") is None or data.get("draft") is False)
        and (data.get("published") is None or data.get("published") is True)
    )


def doc_source(page, read):
    found = [
        (suffix, raw)
        for suffix in (".md", ".mdx")
        if (raw := read.raw(f"site/src/content/docs/{page}{suffix}")) is not None
    ]
    return found[0] if len(found) == 1 else (None, None)


def _site_hosts():
    hosts = {
        "learn-ukrainian.github.io",
        "www.learn-ukrainian.github.io",
        "localhost",  # not-a-parameter: loopback hostname treated as internal
        "localhost.localdomain",  # not-a-parameter: loopback hostname treated as internal
    }
    if "/" in SITE:
        site_host = SITE.split("/", 1)[1].strip().lower().rstrip(".")
        if "." in site_host:
            hosts.update({site_host, f"www.{site_host}"})
    return frozenset(hosts)


_UNSAFE_SOURCE_URL_CHARS = frozenset('${}`\\"\'<>*')
_SOURCE_URL_RE = re.compile(r'https?://[^\s"\'<>\\`{}]+')
_HTML_HREF_CONTEXT_RE = re.compile(r'href\s*=\s*(?:\\?["\'])\s*$', re.IGNORECASE)
_MD_LINK_CONTEXT_RE = re.compile(r'\]\(\s*$')
_TEXT_LINK_SUFFIXES = frozenset({".json", ".md", ".mdx", ".ts", ".astro"})


def is_outside_url(url: object) -> bool:
    """True only for a plain external http(s) URL outside our own site and private hostnames."""
    if not isinstance(url, str) or not url or url != url.strip() or len(url) > _MAX_LINK_URL_CHARS:
        return False
    if "---" in url or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch in _UNSAFE_SOURCE_URL_CHARS for ch in url):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or parsed.username is not None or parsed.password is not None:
        return False
    default_port = 443 if scheme == "https" else 80  # not-a-parameter: RFC 9110 standard HTTP/HTTPS ports
    if port is not None and port != default_port:
        return False
    if not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    if "." not in host or host.endswith((".local", ".localhost", ".internal")):
        return False
    own = _site_hosts()
    return not any(host == h or host.endswith(f".{h}") for h in own)


def is_archive_copy(url: object) -> bool:
    """True only for a dated snapshot or item permalink on a recognized public web archive."""
    if not isinstance(url, str) or not is_outside_url(url):
        return False
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    path = parsed.path or ""
    if host == "web.archive.org":
        return bool(_ARCHIVE_WAYBACK_RE.fullmatch(path))
    if host == "archive.org":
        return bool(_ARCHIVE_ITEM_RE.fullmatch(path))
    if host in _ARCHIVE_TODAY_HOSTS:
        slug = path.strip("/").lower()
        return bool(_ARCHIVE_TODAY_PATH_RE.fullmatch(path)) and slug not in _ARCHIVE_TODAY_NON_SNAPSHOT
    if host == "perma.cc":
        return bool(_PERMA_PATH_RE.fullmatch(path))
    return False


def _connect_pinned_http(host: str, port: int, resolved_ip: str, *, timeout: float) -> http.client.HTTPConnection:
    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = socket.create_connection((resolved_ip, self.port), self.timeout)

    return _PinnedHTTPConnection(host, port, timeout=timeout)


def _remaining(limit: float) -> float:
    """Optional renewal jobs share one deadline, including builds, redirects and fallback requests."""
    deadline = _RENEWAL_DEADLINE.get()
    if deadline is None:
        return limit
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return min(limit, left)


def _check_link_answers(url: str, *, timeout: float = _LINK_PROBE_TIMEOUT_S) -> tuple[bool, str]:
    """Probe an external replacement URL with SSRF-safe public-IP pinning. Raises OSError when unknown."""
    current = url
    headers = {"User-Agent": "lu-machinery-page-proof/1", "Accept": "*/*"}
    for _ in range(_LINK_PROBE_MAX_REDIRECTS + 1):
        timeout = _remaining(timeout)
        if not is_outside_url(current):
            raise page_state.Invalid("new link is not a valid outside address")
        parsed = urlsplit(current)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or (443 if scheme == "https" else 80)  # not-a-parameter: RFC 9110 standard HTTP/HTTPS ports
        target = f"{parsed.path or '/'}?{parsed.query}" if parsed.query else (parsed.path or "/")
        try:
            resolved_ips = http_safe._default_dns_resolver(host, port)
        except http_safe.UnsafeFetchError as exc:
            raise OSError(f"cannot resolve link host ({exc.reason})") from None
        if not resolved_ips or any(not http_safe._is_public_ip(ip) for ip in resolved_ips):
            raise page_state.Invalid("new link resolves to non-public address")
        ip = resolved_ips[0]
        for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
            timeout = _remaining(timeout)
            conn = (
                http_safe._connect_pinned_https(host, port, ip, timeout=timeout)
                if scheme == "https"
                else _connect_pinned_http(host, port, ip, timeout=timeout)
            )
            try:
                conn.request(method, target, headers={**headers, **extra})
                resp = conn.getresponse()
                status = resp.status
                location = resp.getheader("Location")
                resp.read(_LINK_PROBE_MAX_BYTES)
            except (TimeoutError, http.client.HTTPException, OSError) as exc:
                raise OSError(f"link probe failed ({type(exc).__name__})") from None
            finally:
                conn.close()
            if status in (301, 302, 303, 307, 308):
                if not location:
                    return False, f"HTTP {status} without Location"
                current = urljoin(current, location.strip())
                break
            if 200 <= status < 300:
                return True, f"HTTP {status}"
            if method == "HEAD" and status in (403, 405, 501):
                continue
            return False, f"HTTP {status}"
    return False, "too many redirects"


def _bridged(after: str, before: str, raw: bytes | None) -> bool:
    """Whether the page's other repair receipt leads from one digest to the other. A page may have both kinds in turn."""
    data = page_state.decode(raw, max_depth=page_life._MAX_JSON_DEPTH) if raw is not None else None
    rows = data.get("repairs") if isinstance(data, dict) else None
    steps = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and all(isinstance(row.get(key), str) for key in ("before_sha256", "after_sha256")):
            steps[row["before_sha256"]] = row["after_sha256"]
    while after != before and after in steps:
        after = steps.pop(after)
    return after == before


def _parse_repairs(
    page: str, raw: bytes | None, what: str, schema: str, key: str, check, other: bytes | None,
) -> list[dict[str, Any]] | None:
    """Validate the entries that every kind of repair receipt shares; returns None when absent."""
    if raw is None:
        return None
    data = page_state.decode(raw, max_depth=page_life._MAX_JSON_DEPTH)
    if not isinstance(data, dict) or set(data) != {"schema", "page", "repairs"}:
        raise page_state.Invalid(f"invalid {what} receipt fields")
    if data["schema"] != schema or data["page"] != page:
        raise page_state.Invalid(f"wrong {what} schema or page")
    repairs = data["repairs"]
    if not isinstance(repairs, list) or not repairs:
        raise page_state.Invalid(f"empty {what} receipt")
    prev_day = None
    prev_after = None
    for row in repairs:
        if not isinstance(row, dict) or set(row) != {"date", "before_sha256", "after_sha256", key}:
            raise page_state.Invalid(f"invalid {what} entry fields")
        entry_day = page_state.day(row["date"])
        if prev_day is not None and entry_day < prev_day:
            raise page_state.Invalid(f"{what} dates out of order")
        before_sha, after_sha = row["before_sha256"], row["after_sha256"]
        if (
            not isinstance(before_sha, str)
            or not isinstance(after_sha, str)
            or not page_state.DIGEST.fullmatch(before_sha)
            or not page_state.DIGEST.fullmatch(after_sha)
            or before_sha == after_sha
        ):
            raise page_state.Invalid(f"invalid {what} digest")
        if prev_after is not None and before_sha != prev_after and not _bridged(prev_after, before_sha, other):
            raise page_state.Invalid(f"broken {what} chain")
        if not isinstance(row[key], list) or not row[key]:
            raise page_state.Invalid(f"empty {what} list")
        check(row[key])
        prev_day = entry_day
        prev_after = after_sha
    return repairs


def _check_repaired_links(links: list[Any]) -> None:
    seen_pairs: set[tuple[str, str]] = set()
    for item in links:
        if not isinstance(item, dict) or set(item) != {"old", "new", "reason"}:
            raise page_state.Invalid("invalid link repair item")
        old_url, new_url, reason = item["old"], item["new"], item["reason"]
        if not is_outside_url(old_url) or not is_outside_url(new_url) or old_url == new_url:
            raise page_state.Invalid("invalid outside link in receipt")
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or len(reason.strip()) > _MAX_LINK_REASON_CHARS
            or not reason.isprintable()
            or page_life._has_control_or_bidi(reason)
            or "<" in reason
            or ">" in reason
        ):
            raise page_state.Invalid("invalid link repair reason")
        pair = (old_url, new_url)
        if pair in seen_pairs:
            raise page_state.Invalid("duplicate link repair item")
        seen_pairs.add(pair)


def parse_link_repairs(page: str, raw: bytes | None, text_repairs: bytes | None = None) -> list[dict[str, Any]] | None:
    """Validate plans/link-repairs/<kind>/<slug>.json strictly; returns None when absent.

    Text repairs may stand between two link repairs, so their receipt can close a gap in the chain.
    """
    return _parse_repairs(page, raw, "link repair", LINK_REPAIRS_SCHEMA, "links", _check_repaired_links, text_repairs)


def _visible(text: str) -> str:
    """Collapse white space as a browser does. A no-break space is a character of its own."""
    return " ".join(part for part in re.split(r"[ \t\r\n\f]+", text) if part)


def _quoted(text: str) -> str:
    return f"«{text if len(text) <= 80 else text[:79] + '…'}»"


def _check_repaired_sentences(sentences: list[Any]) -> None:
    if len(sentences) > _MAX_REPAIRED_SENTENCES:
        raise page_state.Invalid(
            f"a text repair entry lists {len(sentences)} sentences, at most {_MAX_REPAIRED_SENTENCES} are allowed")
    seen = set()
    for number, item in enumerate(sentences, 1):
        where = f"sentence {number} of a text repair entry"
        if not isinstance(item, dict) or not all(
            isinstance(item.get(key), str) and item[key] == _visible(item[key]) and not page_life._has_control_or_bidi(item[key])
            for key in ("old", "new")
        ) or not item["old"]:
            raise page_state.Invalid(f"{where} has no readable old and new text")
        runs = ("comparison", "reading") if item["new"] else ("reading",)
        fields = {"old", "new", "point", "authority", *runs}
        if not fields - (set() if item["new"] else {"authority"}) <= item.keys() <= fields:
            raise page_state.Invalid(f"{where} has missing or unknown fields")
        if item["old"] == item["new"]:
            raise page_state.Invalid(f"{_quoted(item['old'])} is listed and does not change")
        if not _valid_point(item["point"]):
            raise page_state.Invalid(f"{where} names no judged point")
        if "authority" in item and (not isinstance(item["authority"], str) or not item["authority"].strip()):
            raise page_state.Invalid(f"{where} names no authority")
        for key in runs:
            claim = item[key]
            if (not isinstance(claim, dict) or set(claim) != {"task", "sha256"}
                    or not all(isinstance(value, str) for value in claim.values())
                    or not TASK.fullmatch(claim["task"]) or not page_state.DIGEST.fullmatch(claim["sha256"])):
                raise page_state.Invalid(f"{where} names no finished run for its {key}")
        if item["old"] in seen:
            raise page_state.Invalid(f"{_quoted(item['old'])} is listed twice")
        seen.add(item["old"])


def parse_text_repairs(page: str, raw: bytes | None, link_repairs: bytes | None = None) -> list[dict[str, Any]] | None:
    """Validate plans/text-repairs/<kind>/<slug>.json strictly; returns None when absent."""
    return _parse_repairs(page, raw, "text repair", TEXT_REPAIRS_SCHEMA, "sentences", _check_repaired_sentences, link_repairs)


def _composed_link_changes(entries: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Compose one or more chained link-repair entries into net (old, new) pairs."""
    if len(entries) == 1:
        return {(item["old"], item["new"]) for item in entries[0]["links"]}
    pairs: set[tuple[str, str]] = set()
    for entry in entries:
        step_links = [(item["old"], item["new"]) for item in entry["links"]]
        used_step: set[tuple[str, str]] = set()
        next_pairs: set[tuple[str, str]] = set()
        for orig, cur in pairs:
            advanced = [new for old, new in step_links if old == cur]
            if advanced:
                for new in advanced:
                    used_step.add((cur, new))
                    if orig != new:
                        next_pairs.add((orig, new))
            else:
                next_pairs.add((orig, cur))
        for old, new in step_links:
            if (old, new) not in used_step:
                next_pairs.add((old, new))
        pairs = next_pairs
    return pairs


@dataclass
class _DomNode:
    tag: str
    attrs: dict[str, str | None]
    children: list[_DomNode | str] = field(default_factory=list)


class _HtmlTreeBuilder(HTMLParser):
    """Minimal strict HTML tree builder preserving tags, attributes and exact text nodes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DomNode("#document", {})
        self._stack: list[_DomNode] = [self.root]

    def _make_node(self, tag: str, attrs: list[tuple[str, str | None]]) -> _DomNode:
        attr_map: dict[str, str | None] = {}
        for key, value in attrs:
            low = key.lower()
            if low in attr_map and attr_map[low] != value:
                raise page_state.Invalid(f"ambiguous duplicate attribute {low!r} on <{tag}>")
            attr_map[low] = value
        return _DomNode(tag.lower(), attr_map)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = self._make_node(tag, attrs)
        self._stack[-1].children.append(node)
        if node.tag not in _VOID_HTML_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._stack[-1].children.append(self._make_node(tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == low:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if not data:
            return
        parent = self._stack[-1]
        if parent.children and isinstance(parent.children[-1], str):
            parent.children[-1] += data
        else:
            parent.children.append(data)


class _WholeTreeBuilder(_HtmlTreeBuilder):
    """Keeps also what no reader sees: comments, declarations, processing instructions and end tags without a start."""

    def handle_comment(self, data: str) -> None:
        self._stack[-1].children.append(_DomNode("#hidden", {"text": data}))

    handle_pi = unknown_decl = handle_comment

    def handle_decl(self, decl: str) -> None:
        self.handle_comment(decl)

    def handle_endtag(self, tag: str) -> None:
        if any(node.tag == tag for node in self._stack[1:]):
            super().handle_endtag(tag)
        else:
            self.handle_comment(f"</{tag}>")


def _parse_built_html(raw_html: str, builder: type[_HtmlTreeBuilder] = _HtmlTreeBuilder) -> _DomNode:
    if _REDIRECT_META_RE.search(raw_html[:1024]):
        raise page_state.Invalid("built page is a redirect stub")
    parser = builder()
    parser.feed(raw_html)
    parser.close()
    return parser.root


def _find_tags(node: _DomNode, name: str) -> list[_DomNode]:
    found: list[_DomNode] = []
    for child in node.children:
        if isinstance(child, _DomNode):
            if child.tag == name:
                found.append(child)
            found.extend(_find_tags(child, name))
    return found


def _head_metadata(doc: _DomNode) -> tuple[list[str], list[str]]:
    titles = ["".join(c for c in node.children if isinstance(c, str)) for node in _find_tags(doc, "title")]
    descs = [
        str(node.attrs.get("content") or "")
        for node in _find_tags(doc, "meta")
        if (node.attrs.get("name") or "").lower() == "description"
    ]
    return titles, descs


def _diff_dom(node_a: _DomNode | str, node_b: _DomNode | str, changed_links: list[tuple[str, str]]) -> None:
    if isinstance(node_a, str) or isinstance(node_b, str):
        if node_a != node_b:
            raise page_state.Invalid("built page text or structure differs")
        return
    if node_a.tag != node_b.tag:
        raise page_state.Invalid("built page structure differs")
    if node_a.tag == "a":
        other_a = {k: v for k, v in node_a.attrs.items() if k != "href"}
        other_b = {k: v for k, v in node_b.attrs.items() if k != "href"}
        if other_a != other_b:
            raise page_state.Invalid("link attributes differ")
        old_href, new_href = node_a.attrs.get("href"), node_b.attrs.get("href")
        if old_href != new_href:
            if not (isinstance(old_href, str) and isinstance(new_href, str) and is_outside_url(old_href) and is_outside_url(new_href)):
                raise page_state.Invalid("inside link or invalid address differs")
            changed_links.append((old_href, new_href))
    elif node_a.attrs != node_b.attrs:
        raise page_state.Invalid(f"built page differs on <{node_a.tag}>")
    if len(node_a.children) != len(node_b.children):
        raise page_state.Invalid("built page structure differs")
    for child_a, child_b in zip(node_a.children, node_b.children, strict=True):
        _diff_dom(child_a, child_b, changed_links)


def _srcset_urls(srcset: str) -> list[str]:
    urls: list[str] = []
    for candidate in srcset.split(","):
        parts = candidate.strip().split()
        if parts:
            urls.append(parts[0])
    return urls


def _local_asset_hashes(main_node: _DomNode, html_path: Path, dist: Path) -> dict[str, str]:
    """Hash every local picture, audio, video or embedded asset referenced inside <main>."""
    refs: list[str] = []

    def walk(node: _DomNode) -> None:
        tag, attrs = node.tag, node.attrs
        if tag in {"img", "source", "audio", "video", "embed"} and attrs.get("src"):
            refs.append(str(attrs["src"]))
        if tag in {"img", "source"} and attrs.get("srcset"):
            refs.extend(_srcset_urls(str(attrs["srcset"])))
        if tag == "video" and attrs.get("poster"):
            refs.append(str(attrs["poster"]))
        if tag == "button" and attrs.get("data-say"):
            refs.append(str(attrs["data-say"]))
        if tag == "object" and attrs.get("data"):
            refs.append(str(attrs["data"]))
        if tag in {"image", "use"}:
            for key in ("href", "xlink:href"):
                if attrs.get(key):
                    refs.append(str(attrs[key]))
        for child in node.children:
            if isinstance(child, _DomNode):
                walk(child)

    walk(main_node)
    resolved_dist = dist.resolve()
    hashes: dict[str, str] = {}
    for raw_ref in refs:
        ref = raw_ref.strip()
        if not ref or ref.startswith(("#", "data:")):
            continue
        parsed = urlsplit(ref)
        if parsed.scheme or parsed.netloc:
            continue
        rel_part = unquote(parsed.path)
        if not rel_part:
            continue
        candidate = (resolved_dist / rel_part.lstrip("/")) if rel_part.startswith("/") else (html_path.parent / rel_part)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(resolved_dist):
            raise page_state.Invalid("built asset escapes dist")
        key = resolved.relative_to(resolved_dist).as_posix()
        if key not in hashes:
            try:
                hashes[key] = digest(store.read_regular_bytes(resolved))
            except (OSError, ValueError) as exc:
                raise page_state.Invalid(f"missing or unreadable built asset: {key}") from exc
    return hashes


def _built_html_path(page: str, dist: Path) -> Path:
    resolved_dist = dist.resolve()
    if page.endswith("/index"):
        candidate = resolved_dist / f"{page}.html"
    else:
        candidate = resolved_dist / page / "index.html"
        if not candidate.is_file():
            direct = resolved_dist / f"{page}.html"
            if direct.is_file():
                candidate = direct
    resolved = candidate.resolve()
    if not resolved.is_relative_to(resolved_dist) or not resolved.is_file():
        raise page_state.Invalid(f"missing built page for {page}")
    return resolved


def _extract_built_pages(
    page: str, public_dist: Path, new_dist: Path,
) -> tuple[tuple[list[str], list[list[str]]], tuple[list[str], list[list[str]]]]:
    """Run scripts/review/teacher_read.py's existing HTML text/media extraction on both built pages."""
    root = resolve_main_root_without_git(product_root())
    result = github_client.run(
        [str(project_interpreter(root, env={})), "-I", "-B", "-c", _TEACHER_EXTRACT_CODE,
         page, str(public_dist), str(new_dist)],
        cwd=root, text=True, capture_output=True, timeout=_remaining(page_life._GIT_TIMEOUT_S), check=False,
    )
    if result.returncode:
        raise OSError("teacher_read extraction failed")
    parsed = json_depth.loads(result.stdout, max_depth=page_life._MAX_JSON_DEPTH)
    if (
        not isinstance(parsed, list)
        or len(parsed) != 2
        or any(not isinstance(item, list) or len(item) != 2 for item in parsed)
    ):
        raise ValueError("invalid teacher_read extraction output")
    return (parsed[0][0], parsed[0][1]), (parsed[1][0], parsed[1][1])


def compare_built_pages(page: str, public_dist: Path, new_dist: Path) -> list[tuple[str, str]]:
    """Prove two built pages differ only in outside <a href> targets using teacher_read and exact DOM comparison."""
    pub_html_path = _built_html_path(page, public_dist)
    new_html_path = _built_html_path(page, new_dist)
    pub_raw = store.read_regular_bytes(pub_html_path).decode("utf-8")
    new_raw = store.read_regular_bytes(new_html_path).decode("utf-8")

    pub_doc = _parse_built_html(pub_raw)
    new_doc = _parse_built_html(new_raw)
    if _head_metadata(pub_doc) != _head_metadata(new_doc):
        raise page_state.Invalid("page title or description differs")
    pub_mains = _find_tags(pub_doc, "main")
    new_mains = _find_tags(new_doc, "main")
    if len(pub_mains) != 1 or len(new_mains) != 1:
        raise page_state.Invalid("built page lacks a single <main> element")

    (pub_lines, pub_recs), (new_lines, new_recs) = _extract_built_pages(page, public_dist, new_dist)
    if pub_lines != new_lines:
        raise page_state.Invalid("visible words, labels or pictures differ")
    if pub_recs != new_recs:
        raise page_state.Invalid("page recordings differ")

    changed_links: list[tuple[str, str]] = []
    _diff_dom(pub_mains[0], new_mains[0], changed_links)
    if not changed_links:
        raise page_state.Invalid("no outside link changed on the built page")

    if _local_asset_hashes(pub_mains[0], pub_html_path, public_dist) != _local_asset_hashes(
        new_mains[0], new_html_path, new_dist
    ):
        raise page_state.Invalid("built picture or sound file changed")
    return changed_links


def _split_source_urls(text: str) -> list[str]:
    """Split source text into alternating non-URL and URL tokens, trimming Markdown ')' delimiters."""
    tokens: list[str] = []
    pos = 0
    while True:
        match = _SOURCE_URL_RE.search(text, pos)
        if match is None:
            tokens.append(text[pos:])
            return tokens
        start = match.start()
        prefix = text[pos:start]
        url = match.group(0)
        if _MD_LINK_CONTEXT_RE.search(prefix):
            depth = 0
            for idx, ch in enumerate(url):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        url = url[:idx]
                        break
                    depth -= 1
        tokens.append(prefix)
        tokens.append(url)
        pos = start + len(url)


def diff_listed_outside_links(
    prior_text: str, current_text: str, expected_pairs: set[tuple[str, str]],
) -> set[tuple[str, str]] | None:
    """Return changed outside link pairs if ONLY listed link targets in link contexts changed; else None."""
    old_tokens = _split_source_urls(prior_text)
    new_tokens = _split_source_urls(current_text)
    if len(old_tokens) != len(new_tokens):
        return None
    for idx in range(0, len(old_tokens), 2):
        if old_tokens[idx] != new_tokens[idx]:
            return None
    observed: set[tuple[str, str]] = set()
    for idx in range(1, len(old_tokens), 2):
        old_url, new_url = old_tokens[idx], new_tokens[idx]
        if old_url != new_url:
            before, after = old_tokens[idx - 1], old_tokens[idx + 1]
            in_html = bool(_HTML_HREF_CONTEXT_RE.search(before)) and after.startswith(('"', "'", '\\"', "\\'"))
            in_md = bool(_MD_LINK_CONTEXT_RE.search(before)) and (not after or after[0] in {")", " ", "\t", "\n", "\r"})
            if not (in_html or in_md):
                return None
            if not (is_outside_url(old_url) and is_outside_url(new_url)):
                return None
            pair = (old_url, new_url)
            if pair not in expected_pairs:
                return None
            observed.add(pair)
    return observed


def only_listed_outside_links_changed(
    prior_text: str, current_text: str, expected_pairs: set[tuple[str, str]],
) -> bool:
    """True only when every diff between two source texts is a listed outside link in a link context."""
    return bool(expected_pairs) and diff_listed_outside_links(prior_text, current_text, expected_pairs) == expected_pairs


def _verify_source_inputs_link_only(
    base: Reader, read: Reader, base_inputs: list[str], head_inputs: list[str], expected_pairs: set[tuple[str, str]],
) -> None:
    """Prove at source level, before any build, that only listed outside links changed."""
    if sorted(base_inputs) != sorted(head_inputs):
        raise page_state.Invalid("page input file list changed")
    observed: set[tuple[str, str]] = set()
    changed_any = False
    for rel in sorted(base_inputs):
        old_raw, new_raw = base.raw(rel), read.raw(rel)
        if old_raw is None or new_raw is None:
            raise page_state.Invalid(f"missing page input: {rel}")
        if old_raw == new_raw:
            continue
        changed_any = True
        if Path(rel).suffix.lower() not in _TEXT_LINK_SUFFIXES:
            raise page_state.Invalid(f"non-text page input changed: {rel}")
        try:
            old_text, new_text = old_raw.decode("utf-8"), new_raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise page_state.Invalid(f"non-UTF-8 page input changed: {rel}") from exc
        pairs = diff_listed_outside_links(old_text, new_text, expected_pairs)
        if not pairs:
            raise page_state.Invalid(f"non-link source change in {rel}")
        observed.update(pairs)
    if not changed_any or observed != expected_pairs:
        raise page_state.Invalid("source link changes do not match receipt")


def _page_inputs_list(page: str, read: Reader, get, head: str | None) -> list[str]:
    if page_state.VERSIONED.fullmatch(page):
        if head:
            inputs = list(commit_inputs(page, head, get))
            fetch_ahead(read, inputs)
            return inputs
        return list(page_state.local_inputs(product_root(), page, timeout=page_life._GIT_TIMEOUT_S))
    if page == "a1/index":
        return ["site/src/pages/a1/index.astro"]
    suffix, _ = doc_source(page, read)
    if not suffix:
        raise page_state.Invalid("missing page source")
    return [f"site/src/content/docs/{page}{suffix}"]


def _prune_single_page_site(site: Path, page: str) -> None:
    kind, slug = page.split("/")
    pages_dir = site / "src/pages"
    if kind == "bio":
        keep_pages = {"bio/[person].astro", "bio/[person]"}
        entries = site / "src/data/bio/entries"
        for child in list(entries.iterdir()):
            if child.name != slug:
                shutil.rmtree(child)
    elif kind == "hist":
        keep_pages = {"hist/[lesson].astro", "hist/[lesson]"}
        lessons = site / "src/data/history/lessons"
        for child in list(lessons.iterdir()):
            if child.name != slug:
                shutil.rmtree(child)
    elif kind == "a1":
        keep_pages = {"a1/index.astro"} if slug == "index" else {"a1/lesson-[number].astro"}
        if slug != "index":
            lessons = site / "src/data/a1/lessons"
            for child in list(lessons.iterdir()):
                if child.name != slug:
                    shutil.rmtree(child)
    else:
        keep_pages = {"[...slug].astro"}
        docs = site / "src/content/docs"
        keep_doc = next((docs / f"{page}{ext}" for ext in (".mdx", ".md") if (docs / f"{page}{ext}").is_file()), None)
        for item in list(docs.rglob("*")):
            if item.is_file() and item != keep_doc:
                item.unlink()
    for item in list(pages_dir.rglob("*")):
        if item.is_file():
            rel = item.relative_to(pages_dir).as_posix()
            if not any(rel == kept or rel.startswith(kept + "/") for kept in keep_pages):
                item.unlink()
    if kind in {"bio", "hist"}:
        (site / "astro.config.mjs").unlink(missing_ok=True)
        covers = site / "src/pages/covers/[...story].webp.ts"
        covers.parent.mkdir(parents=True, exist_ok=True)
        covers.write_text("export { getStaticPaths, GET } from '../../trail-post/entrance/cover';\n", encoding="utf-8")
    else:
        (site / "astro.config.mjs").write_text(_SINGLE_PAGE_ASTRO_CONFIG, encoding="utf-8")


@contextmanager
def _build_page_pair(page: str, base: Reader, read: Reader, get, head: str | None):
    """Build the public and candidate copies of one page using only the trusted public commit's build code."""
    root = resolve_main_root_without_git(product_root())
    base_commit = base.commit
    if not base_commit or not SHA.fullmatch(base_commit):
        raise ValueError("missing deployed commit for built-page comparison")
    git_env = sanitized_git_env()
    has_base = subprocess.run(
        ["git", "cat-file", "-e", f"{base_commit}^{{commit}}"], cwd=root, env=git_env,
        timeout=_remaining(page_life._GIT_TIMEOUT_S), capture_output=True, check=False,
    )
    if has_base.returncode != 0:
        subprocess.run(
            ["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", "refs/heads/main"],
            cwd=root, env=git_env, timeout=_remaining(_LINK_BUILD_TIMEOUT_S), capture_output=True, check=True,
        )
    astro = root / "site/node_modules/.bin/astro"
    if not astro.is_file():
        raise FileNotFoundError("astro binary unavailable")
    with tempfile.TemporaryDirectory(prefix="page-proof-links-") as tmp:
        work = Path(tmp)
        tar = work / "base.tar"
        pub_tree, new_tree, home = work / "public", work / "new", work / "home"
        pub_tree.mkdir()
        home.mkdir()
        subprocess.run(
            ["git", "archive", f"--output={tar}", base_commit, "--", "site", "plans/a1-course", "packages"],
            cwd=root, env=git_env, timeout=_remaining(page_life._GIT_TIMEOUT_S), capture_output=True, check=True,
        )
        subprocess.run(["tar", "-xf", str(tar), "-C", str(pub_tree)], cwd=work, env=git_env,
                       timeout=_remaining(page_life._GIT_TIMEOUT_S), capture_output=True, check=True)
        shutil.copytree(pub_tree, new_tree, symlinks=True)

        # Overlay ONLY this page's files (and version index) from the candidate commit onto the trusted base tree.
        if page_state.VERSIONED.fullmatch(page):
            for folder in page_state.directories(page):
                target_dir = new_tree / folder
                if target_dir.exists():
                    shutil.rmtree(target_dir)
        target_inputs = _page_inputs_list(page, read, get, head)
        overlay_paths = list(target_inputs)
        if page_state.VERSIONED.fullmatch(page):
            overlay_paths.append(f"site/page-versions/{page}/index.json")
        for rel in overlay_paths:
            raw = read.raw(rel)
            if raw is None:
                raise page_state.Invalid(f"missing candidate page file: {rel}")
            dest = (new_tree / rel).resolve()
            if not dest.is_relative_to(new_tree.resolve()):
                raise page_state.Invalid("candidate page path escapes build tree")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        build_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "TMPDIR": str(work),
            "LANG": "C.UTF-8",
            "ASTRO_TELEMETRY_DISABLED": "1",
        }
        for tree in (pub_tree, new_tree):
            site_dir = tree / "site"
            _prune_single_page_site(site_dir, page)
            (site_dir / "node_modules").symlink_to(root / "site/node_modules")
            res = http_safe.run_checked_command(
                str(astro), ["build"], cwd=site_dir, env=build_env, timeout=_remaining(_LINK_BUILD_TIMEOUT_S),
            )
            if res.returncode != 0:
                raise OSError("single-page Astro build failed")
        yield pub_tree / "site/dist", new_tree / "site/dist"


def _built_address(page: str, url: str) -> str:
    """Return the address the built page links to for one source address, as our HTML parser reads it."""
    if page.startswith("a1/") and page != "a1/index":
        return url  # A1 lesson text is not HTML: the build encodes its addresses.
    # One attribute decoding, not html.unescape: that would also change a bare "&section=" or "&copy=".
    link = _find_tags(_parse_built_html(f'<a href="{url}">'), "a")[0]
    return str(link.attrs["href"])


def _repair_frame(page: str, read: Reader, base: Reader, get, head: str | None, what: str):
    """Prove what every repair shares: an appended receipt, a page that stays public, its version and other records."""
    kind, slug = page.split("/")
    parse, own, other = ((parse_link_repairs, LINK_REPAIRS, TEXT_REPAIRS) if what == "link repair"
                         else (parse_text_repairs, TEXT_REPAIRS, LINK_REPAIRS))
    receipt_path, other_path = (path.format(kind=kind, slug=slug) for path in (own, other))
    base_repairs = parse(page, base.raw(receipt_path), base.raw(other_path)) or []
    new_repairs = parse(page, read.raw(receipt_path), read.raw(other_path))
    if not new_repairs or len(new_repairs) <= len(base_repairs) or new_repairs[:len(base_repairs)] != base_repairs:
        raise page_state.Invalid(f"{what} receipt must append new repair entries")
    added = new_repairs[len(base_repairs):]

    # Page must already be public on base and stay public on read, with no hidden metadata changes.
    if kind in SWITCH:
        story_path = SWITCH[kind].format(slug)
        base_story, new_story = base(story_path), read(story_path)
        if not (isinstance(base_story, dict) and base_story.get("published") is True
                and isinstance(new_story, dict) and new_story.get("published") is True):
            raise page_state.Invalid(f"{what} requires an already public page")
        if base_story.get("whats_new") != new_story.get("whats_new"):
            raise page_state.Invalid("announcement metadata changed")
    elif kind == "a1":
        check_path = "site/src/pages/a1/index.astro" if slug == "index" else f"site/src/data/a1/lessons/{slug}/lesson.ts"
        if base.raw(check_path) is None or read.raw(check_path) is None:
            raise page_state.Invalid(f"{what} requires an already public page")
    else:
        base_suffix, base_raw = doc_source(page, base)
        new_suffix, new_raw = doc_source(page, read)
        if not base_suffix or base_suffix != new_suffix or base_raw is None or new_raw is None:
            raise page_state.Invalid(f"{what} requires an already public page")
        before_doc, after_doc = base_raw.decode("utf-8"), new_raw.decode("utf-8")
        if not (mdx_published(before_doc) and mdx_published(after_doc)):
            raise page_state.Invalid(f"{what} requires an already public page")
        base_fm = FRONTMATTER.match(before_doc)
        new_fm = FRONTMATTER.match(after_doc)
        if not base_fm or not new_fm or yaml.safe_load(base_fm.group(1)) != yaml.safe_load(new_fm.group(1)):
            raise page_state.Invalid("page frontmatter changed")

    # No other proof record for this page may change in a repair, nor its receipt of the other kind.
    untouched = [
        RECORD.format(kind=kind, slug=slug),
        f"plans/teacher-reads/owner-reads/{page}.json",
        SOURCES.format(kind=kind, slug=slug),
        f"site/src/data/language-checks/{page}.json",
        other_path,
    ]
    if kind == "a1" and slug != "index":
        untouched.append(f"plans/a1-course/lessons/{slug}/receipt.json")
    for proof_path in untouched:
        if read.raw(proof_path) != base.raw(proof_path):
            raise page_state.Invalid(f"proof record changed alongside {what}")

    base_inputs = _page_inputs_list(page, base, get, base.commit)
    head_inputs = _page_inputs_list(page, read, get, head)
    base_digest = page_state.fingerprint(page, base_inputs, base.raw)
    head_digest = page_state.fingerprint(page, head_inputs, read.raw)
    if base_digest == head_digest:
        raise page_state.Invalid("page inputs did not change")
    if added[0]["before_sha256"] != base_digest or added[-1]["after_sha256"] != head_digest:
        raise page_state.Invalid(f"{what} receipt digest does not match page change")

    version_step: Step | None = None
    if page_state.VERSIONED.fullmatch(page):
        base_ed = edition_at(page, base, get, base.commit)
        new_ed = edition_at(page, read, get, head)
        base_sel, new_sel = base_ed["selected"], new_ed["selected"]
        if new_sel["version"].startswith("draft of ") or new_sel["version"] != base_sel["version"]:
            raise page_state.Invalid(f"{what} must keep the page version")
        if new_sel.get("proof") != base_sel.get("proof") or new_ed["kept"] != base_ed["kept"]:
            raise page_state.Invalid(f"{what} cannot alter edition proof or kept history")
        if new_sel["date"] < base_sel["date"] or new_sel["date"] != added[-1]["date"]:
            raise page_state.Invalid(f"edition date must match the {what} date")
        version_step = Step(page, "version", 0, new_sel["version"])
    return added, base_inputs, head_inputs, version_step


def link_only_repair(page: str, read: Reader, base: Reader, get, head: str | None) -> list[Step]:
    """Prove a public page changed only in outside link targets, with a valid receipt and unchanged version."""
    added, base_inputs, head_inputs, version_step = _repair_frame(page, read, base, get, head, "link repair")
    expected_pairs = _composed_link_changes(added)
    if not expected_pairs:
        raise page_state.Invalid("link repair receipt lists no net link changes")

    _verify_source_inputs_link_only(base, read, base_inputs, head_inputs, expected_pairs)

    with _build_page_pair(page, base, read, get, head) as (public_dist, new_dist):
        observed_pairs = set(compare_built_pages(page, public_dist, new_dist))
    built_pairs = {(_built_address(page, old), _built_address(page, new)) for old, new in expected_pairs}
    if observed_pairs != built_pairs:
        raise page_state.Invalid("built link changes do not match receipt")

    for new_url in sorted({new for _, new in built_pairs}):
        if is_archive_copy(new_url):
            continue
        ok, detail = _check_link_answers(new_url, timeout=_remaining(_LINK_PROBE_TIMEOUT_S))
        if not ok:
            raise page_state.Invalid(f"replacement link did not answer ({detail})")

    rows = [Step(page, "link_repair", 0, f"{len(expected_pairs)} outside link(s) repaired on {added[-1]['date']}")]
    if version_step is not None:
        rows.append(version_step)
    return rows


_WAITS = "it waits for the new edition of the page"
# Everything else in the story file is a title, a header, a picture, a recording or data, and stays as it is.
_REPAIRED_FIELDS = frozenset({
    "chapters", "maps", "stops", "glossary", "years", "family", "world", "witness", "unknown", "sourceIntro", "sources",
    "pictures", "visit", "reading", "sentence", "attribution", "sentenceNote", "exercises", "afterword",
})
_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "button", "cite", "code", "em", "i", "mark", "q", "s", "span", "strong", "sub", "sup", "time", "u",
    "#hidden",
})
# The site puts these around a word card and the punctuation beside it. They hold no other attribute.
_CARD_LAYOUT = tuple({"class": name} for name in ("word-bound", "word-bound word-bound-wrap", "word-head", "word-tail"))
_MARKUP = re.compile(r"<[^>]*>?")
_FIXED_TAGS = {
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6", "summary", "title", "th", "#title", "#number", "#heading"), "a heading"),
    "nav": "a menu", "dialog": "a menu", "#evidenceRefs": "a reference", "#id": "a reference", "#file": "a picture", "#alt": "a picture",
}
_MEDIA_TAGS = {"img": "a picture", "picture": "a picture", "source": "a picture or a sound", "image": "a picture",
               "audio": "a sound", "video": "a recording", "iframe": "a recording"}
# A full stop after one of these, or after a single letter, does not end a sentence.
_ABBREVIATIONS = frozenset({
    "рр", "ст", "стст", "див", "пор", "ім", "вул", "просп", "пл", "буд", "кв", "обл", "смт", "св", "проф", "акад", "доц", "ред",
    "упоряд", "уклад", "вид", "зб", "кн", "гл", "розд", "арк", "спр", "оп", "стор", "тис", "млн", "млрд", "грн", "крб", "напр",
    "англ", "нім", "лат", "грец", "пол", "фр", "укр", "нар", "бл", "мал", "табл", "іл",
})
_SENTENCE_END = re.compile(r"[.!?…]+[»”\")\]]*(\s+)(?=[«„“\"(\[–—\s]*(\w))")


def _sentences(text: str) -> list[tuple[int, int]]:
    """Where each sentence of a paragraph starts and ends. Without an end mark, the whole text is one."""
    found, start = [], 0
    for end in _SENTENCE_END.finditer(text):
        if not (end[2].isupper() or end[2].isdigit()):
            continue
        word = re.search(r"(\w+)\.$", text[start:end.start(1)])
        if word and (len(word[1]) == 1 or word[1].lower() in _ABBREVIATIONS) and not word[1].isdigit():
            continue
        if word and word[1].isdigit() and word.start() == 0:
            continue  # The number of a list item.
        found.append((start, end.start(1)))
        start = end.end(1)
    return [*found, (start, len(text))] if start < len(text) else found


class _Words(NamedTuple):
    """One run of text: its characters, the inline elements around each of them, and where elements without any text stand."""

    text: str
    around: list[tuple[Any, ...]]
    empty: list[Any]

    def marks(self, start, end):
        """The inline elements of a sentence in order, each with the words that it holds there and where they start."""
        held: dict[Any, tuple[str, int]] = {}
        for at, (char, around) in enumerate(zip(self.text[start:end], self.around[start:end], strict=True)):
            for mark in around:
                words, first = held.get(mark, ("", at))
                held[mark] = words + char, first
        return [(tag, attrs, *place) for (_, tag, attrs), place in held.items()]


def _words(run: list[_DomNode | str]) -> _Words:
    chars: list[str] = []
    around: list[tuple[Any, ...]] = []
    empty: list[Any] = []
    count = 0

    def say(text, marks):
        for char in re.sub(r"[ \t\r\n\f]+", " ", text):
            if char != " " or (chars and chars[-1] != " "):
                chars.append(char)
                around.append(marks)

    def walk(parts, marks):
        nonlocal count
        last = None
        for part in parts:
            if isinstance(part, str):
                say(part, marks)
            else:
                if part.tag == "span" and isinstance(last, _DomNode) and last.tag == "span":
                    say(" ", marks)  # The lines of a verse.
                attrs = tuple(sorted(part.attrs.items(), key=lambda pair: pair[0]))
                count += 1
                before = len(chars)
                walk(part.children, (*marks, (count, part.tag, attrs)))
                if not "".join(chars[before:]).strip():
                    empty.append((before, part.tag, attrs))
            last = part

    walk(run, ())
    if chars and chars[-1] == " ":
        chars.pop()
        around.pop()
    return _Words("".join(chars), around, empty)


def _holds_lines(node: _DomNode, child: _DomNode) -> bool:
    """A list link shows its bold date or name on a line of its own."""
    return node.tag == "a" and child.tag == "b"


def _is_inline(node: _DomNode) -> bool:
    if node.tag == "a" and node.attrs.get("class") == "back":
        return False  # The way back from a note to its paragraph stands before the note's own words.
    return node.tag in _INLINE_TAGS and all(
        isinstance(child, str) or (_is_inline(child) and not _holds_lines(node, child)) for child in node.children)


def _blocks(node: _DomNode) -> list[_DomNode | list[_DomNode | str]]:
    """The block elements of a node and, between them, its runs of text."""
    blocks: list[Any] = []
    run: list[_DomNode | str] = []
    for child in [*node.children, None]:
        if isinstance(child, str) or (child is not None and _is_inline(child) and not _holds_lines(node, child)):
            run.append(child)
            continue
        if any(not isinstance(part, str) or part.strip(" \t\r\n\f") for part in run):
            blocks.append(run)
        run = []
        if child is not None:
            blocks.append(child)
    return blocks


def _block_texts(node: _DomNode) -> list[str]:
    texts = [_words(block).text if isinstance(block, list) else " ".join(_block_texts(block)) for block in _blocks(node)]
    return [text for text in texts if text]


def _listable(node: _DomNode) -> list[str]:
    """Every text that a receipt could name: each sentence, and each paragraph or list item that is more than one sentence."""
    found: list[str] = []
    for block in _blocks(node):
        if isinstance(block, list):
            text = _words(block).text
            found.extend(text[a:b] for a, b in _sentences(text))
            continue
        inside = _listable(block)
        whole = " ".join(_block_texts(block))
        found.extend(inside if block.tag not in ("li", "p") or not whole or whole in inside else [*inside, whole])
    return found


def _data(row: dict[str, Any], *texts: str) -> dict[str, str | None]:
    """The values of a row that are no text. As JSON, because Python holds 1 and True for equal."""
    return {key: json.dumps(item, sort_keys=True) for key, item in row.items() if key not in texts}


def _story_node(value: Any, tag: str) -> _DomNode:
    """Story data in the shape of the page, so that one comparison reads both."""
    if isinstance(value, str):
        node = _DomNode(tag, {}, _parse_built_html(value, _WholeTreeBuilder).children)
        if markup := _MARKUP.findall(value):
            node.attrs["#markup"] = "\0".join(markup)
        return node
    if isinstance(value, list):
        if tag in ("#text", "#sentence"):  # A passage: plain text and the words that have a card.
            return _DomNode(tag, {}, [part if isinstance(part, str) else _DomNode(
                "button", _data(part, "label"), [part["label"]]) for part in value])
        return _DomNode(tag, {}, [_story_node(item, "li") for item in value])
    if not isinstance(value, dict):
        raise page_state.Invalid("the story data has an unknown form")
    if "town" in value:  # A stop of the journey. The page prints it as one label.
        label = f"{value['date']} · {value['town']}" + (" · Місце приблизне" if value.get("approx") else "")
        return _DomNode("#stop", {**_data(value, "date", "town"), "date": str(value["date"].count(" · "))}, [label])
    texts = {key: item for key, item in value.items() if isinstance(item, str | list | dict)}
    return _DomNode("#card" if "meaning" in value else tag, _data(value, *texts),
                    [_story_node(item, f"#{key}") for key, item in texts.items()])


class _TextRepair:
    """Compare two copies of a page. Every difference must be a listed sentence; anything else is refused by name."""

    def __init__(self, pairs: dict[str, str]):
        self.pairs = pairs
        self.found: dict[str, set[str]] = {}  # Each listed sentence that changed, with its new paragraphs.

    def compare(self, old: _DomNode, new: _DomNode, fixed: str | None = None) -> None:
        if old == new:
            return
        if old.tag != new.tag:
            raise page_state.Invalid(f"the structure of the page changed at <{old.tag}>, {_WAITS}")
        for key in sorted(old.attrs.keys() | new.attrs.keys()):
            was, now = old.attrs.get(key), new.attrs.get(key)
            if key == "#markup" or (was == now and (key in old.attrs) == (key in new.attrs)):
                continue
            if key in ("data-stops", "data-words") and was and now:  # The map and the word cards.
                was_node, now_node = (_story_node(page_state.decode(raw, max_depth=page_life._MAX_JSON_DEPTH), f"#{key}")
                                      for raw in (was, now))
                self.compare(was_node, now_node)
            elif old.tag == "a":
                raise page_state.Invalid(f"a link or a reference changed at {_quoted(' '.join(_block_texts(old)))}, "
                                         "a text repair keeps every link")
            else:
                raise page_state.Invalid(f"{_MEDIA_TAGS.get(old.tag, f'«{key}» of <{old.tag}>')} changed, {_WAITS}")
        if old.tag in _FIXED_TAGS:
            fixed = _FIXED_TAGS[old.tag]
        elif "cover" in str(old.attrs.get("class") or "").split():
            fixed = "the header of the page"
        before, after = _blocks(old), _blocks(new)
        if len(after) > len(before):
            raise page_state.Invalid(f"a new paragraph, list item or word card has no old one, {_WAITS}")
        spare, at = len(before) - len(after), 0
        for block in after:
            while spare and before[at] != block and self._gone(before[at], fixed):
                at, spare = at + 1, spare - 1
            if spare and before[at] != block and block in before[at + 1:at + 1 + spare]:
                raise self._lost(before[at])
            self._pair(before[at], block, fixed)
            at += 1
        for block in before[at:]:
            if not self._gone(block, fixed):
                raise self._lost(block)
        # Also what no parser reports: a repaired text brings no tag that did not stand there, letter for letter, in this order.
        left = iter(str(old.attrs.get("#markup", "")).split("\0"))
        if "#markup" in new.attrs and any(tag not in left for tag in str(new.attrs["#markup"]).split("\0")):
            raise page_state.Invalid(f"the markup of {_quoted(' '.join(_block_texts(old)))} changed, {_WAITS}")

    def _lost(self, block) -> page_state.Invalid:
        text = _words(block).text if isinstance(block, list) else " ".join(_block_texts(block))
        if self.pairs.get(text) == "":
            return page_state.Invalid(f"{_quoted(text)} cannot go away with its heading, link or place on the map, {_WAITS}")
        return page_state.Invalid(f"{_quoted(text)} is gone from the page and is not listed as a deletion")

    def _pair(self, old, new, fixed):
        if isinstance(old, list) and isinstance(new, list):
            self._text(_words(old), _words(new), fixed)
        elif isinstance(old, _DomNode) and isinstance(new, _DomNode):
            self.compare(old, new, fixed)
        else:
            raise page_state.Invalid(f"the structure of the page changed, {_WAITS}")

    def _gone(self, block, fixed) -> bool:
        """Whether the receipt lists this whole paragraph or list item as deleted. Its links may only lead to paragraphs."""
        if fixed:
            return False
        if isinstance(block, list):
            words = _words(block)
            if words.empty or any(self.pairs.get(words.text[a:b]) != "" or words.marks(a, b) for a, b in _sentences(words.text)):
                return False
            for a, b in _sentences(words.text):
                self.found.setdefault(words.text[a:b], set())
            return True
        text = " ".join(_block_texts(block))
        if block.tag not in ("li", "p") or self.pairs.get(text) != "" or not self._plain(block):
            return False
        self.found.setdefault(text, set())
        return True

    def _plain(self, node: _DomNode) -> bool:
        if node.tag in _FIXED_TAGS or node.tag in _MEDIA_TAGS or node.attrs.keys() - {"class", "href", "paragraph", "#markup"}:
            return False
        if "href" in node.attrs and not re.fullmatch(r"#a\d+", str(node.attrs["href"])):
            return False
        return all(isinstance(child, str) or self._plain(child) for child in node.children)

    def _text(self, old: _Words, new: _Words, fixed: str | None) -> None:
        before, after = _sentences(old.text), _sentences(new.text)
        same = {(i, j) for i, (a, b) in enumerate(before) for j, (c, d) in enumerate(after)
                if old.text[a:b] == new.text[c:d] and old.marks(a, b) == new.marks(c, d)}
        if len(before) == len(after) and all((i, i) in same for i in range(len(before))) and old.empty == new.empty:
            return
        if fixed:
            raise page_state.Invalid(f"{fixed} changed at {_quoted(old.text)}, {_WAITS}")
        if old.empty or new.empty:
            raise page_state.Invalid(f"{_quoted(old.text)} changed beside a comment or an element without text, {_WAITS}")
        # Each step keeps a sentence or puts the listed text in its place. ``best`` maps a place to the changes before it.
        ways: dict[tuple[int, int], tuple[str, ...]] = {(0, 0): ()}
        for i, (a, b) in enumerate(before):
            sentence = old.text[a:b]
            for j in range(len(after) + 1):
                if (i, j) not in ways:
                    continue
                if (i, j) in same:
                    ways.setdefault((i + 1, j + 1), ways[i, j])
                if (wanted := self.pairs.get(sentence)) is None:
                    continue
                if not wanted:
                    if all(tag == "button" or (tag == "span" and not attrs) for tag, attrs, *_ in old.marks(a, b)):
                        ways.setdefault((i + 1, j), (*ways[i, j], sentence))
                    continue
                for end in range(j + 1, min(j + 1 + _MAX_ADDED_SENTENCES, len(after)) + 1):
                    c, d = after[j][0], after[end - 1][1]
                    if new.text[c:d] == wanted and self._same_links(old, a, b, new, c, d):
                        ways.setdefault((i + 1, end), (*ways[i, j], sentence))
        used = ways.get((len(before), len(after)))
        if used is None:
            kept = {i for i, _ in same}
            changed = [old.text[a:b] for i, (a, b) in enumerate(before) if i not in kept]
            unlisted = next((text for text in changed if text not in self.pairs), None)
            if unlisted and unlisted in (new.text[c:d] for c, d in after):
                raise page_state.Invalid(f"a link, a reference or the form of {_quoted(unlisted)} changed, a text repair keeps them")
            if unlisted:
                raise page_state.Invalid(f"{_quoted(unlisted)} changed on the page and the receipt does not list it")
            raise page_state.Invalid(
                f"the new words, a link or a word card at {_quoted((changed or [old.text])[0])} differ from the receipt")
        for sentence in used:
            self.found.setdefault(sentence, set()).add(new.text)

    @staticmethod
    def _same_links(old: _Words, a: int, b: int, new: _Words, c: int, d: int) -> bool:
        """A changed sentence keeps its links, note numbers and emphasis. A word may lose its card, never gain one."""
        before, after = old.marks(a, b), new.marks(c, d)
        cards = {attrs: words for tag, attrs, words, _ in before if tag == "button"}
        kept = [mark for mark in after if mark[0] == "button"]
        if len({mark[1] for mark in kept} & cards.keys()) != len(kept):
            return False
        pairs = [((tag, attrs, cards[attrs], 0), (tag, attrs, words, 0)) for tag, attrs, words, _ in kept]
        before, after = ([mark for mark in marks if mark[0] != "button"] for marks in (before, after))
        if len(before) != len(after):
            return False
        for (tag, attrs, was, _), (new_tag, new_attrs, now, _) in [*pairs, *zip(before, after, strict=True)]:
            if (tag, attrs) != (new_tag, new_attrs):
                return False
            if was == now:
                continue
            # The number of a note is a reference. Other words may be corrected, but the element stays on its words.
            if (tag == "sup" or str(dict(attrs).get("href")).startswith("#")) and not (
                    any(map(str.isalpha, was)) and any(map(str.isalpha, now))):
                return False
            if (was in new.text[c:d] and was not in now) or (now in old.text[a:b] and now not in was):
                return False
        return True

    def finish(self) -> None:
        if idle := next((old for old in self.pairs if old not in self.found), None):
            raise page_state.Invalid(f"{_quoted(idle)} is listed and is not a changed sentence of the page")


def _verify_story_text(old_raw: bytes | None, new_raw: bytes | None, pairs: dict[str, str]) -> None:
    """Prove before any build that the story file changed only in listed sentences, also where the page does not show it."""
    old, new = (page_state.decode(raw or b"", max_depth=page_life._MAX_JSON_DEPTH) for raw in (old_raw, new_raw))
    if not isinstance(old, dict) or not isinstance(new, dict):
        raise page_state.Invalid("the story file is unreadable")
    stands = Counter(_listable(_story_node(old, "#story")))
    if text := next((text for text in pairs if stands[text] > 1), None):
        raise page_state.Invalid(f"{_quoted(text)} stands {stands[text]} times in the page data and the receipt cannot say which one "
                                 f"changes. Take it out of this repair, {_WAITS}")
    repair = _TextRepair(pairs)
    for key in sorted(old.keys() | new.keys()):
        if key in old and key in new and json.dumps(old[key], sort_keys=True) == json.dumps(new[key], sort_keys=True):
            continue
        if key not in _REPAIRED_FIELDS or key not in old or key not in new:
            raise page_state.Invalid(f"«{key}» of the story is no sentence of a text repair, {_WAITS}")
        repair.compare(_story_node(old[key], f"#{key}"), _story_node(new[key], f"#{key}"))
    repair.finish()


def _without_main(node: _DomNode) -> _DomNode:
    """The page around its text. The version line is proved from the edition index."""
    return _DomNode(node.tag, node.attrs, [child if isinstance(child, str) else _without_main(child) for child in node.children
                                           if isinstance(child, str) or (child.tag != "main" and "data-page-version" not in child.attrs)])


def _without_card_layout(node: _DomNode) -> _DomNode:
    children: list[_DomNode | str] = []
    for child in node.children:
        plain = child if isinstance(child, str) else _without_card_layout(child)
        for part in plain.children if isinstance(plain, _DomNode) and plain.tag == "span" and plain.attrs in _CARD_LAYOUT else [plain]:
            if isinstance(part, str) and children and isinstance(children[-1], str):
                children[-1] += part
            else:
                children.append(part)
    return _DomNode(node.tag, node.attrs, children)


def compare_repaired_pages(page: str, public_dist: Path, new_dist: Path, pairs: dict[str, str]) -> dict[str, set[str]]:
    """Prove two built pages differ in exactly the listed sentences. Return the new paragraphs of each."""
    paths = [_built_html_path(page, dist) for dist in (public_dist, new_dist)]
    old, new = (_parse_built_html(store.read_regular_bytes(path).decode("utf-8"), _WholeTreeBuilder) for path in paths)
    mains = [_find_tags(doc, "main") for doc in (old, new)]
    if any(len(found) != 1 for found in mains):
        raise page_state.Invalid("built page lacks a single <main> element")
    if _without_main(old) != _without_main(new):
        raise page_state.Invalid(f"the title or a part around the text of the page changed, {_WAITS}")
    repair = _TextRepair(pairs)
    repair.compare(_without_card_layout(mains[0][0]), _without_card_layout(mains[1][0]))
    repair.finish()
    hashes = [_local_asset_hashes(found[0], path, dist)
              for found, path, dist in zip(mains, paths, (public_dist, new_dist), strict=True)]
    if hashes[0] != hashes[1]:
        raise page_state.Invalid(f"a picture or sound file changed, {_WAITS}")
    return repair.found


def _order_text(raw: bytes) -> str:
    """An order as its reader sees it. The site prints the address of a link in ⟨⟩ behind its words."""
    return re.sub(r" *⟨[^⟩]*⟩", "", raw.decode("utf-8", errors="replace"))


def _finished_answer(runs: Runs, claim: dict[str, str]) -> tuple[dict[str, Any], list[str], str]:
    """The run that a repair names, its order, which may stand in several files, and its answer."""
    name = claim["task"]
    reason = "is not in the task store"
    for path in runs.candidates(name, b""):
        try:
            run = read_run(path)
        except FileNotFoundError:
            continue
        except UNKNOWN:
            raise page_state.Invalid(f"the record of run {name} cannot be read") from None
        if not run or run.get("task_id") != name:
            continue
        if not runs.finished(run)[0]:
            reason = "did not finish successfully for this page"
            continue
        try:
            prompt = store.read_regular_bytes(runs.root / path.with_suffix(".prompt").name)
            result = store.read_regular_bytes(path.with_suffix(".result"))
            answer = result.decode()
        except UNKNOWN:
            reason = "has no readable order or answer"
            continue
        if digest(prompt) != run.get("prompt_sha256"):
            reason = "has another order than its record"
        elif not digest(result) == run.get("result_sha256") == claim["sha256"]:
            reason = "gave another answer than the receipt names"
        else:
            orders = [prompt, *runs.files.packets(run, named_digests(prompt), read=bytes)]
            return run, list(map(_order_text, orders)), answer
    raise page_state.Invalid(f"run {name} {reason}")


class _PageOrder:
    """What an order shows and asks about one page. Text for another page, or for no named page, is no proof for this one."""

    def __init__(self, page: str, labelled: bool, orders: list[str]):
        self.shown: set[str] = set()
        self.asked: dict[str, set[tuple[bool, str]]] = {}  # The texts of each number, and whether each is a deletion.
        self.elsewhere: set[str] = set()  # The numbers of other pages.
        self.alone = True
        for order in orders:
            first, *rest = ORDER_PAGE.split(order)
            if labelled and not rest:
                self._read(first)
            for name, text in zip(rest[::2], rest[1::2], strict=True):
                if name == page:
                    self._read(text)
                else:
                    self.alone = False
                    self.elsewhere.update(ORDER_SENTENCE.findall(text))

    def _read(self, text: str) -> None:
        for line in text.splitlines():
            if found := ORDER_LINE.fullmatch(_visible(line.replace("\u00a0", " "))):
                number, place, words = found.groups()
                if number:
                    self.asked.setdefault(number, set()).add((place == "deleted", words))
                self.shown.add(words)

    def numbers(self, texts: set[str], deleted: bool) -> set[str]:
        """The numbers that stand for one of these texts and for nothing else."""
        return {number for number, asked in self.asked.items()
                if number not in self.elsewhere and len(asked) == 1 and asked <= {(deleted, text) for text in texts}}


def _check_answer(name: str, kind: str, order: _PageOrder, answer: str, item: dict[str, Any], paragraphs: set[str]) -> None:
    """The order must ask about the repaired text and show its whole new paragraph. The answer must cover it and find no fault."""
    new = item["new"].replace("\u00a0", " ")
    whole_texts = [paragraph.replace("\u00a0", " ") for paragraph in sorted(paragraphs)]
    for paragraph in whole_texts:
        if paragraph not in order.shown:
            raise page_state.Invalid(f"the order of run {name} does not show {_quoted(paragraph)} as it stands after the repair")
    # A numbered line can hold one sentence or several that follow each other in the new paragraph.
    lines: dict[str, set[str]] = {}
    for paragraph in whole_texts:
        ends = _sentences(paragraph)
        for i, (start, _) in enumerate(ends):
            for j in range(i, len(ends)):
                for a, b in ends[i:j + 1]:
                    lines.setdefault(paragraph[a:b], set()).add(paragraph[start:ends[j][1]])
    own: set[str] = set()
    for sentence in [new[a:b] for a, b in _sentences(new)] or [item["old"].replace("\u00a0", " ")]:
        numbers = order.numbers(lines.get(sentence, set()) if new else {sentence}, deleted=not new)
        if not numbers:
            raise page_state.Invalid(f"the order of run {name} does not ask about {_quoted(sentence)} on a numbered line"
                                     + ("" if new else " that begins with (deleted)"))
        own |= numbers

    subject = _quoted(item["new"] or item["old"])
    answered: set[str] = set()
    judged: set[str] = set()
    read: set[str] = set()
    whole = False
    for line in answer.splitlines():
        if not line.lstrip().startswith("{"):
            if ANSWER_KEY.search(line):
                raise page_state.Invalid(f"the answer of run {name} has an unreadable line")
            continue
        try:
            reply = page_state.decode(line, max_depth=page_life._MAX_JSON_DEPTH)
        except page_state.Invalid:
            raise page_state.Invalid(f"the answer of run {name} has an unreadable line") from None
        ids = set(re.split(r"[\s,]+", str(reply.get("id") or ""))) - {""}
        # Only a line about sentences of other pages says nothing here. One with an unknown number, or with none, counts.
        if ids and ids <= order.elsewhere:
            continue
        answered |= ids
        about = next((_quoted(text) for number in sorted(ids) for _, text in order.asked.get(number, ())), subject)
        if reply.get("must", []) != []:
            raise page_state.Invalid(f"run {name} has a required point on {about}")
        if "verdict" in reply:
            if reply["verdict"] not in ("ok", "none"):
                raise page_state.Invalid(f"run {name} did not approve {about}")
            judged |= ids
        if "must" in reply:
            read |= ids
            whole = whole or ("id" not in reply and order.alone)
    if kind == "comparison" and not own <= judged:
        raise page_state.Invalid(f"run {name} compared no source with {subject}")
    if kind == "reading" and not whole and not own <= read:
        raise page_state.Invalid(f"run {name} did not read {subject} as a teacher")
    if (left := order.asked.keys() - answered) and not whole:
        raise page_state.Invalid(f"run {name} left {len(left)} numbered sentence(s) of this page without an answer")


def text_only_repair(page: str, read: Reader, base: Reader, get, head: str | None, pr=None, review_data=None, files=None) -> list[Step]:
    """Prove an old public life changed only in the listed sentences, each compared, read and reviewed by another company."""
    step = "text_repair"
    kind, slug = page.split("/")
    folder = LINK_REPAIRS.partition("{")[0]
    if pr and (link := next((path for path in integration_sweep.pr_file_paths(_pull(get, *pr)[1]) if path.startswith(folder)), None)):
        raise page_state.Invalid(f"{link} changed too, a link repair needs its own pull request")
    for reader in (base, read):
        waiting = reader(BEFORE_CHECK)
        if kind != "bio" or not isinstance(waiting, dict) or page not in waiting:
            raise page_state.Invalid("a text repair is only for a life that is older than our readings")
    if base.raw(RECORD.format(kind=kind, slug=slug)) is not None:
        raise page_state.Invalid("a page with a teacher record needs its full proof, not a text repair")
    added, base_inputs, head_inputs, version_step = _repair_frame(page, read, base, get, head, "text repair")

    if len(added) != 1:  # Nobody can check a state between two of them.
        raise page_state.Invalid(f"the receipt has {len(added)} new entries, publish the first one before you add the next")
    listed = added[0]["sentences"]
    pairs = {item["old"]: item["new"] for item in listed}
    for old, new in pairs.items():
        if new and len(_sentences(old)) != 1:
            raise page_state.Invalid(f"{_quoted(old)} is more than one sentence, list each of them")
        if len(_sentences(new)) > 1 + _MAX_ADDED_SENTENCES:
            raise page_state.Invalid(f"the new text of {_quoted(old)} adds more than {_MAX_ADDED_SENTENCES} sentences")

    story = SWITCH[kind].format(slug)
    if sorted(base_inputs) != sorted(head_inputs):
        raise page_state.Invalid(f"a file of the page was added or removed, {_WAITS}")
    if other := next((name for name in sorted(base_inputs) if name != story and base.raw(name) != read.raw(name)), None):
        raise page_state.Invalid(f"the picture or file {Path(other).name} changed, {_WAITS}")
    _verify_story_text(base.raw(story), read.raw(story), pairs)
    try:
        with _build_page_pair(page, base, read, get, head) as (public_dist, new_dist):
            found = compare_repaired_pages(page, public_dist, new_dist, pairs)
    except (page_state.Invalid, github_client.GitHubRateLimited):
        raise
    except UNKNOWN:
        return [Step(page, step, 2, "the public page and the new page could not both be built and read")]

    runs = Runs(batch_state_dir(), page, files)
    answers: dict[tuple[str, str], tuple[dict[str, Any], _PageOrder, str]] = {}
    for item in listed:
        for claimed in ("comparison", "reading") if item["new"] else ("reading",):
            claim = item[claimed]
            key = claim["task"], claim["sha256"]
            if key not in answers:
                run, orders, answer = _finished_answer(runs, claim)
                answers[key] = run, _PageOrder(page, run.get("page") == page, orders), answer
            _check_answer(claim["task"], claimed, *answers[key][1:], item, found[item["old"]])

    # The review of this head attests which companies wrote it. The receipt cannot say so itself.
    authors: set[str] = set()
    reviews: list[Step] = head_review(page, runs, get, TEXT_REPAIRS.format(kind=kind, slug=slug), pr, head, review_data, authors=authors)
    if any(row.code for row in reviews):
        return reviews
    rows = []
    for (name, _), (run, _, _) in answers.items():
        try:
            family = concrete_family(str(run.get("resolved_model") or run.get("model")), what="reader")
        except ValueError:
            raise page_state.Invalid(f"run {name} names no known model") from None
        if not authors or family in authors:
            raise page_state.Invalid(f"run {name} is of a company that wrote the repair")
        rows.append(Step(page, step, 0, run_name(run), run))
    return [Step(page, step, 0, f"{len(listed)} sentence(s) repaired on {added[0]['date']}"), *rows,
            *([version_step] if version_step else []), *reviews]


def form_only_repair(page, workflow_path, read, base):
    """Prove a pre-check docs page changed only in exercise form since the live deployment."""
    waiting = base(BEFORE_CHECK)
    if waiting is None:
        return False
    if not isinstance(waiting, dict):
        raise ValueError
    entry = waiting.get(page)
    if not isinstance(entry, str) or not FINGERPRINT.fullmatch(entry):
        return False
    if base.raw(workflow_path) is not None:
        return False
    kind, slug = page.split("/")
    if base.raw(RECORD.format(kind=kind, slug=slug)) is not None:
        return False
    base_suffix, base_raw = doc_source(page, base)
    target_suffix, target_raw = doc_source(page, read)
    if not base_suffix or base_suffix != target_suffix or base_raw is None or target_raw is None:
        return False
    before, after = base_raw.decode("utf-8"), target_raw.decode("utf-8")
    return mdx_published(before) and exercise_form(before) == exercise_form(after)


def commit_inputs(page, head, get):
    """List regular inputs at exactly this commit, even if it is only on GitHub."""
    if not SHA.fullmatch(head):
        raise page_state.Invalid("invalid target commit")
    folders = page_state.directories(page)
    tree = subprocess.run(
        ["git", "ls-tree", "-r", "-z", head, "--", *folders], cwd=product_root(),
        env=sanitized_git_env(), timeout=page_life._GIT_TIMEOUT_S, capture_output=True, check=False,
    )
    if tree.returncode == 0:
        for record in tree.stdout.split(b"\0"):
            if record:
                info, name = record.split(b"\t", 1)
                if info.split()[0] not in (b"100644", b"100755"):
                    raise page_state.Invalid("linked page input")
                yield name.decode()
        return

    def entries(ref):
        listing = get(f"git/trees/{ref}")
        if not listing or listing.get("truncated") is not False:
            raise OSError("incomplete page tree")
        return listing["tree"]

    for folder in folders:
        ref = head
        for part in folder.split("/"):
            entry = next((e for e in entries(ref) if e["path"] == part), None)
            if entry is None:
                break  # optional recordings directory
            if entry["type"] != "tree" or not SHA.fullmatch(entry["sha"]):
                raise page_state.Invalid("linked page directory")
            ref = entry["sha"]
        else:
            for item in entries(f"{ref}?recursive=1"):
                if item["type"] == "tree":
                    continue
                if item["type"] != "blob" or item["mode"] not in ("100644", "100755"):
                    raise page_state.Invalid("linked page input")
                yield f"{folder}/{item['path']}"


def edition_at(page, read, get, head):
    raw = read.raw(f"site/page-versions/{page}/index.json")
    if head:
        def fingerprint():
            inputs = list(commit_inputs(page, head, get))
            fetch_ahead(read, inputs)
            return page_state.fingerprint(page, inputs, read.raw)

        edition = page_state.versions(page, raw, fingerprint,
                                      max_depth=page_life._MAX_JSON_DEPTH)
    else:
        edition = page_state.local_versions(product_root(), page, raw, timeout=page_life._GIT_TIMEOUT_S,
                                            max_depth=page_life._MAX_JSON_DEPTH)
    return edition


def version(page, read, get, head):
    edition = edition_at(page, read, get, head)
    return Step(page, "version", 0, edition["selected"]["version"])


def language_current(page, path, read, get, target_sha):
    """Compare the exact learner text with the page at the dictionary receipt's commit."""
    kind, slug = page.split("/")
    story = SWITCH[kind].format(slug)
    root = product_root()
    if not at_checkout(target_sha):
        sha = get(f"commits?sha={target_sha}&path={path}&per_page=1")[0]["sha"]
        previous = contents(get, sha).raw(story)
        return bool(previous and page_state.same_words(previous, read.raw(story), max_depth=page_life._MAX_JSON_DEPTH))
    ok, commits, _ = page_life.collect_git_file_index(root, [path])
    if not ok or path not in commits:
        raise OSError
    return page_state.unchanged_words(root, story, commits[path]["sha"], read.raw(story),
                                      timeout=page_life._GIT_TIMEOUT_S, max_depth=page_life._MAX_JSON_DEPTH)


def _proof_paths(kind, slug, spec, read):
    if "{unit}" in spec.get("path", ""):
        unit = page_state.parse_units(read.raw("plans/a1-course/lessons.tsv")).get(slug)
        if not unit:
            raise page_state.Invalid("missing lesson unit")
        spec, _ = page_life._unit_paths(spec, [], unit)
    paths = [page_life._expand_template(t, kind=kind, slug=slug)
             for t in (spec.get("path"), *spec.get("paths", [])) if t]
    if not all(paths):
        raise page_state.Invalid("invalid proof path")
    return paths


def local_steps(page, read, required, get, target_sha):
    """Check workflow evidence not covered by the run, comment and review readers."""
    kind, slug = page.split("/")
    for sid, original in required.items():
        spec = original
        proof_kind = spec.get("kind")
        if sid in {"teacher_read", "teacher_repairs", "teacher_reread", "sound", "owner_read",
                   "ukrainian_check", "final_read", "source_check", "review_of_record"}:
            continue
        try:
            paths = _proof_paths(kind, slug, spec, read)
            if not paths:
                raise page_state.Invalid("missing or invalid proof path")
            if proof_kind == "file":
                if not any((read.raw(p) or b"").strip() for p in paths):
                    raise page_state.Invalid("missing or empty proof file")
            elif proof_kind == "json_field":
                exists, value = page_life._get_nested_field(read(paths[0]), spec["field"])
                if not exists or type(value) is not type(spec["equals"]) or value != spec["equals"]:
                    raise page_state.Invalid("publication field differs")
            elif proof_kind in ("language_check", "a1_receipt"):
                data = read(paths[0])
                page_state.record(proof_kind, data, page, spec)
                if proof_kind == "a1_receipt":
                    section = data.get("ukrainian")
                    if (not isinstance(section, dict) or not page_state.DIGEST.fullmatch(str(section.get("sha256")))
                            or section.get("russianisms")):
                        raise page_state.Invalid("missing or unresolved language checks")
                else:
                    if not language_current(page, paths[0], read, get, target_sha):
                        raise page_state.Invalid("text changed after dictionary check")
                    accepted = page_state.accepted_words(read("site/src/data/language-checks/accepted.json"))
                    for word, fact in data.get("not in VESUM", {}).items():
                        if not page_life._word_accepted(word, fact, accepted):
                            raise page_state.Invalid("unresolved language finding")
            else:
                raise page_state.Invalid("unsupported required proof")
        except page_state.Invalid as exc:
            yield Step(page, sid, 1, str(exc))
        except UNKNOWN:
            yield Step(page, sid, 2, "cannot read evidence")
        else:
            yield Step(page, sid, 0, "workflow evidence")


def approval_matches_base(page, owner, base, path, sound_path):
    previous = base(path)
    if not isinstance(previous, dict) or not page.startswith("a1/lesson-"):
        return False
    if any(previous.get(k) != owner.get(k) for k in ("source", "recorded_at", "fingerprint", "sound_sha256")):
        return False
    approved = page_life._normalize_digest(owner.get("sound_sha256"))
    return bool(approved and page_life._sound_digest((base(sound_path) or {}).get("sound")) == approved)


def _workflow_path(kind):
    alias = {"bio": "life", "hist": "history"}.get(kind, kind)
    return f"{page_life.WORKFLOW_DIR_REL}/{alias}.json"


def public_without_plan(page, read, base):
    """An old B1 or B2 page: its kind never had a workflow file, and readers already have the page."""
    kind = page.split("/")[0]
    if kind not in {"b1", "b2"} or any(reader.raw(_workflow_path(kind)) is not None for reader in (read, base)):
        return False
    _, raw = doc_source(page, base)
    return raw is not None and mdx_published(raw.decode("utf-8"))


def prove(page, read, get, pr=None, target_sha=None, public=None, review_data=None, files=None, *, _try_repair=True):
    step = "teacher_read"
    try:
        kind, slug = page.split("/")
        workflow_path = _workflow_path(kind)
        workflow = read(workflow_path)
        base = public if public is not None else public_reader(get)
        paths = {"link_repair": LINK_REPAIRS.format(kind=kind, slug=slug), "text_repair": TEXT_REPAIRS.format(kind=kind, slug=slug)}
        repairs = [name for name, path in paths.items()
                   if _try_repair and read.raw(path) is not None and read.raw(path) != base.raw(path)]
        if repairs:
            step = repairs[-1]
            try:
                if len(repairs) > 1:
                    raise page_state.Invalid("link repairs and text repairs of one page cannot go public together, publish one first")
                if step == "link_repair":
                    yield from link_only_repair(page, read, base, get, target_sha)
                else:
                    yield from text_only_repair(page, read, base, get, target_sha, pr, review_data, files)
                return
            except page_state.Invalid as exc:
                full = list(prove(page, read, get, pr=pr, target_sha=target_sha, public=base,
                                  review_data=review_data, files=files, _try_repair=False))
                yield from (full if full and all(r.code == 0 for r in full) else [Step(page, step, 1, str(exc))])
                return
        if read.raw(workflow_path) is None and kind not in NEW_WORKFLOWS and read.raw(RECORD.format(kind=kind, slug=slug)) is None:
            step = "before_check"
            if form_only_repair(page, workflow_path, read, base):
                yield Step(page, step, 0, "exercise form only")
                return
            step = "teacher_read"
        if not workflow and kind not in {"bio", "hist", "a2"} and not public_without_plan(page, read, base):
            yield Step(page, "workflow", 1, "no plan")
            return
        steps = {s["id"]: s for s in (workflow or {}).get("steps", []) if s["required_for_publish"]}
        required = {sid: s["proof"] for sid, s in steps.items()}
        if kind in SWITCH:
            required.setdefault("final_read", {})
            required.setdefault("source_check", {})
        if kind == "a1" and slug == "index":
            required = {}
        elif kind == "a1" and {"teacher_read", "teacher_repairs", "teacher_reread", "sound",
                               "ukrainian_check", "final_read"} - required.keys():
            yield Step(page, "workflow", 1, "incomplete plan")
            return

        try:
            fetch_ahead(read, sorted({name for spec in required.values() for name in _proof_paths(kind, slug, spec, read)}))
        except github_client.GitHubRateLimited:
            raise
        except UNKNOWN:
            pass  # A proof without a valid path. Its own step refuses it.

        def path(sid, default):
            return page_life._expand_template(required.get(sid, {}).get("path", default), kind=kind, slug=slug)

        rec = read(path(step, RECORD))
        fp = rec.get("fingerprint") if isinstance(rec, dict) else None
        if not rec or rec.get("page") != page or not isinstance(fp, str) or not FINGERPRINT.fullmatch(fp):
            yield Step(page, step, 1, "page record or fingerprint")
            return
        page_state.record("teacher_read", rec, page, required.get("teacher_read", {}))
        published = None
        if kind in SWITCH:
            published = ((read(SWITCH[kind].format(slug)) or {}).get("whats_new") or {}).get("published")
            # The site refuses an announcement older than the steps that a page owes, so the day can be trusted.
            if page_life.predates_requirement(published, steps.get("teacher_reread", {}).get("required_since")):
                del required["teacher_reread"]
        times = {key: page_state.timestamp(value) for key, value in rec.get("step_timestamps", {}).items()}
        if "recorded_at" in rec:
            times.setdefault("teacher_read", page_state.timestamp(rec["recorded_at"]))
        change = page_state.reading_change(rec, max_depth=page_life._MAX_JSON_DEPTH)
        a1 = kind == "a1" and slug != "index"
        runs = Runs(batch_state_dir(), page, files)
        single_end = yield from readings(page, rec, runs, required)
        if single_end:
            times.setdefault("teacher_read", single_end)
        # Linking a review of this very head would change the head. Only an unclaimed final
        # reading can use the independent Ukrainian review of record. Never ignore a bad link.
        final_on_head = (kind in NEW_WORKFLOWS and "final_read" in required
                         and "final_read" not in rec.get("verdicts", {}) and "final_read" not in times)
        for step in ("ukrainian_check", "final_read"):
            if step == "final_read" and final_on_head:
                continue
            if step in required or step in rec.get("verdicts", {}):
                yield review(page, step, rec, runs, get)
        sound_path = path("sound", "plans/a1-course/lessons/{slug}/receipt.json")
        if "sound" in required or "sound_check_run" in rec:
            step = "sound"
            receipt = read(sound_path)
            yield sound_check(page, rec, runs, receipt, required.get("sound", {}), read)
            if a1:
                times["sound"] = page_state.timestamp(receipt["sound_check_run"]["recorded_at"])
        if "source_check" in required:
            step = "source_check"
            spec = required[step]
            needed = page_life.required_source_checkers(published, spec)
            sources = read(path(step, SOURCES))

            was_public = (base(SWITCH[kind].format(slug)) or {}).get("published") is True
            public_sources = (base(path(step, SOURCES)) or {}) if was_public else None
            yield from source_check(page, sources, rec.get("step_timestamps", {}).get(step), runs, needed, public_sources)
        step = "final_read" if final_on_head else "ukrainian_review"
        reviews = head_review(page, runs, get, path("teacher_read", RECORD), pr, target_sha, review_data,
                              record=rec if kind in NEW_WORKFLOWS else None, final_on_head=final_on_head,
                              read=read, base=base)
        head_time = max((row.approved_at for row in reviews if row.approved_at), default=None)
        if head_time:
            times["final_read"] = page_state.timestamp(head_time)
        # A single run must finish before the final approval, even when the workflow omits that dependency.
        if single_end and "final_read" in times and times["final_read"] <= max(single_end, times["teacher_read"]):
            yield Step(page, "final_read", 1, "does not follow teacher_read")
        for sid, spec in steps.items():
            if sid not in required or sid not in times or sid == "owner_read":
                continue
            deps = page_state.predecessors(sid, spec.get("needs", []), change, steps, a1=a1)
            if single_end:
                same_read = sid in {"teacher_repairs", "teacher_reread"} and times[sid] == times["teacher_read"]
                if sid == "final_read" or same_read:
                    deps.discard("teacher_read")
                # A1 can record all three steps at the time of the same clean reading.
                if sid == "teacher_reread" and "teacher_repairs" in times and not (
                    a1 and same_read and times["teacher_repairs"] == times["teacher_read"]
                ):
                    deps.add("teacher_repairs")
            for dep in deps:
                if (dep in times and (times[sid] < times[dep] or (
                        times[sid] == times[dep] and not {sid, dep} <= WRITING_STEPS))
                        and not page_state.repeated_after_repair(list(steps.values()), sid, dep, times)):
                    yield Step(page, sid, 1, f"does not follow {dep}")
        if final_on_head:
            for row in reviews:
                if row.code or row.approved_at:
                    yield Step(page, "final_read", row.code, row.reason)
        if "owner_read" in required:
            step = "owner_read"
            question = rec.get("owner_question") is True or any(
                isinstance(q, str) and q.strip() for q in rec.get("about_plan", []))
            if page_state.needs_owner(steps[step], slug, question):
                owner_path = path(step, "plans/teacher-reads/owner-reads/{kind}/{slug}.json")
                yield owner_read(page, read(owner_path), get, rec, required[step], base, owner_path, sound_path,
                                 head_time=head_time)
        if page_state.VERSIONED.fullmatch(page):
            yield from local_steps(page, read, required, get, target_sha)
        for row in reviews:
            if "review_of_record" in required:
                row.step = "review_of_record"
            yield row
        if page_state.VERSIONED.fullmatch(page):
            step = "version"
            yield version(page, read, get, target_sha)
    except page_state.Invalid as exc:
        yield Step(page, step, 1, str(exc))
    except github_client.GitHubRateLimited:
        raise
    except UNKNOWN:
        yield Step(page, step, 2, "cannot read evidence")


def edition_path(path):
    return path.startswith(("site/page-versions/", "site/src/data/a1/lessons/", "site/public/audio/a1/",
                            "site/src/data/bio/entries/", "site/src/data/history/lessons/"))


def deleted_pages(files, get, head):
    """Retire a removed source only when the target has neither an edition nor another page at that address."""
    removed = {f["filename"] if f["status"] == "removed" else f.get("previous_filename") for f in files}
    deleted = set()
    read = contents(get, head)
    for page in changed_paths(path for path in removed if path and edition_path(path)):
        if not page_state.VERSIONED.fullmatch(page):
            continue
        kind, slug = page.split("/")
        source = SWITCH.get(kind, "site/src/data/a1/lessons/{}/lesson.ts").format(slug)
        if source in removed and all(read.raw(p) is None for p in (
            source, f"site/page-versions/{page}/index.json", f"site/src/content/docs/{page}.md", f"site/src/content/docs/{page}.mdx",
        )):
            deleted.add(page)
    return deleted


def changed(files, metadata=None):
    return changed_paths((
        path for f in files for path in (f["filename"], f.get("previous_filename"))
        if path and ((metadata is not None and edition_path(path)) or (path == f["filename"] and f["status"] != "removed"))
    ), metadata)


def recorded(files):
    """Pages whose record of readings or repairs changes, also when their text does not. Readers see no record."""
    found = (re.fullmatch(
        r"(?:plans/(?:teacher-reads(?:/owner-reads)?|link-repairs|text-repairs)|site/src/data/source-checks)/([^/]+/[^/]+)\.json",
        f["filename"],
    ) for f in files)
    return {match[1] for match in found if match and page_life.parse_page_ref(match[1])}


def pr_paths(files, *, include_notes=False):
    """Group the PR's changes by page, including evidence-only edits that deploy ignores."""
    pages = {}
    # CI diffs without rename detection. Removing a recording or a record also changes its page.
    for path in integration_sweep.pr_file_paths(files):
        refs = [*changed_paths([path], set()), *recorded([{"filename": path}])]
        if match := re.fullmatch(r"plans/a1-course/lessons/(lesson-\d+)/receipt\.json", path):
            refs.append(f"a1/{match[1]}")
        # CI checks open conditions on editorial notes and post-publication records.
        # These alone do not change the text or the evidence used by publication.
        if not refs and not include_notes:
            continue
        for pattern, replacement in (
            (r"plans/a1-course/lessons/(lesson-\d+)/edit-notes\.md", r"a1/\1"),
            (r"plans/bio-drafts/([^/]+)/(?:changes|additions)\.md", r"bio/\1"),
            (r"plans/history-drafts/([^/]+)/(?:changes|additions)\.md", r"hist/\1"),
            (r"(?:plans/teacher-reads/live-checks|site/src/data/language-checks)/((?:bio|hist|a1)/[^/]+)\.json", r"\1"),
        ):
            if match := re.fullmatch(pattern, path):
                refs.append(match.expand(replacement))
        for page in refs:
            if not page_life.parse_page_ref(page):
                raise ValueError
            pages.setdefault(page, []).append(path)
    return pages


def pr_targets(files, get, head):
    """Use the same edition exceptions in the PR command and at enqueue."""
    paths = pr_paths(files)
    retired = deleted_pages(files, get, head)
    targets = paths.keys() - retired
    metadata = {page for page in targets if all(path.startswith("site/page-versions/") for path in paths[page])}
    return targets, metadata, retired


def _pull(get, number, head=None):
    """The head of a pull request and all files that it changes, or an error when either moves or is cut short."""
    pull = get(f"pulls/{number}")
    head, files = head or pull["head"]["sha"], []
    for n in range(1, (pull["changed_files"] + 99) // 100 + 1):
        files.extend(get(f"pulls/{number}/files?per_page=100&page={n}"))
    if len(files) != pull["changed_files"] or head != get(f"pulls/{number}")["head"]["sha"]:
        raise ValueError
    return head, files


def changed_paths(paths, metadata=None):
    pages, indexes = set(), set()
    for path in paths:
        for pattern, replacement in (
            (r"site/page-versions/([^/]+/[^/]+)/index\.json", r"\1"),
            (r"site/src/data/a1/lessons/([^/]+)/.+", r"a1/\1"),
            (r"site/src/pages/a1/index\.astro", "a1/index"),
            (r"site/public/audio/a1/(lesson-\d+)/.+", r"a1/\1"),
            (r"site/src/data/bio/entries/([^/]+)/.+", r"bio/\1"),
            (r"site/src/data/history/lessons/([^/]+)/.+", r"hist/\1"),
            (r"site/src/content/docs/([^/]+/[^/]+)\.mdx?", r"\1"),
        ):
            if match := re.fullmatch(pattern, path):
                page = match.expand(replacement)
                if not page_life.parse_page_ref(page):
                    raise ValueError
                (indexes if path.startswith("site/page-versions/") else pages).add(page)
    if metadata is not None:
        metadata.update(indexes - pages)
        pages.update(indexes)
    return sorted(pages)


def github(reader, cwd, env):
    from lu_machinery.publish.github import is_not_found_result

    def get(endpoint):
        result = reader(["gh", "api", "--method", "GET", f"repos/{SITE}/{endpoint}"],
                        cwd=cwd, env=env, text=True, capture_output=True, check=False, timeout=page_life._GIT_TIMEOUT_S)
        if result.returncode:
            if is_not_found_result(result):
                return None
            raise OSError
        value = json_depth.loads(result.stdout, max_depth=page_life._MAX_JSON_DEPTH)
        if value is None:  # Only an actual 404 establishes absence (including for hidden pages).
            raise ValueError
        return value

    return get


def hidden(page, read, *, strict=False):
    """Only a readable false hides a page. Anything else counts as public."""
    kind, slug = page.split("/")
    try:
        # A course page at the same address stays readable, whatever the switch says.
        return kind in SWITCH and (read(SWITCH[kind].format(slug)) or {}).get("published") is False and all(
            read.raw(f"site/src/content/docs/{page}{suffix}") is None for suffix in (".md", ".mdx"))
    except UNKNOWN:
        if strict:
            raise
        return False


class Reader:
    """Read JSON or raw bytes from one commit or checkout, each path once. A failed read stays failed for the whole check."""

    def __init__(self, raw, commit=None):
        self.commit = commit
        self._raw = raw
        self._cache = {}

    def raw(self, path):
        if path not in self._cache:
            try:
                self._cache.setdefault(path, self._raw(path))
            except UNKNOWN as exc:
                self._cache[path] = exc  # Also over another thread's success.
        if isinstance(found := self._cache[path], Exception):
            raise found
        return found

    def __call__(self, path):
        data = self.raw(path)
        return None if data is None else page_state.decode(data, max_depth=page_life._MAX_JSON_DEPTH)


def contents(get, commit):
    if not SHA.fullmatch(commit):
        raise ValueError

    def fetch(path):
        data = get(f"contents/{path}?ref={commit}")
        if data is None:
            return None
        if isinstance(data, dict) and data.get("encoding") == "none" and SHA.fullmatch(data.get("sha", "")):
            data = get(f"git/blobs/{data['sha']}")
        if not isinstance(data, dict) or data.get("encoding") not in (None, "base64"):
            raise ValueError
        raw = base64.b64decode(data["content"].replace("\n", ""), validate=True)
        if data.get("size", len(raw)) != len(raw):
            raise OSError("incomplete page input")
        return raw

    return Reader(fetch, commit)


def public_reader(get):
    """The deployed commit, looked up at the first read and then kept for every page that shares this reader."""
    reader, lock = None, threading.Lock()

    def fetch(path):
        nonlocal reader
        with lock:
            if reader is None:
                reader = contents(get, deployment(get))
                public.commit = reader.commit
        return reader.raw(path)

    public = Reader(fetch)
    return public


def _story_paths(kind, slug, read):
    """The same page-specific and shared proof paths as the site's page_versions._proofs."""
    plan = _workflow_path(kind)
    files = set()
    shared = {plan, "site/src/trail-post/shell/TrailPostShell.astro", "site/src/trail-post/shell/StoryReader.astro"}
    if kind == "bio":
        shared.update(f"site/src/data/bio/{name}.json" for name in ("series", "people", "timeline"))
    else:
        shared.add("site/src/data/history/eras.json")
    workflow = read(plan)
    if not isinstance(workflow, dict) or not isinstance(workflow.get("steps"), list) or not workflow["steps"]:
        raise page_state.Invalid("invalid archived workflow")
    for step in workflow["steps"]:
        if not isinstance(step, dict) or not isinstance(step.get("id"), str):
            raise page_state.Invalid("invalid archived step")
        if step["id"] == "version":
            continue
        spec = step.get("proof")
        if not isinstance(spec, dict) or not isinstance(spec.get("paths", []), list):
            raise page_state.Invalid("invalid archive proof")
        for template in (spec.get("path"), *spec.get("paths", [])):
            if template is not None:
                name = page_life._expand_template(template, kind=kind, slug=slug)
                if not name:
                    raise page_state.Invalid("invalid archive path")
                (files if "{slug}" in template else shared).add(name)
    return files, shared


def restored_version(page, read, base, get, head):
    """Only a former edition in the deployed index can stand in for fresh readings."""
    kind, slug = page.split("/")
    story = SWITCH[kind].format(slug)
    folder = f"site/page-versions/{page}"
    index = f"{folder}/index.json"
    previous = base(index)
    if base.raw(index) is None:
        return None
    if (not isinstance(previous, dict) or not isinstance(previous.get("kept"), list)
            or not all(isinstance(item, dict) for item in previous["kept"])):
        raise page_state.Invalid("invalid deployed version index")
    if not previous["kept"]:
        return None
    candidate = read(index)
    if not isinstance(candidate, dict) or not isinstance(candidate.get("selected"), dict):
        raise page_state.Invalid("invalid selected edition")
    selected = candidate["selected"]
    if not any(row.get("sha256") == selected.get("sha256") for row in previous["kept"]):
        return None
    prior = edition_at(page, base, get, base.commit)
    former = next((row for row in prior["kept"] if row["state"] == "former" and
                   {k: v for k, v in row.items() if k not in ("state", "bundle_sha256")} == selected), None)
    if not former:
        return None
    if (not all(isinstance(data, dict) and data.get("published") is True for data in (base(story), read(story)))
            or any(read.raw(f"site/src/content/docs/{page}{ext}") is not None for ext in (".md", ".mdx"))):
        raise page_state.Invalid("not a public story restoration")

    row = version(page, read, get, head)
    bundle = former.get("bundle_sha256")
    path = f"{folder}/{selected['sha256']}/{bundle or 'manifest'}.json"
    raw = base.raw(path)
    if not raw or read.raw(path) != raw or (bundle and digest(raw) != bundle):
        raise page_state.Invalid("missing or changed public archive")
    meta = base(path)
    if (not isinstance(meta, dict) or set(meta) != {"schema", "page", "sha256", "files", "shared", "baseline"}
            or not isinstance(meta["files"], dict) or not isinstance(meta["shared"], dict)
            or not isinstance(meta["baseline"], str | None)
            or meta["schema"] != "page-bundle.v1" or meta["page"] != page or meta["sha256"] != selected["sha256"]):
        raise page_state.Invalid("wrong public archive")

    # Include absent proof paths too. A new receipt alongside old text is not an exact switch.
    plan = _workflow_path(kind)
    plan_raw = read.raw(plan)
    if not plan_raw or meta["shared"].get(plan) != digest(plan_raw):
        raise page_state.Invalid("workflow changed since publication")
    files, shared = _story_paths(kind, slug, read)
    files.update(commit_inputs(page, head, get))
    for group, names in (("files", files), ("shared", shared)):
        if {p: digest(data) for p in names if (data := read.raw(p)) is not None} != meta[group]:
            raise page_state.Invalid("restored files differ from public archive")
    if f"plans/teacher-reads/{page}.json" not in meta["files"] and (
            row.reason != "0.9" or not FINGERPRINT.fullmatch(meta["baseline"] or "")):
        raise page_state.Invalid("no public baseline")
    for key in set(meta["files"].values()):
        blob = f"site/page-versions/blobs/{key}"
        data = base.raw(blob)
        if data is None or digest(data) != key or read.raw(blob) != data:
            raise page_state.Invalid("missing or changed archived file")
    return row


def side_by_side(work, items, at_once):
    """Yield ``work(item)`` in the order of the items. The context carries the caller's GitHub budget into the threads."""
    items = list(items)
    if len(items) == 1:
        yield work(items[0])
    elif items:
        with ThreadPoolExecutor(min(len(items), at_once)) as pool:
            for done in [pool.submit(copy_context().run, work, item) for item in items]:
                yield done.result()


def fetch_ahead(read, paths):
    """Fetch files together. A rate limit stops the check; any other failure waits in the reader for the step that needs the file."""
    def fetch(path):
        try:
            read.raw(path)
        except github_client.GitHubRateLimited:
            raise
        except UNKNOWN:
            pass

    deque(side_by_side(fetch, paths, FILES_AT_ONCE), maxlen=0)


def judged(get, head, pages, pr=None, public=None, metadata=(), *, read=None, review_data=None, files=None):
    """Yield all steps of one page after the other. Nearly all the time goes into single reads from GitHub, so pages do not wait in line."""
    read = read or contents(get, head)
    base = public or public_reader(get)
    files = files or TaskFiles()
    yield from side_by_side(lambda page: list(_judge(page, read, base, get, head, pr, metadata, review_data, files)), pages, PAGES_AT_ONCE)


def target(*args, **kwargs):
    for rows in judged(*args, **kwargs):
        yield from rows


def _judge(page, read, base, get, head, pr, metadata, review_data, files):
    if hidden(page, read, strict=pr is not None):
        yield Step(page, HIDDEN, 0, "")
        return
    if page in metadata and page_state.VERSIONED.fullmatch(page):
        try:
            row = version(page, read, get, head)
        except page_state.Invalid as exc:
            yield Step(page, "version", 1, str(exc))
            return
        if row.reason == "0.9":
            yield row
            return
    if page.split("/")[0] in SWITCH:
        try:
            restored = None
            if read.raw(f"site/page-versions/{page}/index.json") is not None:
                restored = restored_version(page, read, base, get, head)
        except page_state.Invalid as exc:
            yield Step(page, "version", 1, str(exc))
            return
        except github_client.GitHubRateLimited:
            raise
        except UNKNOWN:
            yield Step(page, "version", 2, "cannot read edition history")
            return
        if restored:
            yield restored  # Like index-only edits, a switch cannot mint publication proof.
            return
    yield from prove(page, read, get, pr, head, base, review_data, files)


def _comparison_files(get, base, head, *, local_available=True):
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError
    diff = get(f"compare/{base}...{head}?per_page=1")
    if diff["status"] not in ("ahead", "identical") or not isinstance(diff["files"], list):
        raise ValueError
    # GitHub truncates the file list at 300.
    if len(diff["files"]) < 300:
        return diff["files"]
    if not local_available:
        raise ValueError("truncated comparison without local history")
    return local_files(base, head)


def comparison(get, base, head, metadata=None):
    files = _comparison_files(get, base, head)
    if metadata is None:
        metadata = set()
    return sorted(set(changed(files, metadata)) - deleted_pages(files, get, head))


def local_files(base, head):
    changes = subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-status", "-z", base, *([head] if head else []), "--"],
        cwd=product_root(), env=sanitized_git_env(), timeout=page_life._GIT_TIMEOUT_S, stderr=subprocess.DEVNULL,
    ).decode().rstrip("\0")
    fields = iter(changes.split("\0") if changes else ())
    return [dict(filename=path, status="removed" if status == "D" else "modified")
            for status, path in zip(fields, fields, strict=True)]


def local_changes(base, head):
    return [f["filename"] for f in local_files(base, head) if f["status"] != "removed" or edition_path(f["filename"])]


def deployment(get):
    for dep in get("deployments?environment=github-pages&per_page=100"):
        statuses = get(f"deployments/{int(dep['id'])}/statuses?per_page=100")
        if any(s["state"] == "success" for s in statuses):
            return dep["sha"]
    raise ValueError


def _proof_inputs(page, read):
    """Resolve the required files from the same workflow as prove, including alternative source paths."""
    kind, slug = page.split("/")
    workflow = read(_workflow_path(kind))
    required = {step["id"]: step["proof"] for step in workflow["steps"] if step["required_for_publish"]}
    required["teacher_read"] = {"path": RECORD, **required.get("teacher_read", {})}
    if kind in SWITCH:
        required["source_check"] = {"path": SOURCES, **required.get("source_check", {})}
    return {path for spec in required.values() for path in _proof_paths(kind, slug, spec, read)}


def _changed_inputs(get, previous, head):
    try:
        return {f["filename"] for f in local_files(previous, head)}
    except subprocess.CalledProcessError:
        files = _comparison_files(get, previous, head, local_available=False)
        return set(integration_sweep.pr_file_paths(files))


def _receipt_heads(head, pages, kinds, deadline):
    """Start complete stories before spending the renewal budget on incomplete proofs and late corrections."""
    state = batch_state_dir()
    deferred = []
    for kind in sorted(kinds, key=lambda kind: (kind not in SWITCH, kind)):
        for path in (state / page_history.DIR_NAME / kind).glob("*.json"):
            if deadline is not None and monotonic() >= deadline:
                return
            page = f"{kind}/{path.stem}"
            if page in pages or not page_state.VERSIONED.fullmatch(page):
                continue
            try:
                saved = page_history.read(state, page).get("publication")
            except UNKNOWN:
                print(f"{page}  history  unknown  cannot read earlier receipt", file=sys.stderr)
                continue
            previous = saved.get("head") if isinstance(saved, dict) else None
            if not isinstance(previous, str) or not SHA.fullmatch(previous) or previous == head:
                continue
            steps = saved.get("steps")
            if (kind in SWITCH and saved.get("verdict") == "proved" and isinstance(steps, dict)
                    and {"teacher_read", "source_check", "final_read", "version"} <= steps.keys()):
                yield page, saved
            else:
                deferred.append((page, saved))
    yield from deferred


def _older_receipts(head, pages, kinds, compare, *, deadline=None):
    """Compare each receipt head once, even if its changes have already been deployed."""
    differences = {}
    for page, saved in _receipt_heads(head, pages, kinds, deadline):
        previous = saved["head"]
        if previous not in differences:
            try:
                differences[previous] = compare(previous)
            except github_client.GitHubRateLimited:
                raise
            except UNKNOWN:
                differences[previous] = None  # Do not retry an unreadable comparison for each page.
                print(f"{page}  history  unknown  cannot compare earlier receipt", file=sys.stderr)
        if changed_files := differences[previous]:
            yield page, saved, changed_files


def _needs_recheck(page, read, changed_files, *, corrections=False):
    """Late corrections are separate from shared changes. Neither can stand in for proving changed text."""
    kind, slug = page.split("/")
    changed = False
    if kind in SWITCH:
        # The story itself is also the workflow's publish proof, never a proof-only correction.
        folder = page_state.directories(page)[0] + "/"
        changed = any(path.startswith(folder) for path in changed_files)
        if changed and (not corrections or LINK_REPAIRS.format(kind=kind, slug=slug) not in changed_files):
            return False
    if corrections and not changed and not _proof_inputs(page, read).isdisjoint(changed_files):
        return True
    if kind not in SWITCH:
        return False
    _, shared = _story_paths(kind, slug, read)
    if not changed and shared.isdisjoint(changed_files):
        return False
    index = read(f"site/page-versions/{page}/index.json")
    if not index or index["selected"]["version"] != "0.9":
        return False
    story = read(SWITCH[kind].format(slug))
    return story["published"] is True and read.raw(RECORD.format(kind=kind, slug=slug)) is not None


def renewal_pages():
    """Name unchanged stories due for proof on main. Never judge a page or write history."""
    from lu_machinery.publish.github import merge_readiness_runner

    get = github(merge_readiness_runner(), Path.cwd(), os.environ.copy())
    head = get("commits/main")["sha"]
    read = contents(get, head)
    metadata = set()
    pages = set(comparison(get, deployment(get), head, metadata)) - metadata
    names = []
    for page, _, changed_files in _older_receipts(head, pages, SWITCH, lambda sha: _changed_inputs(get, sha, head)):
        try:
            if _needs_recheck(page, read, changed_files):
                names.append(page)
        except UNKNOWN:
            print(f"{page}  version  unknown  cannot read renewal inputs", file=sys.stderr)
    return sorted(names)


def _with_link_steps(result, saved):
    """Only a successful link-only proof can inherit steps from a proved publication."""
    if (result["verdict"] == "proved" and "link_repair" in result["steps"] and "teacher_read" not in result["steps"]
            and isinstance(saved, dict) and saved.get("verdict") == "proved" and isinstance(saved.get("steps"), dict)):
        return page_history.publication_result(result["head"], {**saved["steps"], **result["steps"]}.items())
    return result


def _renew_link(page, saved, base, read, get, head, files):
    """A proved link change postdates the original review. Bind that exception to exactly the repaired edition."""
    kind, slug = page.split("/")
    story = SWITCH[kind].format(slug)
    link = LINK_REPAIRS.format(kind=kind, slug=slug)
    text = TEXT_REPAIRS.format(kind=kind, slug=slug)
    plan = _workflow_path(kind)
    teacher = RECORD.format(kind=kind, slug=slug)
    source = SOURCES.format(kind=kind, slug=slug)
    steps = saved["steps"]
    if (saved != page_history.publication_result(base.commit, steps.items()) or saved["verdict"] != "proved"
            or not {"teacher_read", "source_check", "final_read"} <= steps.keys()):
        raise page_state.Invalid("missing prior proof")
    untouched = {plan, text, teacher, source, *_proof_inputs(page, read)} - {story}
    if any(read.raw(path) != base.raw(path) for path in untouched):
        raise page_state.Invalid("proof changed alongside link repair")
    rec, story_data = read(teacher), read(story)
    if story_data["published"] is not True or rec["page"] != page:
        raise page_state.Invalid("missing public reading")
    required = {s["id"]: s for s in read(plan)["steps"] if s["required_for_publish"]}
    published = (story_data.get("whats_new") or {}).get("published")
    if page_life.predates_requirement(published, required.get("teacher_reread", {}).get("required_since")):
        del required["teacher_reread"]
    page_state.record("teacher_read", rec, page, required["teacher_read"]["proof"])
    runs = Runs(batch_state_dir(), page, files)
    if failed := next((row for row in readings(page, rec, runs, required) if row.code), None):
        return failed
    needed = page_life.required_source_checkers(published, required.get("source_check", {}).get("proof", {}))
    claim = rec.get("step_timestamps", {}).get("source_check")
    if failed := next((row for row in source_check(page, read(source), claim, runs, needed, base(source)) if row.code), None):
        return failed
    if read.raw(link) != base.raw(link):
        rows = link_only_repair(page, read, base, get, head)
    else:
        # The repair itself was already published. No new repair can be inferred from a shared edit.
        repairs = parse_link_repairs(page, read.raw(link), read.raw(text))
        edition = edition_at(page, read, get, head)
        if ("link_repair" not in steps or not repairs or edition != edition_at(page, base, get, base.commit)
                or repairs[-1]["after_sha256"] != edition["selected"]["sha256"]
                or repairs[-1]["date"] != edition["selected"]["date"]):
            raise page_state.Invalid("unproved repaired edition")
        rows = [Step(page, "link_repair", 0, "same repaired edition"), Step(page, "version", 0, edition["selected"]["version"])]
    if failed := next((row for row in rows if row.code), None):
        return failed
    if not any(row.step == "version" and row.reason == "0.9" for row in rows):
        raise page_state.Invalid("expected a repaired 0.9 story")
    result = page_history.publication_result(head, ((row.step, row.outcome) for row in rows))
    return _with_link_steps(result, saved)


def _renewal_reader(get, commit, deadline=None):
    """Use immutable local Git objects when available; fall back to the GitHub contents API if ``.git`` or the commit is absent."""
    root = product_root()
    if not SHA.fullmatch(commit):
        raise ValueError
    if not (root / ".git").exists():
        return contents(get, commit)

    def git(*args):
        left = _remaining(page_life._GIT_TIMEOUT_S) if deadline is None else deadline - monotonic()
        if left <= 0:
            raise TimeoutError
        return subprocess.check_output(
            ["git", "--no-replace-objects", "--literal-pathspecs", *args], cwd=root,
            env=sanitized_git_env(), timeout=min(left, page_life._GIT_TIMEOUT_S), stderr=subprocess.DEVNULL,
        )

    try:
        git("cat-file", "-e", f"{commit}^{{commit}}")
    except subprocess.CalledProcessError:
        return contents(get, commit)

    def fetch(path):
        entry = git("ls-tree", "-z", commit, "--", path)
        if not entry:
            return None
        info, name = entry.split(b"\t", 1)
        mode, kind, oid = info.split()
        if name != path.encode() + b"\0" or mode not in (b"100644", b"100755") or kind != b"blob":
            raise page_state.Invalid("not a regular proof file")
        return git("cat-file", "blob", oid.decode())

    return Reader(fetch, commit)


def _refresh_corrections(get, head, pages):
    """Stage full proofs for shared changes and late corrections. Only the publisher writes, after rechecking main."""
    deadline = monotonic() + RENEWAL_TIMEOUT_S

    def bounded_get(endpoint):
        if monotonic() >= deadline:
            raise TimeoutError
        return get(endpoint)

    @cache
    def at(commit):
        return _renewal_reader(bounded_get, commit, deadline)

    read, files = at(head), TaskFiles()

    def check(page, saved, comparison_job):
        step = "history"
        try:
            changed_files = comparison_job.result()
            if not changed_files or monotonic() >= deadline:
                return None
            step = "version"
            if not _needs_recheck(page, read, changed_files, corrections=True):
                return None
            # A deployed correction cannot prove itself. Compare to the last proved edition.
            base = at(saved["head"]) if saved.get("verdict") == "proved" else Reader(lambda _: None)
            step = "proof"
            kind, slug = page.split("/")
            if kind in SWITCH:
                new_link = LINK_REPAIRS.format(kind=kind, slug=slug) in changed_files
                same_repair = "link_repair" in saved.get("steps", {}) and _proof_inputs(page, read).isdisjoint(changed_files)
                if new_link or same_repair:
                    return _renew_link(page, saved, base, read, bounded_get, head, files)
            rows = list(target(bounded_get, head, [page], public=base, read=read, files=files))
            if any(row.step == HIDDEN or (row.step == "version" and row.reason.startswith("draft of ")) for row in rows):
                return None
            if failed := next((row for row in rows if row.code), None):
                return failed
            result = page_history.publication_result(head, ((row.step, row.outcome) for row in rows))
            if result["verdict"] == "proved" and {"teacher_read", "version"} <= result["steps"].keys():
                return result
            return Step(page, "proof", 1, "incomplete publication proof")
        except UNKNOWN:
            return Step(page, step, 2, "cannot read renewal inputs")

    pool = ThreadPoolExecutor(PAGES_AT_ONCE)

    def compare(previous):
        # Queue the comparison before any page that waits for it, even with one worker.
        return pool.submit(copy_context().run, _changed_inputs, bounded_get, previous, head)

    def timed_check(*args):
        with _RENEWAL_DEADLINE.set(deadline):
            result = check(*args)
            return result if monotonic() < deadline else None

    pending = {}
    try:
        for page, saved, job in _older_receipts(head, pages, NEW_WORKFLOWS, compare, deadline=deadline):
            if monotonic() >= deadline:
                break
            pending[pool.submit(copy_context().run, timed_check, page, saved, job)] = page
        done, unfinished = wait(pending, timeout=max(0, deadline - monotonic()))
        if unfinished or monotonic() >= deadline:
            print("Renewal time limit reached. Remaining pages wait for the next publication.", file=sys.stderr)
        results = {}
        for job in done:
            result = job.result()
            if isinstance(result, Step):
                print(result, file=sys.stderr)
            elif result is not None:
                results[pending[job]] = result
        return results
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def publication(reader, cwd, env) -> tuple[str | None, str | None]:
    """Return the exact checked commit or a refusal. Only the publisher writes history."""
    get = github(reader, cwd, env)
    refusals: list[str] = []
    try:
        head = get("commits/main")["sha"]
        base_sha = deployment(get)
        public = contents(get, base_sha)
        metadata: set[str] = set()
        pages = comparison(get, base_sha, head, metadata)
        for page, rows in zip(pages, judged(get, head, pages, public=public, metadata=metadata), strict=True):
            if not rows or (len(rows) == 1 and rows[0].step == "version" and not rows[0].code):
                continue  # metadata alone cannot create a publication receipt
            if rows[0].step == HIDDEN:
                print(rows[0], file=sys.stderr)
                continue
            tracked = page.split("/")[0] in NEW_WORKFLOWS
            result = page_history.publication_result(head, ((row.step, row.outcome) for row in rows))
            if result["verdict"] != "proved":
                failed = [row for row in rows if row.code]
                missing_answers = [row for row in failed if row.reason.startswith("answer ")]
                refusals.extend(str(row) for row in (missing_answers or failed[:1]))
                if tracked:
                    page_history.add(batch_state_dir(), page, {}, publication=result)
                continue
            if tracked and "link_repair" in result["steps"] and "teacher_read" not in result["steps"]:
                saved_pub = page_history.read(batch_state_dir(), page).get("publication")
                result = _with_link_steps(result, saved_pub)
            if any(row.step == "version" and row.reason.startswith("draft of ") for row in rows):
                refusals.append(f"{page}  version  unpromoted draft, keep the live edition")
            tasks = []
            for row in rows:
                if row.run:
                    task = page_history.task_row(row.run, match_kind="page_proof", private=row.reason == "private run")
                    task["publication_proof"] = {"step": row.step, "head": head}
                    if row.additional_text and not task.get("private"):
                        task["publication_proof"]["additional text"] = row.additional_text
                    tasks.append(task)
            if tasks or tracked:
                page_history.add(batch_state_dir(), page, {"tasks": tasks}, publication=result if tracked else None)
        renewals = {}
        if not refusals:
            try:
                renewals = _refresh_corrections(get, head, set(pages) - metadata)
            except UNKNOWN:
                print("Late publication evidence unavailable. Keeping earlier receipts.", file=sys.stderr)
        if head != get("commits/main")["sha"]:
            refusals.append("Page proof unknown because main moved")
        else:
            for page, result in renewals.items():
                try:
                    # A busy history lock must not add another wait for each optional proof.
                    page_history.add(batch_state_dir(), page, {}, publication=result, wait_s=0)
                except UNKNOWN:
                    print(f"{page}  history  unknown  cannot write renewed receipt", file=sys.stderr)
    except UNKNOWN:
        refusals.append("Page proof unknown because the publication difference or history is unreadable")
    if refusals:
        return None, "\n".join(refusals)
    return head, None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check page readings against finished runs and GitHub.\nUse before publication. This does not deploy.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -I -m lu_machinery.ops.page_proof --page a1/lesson-05
  .venv/bin/python -I -m lu_machinery.ops.page_proof --pr 14695
Outputs: step table only. No writes. --pr lists a life or history lesson with "published": false as
"hidden, not checked". --page always checks the record.
Exit codes: 0 proved or hidden, 1 missing, 2 unknown or invalid arguments.
Related: docs/runbooks/publish-lesson-site.md, #3701""")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--page", help="Page in the product checkout, e.g. a1/lesson-05")
    group.add_argument("--pr", type=int, help="Lesson site pull request number, e.g. 14695")
    args = parser.parse_args(argv)
    from lu_machinery.publish.github import merge_readiness_runner

    get = github(merge_readiness_runner(), Path.cwd(), os.environ.copy())
    try:
        if args.page is not None:
            if not page_life.parse_page_ref(args.page) or args.page != args.page.strip():
                parser.error("expected kind/slug")

            def local(path):
                if path == page_state.VOWEL_TABLE:
                    return page_life._checkout_vowel_table(product_root())
                try:
                    return store.read_regular_bytes(product_root() / path)
                except FileNotFoundError:
                    return None

            rows = list(prove(args.page, Reader(local), get))
        else:
            head, files = _pull(get, args.pr)
            pages, metadata, _ = pr_targets(files, get, head)
            rows = list(target(get, head, sorted(pages), (args.pr, head), metadata=metadata))
        for row in rows:
            print(row)
        return max((row.code for row in rows), default=0)
    except UNKNOWN:
        print("Page proof unknown, cannot read the pull request or evidence")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
