"""Repair of a few judged sentences on an old public life, without a full new preparation (#14792)."""

from __future__ import annotations

import copy
import json
import re
from contextlib import contextmanager
from html import escape

import pytest

from lu_machinery.api import page_history
from lu_machinery.ops import page_proof as proof
from lu_machinery.review import closeout_cli
from tests.ops.test_page_proof_links import (
    BASE,
    HEAD,
    NEW_ARCHIVE,
    OLD_LINK,
    REASON,
    _built_html,
    _digest,
    _setup_tree,
    _sha,
    _simple_extractor,
    _write_dist,
)

PAGE = "bio/ivan-franko"
STORY = "site/src/data/bio/entries/ivan-franko/entry.json"
RECEIPT = "plans/text-repairs/bio/ivan-franko.json"
LINK_RECEIPT = "plans/link-repairs/bio/ivan-franko.json"
INDEX = f"site/page-versions/{PAGE}/index.json"

AUSTRIA = ("Ця земля належала тоді до Австрії.", "Ця земля належала тоді Австрії.")
SONNET = ("У 1874 р. Франко надрукував перший сонет.",
          "У 1874 р. Франко надрукував перший сонет. Журнал звався «Друг». Його читали у Львові.")
STOP = ("1648–1659 · Кальник", "1649–1659 · Кальник")
GOOD = [AUSTRIA, SONNET, STOP]
WITNESS = "Лист до Драгоманова він написав 1890 року."
YEAR = "1877 Франка заарештували. Три центи ↗"


def _story():
    return {
        "published": True,
        "whats_new": {"published": "2026-12-19T15:26:57Z", "uk": "Франко"},
        "title": "Іван Франко", "role": "Письменник", "period": "1856–1916",
        "opening": {"file": "young", "alt": "Іван Франко", "caption": "Іван Франко. Дрогобич"},
        "chapters": [{"number": "I", "title": "Два зошити", "paragraphs": [
            {"n": 1, "text": ["Яків був ковалем. Ця земля належала тоді до Австрії. У батьковій ", {"word": 0, "label": "кузні"},
                              " горів вогонь."], "evidenceRefs": ["2"]},
            {"n": 2, "text": ["У 1874 р. Франко надрукував перший сонет. Він учився у Дрогобичі. Згодом він переїхав до Львова."],
             "evidenceRefs": ["3"]},
            {"n": 3, "text": [" ".join(f"Це речення має число {n}." for n in range(1, 13))], "evidenceRefs": ["3"],
             "evidence": "Франко згадує школу. Том 1."},
        ]}],
        "stops": [{"paragraph": 1, "pin": 2, "town": "Дрогобич", "date": "1864", "map": 0, "approx": False},
                  {"paragraph": 2, "pin": 5, "town": "Кальник", "date": "1648–1659", "map": 0, "approx": False}],
        "glossary": [{"word": "кузня", "meaning": "Майстерня, де кують метал.", "source": "СУМ-20"}],
        "years": [{"paragraph": 1, "date": "1856", "event": "Народився Іван Франко.", "link": "Два зошити ↗"},
                  {"paragraph": 2, "date": "1877", "event": "Франка заарештували.", "link": "Три центи ↗"}],
        "witness": ['<ul>\n<li>Лист до Драгоманова він написав 1890 року.</li>\n<li>Про суд є '
                    '<a href="https://example.org/a">запис</a> <a href="#e2">2</a>.</li>\n</ul>'],
        "media": ['<a class="record" href="https://example.org/talk"><div>Розмова про Франка</div></a>'],
    }


