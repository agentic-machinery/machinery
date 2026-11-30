"""Refuse a pull request that links no issue, unless it carries the ``no-issue`` label (#1742).

A PR body links an issue when its Markdown prose holds a tracking keyword (close, closes,
closed, fix, fixes, fixed, resolve, resolves, resolved, ref, refs, reference, references),
an optional colon, then ``#N``, ``owner/repo#N`` or ``https://github.com/owner/repo/issues/N``.
Code (fenced, indented and inline), HTML comments and other raw HTML never count, so a
template comment or an example in a code block links nothing. The publisher's pr-create
guard reads PR bodies with the same parser, so both agree on what a link is.

Exceptions: the ``no-issue`` label, and PRs authored by the verified Dependabot account
(login, account id and ``Bot`` type all match). Nothing else exempts a PR. The rule and the
label are documented in agents_extensions/shared/rules/workflow.md, section Merge policy.

The PR's current body, labels and author come from GitHub at run time, not from the event
payload: CI does not run on ``edited`` or ``labeled`` events and a re-run reuses the original
payload, so a link or label added after the PR was opened is seen only by a live read.
"""

from __future__ import annotations

import argparse
import functools
import os
import platform
import re
import sys
from collections.abc import Callable, Mapping
from html.parser import HTMLParser
from pathlib import Path

from lu_machinery.ci._location import module_name
from lu_machinery.common import json_depth
from lu_machinery.review.app_bot_authorship import APP_BOT_ALLOWLIST

EXCEPTION_LABEL = "no-issue"
_DEPENDABOT = next(bot for bot in APP_BOT_ALLOWLIST if bot.login == "dependabot[bot]")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

ISSUE_LINK_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<kw>(?ai:close[sd]?|fix(?:e[sd])?|resolve[sd]?|ref(?:s|erences?)?))(?:[ \t\r\n]*:[ \t\r\n]+|[ \t\r\n]+)"
    r"(?:(?P<url>(?ai:https://github\.com)/(?P<url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?ai:issues)/(?P<url_num>[1-9][0-9]*))"
    r"|(?:(?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#(?P<num>[1-9][0-9]*)))(?!\w)"
)

# The stdlib tokenizer reads raw-text and RCDATA elements, plaintext and comments as HTML5 does from
# CPython 3.14.7 on (3.14.0 lacks the raw-text elements and plaintext; up to 3.14.6 "<!-->" opens a comment).
_TOKENIZER_MIN_PYTHON = (3, 14, 7)
# Elements whose text is never prose: code-like elements, and those whose content an HTML5 tokenizer
# reads as raw text (RAWTEXT, or RCDATA with character references) up to their own end tag; plaintext has none.
_RCDATA_ELEMENTS = frozenset({"textarea", "title"})
_RAW_TEXT_ELEMENTS = frozenset({"style", "xmp", "iframe", "noembed", "noframes", "plaintext", *_RCDATA_ELEMENTS})
_HIDING_ELEMENTS = frozenset({"code", "pre", "kbd", "samp", "tt", *_RAW_TEXT_ELEMENTS})
# Where this reader and a renderer can disagree on what is a tag: script (HTML5 script data has escape
# states the stdlib tokenizer does not model), noscript (raw text only when scripting is on), and
# foreign content (CDATA sections, HTML breakout and integration points).
_AMBIGUOUS_ELEMENTS = frozenset({"script", "noscript", "svg", "math"})
# Names an element no end tag can close, so the rest of the body stays hidden.
_REST_HIDDEN = ""

# Stands in for every dropped span. It is not whitespace and not a word character, so no reference
# pattern matches across it; the parser turns a NUL in the input into U+FFFD, so input cannot forge it.
PROSE_GAP = "\x00"

# GET path -> decoded JSON; raises on any transport or API failure.
GitHubGet = Callable[[str], object]


@functools.cache
def _markdown_parser():
    """CommonMark parser with the GFM table rule; code blocks follow CommonMark, which GFM does not change.

    ``text_join`` is off so backslash escapes and character references stay ``text_special`` tokens.
    """
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark").enable("table").disable("text_join")


