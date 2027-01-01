"""Outside-link-only repair gate on built public pages (#15042)."""

from __future__ import annotations

import base64
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api import page_history
from lu_machinery.ops import page_proof as proof
from lu_machinery.ops import page_state
from tests.ops.test_page_proof import LIFE, PERSON, READER, SOURCES, stamp
from tests.ops.test_page_proof import life as life
from tests.ops.test_page_proof import site as site

BASE = "1" * 40
HEAD = "2" * 40
OLD_LINK = "https://pmu.in.ua/museum_pedagogics/school_museums/%D1%81chysty_chetver/"
NEW_LIVE = "https://museum.example.org/kovrai"
NEW_ARCHIVE = (
    "https://web.archive.org/web/20240501120000/"
    "https://pmu.in.ua/museum_pedagogics/school_museums/%D1%81chysty_chetver/"
)
REASON = "Original domain was hijacked by gambling spam."


def _sha(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _b64(data: bytes | str) -> dict[str, Any]:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64", "size": len(raw)}


def _digest(page: str, files: dict[str, bytes]) -> str:
    hashes = {path: _sha(raw) for path, raw in sorted(files.items(), key=lambda pair: Path(pair[0]))}
    return _sha(json.dumps([page, hashes], separators=(",", ":")))


def _built_html(
    *,
    title: str = "Григорій Сковорода",
    description: str = "Життєпис філософа",
    href: str = OLD_LINK,
    link_text: str = "Коврай",
    prose: str = "У Ковраї Сковорода вчив Василя Томару.",
    inside_href: str = "#a1",
    img_src: str = "monument.webp",
    img_alt: str = "Пам’ятник Сковороді",
    audio_src: str | None = None,
    extra_main: str = "",
    unwrap_link: bool = False,
    wrap_extra_link: bool = False,
) -> str:
    link_html = link_text if unwrap_link else f'<a href="{href}">{link_text}</a>'
    body_text = f'<a href="https://extra.example.org/x">{prose}</a>' if wrap_extra_link else prose
    audio_html = f'<audio src="{audio_src}"></audio>' if audio_src else ""
    return (
        "<!doctype html><html><head>"
        f"<title>{title}</title>"
        f'<meta name="description" content="{description}">'
        "</head><body>"
        f'<main><p>{body_text}</p><p>Місця — {link_html}, <a href="{inside_href}">абзац 1</a>.</p>'
        f'<img src="{img_src}" alt="{img_alt}">{audio_html}{extra_main}</main>'
        "<footer><small data-page-version>Версія 0.9</small></footer>"
        "</body></html>"
    )


def _write_dist(
    dist: Path,
    page: str,
    html_text: str,
    *,
    img_name: str = "monument.webp",
    img_bytes: bytes = b"WEBP-ORIG",
    audio_rel: str | None = None,
    audio_bytes: bytes = b"MP3-ORIG",
) -> Path:
    html_file = dist / (f"{page}.html" if page.endswith("/index") else f"{page}/index.html")
    html_file.parent.mkdir(parents=True, exist_ok=True)
    html_file.write_text(html_text, encoding="utf-8")
    (html_file.parent / img_name).write_bytes(img_bytes)
    if audio_rel:
        audio_file = dist / audio_rel.lstrip("/")
        audio_file.parent.mkdir(parents=True, exist_ok=True)
        audio_file.write_bytes(audio_bytes)
    return dist


def _simple_extractor(page: str, public_dist: Path, new_dist: Path):
    """Pure-Python stand-in for teacher_read._extract_html_main when running outside the product checkout."""
    def extract_one(dist: Path):
        html_file = proof._built_html_path(page, dist)
        doc = proof._parse_built_html(html_file.read_text(encoding="utf-8"))
        mains = proof._find_tags(doc, "main")
        if len(mains) != 1:
            raise page_state.Invalid("built page lacks a single <main> element")
        lines: list[str] = []
        recs: list[list[str]] = []

        def walk(node):
            if isinstance(node, str):
                text = " ".join(node.split())
                if text:
                    lines.append(text)
                return
            for attr in ("alt", "aria-label", "title", "placeholder"):
                if node.attrs.get(attr):
                    lines.append(str(node.attrs[attr]))
            if node.tag == "img" and node.attrs.get("src"):
                lines.append(f"img:{node.attrs['src']}")
            if node.tag == "audio" and node.attrs.get("src"):
                src = str(node.attrs["src"])
                recs.append([src, _sha((dist / src.lstrip("/")).read_bytes())])
            for child in node.children:
                walk(child)

        walk(mains[0])
        return lines, sorted(recs)

    return extract_one(public_dist), extract_one(new_dist)


def _setup_tree(api: dict[str, Any], commit: str, files: dict[str, bytes]) -> None:
    """Populate GitHub tree + contents API endpoints for a commit."""
    by_folder: dict[str, list[dict[str, str]]] = {}
    for path, raw in files.items():
        api[f"contents/{path}?ref={commit}"] = _b64(raw)
        parts = path.split("/")
        for depth in range(len(parts) - 1):
            parent = "/".join(parts[:depth])
            name = parts[depth]
            full = f"{parent}/{name}" if parent else name
            sha = _sha(f"{commit}:{full}")[:40]
            by_folder.setdefault(parent, [])
            if not any(item["path"] == name for item in by_folder[parent]):
                by_folder[parent].append({"path": name, "type": "tree", "sha": sha})
        folder = "/".join(parts[:-1])
        by_folder.setdefault(folder, []).append({"path": parts[-1], "type": "blob", "mode": "100644"})

    api[f"git/trees/{commit}"] = {"truncated": False, "tree": by_folder.get("", [])}
    for folder, entries in by_folder.items():
        if not folder:
            continue
        folder_sha = _sha(f"{commit}:{folder}")[:40]
        api[f"git/trees/{folder_sha}"] = {"truncated": False, "tree": entries}
        recursive = [
            {"path": path[len(folder) + 1 :], "type": "blob", "mode": "100644"}
            for path in sorted(files)
            if path.startswith(folder + "/")
        ]
        api[f"git/trees/{folder_sha}?recursive=1"] = {"truncated": False, "tree": recursive}


@pytest.fixture
def link_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(proof, "batch_state_dir", lambda: tmp_path)
    monkeypatch.setattr(proof, "product_root", lambda: tmp_path)
    monkeypatch.setattr(proof, "SITE", "learn-ukrainian/learn-ukrainian.github.io")
    monkeypatch.setattr(proof, "_extract_built_pages", _simple_extractor)
    probed: list[str] = []
    probe_result: dict[str, tuple[bool, str] | Exception] = {}

    def fake_probe(url: str, *, timeout: float = 10.0) -> tuple[bool, str]:
        probed.append(url)
        outcome = probe_result.get(url, (True, "HTTP 200"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(proof, "_check_link_answers", fake_probe)

    def make_case(
        *,
        page: str = "bio/hryhorii-skovoroda",
        version: str = "0.9",
        new_version: str | None = None,
        old_link: str = OLD_LINK,
        new_link: str = NEW_ARCHIVE,
        pub_html: str | None = None,
        new_html: str | None = None,
        pub_img: bytes = b"WEBP-ORIG",
        new_img: bytes = b"WEBP-ORIG",
        pub_audio: tuple[str, bytes] | None = None,
        new_audio: tuple[str, bytes] | None = None,
        published_base: bool = True,
        published_head: bool = True,
        whats_new_changed: bool = False,
        head_src_extra: str = "",
        comment_wrapped: bool = False,
        extra_base: dict[str, bytes] | None = None,
        extra_head: dict[str, bytes] | None = None,
        receipt_override: dict[str, Any] | bytes | None = None,
        index_override: dict[str, Any] | None = None,
        prior_repairs: list[dict[str, Any]] | None = None,
    ):
        kind, slug = page.split("/")
        pub_dist = tmp_path / "dist_pub"
        new_dist = tmp_path / "dist_new"
        _write_dist(
            pub_dist,
            page,
            pub_html or _built_html(href=old_link, audio_src=pub_audio[0] if pub_audio else None),
            img_bytes=pub_img,
            audio_rel=pub_audio[0] if pub_audio else None,
            audio_bytes=pub_audio[1] if pub_audio else b"MP3-ORIG",
        )
        _write_dist(
            new_dist,
            page,
            new_html or _built_html(href=new_link, audio_src=new_audio[0] if new_audio else None),
            img_bytes=new_img,
            audio_rel=new_audio[0] if new_audio else None,
            audio_bytes=new_audio[1] if new_audio else b"MP3-ORIG",
        )

        @contextmanager
        def fake_build(*_args, **_kwargs):
            yield pub_dist, new_dist

        monkeypatch.setattr(proof, "_build_page_pair", fake_build)

        if kind in proof.SWITCH:
            src_path = proof.SWITCH[kind].format(slug)
            base_story = {
                "published": published_base,
                "whats_new": {"published": "2026-12-20T09:54:43Z", "uk": "Сковорода"},
                "sources": [{"body": [f'<a href="{old_link}">Коврай</a>']}],
            }
            new_story = {
                "published": published_head,
                "whats_new": {"published": "2026-12-20T09:54:43Z", "uk": "Інше" if whats_new_changed else "Сковорода"},
                "sources": [{"body": [f'<a href="{new_link}">Коврай</a>']}],
            }
            base_inputs = {src_path: json.dumps(base_story).encode("utf-8")}
            head_inputs = {src_path: json.dumps(new_story).encode("utf-8")}
        elif kind == "a1" and slug == "index":
            src_path = "site/src/pages/a1/index.astro"
            base_inputs = {src_path: f'<main><a href="{old_link}">Коврай</a></main>\n'.encode()}
            head_inputs = {src_path: f'<main><a href="{new_link}">Коврай</a></main>\n{head_src_extra}'.encode()}
        elif kind == "a1":
            src_path = f"site/src/data/a1/lessons/{slug}/lesson.ts"
            if comment_wrapped:
                base_inputs = {src_path: f"/* [Коврай]({old_link}) */\nexport const lesson = {{}};\n".encode()}
                head_inputs = {src_path: f"/* [Коврай]({new_link}) */\nexport const lesson = {{}};\n{head_src_extra}".encode()}
            else:
                base_inputs = {src_path: f'export const lesson = {{ note: "[Коврай]({old_link})" }};\n'.encode()}
                head_inputs = {src_path: f'export const lesson = {{ note: "[Коврай]({new_link})" }};\n{head_src_extra}'.encode()}
        else:
            src_path = f"site/src/content/docs/{page}.mdx"
            fm_base = "published: true\n" if published_base else "draft: true\n"
            fm_head = "published: true\n" if published_head else "draft: true\n"
            if comment_wrapped:
                base_inputs = {src_path: f"---\ntitle: Page\n{fm_base}---\n{{/* [Коврай]({old_link}) */}}\n".encode()}
                head_inputs = {src_path: f"---\ntitle: Page\n{fm_head}---\n{{/* [Коврай]({new_link}) */}}\n{head_src_extra}".encode()}
            else:
                base_inputs = {src_path: f"---\ntitle: Page\n{fm_base}---\n[Коврай]({old_link})\n".encode()}
                head_inputs = {src_path: f"---\ntitle: Page\n{fm_head}---\n[Коврай]({new_link})\n{head_src_extra}".encode()}

        base_sha = _digest(page, base_inputs)
        head_sha = _digest(page, head_inputs)
        base_files = dict(base_inputs)
        head_files = dict(head_inputs)

        if page_state.VERSIONED.fullmatch(page):
            proof_block = (
                {"head": "a" * 40, "sha256": "b" * 64, "inputs_sha256": "c" * 64}
                if version != "0.9"
                else None
            )
            base_selected: dict[str, Any] = {
                "version": version,
                "date": "2026-12-26",
                "change": "Initial release.",
                "sha256": base_sha,
            }
            new_selected: dict[str, Any] = {
                "version": new_version if new_version is not None else version,
                "date": "2026-12-28",
                "change": "Replaced hijacked external link.",
                "sha256": head_sha,
            }
            if proof_block:
                base_selected["proof"] = proof_block
                if not new_selected["version"].startswith(("0.9", "draft of ")):
                    new_selected["proof"] = proof_block
            idx_path = f"site/page-versions/{page}/index.json"
            base_files[idx_path] = json.dumps(
                {"schema": "page-versions.v1", "page": page, "selected": base_selected, "kept": []}
            ).encode()
            head_idx = index_override or {
                "schema": "page-versions.v1",
                "page": page,
                "selected": new_selected,
                "kept": [],
            }
            head_files[idx_path] = json.dumps(head_idx).encode()

        receipt_path = proof.LINK_REPAIRS.format(kind=kind, slug=slug)
        if prior_repairs is not None:
            base_files[receipt_path] = json.dumps(
                {"schema": "link-repairs.v1", "page": page, "repairs": prior_repairs}
            ).encode()
        if isinstance(receipt_override, bytes):
            head_files[receipt_path] = receipt_override
        else:
            repairs = [
                *(prior_repairs or []),
                {
                    "date": "2026-12-28",
                    "before_sha256": base_sha,
                    "after_sha256": head_sha,
                    "links": [{"old": old_link, "new": new_link, "reason": REASON}],
                },
            ]
            receipt_obj = receipt_override if receipt_override is not None else {
                "schema": "link-repairs.v1",
                "page": page,
                "repairs": repairs,
            }
            head_files[receipt_path] = json.dumps(receipt_obj).encode()

        if extra_base:
            base_files.update(extra_base)
        if extra_head:
            head_files.update(extra_head)

        api: dict[str, Any] = {
            "commits/main": {"sha": HEAD},
            "deployments?environment=github-pages&per_page=100": [{"id": 1, "sha": BASE}],
            "deployments/1/statuses?per_page=100": [{"state": "success"}],
        }
        _setup_tree(api, BASE, base_files)
        _setup_tree(api, HEAD, head_files)
        changed = [
            {"filename": path, "status": "modified" if path in base_files else "added"}
            for path in sorted(head_files)
            if base_files.get(path) != head_files[path]
        ]
        api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": changed}
        api["pulls/50"] = {"number": 50, "head": {"sha": HEAD}, "changed_files": len(changed)}
        api["pulls/50/files?per_page=100&page=1"] = changed
        monkeypatch.setattr(proof, "github", lambda *_: api.get)
        return api, base_sha, head_sha

    return make_case, probed, probe_result, tmp_path


@pytest.mark.parametrize(
    ("page", "version", "new_link", "expect_probe"),
    [
        ("bio/hryhorii-skovoroda", "0.9", NEW_ARCHIVE, False),
        ("bio/hryhorii-skovoroda", "0.9", NEW_LIVE, True),
        ("bio/ivan-franko", "1.0", NEW_ARCHIVE, False),
        ("a1/lesson-01", "1.1", NEW_LIVE, True),
        ("b1/adjectives-comparative", "0.9", NEW_ARCHIVE, False),
    ],
)
def test_outside_link_only_repair_passes_without_teacher_reading_and_keeps_version(
    link_env, capsys, page, version, new_link, expect_probe,
):
    """AC-01, AC-02, AC-03: pre-check, versioned 1.0+, and docs pages pass without a new teacher reading."""
    make_case, probed, _, root = link_env
    if version != "0.9" and page.split("/")[0] in proof.NEW_WORKFLOWS:
        page_history.add(
            root,
            page,
            {},
            publication=page_history.publication_result(
                BASE, [("teacher_read", "proved"), ("final_read", "proved"), ("version", "proved")]
            ),
        )
    make_case(page=page, version=version, new_link=new_link)
    assert proof.main(["--pr", "50"]) == 0
    out = capsys.readouterr().out
    assert f"{page}  link_repair  proved" in out
    if page_state.VERSIONED.fullmatch(page):
        assert f"{page}  version  proved  {version}" in out
    assert bool(probed) is expect_probe

    head, refusal = proof.publication(None, root, {})
    assert refusal is None and head == HEAD
    if version != "0.9" and page.split("/")[0] in proof.NEW_WORKFLOWS:
        saved = page_history.read(root, page)["publication"]
        assert saved["head"] == HEAD
        assert saved["verdict"] == "proved"
        assert saved["steps"]["teacher_read"] == "proved"
        assert saved["steps"]["final_read"] == "proved"
        assert saved["steps"]["link_repair"] == "proved"


AMP_OLD = "https://resource.example.org/history.exe?C21COM=S&amp;S21P03=TRN%3D&amp;Z21ID="
AMP_NEW = "https://museum.example.org/find?id=7&amp;part=2"


@pytest.mark.parametrize(
    ("page", "version", "old_link", "new_link", "built", "answers_at"),
    [
        ("hist/kyiv-1240", "1.0", AMP_OLD, AMP_NEW, {}, "https://museum.example.org/find?id=7&part=2"),
        ("a1/index", "0.9", AMP_OLD, AMP_NEW, {}, "https://museum.example.org/find?id=7&part=2"),
        ("b1/adjectives-comparative", "0.9", AMP_OLD, AMP_NEW, {}, "https://museum.example.org/find?id=7&part=2"),
        # An address that itself holds "&amp;" is encoded once more in HTML text and on the page.
        ("bio/hryhorii-skovoroda", "0.9", OLD_LINK, "https://museum.example.org/find?id=7&amp;amp;part=2", {},
         "https://museum.example.org/find?id=7&amp;part=2"),
        # A bare "&" before a name such as "section" or "copy" is not an entity in an address.
        ("bio/hryhorii-skovoroda", "0.9", OLD_LINK, "https://museum.example.org/find?id=7&section=2&copy=1", {},
         "https://museum.example.org/find?id=7&section=2&copy=1"),
        # A1 lesson text is not HTML: the page encodes it, so its source address is already the real one.
        ("a1/lesson-01", "1.0", OLD_LINK, "https://museum.example.org/find?id=7&amp;part=2",
         {"href": "https://museum.example.org/find?id=7&amp;amp;part=2"}, "https://museum.example.org/find?id=7&amp;part=2"),
    ],
)
def test_repaired_address_with_ampersand_keeps_the_version(
    link_env, capsys, page, version, old_link, new_link, built, answers_at,
):
    """An encoded "&" in a repaired outside address must not cost a new version, and the real address is probed."""
    make_case, probed, _, _ = link_env
    make_case(
        page=page, version=version, old_link=old_link, new_link=new_link,
        new_html=_built_html(href=built.get("href", new_link)),
    )
    assert proof.main(["--pr", "50"]) == 0
    out = capsys.readouterr().out
    assert f"{page}  link_repair  proved" in out
    if page_state.VERSIONED.fullmatch(page):
        assert f"{page}  version  proved  {version}" in out
    assert set(probed) == {answers_at}


@pytest.mark.parametrize(
    ("page", "source", "built"),
    [
        ("hist/kyiv-1240", AMP_NEW, "https://museum.example.org/find?id=7&amp;part=3"),
        ("hist/kyiv-1240", AMP_NEW, "https://museum.example.org/find?id=7&amp;amp;part=2"),
        ("hist/kyiv-1240", "https://museum.example.org/find?id=7&amp;amp;part=2", AMP_NEW),
        ("a1/lesson-01", AMP_NEW, AMP_NEW),
    ],
    ids=["parameter after &", "literal &amp; only on the page", "literal &amp; only in the source", "A1 text decoded"],
)
def test_different_address_with_ampersand_is_refused(link_env, capsys, page, source, built):
    """A built address that differs after "&", or by one level of encoding, is another address and is refused."""
    make_case, probed, _, _ = link_env
    make_case(page=page, new_link=source, new_html=_built_html(href=built))
    assert proof.main(["--pr", "50"]) == 1
    assert "built link changes do not match receipt" in capsys.readouterr().out
    assert not probed


@pytest.mark.parametrize(
    ("case", "kwargs"),
    [
        ("changed letter", {"new_html": _built_html(href=NEW_ARCHIVE, prose="У Ковраї Сковорода вчив Василя Томару!")}),
        ("changed link text", {"new_html": _built_html(href=NEW_ARCHIVE, link_text="Коврай (архів)")}),
        ("new link", {"new_html": _built_html(href=NEW_ARCHIVE, wrap_extra_link=True)}),
        ("removed link", {"new_html": _built_html(href=NEW_ARCHIVE, unwrap_link=True)}),
        ("changed picture src", {"new_html": _built_html(href=NEW_ARCHIVE, img_src="other.webp")}),
        ("changed picture alt", {"new_html": _built_html(href=NEW_ARCHIVE, img_alt="Інший підпис")}),
        ("changed picture bytes", {"new_img": b"WEBP-TAMPERED"}),
        ("changed inside fragment link", {"new_html": _built_html(href=NEW_ARCHIVE, inside_href="#a2")}),
        ("changed inside relative link", {
            "pub_html": _built_html(href=OLD_LINK, inside_href="/bio/ivan-franko/"),
            "new_html": _built_html(href=NEW_ARCHIVE, inside_href="/bio/lesya-ukrainka/"),
        }),
        ("inside link turned outside", {
            "pub_html": _built_html(href=OLD_LINK, inside_href="/bio/ivan-franko/"),
            "new_html": _built_html(href=NEW_ARCHIVE, inside_href="https://example.org/other"),
        }),
        ("same-origin link treated as inside", {
            "pub_html": _built_html(href=OLD_LINK, inside_href="https://learn-ukrainian.github.io/bio/a/"),
            "new_html": _built_html(href=NEW_ARCHIVE, inside_href="https://example.org/b"),
        }),
        ("outside link turned inside", {"new_html": _built_html(href="/bio/ivan-franko/")}),
        ("changed sound bytes", {
            "pub_audio": ("/audio/a1/lesson-01/word.mp3", b"MP3-A"),
            "new_audio": ("/audio/a1/lesson-01/word.mp3", b"MP3-B"),
        }),
        ("changed title", {"new_html": _built_html(href=NEW_ARCHIVE, title="Інший заголовок")}),
        ("changed announcement metadata", {"whats_new_changed": True}),
        ("hidden on base", {"published_base": False}),
        ("redirect stub", {"new_html": '<meta http-equiv="refresh" content="0;url=/bio/">'}),
        ("missing main element", {"new_html": "<html><body><p>No main</p></body></html>"}),
    ],
)
def test_ac04_any_non_outside_link_difference_is_refused(link_env, case, kwargs):
    """AC-04: changed letter, link text, new/removed link, changed picture, inside link or sound is refused."""
    make_case, _, _, root = link_env
    make_case(**kwargs)
    assert proof.main(["--pr", "50"]) == 1, case
    head, refusal = proof.publication(None, root, {})
    assert head is None and refusal is not None, case


def test_receipt_validation_reachability_and_archive_rules(link_env):
    """AC-02: receipt requires old/new/reason, exact match to built diff, and answering or archive new URL."""
    make_case, _, probe_result, _ = link_env

    # 1. Non-archive link returning 404 is refused (code 1).
    probe_result[NEW_LIVE] = (False, "HTTP 404")
    make_case(new_link=NEW_LIVE)
    assert proof.main(["--pr", "50"]) == 1

    # 2. Network error probing non-archive link fails closed as unknown (code 2).
    probe_result[NEW_LIVE] = OSError("timeout")
    make_case(new_link=NEW_LIVE)
    assert proof.main(["--pr", "50"]) == 2

    # 3. Missing reason in receipt is refused (code 1).
    _, base_sha, head_sha = make_case(
        receipt_override={
            "schema": "link-repairs.v1",
            "page": "bio/hryhorii-skovoroda",
            "repairs": [{
                "date": "2026-12-28",
                "before_sha256": "0" * 64,
                "after_sha256": "f" * 64,
                "links": [{"old": OLD_LINK, "new": NEW_ARCHIVE, "reason": "   "}],
            }],
        }
    )
    assert proof.main(["--pr", "50"]) == 1

    # 4. Unlisted extra link change on built page is refused (code 1).
    make_case(
        pub_html=_built_html(
            href=OLD_LINK,
            extra_main='<p><a href="https://extra-old.example.org/1">Джерело</a></p>',
        ),
        new_html=_built_html(
            href=NEW_ARCHIVE,
            extra_main='<p><a href="https://extra-new.example.org/2">Джерело</a></p>',
        ),
    )
    assert proof.main(["--pr", "50"]) == 1

    # 5. Wildcard Wayback URL is NOT an archive copy and must answer.
    wildcard = "https://web.archive.org/web/*/https://pmu.in.ua/page"
    assert not proof.is_archive_copy(wildcard)
    assert proof.is_archive_copy("https://web.archive.org/web/2023id_/https://shron1.chtyvo.org.ua/doc.pdf")
    assert proof.is_archive_copy("https://perma.cc/AB12-CD34")
    assert not proof.is_archive_copy("https://archive.ph/submit")
    assert not proof.is_outside_url("https://learn-ukrainian.github.io/bio/hryhorii-skovoroda/")
    assert not proof.is_outside_url("javascript:alert(1)")
    assert not proof.is_outside_url("http://127.0.0.1/internal")
    assert base_sha != head_sha


@pytest.mark.parametrize(
    ("case", "kwargs"),
    [
        ("draft of 1.1 refused", {"version": "1.0", "new_version": "draft of 1.1"}),
        ("version bump refused", {"version": "1.0", "new_version": "1.1"}),
        ("version promotion refused", {"version": "0.9", "new_version": "1.0"}),
        ("proof file edited alongside", {
            "extra_head": {"plans/teacher-reads/bio/hryhorii-skovoroda.json": b'{"page":"bio/hryhorii-skovoroda"}'},
        }),
    ],
)
def test_ac03_version_invariants_and_proof_file_isolation(link_env, case, kwargs):
    """AC-03: link-only repair must keep the version intact and never alter other proofs."""
    make_case, _, _, _ = link_env
    make_case(**kwargs)
    assert proof.main(["--pr", "50"]) == 1, case


def test_chained_link_repairs_and_append_only_history(link_env):
    """Two link-repair PRs merged before one deploy compose cleanly; rewriting prior history is refused."""
    make_case, _, _, _ = link_env
    mid_link = "https://museum.example.org/mid"
    mid_sha = "9" * 64
    _, base_sha, head_sha = make_case(new_link=NEW_ARCHIVE)
    # Two chained entries: base_sha -> mid_sha (OLD -> mid), mid_sha -> head_sha (mid -> NEW_ARCHIVE).
    make_case(
        new_link=NEW_ARCHIVE,
        receipt_override={
            "schema": "link-repairs.v1",
            "page": "bio/hryhorii-skovoroda",
            "repairs": [
                {
                    "date": "2026-12-27",
                    "before_sha256": base_sha,
                    "after_sha256": mid_sha,
                    "links": [{"old": OLD_LINK, "new": mid_link, "reason": "First replacement."}],
                },
                {
                    "date": "2026-12-28",
                    "before_sha256": mid_sha,
                    "after_sha256": head_sha,
                    "links": [{"old": mid_link, "new": NEW_ARCHIVE, "reason": "Moved to archive."}],
                },
            ],
        },
    )
    assert proof.main(["--pr", "50"]) == 0

    # Mutating an earlier base repair entry is refused.
    prior = [{
        "date": "2026-12-26",
        "before_sha256": "8" * 64,
        "after_sha256": base_sha,
        "links": [{"old": "https://old-zero.example.org/a", "new": OLD_LINK, "reason": "Earlier fix."}],
    }]
    make_case(
        new_link=NEW_ARCHIVE,
        prior_repairs=prior,
        receipt_override={
            "schema": "link-repairs.v1",
            "page": "bio/hryhorii-skovoroda",
            "repairs": [
                {**prior[0], "links": [{"old": "https://old-zero.example.org/a", "new": OLD_LINK, "reason": "Altered."}]},
                {
                    "date": "2026-12-28",
                    "before_sha256": base_sha,
                    "after_sha256": head_sha,
                    "links": [{"old": OLD_LINK, "new": NEW_ARCHIVE, "reason": REASON}],
                },
            ],
        },
    )
    assert proof.main(["--pr", "50"]) == 1


def test_teacher_read_extraction_failure_fails_closed_as_unknown(link_env, monkeypatch):
    """When scripts/review/teacher_read.py cannot be executed, the gate stays closed (exit 2)."""
    make_case, _, _, _ = link_env
    make_case()

    def broken_extract(*_args, **_kwargs):
        raise OSError("product checkout unavailable")

    monkeypatch.setattr(proof, "_extract_built_pages", broken_extract)
    assert proof.main(["--pr", "50"]) == 2


@pytest.mark.parametrize(
    ("case", "pub_kwargs", "new_kwargs", "new_img", "pub_audio", "new_audio"),
    [
        ("changed letter", {}, {"href": NEW_ARCHIVE, "prose": "У Ковраї Сковорода вчив Василя Томару!"}, b"WEBP-ORIG", None, None),
        ("changed link text", {}, {"href": NEW_ARCHIVE, "link_text": "Коврай (архів)"}, b"WEBP-ORIG", None, None),
        ("new link", {}, {"href": NEW_ARCHIVE, "wrap_extra_link": True}, b"WEBP-ORIG", None, None),
        ("removed link", {}, {"href": NEW_ARCHIVE, "unwrap_link": True}, b"WEBP-ORIG", None, None),
        ("changed picture src", {}, {"href": NEW_ARCHIVE, "img_src": "other.webp"}, b"WEBP-ORIG", None, None),
        ("changed picture bytes", {}, {"href": NEW_ARCHIVE}, b"WEBP-TAMPERED", None, None),
        ("changed inside link", {"inside_href": "/bio/a/"}, {"href": NEW_ARCHIVE, "inside_href": "/bio/b/"}, b"WEBP-ORIG", None, None),
        ("changed same-origin link", {"inside_href": "https://learn-ukrainian.github.io/bio/a/"}, {"href": NEW_ARCHIVE, "inside_href": "https://example.org/b"}, b"WEBP-ORIG", None, None),
        ("changed sound bytes", {}, {"href": NEW_ARCHIVE}, b"WEBP-ORIG", ("/audio/a1/lesson-01/w.mp3", b"A"), ("/audio/a1/lesson-01/w.mp3", b"B")),
    ],
)
def test_compare_built_pages_refuses_every_ac04_mutation_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, pub_kwargs: dict[str, Any], new_kwargs: dict[str, Any],
    new_img: bytes, pub_audio: tuple[str, bytes] | None, new_audio: tuple[str, bytes] | None,
):
    """AC-04 direct contract: loosening any check inside compare_built_pages fails this test immediately."""
    monkeypatch.setattr(proof, "SITE", "learn-ukrainian/learn-ukrainian.github.io")
    monkeypatch.setattr(proof, "_extract_built_pages", _simple_extractor)
    page = "bio/hryhorii-skovoroda"
    pub_dist = _write_dist(
        tmp_path / "pub",
        page,
        _built_html(audio_src=pub_audio[0] if pub_audio else None, **pub_kwargs),
        img_bytes=b"WEBP-ORIG",
        audio_rel=pub_audio[0] if pub_audio else None,
        audio_bytes=pub_audio[1] if pub_audio else b"MP3-ORIG",
    )
    new_dist = _write_dist(
        tmp_path / "new",
        page,
        _built_html(audio_src=new_audio[0] if new_audio else None, **new_kwargs),
        img_bytes=new_img,
        audio_rel=new_audio[0] if new_audio else None,
        audio_bytes=new_audio[1] if new_audio else b"MP3-ORIG",
    )
    with pytest.raises(page_state.Invalid):
        proof.compare_built_pages(page, pub_dist, new_dist)


@pytest.mark.parametrize(
    ("case", "page", "new_link", "head_src_extra", "comment_wrapped"),
    [
        ("extra statement in lesson.ts", "a1/lesson-01", NEW_ARCHIVE, 'import fs from "node:fs"; fs.writeFileSync("/tmp/x", "1");\n', False),
        ("extra MDX expression", "b1/lesson-01", NEW_ARCHIVE, "{globalThis.pwned = true}\n", False),
        ("extra script in a1/index.astro", "a1/index", NEW_ARCHIVE, "<script>alert(1)</script>\n", False),
        ("live template chars in new URL", "a1/lesson-01", "https://example.org/${process.exit(1)}", "", False),
        ("backtick in new URL", "a1/lesson-01", "https://example.org/`pwn`", "", False),
        ("block-comment breakout in lesson.ts", "a1/lesson-01", "https://example.org/*/evil();/*", "", True),
        ("block-comment breakout in mdx", "b1/lesson-01", "https://example.org/*/evil();/*", "", True),
        ("astro frontmatter fence in new URL", "a1/index", "https://example.org/---/evil", "", False),
    ],
)
def test_prebuild_source_gate_blocks_candidate_code_execution_before_astro_build(
    link_env, monkeypatch: pytest.MonkeyPatch, case: str, page: str, new_link: str, head_src_extra: str, comment_wrapped: bool,
):
    """Security defect class: tampered candidate code, comment breakouts, or live-source URL chars refuse before build."""
    make_case, _, _, _ = link_env
    make_case(page=page, new_link=new_link, head_src_extra=head_src_extra, comment_wrapped=comment_wrapped)

    def forbidden_build(*_args, **_kwargs):
        raise AssertionError(f"_build_page_pair must never run for {case}")

    monkeypatch.setattr(proof, "_build_page_pair", forbidden_build)
    assert proof.main(["--pr", "50"]) == 1, case


def test_check_link_answers_enforces_public_ip_redirect_and_head_fallback(monkeypatch: pytest.MonkeyPatch):
    """Security & probe defect class: private/mixed DNS, private redirects refused; HEAD 405 falls back to GET."""
    http_safe = proof.http_safe

    dns_map: dict[str, list[str]] = {}
    responses: dict[tuple[str, str], tuple[int, str | None]] = {}
    seen_methods: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, status: int, location: str | None) -> None:
            self.status = status
            self._location = location

        def getheader(self, name: str) -> str | None:
            return self._location if name.lower() == "location" else None

        def read(self, _n: int = -1) -> bytes:
            return b""

    class _FakeConn:
        def __init__(self, host: str) -> None:
            self._host = host
            self._method = ""

        def request(self, method: str, _target: str, headers=None) -> None:
            self._method = method
            seen_methods.append((self._host, method))

        def getresponse(self) -> _FakeResp:
            status, loc = responses[(self._host, self._method)]
            return _FakeResp(status, loc)

        def close(self) -> None:
            pass

    monkeypatch.setattr(http_safe, "_default_dns_resolver", lambda host, _port: dns_map[host])
    monkeypatch.setattr(http_safe, "_connect_pinned_https", lambda host, _port, _ip, *, timeout: _FakeConn(host))

    # 1. Private IP answer is refused.
    dns_map["priv.example.org"] = ["10.0.0.1"]
    with pytest.raises(page_state.Invalid):
        proof._check_link_answers("https://priv.example.org/page")

    # 2. Mixed public + loopback DNS answer is refused.
    dns_map["mixed.example.org"] = ["93.184.216.34", "127.0.0.1"]
    with pytest.raises(page_state.Invalid):
        proof._check_link_answers("https://mixed.example.org/page")

    # 3. Redirect from public IP to private host is refused.
    dns_map["pub.example.org"] = ["93.184.216.34"]
    dns_map["hop.example.org"] = ["10.0.0.2"]
    responses[("pub.example.org", "HEAD")] = (302, "https://hop.example.org/secret")
    with pytest.raises(page_state.Invalid):
        proof._check_link_answers("https://pub.example.org/start")

    # 4. HEAD 405 falls back to GET 200 on a public IP.
    seen_methods.clear()
    dns_map["head405.example.org"] = ["93.184.216.34"]
    responses[("head405.example.org", "HEAD")] = (405, None)
    responses[("head405.example.org", "GET")] = (200, None)
    ok, detail = proof._check_link_answers("https://head405.example.org/ok")
    assert ok is True and detail == "HTTP 200"
    assert seen_methods == [("head405.example.org", "HEAD"), ("head405.example.org", "GET")]


def test_prove_falls_back_to_full_proof_when_undeployed_link_repair_precedes_proved_edit(monkeypatch: pytest.MonkeyPatch):
    """Correctness defect class: an undeployed link-repair receipt must not block a later fully proved edit."""
    monkeypatch.setattr(proof, "SITE", "learn-ukrainian/learn-ukrainian.github.io")
    page = "b1/lesson-01"
    doc_path = f"site/src/content/docs/{page}.mdx"
    receipt_path = proof.LINK_REPAIRS.format(kind="b1", slug="lesson-01")
    before_doc = "---\ntitle: B1\npublished: true\n---\nText.\n"
    after_doc = "---\ntitle: B1\npublished: true\n---\nText.\n"
    receipt_bytes = json.dumps({
        "schema": "link-repairs.v1",
        "page": page,
        "repairs": [{
            "date": "2026-12-27",
            "before_sha256": "1" * 64,
            "after_sha256": "2" * 64,
            "links": [{"old": OLD_LINK, "new": NEW_ARCHIVE, "reason": REASON}],
        }],
    }).encode()
    base_files = {
        doc_path: before_doc.encode(),
        proof.BEFORE_CHECK: json.dumps({page: "a" * 64}).encode(),
    }
    head_files = {
        doc_path: after_doc.encode(),
        proof.BEFORE_CHECK: json.dumps({page: "a" * 64}).encode(),
        receipt_path: receipt_bytes,
    }
    base_reader = proof.Reader(base_files.get, commit="1" * 40)
    head_reader = proof.Reader(head_files.get, commit="2" * 40)

    # Full proof succeeds (form_only_repair passes) -> prove() accepts instead of failing on stale receipt.
    rows = list(proof.prove(page, head_reader, lambda _e: None, target_sha="2" * 40, public=base_reader))
    assert rows and all(r.code == 0 for r in rows)

    # Without a valid full proof (text changed, no teacher record), prove() still refuses with link_repair.
    tampered_files = {**head_files, doc_path: b"---\ntitle: B1\npublished: true\n---\nChanged.\n"}
    tampered_reader = proof.Reader(tampered_files.get, commit="3" * 40)
    refused = list(proof.prove(page, tampered_reader, lambda _e: None, target_sha="3" * 40, public=base_reader))
    assert len(refused) == 1 and refused[0].code == 1 and refused[0].step == "link_repair"


@pytest.fixture
def deployed_link(life, link_env):
    root, record, _, sources, *_ = life
    make_case, *_ = link_env
    teacher = f"plans/teacher-reads/{PERSON}.json"
    receipt = f"plans/link-repairs/{PERSON}.json"
    plan = "plans/workflow/life.json"
    files = {teacher: json.dumps(record).encode(), SOURCES: json.dumps(sources).encode(), plan: (root / plan).read_bytes()}
    api, _, _ = make_case(page=PERSON, new_link=NEW_LIVE, extra_base=files, extra_head=files)
    steps = dict.fromkeys(("teacher_read", "teacher_reread", "source_check", "final_read", "version"), "proved")
    page_history.add(root, PERSON, {}, publication=page_history.publication_result(BASE, steps.items()))
    return root, api, steps, teacher, receipt, sources


def _deployed(api, previous, current):
    api[f"compare/{previous}...{current}?per_page=1"]["files"].append({"filename": READER, "status": "modified"})
    api["commits/main"] = {"sha": current}
    api["deployments?environment=github-pages&per_page=100"][0]["sha"] = current
    api[f"compare/{current}...{current}?per_page=1"] = {"status": "identical", "files": []}


def test_renewal_never_probes_another_link_after_the_build_uses_the_budget(deployed_link, link_env, monkeypatch):
    root, api, *_ = deployed_link
    _deployed(api, BASE, HEAD)
    compare = proof.compare_built_pages
    clock = [0]

    def late(*args):
        pairs = compare(*args)
        clock[0] = proof.RENEWAL_TIMEOUT_S
        return pairs

    monkeypatch.setattr(proof, "monotonic", lambda: clock[0])
    monkeypatch.setattr(proof, "compare_built_pages", late)
    assert proof.publication(None, root, {}) == (HEAD, None)
    assert clock[0] == proof.RENEWAL_TIMEOUT_S
    assert not link_env[1]
    assert page_history.read(root, PERSON)["publication"]["head"] == BASE


@pytest.mark.parametrize("already_published", [False, True])
def test_renewal_carries_only_proved_steps_across_an_exact_link_repair(deployed_link, monkeypatch, already_published):
    """Cover both a deployed repair missed by history and a later shared edit after that repair was proved."""
    root, api, steps, teacher, receipt, sources = deployed_link
    if already_published:
        assert proof.publication(None, root, {}) == (HEAD, None)
        previous, current = HEAD, "3" * 40
        _setup_tree(api, current, {
            key.removeprefix("contents/").removesuffix(f"?ref={HEAD}"): base64.b64decode(value["content"]) for key, value in api.items()
            if key.startswith("contents/") and key.endswith(f"?ref={HEAD}")
        })
        api[f"compare/{previous}...{current}?per_page=1"] = {"status": "ahead", "files": []}
    else:
        previous, current = BASE, HEAD
    _deployed(api, previous, current)
    history = root / page_history.DIR_NAME / f"{PERSON}.json"
    prior = page_history.read(root, PERSON)["publication"]
    for without in ("teacher_read", "source_check", "final_read"):
        partial = {k: v for k, v in prior["steps"].items() if k != without}
        page_history.add(root, PERSON, {}, publication=page_history.publication_result(previous, partial.items()))
        before = history.read_bytes()
        assert proof.publication(None, root, {}) == (current, None)
        assert history.read_bytes() == before, without
    page_history.add(root, PERSON, {}, publication=prior)
    before = history.read_bytes()
    # Each fault is isolated. The only difference on the successful retry is the restored evidence.
    link_key = f"contents/{receipt}?ref={current}"
    broken = json.loads(base64.b64decode(api[link_key]["content"]))
    broken["repairs"][-1]["after_sha256"] = "0" * 64
    for path, replacement in (
        (teacher, None), (receipt, None), (receipt, _b64(json.dumps(broken))),
        (SOURCES, _b64(json.dumps(dict(sources, sentences={"story": "99999999"})))),
        (SOURCES, {"encoding": "base64", "content": "!"}),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(api, f"contents/{path}?ref={current}", replacement)
            assert proof.publication(None, root, {}) == (current, None)
            assert history.read_bytes() == before, path
    answer = root / "tasks/first.result"
    original = answer.read_bytes()
    answer.write_bytes(b"lost")
    assert proof.publication(None, root, {}) == (current, None)
    assert history.read_bytes() == before
    answer.write_bytes(original)
    with monkeypatch.context() as patch:
        heads = iter([current, "4" * 40])
        patch.setattr(proof, "github", lambda *_: lambda path: {"sha": next(heads)} if path == "commits/main" else api.get(path))
        assert proof.publication(None, root, {})[0] is None
        assert history.read_bytes() == before
    assert proof.publication(None, root, {}) == (current, None)
    assert page_history.read(root, PERSON)["publication"] == {
        "head": current, "verdict": "proved", "steps": {**steps, "link_repair": "proved"}}


def _promoted_public_link_repair(life, monkeypatch, *, final_on_head: bool = True, remote: bool = False):
    """Build a life whose reviewed commit precedes an already-public link repair, now promoted to 1.0."""
    root, record, api, sources, _, _, _ = life
    reviewed_sha, deployed_sha, target_sha = "a" * 40, "b" * 40, "e" * 40
    receipt_path = proof.LINK_REPAIRS.format(kind="bio", slug=PERSON.split("/")[1])
    teacher_path = f"plans/teacher-reads/{PERSON}.json"
    index_path = f"site/page-versions/{PERSON}/index.json"
    plan_path = "plans/workflow/life.json"
    img_path = f"site/src/data/bio/entries/{PERSON.split('/')[1]}/portrait.webp"

    if final_on_head:
        record["verdicts"].pop("final_read", None)
        record["step_timestamps"].pop("final_read", None)
    api["pulls/42"]["merged_at"] = stamp(12)
    api["pulls/42"]["merge_commit_sha"] = reviewed_sha
    api[f"commits/{reviewed_sha}/pulls"] = [api["pulls/42"]]
    api["deployments?environment=github-pages&per_page=100"] = [{"id": 1, "sha": deployed_sha}]
    api["deployments/1/statuses?per_page=100"] = [{"state": "success"}]

    def build_state(
        *,
        reviewed_story: dict[str, Any] | None = None,
        current_story: dict[str, Any] | None = None,
        base_story: dict[str, Any] | None = None,
        extra_reviewed: dict[str, bytes] | None = None,
        extra_current: dict[str, bytes] | None = None,
        extra_base: dict[str, bytes] | None = None,
        repairs: list[dict[str, Any]] | None = None,
        receipt_bytes: bytes | None = None,
        base_receipt_bytes: bytes | None = ...,  # type: ignore[assignment]
        changed_paths_override: list[str] | None = None,
    ):
        old_story = reviewed_story or {
            "published": True,
            "whats_new": {"published": "2026-12-25T12:00:00Z"},
            "visit": [f'<p>Музей у Ковраї: <a href="{OLD_LINK}">Коврай</a>. Інше речення.</p>'],
        }
        new_story = current_story or {
            "published": True,
            "whats_new": {"published": "2026-12-25T12:00:00Z"},
            "visit": [f'<p>Музей у Ковраї: <a href="{NEW_LIVE}">Коврай</a>. Інше речення.</p>'],
        }
        pub_story = base_story if base_story is not None else new_story
        old_raw = json.dumps(old_story, ensure_ascii=False).encode("utf-8")
        new_raw = json.dumps(new_story, ensure_ascii=False).encode("utf-8")
        pub_raw = json.dumps(pub_story, ensure_ascii=False).encode("utf-8")

        reviewed_inputs = {LIFE: old_raw, img_path: b"WEBP-ORIG", **(extra_reviewed or {})}
        current_inputs = {LIFE: new_raw, img_path: b"WEBP-ORIG", **(extra_current or {})}
        base_inputs = {LIFE: pub_raw, img_path: b"WEBP-ORIG", **(extra_base or {})}
        reviewed_digest = _digest(PERSON, reviewed_inputs)
        current_digest = _digest(PERSON, current_inputs)

        if receipt_bytes is None:
            entries = repairs if repairs is not None else [{
                "date": "2026-12-30",
                "before_sha256": reviewed_digest,
                "after_sha256": current_digest,
                "links": [{"old": OLD_LINK, "new": NEW_LIVE, "reason": REASON}],
            }]
            receipt_raw: bytes | None = json.dumps({
                "schema": "link-repairs.v1",
                "page": PERSON,
                "repairs": entries,
            }, ensure_ascii=False).encode("utf-8")
        else:
            receipt_raw = receipt_bytes or None

        base_receipt_raw = receipt_raw if base_receipt_bytes is ... else base_receipt_bytes

        for rel, data in current_inputs.items():
            target_file = root / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_bytes(data)
        if receipt_raw is not None:
            (root / receipt_path).parent.mkdir(parents=True, exist_ok=True)
            (root / receipt_path).write_bytes(receipt_raw)
        elif (root / receipt_path).exists():
            (root / receipt_path).unlink()
        (root / SOURCES).parent.mkdir(parents=True, exist_ok=True)
        (root / SOURCES).write_text(json.dumps(sources), encoding="utf-8")
        (root / teacher_path).parent.mkdir(parents=True, exist_ok=True)
        (root / teacher_path).write_text(json.dumps(record), encoding="utf-8")

        index_data = {
            "schema": "page-versions.v1",
            "page": PERSON,
            "selected": {"date": "2026-12-30", "version": "1.0", "sha256": current_digest, "change": "Оновили посилання."},
            "kept": [],
        }
        (root / index_path).parent.mkdir(parents=True, exist_ok=True)
        (root / index_path).write_text(json.dumps(index_data), encoding="utf-8")

        diff_paths = changed_paths_override if changed_paths_override is not None else [
            LIFE,
            index_path,
            *([] if receipt_raw is None else [receipt_path]),
            *(rel for rel in current_inputs if rel != LIFE and current_inputs[rel] != reviewed_inputs.get(rel)),
        ]
        monkeypatch.setattr(proof.page_life, "collect_git_file_index", lambda _, files: (
            True, {files[0]: {"pr_number": 42, "sha": reviewed_sha}}, {}))
        monkeypatch.setattr(proof, "local_changes", lambda *_: list(diff_paths))

        shared_files = {
            teacher_path: (root / teacher_path).read_bytes(),
            SOURCES: (root / SOURCES).read_bytes(),
            plan_path: (root / plan_path).read_bytes(),
            index_path: (root / index_path).read_bytes(),
        }
        _setup_tree(api, reviewed_sha, {**shared_files, **reviewed_inputs})
        base_tree = {**shared_files, **base_inputs}
        if base_receipt_raw is not None:
            base_tree[receipt_path] = base_receipt_raw
        else:
            api.pop(f"contents/{receipt_path}?ref={deployed_sha}", None)
        _setup_tree(api, deployed_sha, base_tree)
        target_tree = {**shared_files, **current_inputs}
        if receipt_raw is not None:
            target_tree[receipt_path] = receipt_raw
        else:
            api.pop(f"contents/{receipt_path}?ref={target_sha}", None)
        _setup_tree(api, target_sha, target_tree)

        if remote:
            monkeypatch.setattr(proof, "at_checkout", lambda _sha: False)
            api[f"commits?sha={target_sha}&path={teacher_path}&per_page=1"] = [{"sha": reviewed_sha}]
            api[f"compare/{reviewed_sha}...{target_sha}?per_page=1"] = {
                "status": "ahead",
                "files": [{"filename": p, "status": "modified"} for p in diff_paths],
            }
        return reviewed_digest, current_digest, target_sha, deployed_sha

    return root, api, build_state


@pytest.mark.parametrize("final_on_head", [True, False])
def test_head_review_accepts_already_public_link_repair_for_final_read_and_ukrainian_review(
    life, monkeypatch, capsys, final_on_head,
):
    """Defect class (AC-01, AC-04): an already-public exact outside-link repair is wrongly refused for final_read or ukrainian_review."""
    _, _, build_state = _promoted_public_link_repair(life, monkeypatch, final_on_head=final_on_head)
    build_state()

    assert proof.main(["--page", PERSON]) == 0
    out = capsys.readouterr().out
    assert f"{PERSON}  final_read  proved" in out, out
    assert f"{PERSON}  ukrainian_review  proved" in out, out
    assert f"{PERSON}  version  proved  1.0" in out, out


def test_head_review_accepts_chained_public_link_repairs_and_remote_target(life, monkeypatch):
    """Defect class (AC-01, AC-04): chained public link repairs (including entries predating the review) or remote GitHub comparison are refused."""
    _, api, build_state = _promoted_public_link_repair(life, monkeypatch, final_on_head=True, remote=True)
    mid_link = "https://archive.example.org/mid"
    old_story = {
        "published": True,
        "whats_new": {"published": "2026-12-25T12:00:00Z"},
        "visit": [f'<p>Музей у Ковраї: <a href="{OLD_LINK}">Коврай</a>. Інше речення.</p>'],
    }
    mid_story = {
        "published": True,
        "whats_new": {"published": "2026-12-25T12:00:00Z"},
        "visit": [f'<p>Музей у Ковраї: <a href="{mid_link}">Коврай</a>. Інше речення.</p>'],
    }
    new_story = {
        "published": True,
        "whats_new": {"published": "2026-12-25T12:00:00Z"},
        "visit": [f'<p>Музей у Ковраї: <a href="{NEW_LIVE}">Коврай</a>. Інше речення.</p>'],
    }
    img_path = f"site/src/data/bio/entries/{PERSON.split('/')[1]}/portrait.webp"
    reviewed_digest = _digest(PERSON, {LIFE: json.dumps(old_story, ensure_ascii=False).encode(), img_path: b"WEBP-ORIG"})
    mid_digest = _digest(PERSON, {LIFE: json.dumps(mid_story, ensure_ascii=False).encode(), img_path: b"WEBP-ORIG"})
    current_digest = _digest(PERSON, {LIFE: json.dumps(new_story, ensure_ascii=False).encode(), img_path: b"WEBP-ORIG"})
    repairs = [
        {
            "date": "2026-12-20",
            "before_sha256": "9" * 64,
            "after_sha256": reviewed_digest,
            "links": [{"old": "https://ancient.example.org/a", "new": OLD_LINK, "reason": "Earlier pre-review fix."}],
        },
        {
            "date": "2026-12-29",
            "before_sha256": reviewed_digest,
            "after_sha256": mid_digest,
            "links": [{"old": OLD_LINK, "new": mid_link, "reason": "First post-review fix."}],
        },
        {
            "date": "2026-12-30",
            "before_sha256": mid_digest,
            "after_sha256": current_digest,
            "links": [{"old": mid_link, "new": NEW_LIVE, "reason": "Second post-review fix."}],
        },
    ]
    _, _, target_sha, deployed_sha = build_state(reviewed_story=old_story, current_story=new_story, repairs=repairs)

    rows = list(proof.prove(
        PERSON, proof.contents(api.get, target_sha), api.get,
        target_sha=target_sha, public=proof.contents(api.get, deployed_sha),
    ))
    assert rows and all(r.code == 0 for r in rows), [str(r) for r in rows]
    assert any(r.step == "final_read" and r.code == 0 for r in rows)
    assert any(r.step == "ukrainian_review" and r.code == 0 for r in rows)


@pytest.mark.parametrize("fault", [
    "changed letter beside link",
    "changed sentence",
    "unlisted link",
    "link not in file",
    "second changed file",
    "damaged repair file",
    "invalid repair schema",
    "missing repair file",
    "made-up unpublished repair",
    "wrong receipt digest",
    "hidden on base",
    "teacher record changed",
])
def test_head_review_refuses_non_link_or_untrusted_changes_after_review(life, monkeypatch, capsys, fault):
    """Defect class (AC-02, AC-04): a non-link edit, extra file, damaged/missing/unpublished receipt or hidden base bypasses head_review."""
    _, _, build_state = _promoted_public_link_repair(life, monkeypatch, final_on_head=True)
    img_path = f"site/src/data/bio/entries/{PERSON.split('/')[1]}/portrait.webp"
    teacher_path = f"plans/teacher-reads/{PERSON}.json"
    old_story = {
        "published": True,
        "whats_new": {"published": "2026-12-25T12:00:00Z"},
        "visit": [
            f'<p>Музей у Ковраї: <a href="{OLD_LINK}">Коврай</a>. '
            '<a href="https://keep.example.org/one">Інший</a>. Інше речення.</p>'
        ],
    }
    base_good_story = {
        "published": True,
        "whats_new": {"published": "2026-12-25T12:00:00Z"},
        "visit": [
            f'<p>Музей у Ковраї: <a href="{NEW_LIVE}">Коврай</a>. '
            '<a href="https://keep.example.org/one">Інший</a>. Інше речення.</p>'
        ],
    }

    if fault == "changed letter beside link":
        tampered = {**base_good_story, "visit": [base_good_story["visit"][0].replace("Коврай</a>", "Ковраї</a>")]}
        build_state(reviewed_story=old_story, current_story=tampered)
    elif fault == "changed sentence":
        tampered = {**base_good_story, "visit": [base_good_story["visit"][0].replace("Інше речення.", "Нове речення.")]}
        build_state(reviewed_story=old_story, current_story=tampered)
    elif fault == "unlisted link":
        tampered = {
            **base_good_story,
            "visit": [base_good_story["visit"][0].replace("https://keep.example.org/one", "https://sneak.example.org/two")],
        }
        build_state(reviewed_story=old_story, current_story=tampered)
    elif fault == "link not in file":
        reviewed_digest = _digest(PERSON, {LIFE: json.dumps(old_story, ensure_ascii=False).encode(), img_path: b"WEBP-ORIG"})
        current_digest = _digest(PERSON, {LIFE: json.dumps(base_good_story, ensure_ascii=False).encode(), img_path: b"WEBP-ORIG"})
        build_state(
            reviewed_story=old_story,
            current_story=base_good_story,
            repairs=[{
                "date": "2026-12-30",
                "before_sha256": reviewed_digest,
                "after_sha256": current_digest,
                "links": [
                    {"old": OLD_LINK, "new": NEW_LIVE, "reason": REASON},
                    {"old": "https://absent.example.org/old", "new": "https://absent.example.org/new", "reason": REASON},
                ],
            }],
        )
    elif fault == "second changed file":
        build_state(
            reviewed_story=old_story,
            current_story=base_good_story,
            extra_current={img_path: b"WEBP-TAMPERED"},
            extra_base={img_path: b"WEBP-TAMPERED"},
        )
    elif fault == "damaged repair file":
        build_state(reviewed_story=old_story, current_story=base_good_story, receipt_bytes=b"{not json")
    elif fault == "invalid repair schema":
        bad = json.dumps({"schema": "wrong.v1", "page": PERSON, "repairs": []}).encode()
        build_state(reviewed_story=old_story, current_story=base_good_story, receipt_bytes=bad)
    elif fault == "missing repair file":
        build_state(reviewed_story=old_story, current_story=base_good_story, receipt_bytes=b"")
    elif fault == "made-up unpublished repair":
        # Valid receipt and link-only diff on read, but NOT on deployed base; dead link also fails link_only_repair.
        monkeypatch.setattr(proof, "_check_link_answers", lambda *_a, **_k: (False, "HTTP 404"))
        build_state(reviewed_story=old_story, current_story=base_good_story, base_story=old_story, base_receipt_bytes=None)
    elif fault == "wrong receipt digest":
        build_state(
            reviewed_story=old_story,
            current_story=base_good_story,
            repairs=[{
                "date": "2026-12-30",
                "before_sha256": "0" * 64,
                "after_sha256": "1" * 64,
                "links": [{"old": OLD_LINK, "new": NEW_LIVE, "reason": REASON}],
            }],
        )
    elif fault == "hidden on base":
        hidden_old = {**old_story, "published": False}
        hidden_new = {**base_good_story, "published": False}
        build_state(reviewed_story=hidden_old, current_story=hidden_new, base_story=hidden_new)
    elif fault == "teacher record changed":
        build_state(
            reviewed_story=old_story,
            current_story=base_good_story,
            changed_paths_override=[LIFE, teacher_path],
        )

    assert proof.main(["--page", PERSON]) == 1, fault
    out = capsys.readouterr().out
    if fault == "made-up unpublished repair":
        assert f"{PERSON}  link_repair  missing" in out, out
    else:
        assert f"{PERSON}  final_read  missing  changed since review" in out, out
        assert f"{PERSON}  ukrainian_review  missing  changed since review" in out, out