def _page(story):
    """The parts of the site's StoryReader that a repair can meet."""
    def passage(parts):
        text = "".join(escape(part) if isinstance(part, str) else
                       f'<button class="word" data-word="{part["word"]}">{part["label"]}</button>' for part in parts)
        return re.sub(r"(<button[^>]*>[^<]*</button>[,.])", r'<span class="word-bound">\1</span>', text)

    def data(value):
        return escape(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    chapters = "".join(
        f'<section id="ch1"><h2>{c["title"]}</h2>' + "".join(
            f'<div class="par" id="a{p["n"]}"><a class="fn" href="#e{p["evidenceRefs"][0]}" '
            f'data-e="{",".join(p["evidenceRefs"])}">{p["n"]}</a><p>{passage(p["text"])}</p></div>' for p in c["paragraphs"])
        + "</section>" for c in story["chapters"])
    years = "".join(f'<li><a href="#a{y["paragraph"]}"><b>{y["date"]}</b>{y["event"]}<small>{y["link"]}</small></a></li>'
                    for y in story["years"])
    notes = "".join(f'<p id="e{p["n"]}"><a class="back" href="#a{p["n"]}">↑ Абзац {p["n"]}</a><span>{p["evidence"]}</span></p>'
                    for c in story["chapters"] for p in c["paragraphs"] if "evidence" in p)
    stops = "".join(f'<li><a href="#a{s["paragraph"]}">{s["date"]} · {s["town"]}</a></li>' for s in story["stops"])
    return (
        f'<!doctype html><html><head><title>{story["title"]}</title></head><body><header>Життєписи</header><main id="main">'
        f'<div class="cover"><div class="era">{story["role"]} <i></i> {story["period"]}</div><h1>{story["title"]}</h1>'
        f'<img src="{story["opening"]["file"]}.webp" alt="{story["opening"]["alt"]}"></div>'
        f'<aside id="atlas" data-stops="{data(story["stops"])}"><span id="town"></span></aside><article>{chapters}</article>'
        f'<ol class="dates">{years}</ol><ol>{stops}</ol><h2 id="witness">Звідки ми це знаємо</h2>{"".join(story["witness"])}'
        f'{"".join(story["media"])}{notes}<dialog id="dictionary" data-words="{data(story["glossary"])}"><p></p></dialog></main>'
        "<footer><small data-page-version>Версія 0.9</small></footer></body></html>"
    )


def _replace(old, new):
    """Change words wherever the story holds them."""
    def change(story):
        for paragraph in story["chapters"][0]["paragraphs"]:
            paragraph["text"] = [part.replace(old, new) if isinstance(part, str) else part for part in paragraph["text"]]
        story["witness"] = [text.replace(old, new) for text in story["witness"]]
    return change


def _repaired(story, *changes):
    story = copy.deepcopy(story)
    for change in changes:
        change(story)
    return story


def _good(story):
    _replace(*AUSTRIA)(story)
    _replace(*SONNET)(story)
    story["stops"][1]["date"] = "1649–1659"


class Case:
    def __init__(self, root, monkeypatch):
        self.root, self.monkeypatch = root, monkeypatch
        self.api = {}
        (root / "tasks").mkdir()

    def run(self, name, sentences, paragraphs, *, model="gemini-4-neon", verdict="ok", must=(), status="done", start=1,
            order=None, answer=None, deleted=(), page=PAGE):
        """A finished run whose order shows the sentences by number and whose answer judges each of them."""
        ids = {text: _sha(text)[:8] for text in sentences}
        order = order if order is not None else "\n".join(
            [f"## The page: {PAGE}", *(f"- [{i}] ({'deleted' if text in deleted else 'chapters 1'}) {text}" for text, i in ids.items()),
             *paragraphs])
        answer = answer if answer is not None else "\n".join(
            [*(json.dumps({"id": i, "verdict": verdict}) for i in ids.values()), json.dumps({"must": list(must)})])
        tasks = self.root / "tasks"
        (tasks / f"{name}.json").write_text(json.dumps({
            "task_id": name, "status": status, "run_nonce": f"nonce-{name}", "page": page, "repo": "public", "model": model,
            "started_at": f"2026-12-29T10:{start:02d}:00Z", "finished_at": f"2026-12-29T10:{start + 1:02d}:00Z",
            "result_sha256": _sha(answer), "prompt_sha256": _sha(order),
        }))
        (tasks / f"{name}.prompt").write_text(order)
        (tasks / f"{name}.result").write_text(answer)
        return {"task": name, "sha256": _sha(answer)}

    def item(self, old, new, comparison, reading):
        item = {"old": old, "new": new, "point": "second reading, point 4", "reading": reading}
        return item if not new else {**item, "authority": "Правопис 2019, § 25", "comparison": comparison}

    def build(self, *, change=_good, pairs=GOOD, entries=None, html=lambda text: text, comparison=None, reading=None,
              edit_receipt=lambda receipt: None, base_files=None, head_files=None, files=None, waiting=True, receipt=True,
              prior=None, version="0.9", review=True, before=None):
        before = before or _story()
        after = _repaired(before, change)
        raw = {name: json.dumps(story, ensure_ascii=False).encode() for name, story in (("old", before), ("new", after))}
        picture = {"site/src/data/bio/entries/ivan-franko/young.webp": b"WEBP"}
        base_inputs, head_inputs = {STORY: raw["old"], **picture}, {STORY: raw["new"], **picture, **(files or {})}
        base_sha, head_sha = _digest(PAGE, base_inputs), _digest(PAGE, head_inputs)

        paragraphs = ["".join(part if isinstance(part, str) else part["label"] for part in p["text"])
                      for p in after["chapters"][0]["paragraphs"]]
        sentences = [part for old, new in pairs for part in
                     ([new[a:b] for a, b in proof._sentences(new)] if new else [old])]
        deleted = [old for old, new in pairs if not new]
        comparison = comparison or self.run("compare", sentences, paragraphs, model="claude-opus-5-6", deleted=deleted)
        reading = reading or self.run("read", sentences, paragraphs, start=3, deleted=deleted)
        groups = entries or [pairs]
        digests = [base_sha, *(_sha(f"step {n}") for n in range(len(groups) - 1)), head_sha]
        document = {"schema": "text-repairs.v1", "page": PAGE, "repairs": [*copy.deepcopy(prior or []), *(
            {"date": "2026-12-29", "before_sha256": digests[n], "after_sha256": digests[n + 1],
             "sentences": [self.item(old, new, comparison, reading) for old, new in group]} for n, group in enumerate(groups))]}
        edit_receipt(document)

        def index(date, sha, number):
            return json.dumps({"schema": "page-versions.v1", "page": PAGE, "kept": [], "selected": {
                "version": number, "date": date, "change": "Corrected a few sentences.", "sha256": sha}}).encode()

        waits = json.dumps({PAGE: "a" * 64} if waiting else {"bio/vasyl-stus": "a" * 64}).encode()
        base = {**base_inputs, INDEX: index("2026-12-26", base_sha, "0.9"), proof.BEFORE_CHECK: waits, **(base_files or {})}
        head = {**head_inputs, INDEX: index("2026-12-29", head_sha, version), proof.BEFORE_CHECK: waits, **(head_files or {})}
        if prior:
            base[RECEIPT] = json.dumps({**document, "repairs": prior}).encode()
        if receipt:
            head[RECEIPT] = json.dumps(document, ensure_ascii=False).encode()
        self.head_sha, self.base_sha, self.document = head_sha, base_sha, document

        dists = []
        for name, text, inputs in (("public", _page(before), base_inputs), ("new", html(_page(after)), head_inputs)):
            folder = self.root / name / PAGE
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "index.html").write_text(text)
            for path, data in inputs.items():
                (folder / path.rsplit("/", 1)[1]).write_bytes(data)
            dists.append(self.root / name)

        @contextmanager
        def pair(*_):
            yield dists

        self.monkeypatch.setattr(proof, "_build_page_pair", pair)
        api = self.api
        api.update({"commits/main": {"sha": HEAD}, "deployments?environment=github-pages&per_page=100": [{"id": 1, "sha": BASE}],
                    "deployments/1/statuses?per_page=100": [{"state": "success"}]})
        _setup_tree(api, BASE, base)
        _setup_tree(api, HEAD, head)
        changed = [{"filename": path, "status": "modified"} for path in sorted(head) if base.get(path) != head[path]]
        api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": changed}
        api["pulls/50"] = {"number": 50, "head": {"sha": HEAD}, "changed_files": len(changed), "merge_commit_sha": HEAD}
        api["pulls/50/files?per_page=100&page=1"] = changed
        api[f"commits/{HEAD}/pulls"] = [api["pulls/50"]]
        self.monkeypatch.setattr(proof, "github", lambda *_: api.get)
        self.approve(review)

    def approve(self, review):
        """The review of record of this head. It attests that an OpenAI model wrote the change."""
        self.run("review", [], [], order="Review.", answer="VERDICT: APPROVE", start=9)
        path = self.root / "tasks/review.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "page": None, "worktree_base_sha": HEAD, "pr": 50,
                                    "review_profile": "ukrainian", "model": "gemini-4-neon-high"}))
        body = (f"### Cross-family review\nReview profile: ukrainian\nSources MCP calls: 1\nhead: {HEAD}\n"
                "Reviewer family: google\nVERDICT: APPROVED\nReviewer model: gemini-4-neon-high\nReviewer effort: high\n"
                "Authored by: gpt-6.3-astra\nTask id: review\n\n"
                f"<!-- cf-verdict v1 sha={HEAD} task=review started=2026-12-29T10:09:00.000000Z verdict=APPROVED "
                "model=gemini-4-neon-high family=google review_profile=ukrainian sources_calls=1 effort=high -->")
        comment = {"body": body, "user": {"login": "seat"}, "author_association": "MEMBER", "id": 999,
                   "created_at": "2026-12-29T10:11:00Z", "updated_at": "2026-12-29T10:11:00Z",
                   "html_url": "https://github.com/unit/public/pull/50#issuecomment-999"}
        self.monkeypatch.setattr(closeout_cli, "load_pull_request_comments", lambda *_: ([comment] if review else [], "seat"))


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(proof, "batch_state_dir", lambda: tmp_path)
    monkeypatch.setattr(proof, "product_root", lambda: tmp_path)
    monkeypatch.setattr(proof, "SITE", "unit/public")
    monkeypatch.setattr(proof.page_life, "collect_git_file_index", lambda _, paths: (True, {paths[0]: {"sha": HEAD}}, {}))
    monkeypatch.setattr(proof, "local_changes", lambda *_: [])
    return Case(tmp_path, monkeypatch)