class _OpenElements(HTMLParser):
    """The elements a body's raw HTML leaves open whose text is never prose, read by an HTML5 tokenizer.

    Every HTML block and inline HTML token is fed in document order to this one tokenizer, so a tag
    spelling inside an attribute value, comment, CDATA section, processing instruction or raw text
    is not a tag. An end tag closes only the innermost open element, and only when the names match.
    Where the tokenizer could disagree with a renderer (markup left unfinished at the end of a piece,
    a CDATA section, script, noscript, foreign content), the rest of the body is hidden: fail closed.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.open: list[str] = []

    def feed_markup(self, html: str) -> None:
        if _REST_HIDDEN in self.open:
            return
        if sys.version_info < _TOKENIZER_MIN_PYTHON:
            raise RuntimeError(
                f"the HTML tokenizer of Python {platform.python_version()} reads raw HTML differently from HTML5; "
                "run the issue-link check on Python 3.14.7 or later"
            )
        self.feed(html)
        if not self.rawdata:
            return
        raw_text = self.cdata_elem
        if raw_text in _RAW_TEXT_ELEMENTS:
            # Text of the open raw-text element, already hidden, waiting for its end tag: drop it and keep reading.
            self.reset()
            self.set_cdata_mode(raw_text, escapable=raw_text in _RCDATA_ELEMENTS)
        else:  # Unfinished markup: a renderer reads the text that follows into it.
            self.open.append(_REST_HIDDEN)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _AMBIGUOUS_ELEMENTS:
            self.open.append(_REST_HIDDEN)
        elif tag in _HIDING_ELEMENTS:
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        # HTML5 ignores the "/" of a non-void element: "<code/>" opens code and "<xmp/>" starts raw text.
        self.handle_starttag(tag, attrs)
        if tag in _RAW_TEXT_ELEMENTS:
            self.set_cdata_mode(tag, escapable=tag in _RCDATA_ELEMENTS)

    def handle_endtag(self, tag: str) -> None:
        if self.open and self.open[-1] == tag:
            self.open.pop()

    def unknown_decl(self, data: str) -> None:
        self.open.append(_REST_HIDDEN)  # A CDATA section: in HTML content a renderer ends it at the first ">".


def markdown_prose(text: str) -> str:
    """Return the Markdown prose of *text*, one line per paragraph line, for issue and PR reference parsing.

    Code never counts: fenced blocks (any opening length, longer closing fences), indented blocks
    (spaces or tabs, inside containers too) and inline spans of any backtick length are dropped by a
    CommonMark parser, not by regular expressions. Raw HTML is dropped: HTML blocks whole (comments,
    ``<pre>`` and every other block) and inline tags. The raw HTML of blocks and inline tags is also
    read in order by an HTML5 tokenizer (``_OpenElements``), and text inside a code-like element
    (``<code>``, ``<pre>``, ``<kbd>``, ``<samp>``, ``<tt>``, a ``/`` before ``>`` included) or a
    raw-text element (``<xmp>``, ``<textarea>``, ``<plaintext>``, ...) is dropped up to the end tag of
    the innermost open element. Any other end tag closes nothing, an element left open hides the
    rest of the body, and so does raw HTML the tokenizer could read differently from a renderer.
    Each dropped inline span, image, autolink (its text is percent-decoded), backslash escape and
    character reference becomes ``PROSE_GAP``, and
    blocks are separated by a ``PROSE_GAP`` line, so text around a dropped span never joins into a
    reference the raw body does not contain and an escaped ``\\#`` never reads as ``#``. Emphasis and
    link markup are not gaps: ``Closes **#42**`` still counts. A body nested past the parser's limit is
    not trusted (the parser would read deeper code as text), so it yields no prose and links nothing.
    """
    parser = _markdown_parser()
    limit = parser.options["maxNesting"] - 1
    lines: list[str] = []
    elements = _OpenElements()
    for token in parser.parse(text):
        if token.level >= limit:
            return ""
        if token.type == "html_block":
            elements.feed_markup(token.content)
        if token.type != "inline":
            continue
        parts: list[str] = []
        in_autolink = False
        for child in token.children or ():
            if child.level >= limit:
                return ""
            if child.markup == "autolink" and child.type in {"link_open", "link_close"}:
                # The parser percent-decodes autolink text, so it is not the raw body's text.
                in_autolink = child.type == "link_open"
                parts.append(PROSE_GAP)
            elif in_autolink:
                continue
            elif child.type == "html_inline":
                elements.feed_markup(child.content)
                parts.append(PROSE_GAP)
            elif elements.open:
                continue
            elif child.type == "text":
                parts.append(child.content)
            elif child.type in {"softbreak", "hardbreak"}:
                parts.append("\n")
            elif child.type in {"code_inline", "image", "text_special"}:
                parts.append(PROSE_GAP)
        lines.append("".join(parts))
    return f"\n{PROSE_GAP}\n".join(lines)


def links_issue(body: str) -> bool:
    """Whether the prose of *body* holds at least one tracking keyword followed by an issue reference."""
    for match in ISSUE_LINK_RE.finditer(markdown_prose(body)):
        repo = match.group("url_repo") or match.group("slug")
        if repo is None or not any(part in {"", ".", ".."} for part in repo.split("/")):
            return True
    return False


def _is_dependabot(user: object) -> bool:
    return (
        isinstance(user, Mapping)
        and user.get("login") == _DEPENDABOT.login
        and type(user.get("id")) is int
        and user.get("id") == _DEPENDABOT.account_id
        and user.get("type") == "Bot"
    )


def admit(pull: object, number: int) -> tuple[bool, str]:
    """Decide one live ``GET repos/{repo}/pulls/{number}`` document: (admitted, reason)."""
    if not isinstance(pull, Mapping) or type(pull.get("number")) is not int or pull["number"] != number:
        raise ValueError("pull request document is missing or names another PR")
    body = pull.get("body")
    labels = pull.get("labels")
    if body is None:
        body = ""
    if not isinstance(body, str) or not isinstance(labels, list):
        raise ValueError("pull request body or labels are malformed")
    names = []
    for label in labels:
        if not isinstance(label, Mapping) or not isinstance(label.get("name"), str):
            raise ValueError("pull request label is malformed")
        names.append(label["name"])
    if links_issue(body):
        return True, "the PR body links an issue"
    if EXCEPTION_LABEL in names:
        return True, f"the PR carries the {EXCEPTION_LABEL} label"
    if _is_dependabot(pull.get("user")):
        return True, "the PR is authored by the verified Dependabot account"
    return False, (
        "the PR body links no issue. Add a tracking line such as 'Closes #N', 'Refs #N', "
        "'Refs owner/repo#N' or 'Refs https://github.com/owner/repo/issues/N' outside code and comments, "
        f"or apply the {EXCEPTION_LABEL} label when the change has no issue "
        "(agents_extensions/shared/rules/workflow.md, Merge policy); then re-run the CI Gate job"
    )


def _github_get() -> GitHubGet | None:
    # The attribution step in the same CI Gate job reads GitHub the same way.
    from lu_machinery.ci.check_agent_attribution import _github_get_from_env

    return _github_get_from_env()


def main(argv: list[str] | None = None, *, github_get: GitHubGet | None = None) -> int:
    name = module_name(__spec__, __file__)
    parser = argparse.ArgumentParser(
        description="Fail a pull request whose body links no issue, unless it carries the no-issue label "
        "or Dependabot authored it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {name}\n"
            f"  GITHUB_EVENT_NAME=pull_request GITHUB_EVENT_PATH=event.json GITHUB_REPOSITORY=owner/repo \\\n"
            f"    GITHUB_TOKEN=... .venv/bin/python -m {name}\n"
            "Inputs: GITHUB_EVENT_NAME (pull_request only), GITHUB_EVENT_PATH (PR number), GITHUB_REPOSITORY,\n"
            "GITHUB_TOKEN; reads the PR's current body, labels and author with one GitHub API GET.\n"
            "Outputs: the decision on stdout, a ::error:: line on refusal; no writes.\n"
            "Exit codes: 0 admitted; 1 no issue link, or the event or PR could not be read; 2 invalid arguments.\n"
            "Related: agents_extensions/shared/rules/workflow.md (Merge policy); machinery #1742."
        ),
    )
    parser.parse_args(argv)
    try:
        if os.environ["GITHUB_EVENT_NAME"] != "pull_request":
            raise ValueError("the issue-link check runs only on pull_request events")
        repository = os.environ["GITHUB_REPOSITORY"]
        if not _REPOSITORY.fullmatch(repository):
            raise ValueError("GITHUB_REPOSITORY is not owner/name")
        payload = json_depth.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"), max_depth=512)
        number = payload["pull_request"]["number"]
        if type(number) is not int or number < 1:
            raise ValueError("the event names no pull request number")
        get = github_get if github_get is not None else _github_get()
        if get is None:
            raise ValueError("GITHUB_TOKEN is required to read the pull request")
        admitted, reason = admit(get(f"repos/{repository}/pulls/{number}"), number)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        print(f"::error::issue-link check could not read the pull request: {exc}", file=sys.stderr)
        return 1
    if not admitted:
        print(f"::error::PR #{number}: {reason}")
        return 1
    print(f"PR #{number} admitted: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