def _refused(capsys, *names):
    assert proof.main(["--pr", "50"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and lines[0].startswith(f"{PAGE}  text_repair  missing  ")
    for name in names:
        assert name in lines[0]


def _accepted(capsys, count):
    assert proof.main(["--pr", "50"]) == 0
    out = capsys.readouterr().out
    assert f"{PAGE}  text_repair  proved  {count} sentence(s) repaired on 2026-12-29" in out
    assert f"{PAGE}  version  proved  0.9" in out and f"{PAGE}  ukrainian_review  proved" in out


def test_listed_sentences_go_public_and_the_page_keeps_its_version(case, capsys):
    """A corrected, a grown and a map sentence pass, at the pull request and at publication."""
    case.build()
    _accepted(capsys, 3)
    assert proof.publication(None, case.root, {}) == (HEAD, None)
    saved = page_history.read(case.root, PAGE)["publication"]
    assert saved["verdict"] == "proved" and "teacher_read" not in saved["steps"]


def test_one_run_can_compare_and_read(case, capsys):
    sentences = [part for _, new in GOOD for part in (new[a:b] for a, b in proof._sentences(new))]
    story = _repaired(_story(), _good)
    both = case.run("both", sentences, [story["chapters"][0]["paragraphs"][0]["text"][0] + "кузні горів вогонь.",
                                        story["chapters"][0]["paragraphs"][1]["text"][0]])
    case.build(comparison=both, reading=both)
    _accepted(capsys, 3)


def test_an_order_can_stand_in_an_attached_file(case, capsys):
    """The prompt names the order by its SHA-256, as for a source comparison."""
    case.build()
    prompt = (case.root / "tasks/read.prompt").read_text()
    order = case.root / "order.md"
    order.write_text(prompt)
    named = f"Read the attached order {_sha(prompt)}."
    path = case.root / "tasks/read.json"
    size = len(prompt.encode())
    path.write_text(json.dumps({
        **json.loads(path.read_text()), "prompt_sha256": _sha(named), "write_boundary": {"inputs": [{"sha256": _sha(prompt)}]},
        "options": {"inputs": json.dumps([{"sha256": _sha(prompt), "bytes": size, "path": str(order)}])}}))
    (case.root / "tasks/read.prompt").write_text(named)
    _accepted(capsys, 3)
    order.write_text(prompt + "\n")
    _refused(capsys, "run read", "does not show")


def _drop_year(story):
    del story["years"][1]


def _drop_witness(story):
    story["witness"] = [story["witness"][0].replace(f"<li>{WITNESS}</li>\n", "")]


@pytest.mark.parametrize(("change", "gone"), [
    (_replace(" Він учився у Дрогобичі.", ""), "Він учився у Дрогобичі."),
    (_drop_witness, WITNESS),
    (_drop_year, YEAR),
], ids=["a sentence", "a list item", "a year with its jump to the paragraph"])
def test_a_deletion_needs_a_reading_and_no_comparison(case, capsys, change, gone):
    case.build(change=change, pairs=[(gone, "")])
    assert "comparison" not in case.document["repairs"][0]["sentences"][0]
    _accepted(capsys, 1)


def _many(first, last):
    """Change these numbered sentences. Return the change and its pairs."""
    pairs = [(f"Це речення має число {n}.", f"Це речення носить число {n}.") for n in range(first, last + 1)]

    def change(story):
        for old, new in pairs:
            _replace(old, new)(story)
    return change, pairs


def test_more_than_ten_sentences_need_several_pull_requests(case, capsys):
    """An eleventh sentence in one entry is refused. It can follow when the first ten are public."""
    change, pairs = _many(1, 11)
    case.build(change=change, pairs=pairs)
    _refused(capsys, "11 sentences", "10")
    change, pairs = _many(1, 10)
    case.build(change=change, pairs=pairs)
    _accepted(capsys, 10)
    public, published = _repaired(_story(), change), case.document["repairs"]
    change, pairs = _many(11, 12)
    case.build(before=public, change=change, pairs=pairs, prior=published)
    _accepted(capsys, 2)


def test_one_pull_request_brings_one_entry(case, capsys):
    """Nobody can check a state between two new entries: here its digest belongs to no page, and twelve sentences changed."""
    change, pairs = _many(1, 12)
    case.build(change=change, pairs=pairs, entries=[pairs[:10], pairs[10:]])
    _refused(capsys, "2 new entries", "publish the first")


def _repeats(story):
    story["chapters"][0]["paragraphs"][2]["text"] = [" ".join(["Це повторення."] * 11)]


def test_a_sentence_that_stands_twice_is_refused(case, capsys):
    """One listed pair would change every place where the page data hold its old text."""
    pair = ("Це повторення.", "Це заміна.")
    case.build(before=_repaired(_story(), _repeats), change=_replace(*pair), pairs=[pair])
    _refused(capsys, pair[0], "11 times", "new edition")
    # Changing only one of two places is no better, and the second one may stand in another field.
    second = _repaired(_story(), lambda story: story.update(world=[f"<p>{AUSTRIA[0]}</p>"]))
    case.build(before=second)
    _refused(capsys, AUSTRIA[0], "2 times")


OTHER_PAGE = "a2/lesson-01"


def test_a_link_repair_of_another_page_waits_for_its_own_pull_request(case, capsys):
    source, receipt = f"site/src/content/docs/{OTHER_PAGE}.md", f"plans/link-repairs/{OTHER_PAGE}.json"
    old, new = ({source: f"---\ntitle: Page\npublished: true\n---\n[Коврай]({link})\n".encode()} for link in (OLD_LINK, NEW_ARCHIVE))
    repairs = [{"date": "2026-12-28", "before_sha256": _digest(OTHER_PAGE, old), "after_sha256": _digest(OTHER_PAGE, new),
                "links": [{"old": OLD_LINK, "new": NEW_ARCHIVE, "reason": REASON}]}]
    case.build(base_files=old, head_files={**new, receipt: json.dumps(
        {"schema": "link-repairs.v1", "page": OTHER_PAGE, "repairs": repairs}).encode()})
    dists = [_write_dist(case.root / name, OTHER_PAGE, _built_html(href=link))
             for name, link in (("public", OLD_LINK), ("new", NEW_ARCHIVE))]
    lives = proof._build_page_pair

    @contextmanager
    def pair(page, *rest):
        if page == OTHER_PAGE:
            yield dists
        else:
            with lives(page, *rest) as found:
                yield found

    case.monkeypatch.setattr(proof, "_build_page_pair", pair)
    case.monkeypatch.setattr(proof, "_extract_built_pages", _simple_extractor)
    assert proof.main(["--pr", "50"]) == 1
    out = capsys.readouterr().out
    assert f"{OTHER_PAGE}  link_repair  proved" in out
    line = next(line for line in out.splitlines() if line.startswith(PAGE))
    assert line.startswith(f"{PAGE}  text_repair  missing  ") and receipt in line and "own pull request" in line


def _around(name, value):
    return f'<span class="word-x" {name}="{value}">{WITNESS}</span>'


HIDDEN = {
    "hidden by style": (WITNESS, _around("style", "display:none")),
    "script on a click": (WITNESS, _around("onclick", "alert(1)")),
    "declaration": (WITNESS, WITNESS + "<!secret payload>"),
    "document type": (WITNESS, WITNESS + "<!DOCTYPE secret payload>"),
    "processing instruction": (WITNESS, WITNESS + "<?secret payload?>"),
    "character data": (WITNESS, WITNESS + "<![CDATA[secret payload]]>"),
    "comment": (WITNESS, "<!-- secret payload -->" + WITNESS),
    "comment written as an end tag": (WITNESS, WITNESS + "</#secret payload>"),
    "comment between two items": ("</li>\n<li>Про", "</li><!-- secret payload -->\n<li>Про"),
    "layout class of the word cards": (WITNESS, f'<span class="word-bound">{WITNESS}</span>'),
    "element without attributes": (WITNESS, f"<span>{WITNESS}</span>"),
    "hidden item": (f"<li>{WITNESS}", f"<li hidden>{WITNESS}"),
    "second attribute of a link": ('<a href="#e2">', '<a href="#e2" onclick="alert(1)">'),
    "empty element": (WITNESS, WITNESS + '<i class="secret"></i>'),
    "template": (WITNESS, WITNESS + "<template>secret</template>"),
    "script": ("</ul>", "</ul><script>alert(1)</script>"),
    "style sheet": ("</ul>", "</ul><style>li{display:none}</style>"),
    "end tag without a start": (WITNESS, WITNESS + "</p>"),
}


@pytest.mark.parametrize(("old", "new"), HIDDEN.values(), ids=HIDDEN)
def test_nothing_hidden_comes_with_a_repair(case, capsys, old, new):
    """The receipt is good and lists nothing of this. The story file and, alone, the built page are refused."""
    def plant(text):
        assert text.count(old) == 1
        return text.replace(old, new)

    case.build(change=_with(lambda story: story.update(witness=[plant(story["witness"][0])])))
    _refused(capsys)
    if "word-bound" not in new:  # The site itself puts this class around a word card with its comma.
        case.build(html=plant)
        _refused(capsys)


@pytest.mark.parametrize("new", [f"{WITNESS}</li onclick=x>", f"{WITNESS}</li><li", f"{WITNESS}</>"],
                         ids=["attribute of an end tag", "broken tag", "empty end tag"])
def test_markup_that_a_parser_skips_is_refused(case, capsys, new):
    case.build(change=_with(_replace(f"{WITNESS}</li>", new)))
    _refused(capsys)


def test_markup_cannot_move_beside_an_unlisted_sentence(case, capsys):
    """The same words and the same elements, but the emphasis or the empty element stands somewhere else."""
    for old, new in (("<b>він</b> писав, і він жив.", "він писав, і <b>він</b> жив."), ("Він <i></i>писав.", "<i></i>Він писав.")):
        start = _repaired(_story(), lambda story, old=old: story.update(world=[f"<p>{old}</p>"]))
        case.build(before=start, change=_with(lambda story, new=new: story.update(world=[f"<p>{new}</p>"])))
        _refused(capsys)


def test_a_number_is_no_yes_or_no(case, capsys):
    """Python holds 0 and False for equal, a page does not."""
    case.build(change=_with(lambda story: story["stops"][0].update(approx=0)))
    _refused(capsys, "approx")
    case.build(change=_with(lambda story: story["opening"].update(width=1.0)), before=_repaired(
        _story(), lambda story: story["opening"].update(width=1)))
    _refused(capsys, "opening")


def _with(*more):
    def change(story):
        _good(story)
        for one in more:
            one(story)
    return change


def _heading(story):
    story["chapters"][0]["title"] = "Три зошити"


def _header_date(story):
    story["period"] = "1856–1915"


def _picture(story):
    story["opening"]["alt"] = "Франко"


def _recording(story):
    story["media"] = [story["media"][0].replace("Розмова", "Бесіда")]


def _new_item(story):
    story["witness"] = [story["witness"][0].replace("\n</ul>", "\n<li>Є ще один лист.</li>\n</ul>")]


def _new_card(story):
    story["glossary"].append({"word": "сонет", "meaning": "Вірш.", "source": "СУМ-20"})


def _reference(story):
    story["chapters"][0]["paragraphs"][0]["evidenceRefs"] = ["3"]


def _pin(story):
    story["stops"][1]["pin"] = 6


@pytest.mark.parametrize(("change", "names"), [
    (_with(_replace("Він учився у", "Він навчався у")), ["«Він учився у Дрогобичі.»", "does not list it"]),
    (_with(_heading), ["heading", "new edition"]),
    (_with(_header_date), ["period", "new edition"]),
    (_with(_picture), ["opening", "new edition"]),
    (_with(_recording), ["media", "new edition"]),
    (_with(_replace("https://example.org/a", "https://example.org/b")), ["link", "запис"]),
    (_with(_reference), ["a reference", "new edition"]),
    (_with(_replace('<a href="#e2">2</a>', '<a href="#e3">3</a>')), ["«Про суд є запис 2.»"]),
    (_with(_new_item), ["list item", "new edition"]),
    (_with(_new_card), ["word card", "new edition"]),
    (_with(_pin), ["pin"]),
    (_with(_drop_witness), [WITNESS[:20], "deletion"]),
], ids=["unlisted word", "heading", "date in the header", "picture", "label of a recording", "changed link", "note of a paragraph",
        "note number in a text", "new list item", "new word card", "place of a pin", "unlisted deletion"])
def test_a_change_of_the_story_that_is_no_listed_sentence_is_refused(case, capsys, change, names):
    case.build(change=change)
    _refused(capsys, *names)


NOTED = "Про суд є запис 2."


@pytest.mark.parametrize(("change", "pair", "name"), [
    (_with(_heading), ("Два зошити", "Три зошити"), "new edition"),
    (_with(_header_date), ("1856–1916", "1856–1915"), "new edition"),
    (_with(_new_item), ("Є ще один лист.", ""), "new edition"),
    (_with(_replace('<a href="#e2">2</a>', '<a href="#e3">3</a>')), (NOTED, "Про суд є запис 3."), NOTED),
    (_with(_replace('<a href="#e2">2</a>', '<a href="#e2">3</a>')), (NOTED, "Про суд є запис 3."), NOTED),
    (_with(_replace(">запис</a>", ' title="x">допис</a>')), (NOTED, "Про суд є допис 2."), NOTED),
    (_with(_replace('Про суд є <a href="https://example.org/a">запис</a>', '<a href="https://example.org/a">Про цей суд</a> є запис')),
     (NOTED, "Про цей суд є запис 2."), NOTED),
    (_with(_replace('<li>Про суд є <a href="https://example.org/a">запис</a> <a href="#e2">2</a>.</li>\n', "")), (NOTED, ""), NOTED),
], ids=["heading", "date in the header", "new list item", "note number and its link", "note number", "link", "moved link",
        "list item with an outside link"])
def test_a_listing_does_not_open_what_is_no_sentence(case, capsys, change, pair, name):
    case.build(change=change, pairs=[*GOOD, pair])
    _refused(capsys, name)


def test_words_of_a_link_can_be_corrected_in_their_place(case, capsys):
    case.build(change=_with(_replace(">запис</a>", ">допис</a>")), pairs=[*GOOD, (NOTED, "Про суд є допис 2.")])
    _accepted(capsys, 4)


CARD = "У батьковій кузні горів вогонь."


@pytest.mark.parametrize(("parts", "new"), [
    (["У батьковій ", {"word": 0, "label": "кузні"}, " палав вогонь."], "У батьковій кузні палав вогонь."),
    (["У батька, у ", {"word": 0, "label": "кузні"}, ", горів вогонь."], "У батька, у кузні, горів вогонь."),
    (["У батьковій майстерні горів вогонь."], "У батьковій майстерні горів вогонь."),
], ids=["card stays", "card gets a comma", "card goes"])
def test_a_sentence_with_a_word_card_can_be_corrected(case, capsys, parts, new):
    def change(story):
        text = story["chapters"][0]["paragraphs"][0]["text"]
        story["chapters"][0]["paragraphs"][0]["text"] = [text[0].removesuffix("У батьковій ") + parts[0], *parts[1:]]

    case.build(change=change, pairs=[(CARD, new)])
    _accepted(capsys, 1)


@pytest.mark.parametrize("word", [{"word": 1, "label": "кузні"}, {"word": 0, "label": "кузні", "style": "display:none"}],
                         ids=["another card", "more on the card"])
def test_a_corrected_sentence_brings_no_word_card(case, capsys, word):
    def change(story):
        story["chapters"][0]["paragraphs"][0]["text"][1:] = [word, " палав вогонь."]

    case.build(change=change, pairs=[(CARD, "У батьковій кузні палав вогонь.")])
    _refused(capsys, "word card", CARD)


def test_the_first_sentence_of_a_note_is_not_joined_to_its_way_back(case, capsys):
    """The page prints «↑ Абзац 3» directly before the words of the note."""
    def note(story):
        story["chapters"][0]["paragraphs"][2]["evidence"] = "Франко згадує гімназію. Том 1."

    case.build(change=note, pairs=[("Франко згадує школу.", "Франко згадує гімназію.")], reading=case.run(
        "note", ["Франко згадує гімназію."], ["Франко згадує гімназію. Том 1."]), comparison=case.run(
        "source", ["Франко згадує гімназію."], ["Франко згадує гімназію. Том 1."], model="claude-opus-5-6"))
    _accepted(capsys, 1)


def test_another_file_of_the_new_build_cannot_change(case, capsys):
    """The page names the same picture, but the build holds another one."""
    case.build()
    (case.root / "new" / PAGE / "young.webp").write_bytes(b"OTHER")
    _refused(capsys, "picture")


@pytest.mark.parametrize(("old", "new", "names"), [
    ("Згодом він", "Пізніше він", ["«Згодом він переїхав до Львова.»"]),
    ("</article>", '<img src="young.webp" alt="Франко"></article>', ["new edition"]),
    ('src="young.webp"', 'src="other.webp"', ["picture"]),
    ("https://example.org/a", "https://example.org/b", ["link"]),
    ('href="#e2" data-e="2"', 'href="#e3" data-e="2"', ["reference"]),
    ('<a href="#e2">2</a>', '<a href="#e2">3</a>', ["«Про суд є запис 2.»"]),
    ('<a href="#e2">2</a>', "2", ["a reference", "«Про суд є запис 2.»"]),
    ("<h2>Два зошити</h2>", "<h2>Три зошити</h2>", ["heading"]),
    ("Письменник <i>", "Поет <i>", ["header"]),
    ("Розмова про", "Бесіда про", ["«Розмова про Франка»"]),
    ("<title>Іван Франко", "<title>Франко", ["title"]),
    ("<header>Життєписи", "<header>Життя", ["around"]),
    ("</ol><ol>", "<li>1900 Нове.</li></ol><ol>", ["list item", "new edition"]),
    ("Він учився", "<i>Він</i> учився", ["«Він учився у Дрогобичі.»"]),
], ids=["word", "new picture", "picture", "link", "note of a paragraph", "note number", "note without its link", "heading",
        "header", "label of a recording",
        "title", "shared template", "list item", "emphasis"])
def test_the_built_page_itself_is_compared(case, capsys, old, new, names):
    """The story file is good, but the new page differs from the public one in something that nobody listed."""
    def html(text):
        assert text.count(old) >= 1
        return text.replace(old, new, 1)

    case.build(html=html)
    _refused(capsys, *names)


@pytest.mark.parametrize(("change", "pairs", "names"), [
    (_good, [*GOOD, ("Яків був ковалем.", "Яків був славним ковалем.")], ["«Яків був ковалем.»", "not a changed sentence"]),
    (_good, [("Ця земля належала тоді до Австрії. У батьковій кузні горів вогонь.",
              "Ця земля належала тоді Австрії. У батьковій кузні горів вогонь."), *GOOD[1:]], ["more than one sentence"]),
    (_with(_replace("у Львові.", "у Львові. Він любив його.")),
     [AUSTRIA, (SONNET[0], SONNET[1] + " Він любив його."), STOP], ["adds more than 2"]),
    (_good, [(AUSTRIA[0], "Ця земля належала Австрії."), *GOOD[1:]], [AUSTRIA[0], "differ from the receipt"]),
], ids=["listed but unchanged", "two sentences as one", "three added sentences", "other words than listed"])
def test_a_listed_pair_must_be_one_sentence_that_changed_so(case, capsys, change, pairs, names):
    case.build(change=change, pairs=pairs)
    _refused(capsys, *names)


SHOWN = [part for _, new in GOOD for part in (new[a:b] for a, b in proof._sentences(new))]
AROUND = ["Яків був ковалем. Ця земля належала тоді Австрії. У батьковій кузні горів вогонь.",
          f"{SONNET[1]} Він учився у Дрогобичі. Згодом він переїхав до Львова."]


@pytest.mark.parametrize("claimed", ["comparison", "reading"])
@pytest.mark.parametrize(("run", "names"), [
    ({"model": "gpt-6.3-astra"}, ["wrote the repair"]),
    ({"sentences": ["Зовсім інший текст."], "paragraphs": []}, ["does not show", "«Яків був ковалем. Ця земля належала тоді Австрії."]),
    ({"sentences": SHOWN[1:]}, ["does not ask", SHOWN[0]]),
    ({"paragraphs": AROUND[1:]}, ["does not show", "«Яків був ковалем. Ця земля належала тоді Австрії."]),
    ({"verdict": "wrong"}, ["did not approve", SHOWN[0]]),
    ({"must": [{"place": "1", "issue": "wrong case"}]}, ["required point", SHOWN[0]]),
    ({"answer": "I read it."}, [SHOWN[0]]),
    ({"answer": '{"must": ['}, ["unreadable line"]),
    ({"status": "failed"}, ["did not finish"]),
], ids=["company of the writer", "another text", "sentence without a number", "no paragraph around it", "fault", "required point", "no answer",
        "broken answer", "unfinished run"])
def test_a_run_that_proves_nothing_is_refused(case, capsys, claimed, run, names):
    options = {"sentences": SHOWN, "paragraphs": AROUND, "model": "claude-opus-5-6", **run}
    claim = case.run("other", options.pop("sentences"), options.pop("paragraphs"), **options)
    case.build(**{claimed: claim})
    _refused(capsys, "run other", *names)


def _order(*lines, page=PAGE):
    return "\n".join([f"## The page: {page}", *lines])


def _answer(*replies):
    return "\n".join(json.dumps(reply, ensure_ascii=False) for reply in replies)


CLEAN = {"must": []}
SCHOOL = "Він учився у Дрогобичі."
LAST = "Згодом він переїхав до Львова."
FIRST, ONE = "11111111", {"id": "11111111", "must": []}
S1, S2, S3 = SHOWN[1:4]


@pytest.mark.parametrize(("pair", "order", "answer", "options"), [
    # Shown by the review of c664527c50dc.
    ((WITNESS, ""), _order(f"- [{FIRST}] {WITNESS}", page="bio/other-life"), _answer(CLEAN), {"page": None}),
    ((SCHOOL, ""), _order(f"- [{FIRST}] {SCHOOL}", f"{SONNET[0]} {SCHOOL} {LAST}"), _answer(CLEAN), {}),
    (SONNET, _order(f"- [{FIRST}] {S1}", AROUND[1]), _answer(ONE, {"id": "22222222", "must": ["S2 has a fatal factual error"]}), {}),
    (AUSTRIA, _order(f"- [{FIRST}] {AUSTRIA[1]}", AROUND[0]), _answer({"id": "note-1", "must": ["Wrong case on Austria"]}, CLEAN), {}),
    # The same class.
    ((WITNESS, ""), f"- [{FIRST}] (deleted) {WITNESS}", _answer(CLEAN), {"page": None}),
    ((WITNESS, ""), _order(f"- [{FIRST}] (witness 1) {WITNESS}"), _answer(CLEAN), {}),
    ((LAST, ""), _order(f"- [{FIRST}] (deleted) {LAST}", f"{SONNET[0]} {SCHOOL} {LAST}"), _answer(CLEAN), {}),
    ((WITNESS, ""), _order(f"- [{FIRST}] (deleted) {WITNESS}", _order("Інша сторінка.", page="bio/other-life")), _answer(CLEAN),
     {"page": None}),
    (SONNET, _order(f"- [{FIRST}] {S1}", AROUND[1]), _answer(ONE), {}),
    (SONNET, _order(f"- [{FIRST}] {S1}", f"- [22222222] {S2}", f"- [33333333] {S3}", AROUND[1]),
     _answer(ONE, {"id": "22222222", "must": []}), {}),
    (AUSTRIA, _order(f"- [{FIRST}] {AUSTRIA[1]}", "- [22222222] Яків був ковалем.", AROUND[0]),
     _answer(ONE, {"id": "22222222", "must": ["Now it contradicts the next sentence"]}), {}),
    (AUSTRIA, _order(f"- [{FIRST}] {AUSTRIA[1]}", AROUND[0]), _answer({"id": None, "must": []}), {}),
    (AUSTRIA, _order(f"- [{FIRST}] {AUSTRIA[1]}", AROUND[0]), '[{"must": ["Wrong case on Austria"]}]\n' + _answer(CLEAN), {}),
], ids=["another page", "paragraph before the deletion", "point on a sentence without a number", "point with an unknown number",
        "no page at all", "whole item before its deletion", "last sentence before its deletion", "order for two pages",
        "added sentences without a number", "a sentence without an answer", "point on the sentence beside it", "empty number",
        "point in a list"])
def test_a_reading_of_something_else_proves_nothing(case, capsys, pair, order, answer, options):
    change = _drop_witness if pair[0] == WITNESS else _replace(" " + pair[0], "") if not pair[1] else _replace(*pair)
    case.build(change=change, pairs=[pair], reading=case.run("other", [], [], order=order, answer=answer, **options))
    _refused(capsys, "run other")


@pytest.mark.parametrize("lines", [
    [f"- [{FIRST}] Неправда: {AUSTRIA[1]}"],
    [f"- [{FIRST}] {AUSTRIA[1]}", f"- [{FIRST}] Неправда: {AUSTRIA[1]}"],
], ids=["more words on the line", "one number for two texts"])
def test_a_comparison_of_another_sentence_proves_nothing(case, capsys, lines):
    case.build(change=_replace(*AUSTRIA), pairs=[AUSTRIA], comparison=case.run(
        "other", [], [], model="claude-opus-5-6", order=_order(*lines, AROUND[0]), answer=_answer({"id": FIRST, "verdict": "ok"})))
    _refused(capsys, "run other", AUSTRIA[1])


def test_one_order_can_hold_several_pages_when_each_answer_has_a_number(case, capsys):
    """A point on another page is no point on this one, and one line can hold the whole new text of a sentence."""
    order = "\n".join([_order(f"- [{FIRST}] (chapters 1) {SONNET[1]}", AROUND[1]),
                       _order("- [99999999] Інше речення.", "Інше речення.", page="bio/other-life")])
    both = case.run("both", [], [], page=None, order=order, answer=_answer(
        {"id": FIRST, "verdict": "ok", "must": []}, {"id": "99999999", "verdict": "wrong", "must": ["Not this page"]}))
    case.build(change=_replace(*SONNET), pairs=[SONNET], comparison=both, reading=both)
    _accepted(capsys, 1)


@pytest.mark.parametrize(("kind", "order", "answer"), [
    ("comparison", _order(f"- [{FIRST}] {S1}", f"- [22222222] {S2} {S3}", AROUND[1]),
     _answer({"id": FIRST, "verdict": "ok"}, {"id": "22222222", "must": []})),
    ("reading", _order(f"- [{FIRST}] {S1}", f"- [22222222] {S2} {S3}", AROUND[1]),
     _answer(ONE, {"id": "22222222", "verdict": "ok"})),
    ("reading", _order(f"- [{FIRST}] {SONNET[1]}", f"- [22222222] {SCHOOL}", AROUND[1]), _answer(ONE)),
    ("reading", "\n".join([_order(f"- [{FIRST}] {SONNET[1]}", AROUND[1]), _order(f"- [{FIRST}] Інше.", page="bio/other-life")]),
     _answer(ONE)),
    ("reading", "\n".join([_order(f"- [{FIRST}] {SONNET[1]}", f"- [22222222] {SCHOOL}", AROUND[1]),
                           _order("- [22222222] Інше.", page="bio/other-life")]), _answer(ONE, {"id": "22222222", "must": ["Wrong"]})),
], ids=["sentence read but not compared", "sentence compared but not read", "sentence beside it without an answer",
        "one number on two pages", "point on a number of two pages"])
def test_every_numbered_sentence_needs_its_own_answer(case, capsys, kind, order, answer):
    case.build(change=_replace(*SONNET), pairs=[SONNET], **{kind: case.run("other", [], [], order=order, answer=answer)})
    _refused(capsys, "run other")


def test_a_place_cannot_move_into_the_date_of_a_stop(case, capsys):
    """Both print «1648–1659 · Кальник · замок», but the map shows the town alone."""
    def stop(date, town):
        return lambda story: story["stops"][1].update(date=date, town=town)

    case.build(before=_repaired(_story(), stop("1648–1659", "Кальник · замок")), pairs=[AUSTRIA],
               change=lambda story: (_replace(*AUSTRIA)(story), stop("1648–1659 · Кальник", "замок")(story)))
    _refused(capsys, "date")


def test_a_run_must_exist_and_have_given_the_named_answer(case, capsys):
    case.build(reading={"task": "nobody", "sha256": "e" * 64})
    _refused(capsys, "run nobody", "not in the task store")
    case.build(edit_receipt=lambda receipt: receipt["repairs"][0]["sentences"][0]["reading"].update(sha256="e" * 64))
    _refused(capsys, "run read", "another answer")


def test_the_review_of_record_is_still_required(case, capsys):
    case.build(review=False)
    assert proof.main(["--pr", "50"]) == 1
    assert f"{PAGE}  ukrainian_review  missing" in capsys.readouterr().out


@pytest.mark.parametrize(("options", "names"), [
    ({"version": "1.0"}, ["version"]),
    ({"head_files": {f"site/src/data/language-checks/{PAGE}.json": b"{}"}}, ["proof record"]),
    ({"head_files": {f"plans/teacher-reads/{PAGE}.json": b"{}"}}, ["proof record"]),
    ({"base_files": {f"plans/teacher-reads/{PAGE}.json": b"{}"}, "head_files": {f"plans/teacher-reads/{PAGE}.json": b"{}"}},
     ["teacher record"]),
    ({"waiting": False}, ["older than our readings"]),
    ({"files": {"site/src/data/bio/entries/ivan-franko/young.webp": b"OTHER"}}, ["young.webp"]),
    ({"files": {"site/src/data/bio/entries/ivan-franko/new.webp": b"WEBP"}}, ["added or removed"]),
    ({"change": _with(lambda story: story.update(published="yes"))}, ["public"]),
], ids=["version", "language record", "new teacher record", "page with a teacher record", "page outside the old list",
        "picture file", "new file", "not public"])
def test_everything_else_of_the_page_stays(case, capsys, options, names):
    case.build(**options)
    _refused(capsys, *names)


@pytest.mark.parametrize("edit", [
    lambda receipt: receipt.update(schema="text-repairs.v2"),
    lambda receipt: receipt["repairs"][0].update(after_sha256="e" * 64),
    lambda receipt: receipt["repairs"][0]["sentences"][0].pop("point"),
    lambda receipt: receipt["repairs"][0]["sentences"][0].pop("authority"),
    lambda receipt: receipt["repairs"][0]["sentences"][0].pop("comparison"),
    lambda receipt: receipt["repairs"][0]["sentences"][0].pop("reading"),
    lambda receipt: receipt["repairs"][0]["sentences"].append(receipt["repairs"][0]["sentences"][0]),
], ids=["schema", "digest", "no point", "no authority", "no comparison", "no reading", "listed twice"])
def test_an_incomplete_receipt_is_refused(case, capsys, edit):
    case.build(edit_receipt=edit)
    _refused(capsys)


def _entry(before, after):
    run = {"task": "earlier", "sha256": "d" * 64}
    return {"date": "2026-12-27", "before_sha256": before, "after_sha256": after, "sentences": [
        {"old": "Старе.", "new": "Нове.", "point": "1", "authority": "СУМ-20", "comparison": run, "reading": run}]}


def test_the_receipt_is_append_only(case, capsys):
    case.build()
    earlier = _entry("8" * 64, case.base_sha)
    case.build(prior=[earlier])
    _accepted(capsys, 3)
    case.build(prior=[earlier], edit_receipt=lambda receipt: receipt["repairs"][0]["sentences"][0].update(point="2"))
    _refused(capsys, "append")


def _links(before, after):
    return {"date": "2026-12-28", "before_sha256": before, "after_sha256": after, "links": [
        {"old": "https://old.example.org/a", "new": "https://example.org/a", "reason": "The old address is dead."}]}


def test_link_and_text_repairs_can_follow_each_other_but_not_go_public_together(case, capsys):
    def receipt(*rows):
        return json.dumps({"schema": "link-repairs.v1", "page": PAGE, "repairs": rows}).encode()

    case.build()
    link = receipt(_links("9" * 64, case.base_sha))
    case.build(head_files={LINK_RECEIPT: link})
    _refused(capsys, "together")
    # A text repair, a link repair and this text repair, one after the other.
    history = {LINK_RECEIPT: link}
    case.build(prior=[_entry("8" * 64, "9" * 64)], base_files=history, head_files=history)
    _accepted(capsys, 3)
    # The gap in a chain closes only with the other receipt.
    texts = json.dumps({"schema": "text-repairs.v1", "page": PAGE, "repairs": [_entry("8" * 64, "9" * 64)]}).encode()
    chain = receipt(_links("7" * 64, "8" * 64), _links("9" * 64, "6" * 64))
    assert len(proof.parse_link_repairs(PAGE, chain, texts)) == 2
    with pytest.raises(proof.page_state.Invalid):
        proof.parse_link_repairs(PAGE, chain)


def test_a_page_without_a_receipt_still_needs_its_full_proof(case, capsys):
    case.build(receipt=False)
    assert proof.main(["--pr", "50"]) == 1
    out = capsys.readouterr().out
    assert f"{PAGE}  teacher_read  missing" in out and "text_repair" not in out


def test_a_build_that_fails_leaves_the_repair_unknown(case, capsys):
    case.build()

    @contextmanager
    def broken(*_):
        raise OSError("single-page Astro build failed")
        yield

    case.monkeypatch.setattr(proof, "_build_page_pair", broken)
    assert proof.main(["--pr", "50"]) == 2
    out = capsys.readouterr().out
    assert f"{PAGE}  text_repair  unknown" in out and "could not both be built" in out


@pytest.mark.parametrize(("text", "count"), [
    ("У 1874 р. Франко писав. Потім він замовк.", 2),
    ("Про це писав І. Франко у т. 50.", 1),
    ("«Чи так?» Він не знав… 1890 року він написав листа.", 3),
    ("1. Перша стаття.", 1),
    ("1648–1659 · Кальник", 1),
])
def test_sentences_are_counted_as_a_reader_does(text, count):
    assert len(proof._sentences(text)) == count
