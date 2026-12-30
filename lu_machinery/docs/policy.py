"""Compare documentation obligations in two committed trees without checking either out."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from difflib import SequenceMatcher
from functools import cached_property, lru_cache
from pathlib import Path, PurePosixPath

from markdown_it import MarkdownIt

from lu_machinery.api import page_life
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.docs import catalogue, order_docs
from lu_machinery.review.security_paths import is_security_sensitive_change

SETTINGS = "docs/knowledge/docs-as-code.yaml"
REGISTER = "docs/decisions/decisions.yaml"
WORKFLOWS = page_life.WORKFLOW_DIR_REL


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def path_name(value: str, *, directory: bool = False) -> str:
    require(isinstance(value, str) and value.isprintable(), f"Use a printable path in {SETTINGS}.")
    path = value.removesuffix("/") if directory else value
    require(path not in ("", ".") and not path.startswith("/") and ".." not in path.split("/")
            and str(PurePosixPath(path)) == path and not set(path).intersection(":\\"),
            f"Use a repository-relative path for {value!r} in {SETTINGS}.")
    return value


def git(repo: Path, *args: str) -> bytes:
    return catalogue.git(repo, "--no-lazy-fetch", "--no-replace-objects", "--literal-pathspecs",
                         *args, env=sanitized_git_env())


@dataclass(frozen=True)
class Tree:
    repo: Path
    sha: str

    @classmethod
    def resolve(cls, repo: Path, ref: str) -> Tree:
        sha = git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
        return cls(repo, sha)

    @classmethod
    def index(cls, repo: Path) -> Tree:
        return cls(repo, "")

    def entries(self, *paths: str) -> dict[str, tuple[str, str]]:
        if not self.sha:
            rows = git(self.repo, "ls-files", "-s", "-z", "--", *paths)
            result = {}
            for row in rows.split(b"\0")[:-1]:
                meta, name = row.decode().split("\t", 1)
                mode, oid, stage = meta.split()
                require(stage == "0", f"Resolve unmerged index entry {name} before checking.")
                if paths and any(p.endswith("/") and name.startswith(p) and "/" in name[len(p):] for p in paths):
                    continue
                result[name] = (mode, oid)
            return result
        rows = git(self.repo, "ls-tree", "-z" if paths else "-rz", self.sha, "--", *paths)
        result = {}
        for row in rows.split(b"\0")[:-1]:
            meta, name = row.decode().split("\t", 1)
            mode, _, oid = meta.split()
            result[name] = (mode, oid)
        return result

    @cached_property
    def files(self) -> dict[str, str]:
        return {name: oid for name, (mode, oid) in self.entries().items() if mode in ("100644", "100755")}

    def read(self, path: str) -> bytes:
        mode, oid = self.entries(path).get(path, ("", ""))
        require(mode in ("100644", "100755"), f"Restore {path} as a regular file.")
        size = int(git(self.repo, "cat-file", "-s", oid))
        require(size <= catalogue.MAX_CATALOGUE_BYTES, f"Reduce the size of {path} before checking it.")
        return git(self.repo, "cat-file", "blob", oid)

    def yaml(self, path: str) -> dict:
        try:
            return catalogue.parse(self.read(path))
        except catalogue.CatalogueLoadError as exc:
            raise ValueError(f"Fix {exc.code} in {path}.") from None

    def workflows(self) -> dict[str, dict]:
        names = [name for name in self.entries(WORKFLOWS + "/")
                 if name.lower().endswith((".json", ".yaml", ".yml"))]
        if not names:
            return {}
        require(len(names) <= page_life._MAX_WORKFLOW_FILES, f"Reduce the workflow count in {WORKFLOWS}.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in names:
                require(name.endswith(".json") and page_life.valid_kind(Path(name).stem),
                        f"Use a valid kind and JSON filename in {WORKFLOWS}.")
                (root / Path(name).name).write_bytes(self.read(name))
            flows, errors, reason = page_life.load_workflows(root, workflow_dir=root)
        if errors:
            raise ValueError(f"Fix {errors[0]['error']} in {WORKFLOWS}/{errors[0]['file']}.")
        require(not reason and len(flows) == len(names), f"Restore the missing workflow in {WORKFLOWS}.")
        return {flow["kind"]: flow for flow in flows}


def strings(values: object, source: str) -> list[str]:
    if not isinstance(values, list) or not all(isinstance(s, str) and s.strip() for s in values):
        raise ValueError(f"Supply a list of nonempty strings in {source}.")
    return values


def settings(tree: Tree) -> dict:
    data = tree.yaml(SETTINGS)
    require(type(data.get("version")) is int and data["version"] == 1
            and not data.keys() - {
                "version", "mappings", "tables", "exclusions", "code_roots",
                "protected", "deferrable", "deferrals", "dispatch_injection",
            },
            f"Use version 1 and supported fields in {SETTINGS}.")
    for section in ("mappings", "tables"):
        rows = data.setdefault(section, {})
        require(isinstance(rows, dict), f"Supply {section} as a mapping in {SETTINGS}.")
        for key, docs in rows.items():
            if section == "tables":
                require(page_life.valid_kind(key), f"Correct the workflow kind in {SETTINGS}.")
            else:
                path_name(key, directory=True)
            require(strings(docs, SETTINGS), f"Name the document for {key} in {SETTINGS}.")
            for doc in docs:
                path_name(doc)
    for field in ("exclusions", "code_roots", "protected", "deferrable"):
        for path in strings(data.setdefault(field, []), SETTINGS):
            path_name(path, directory=field != "deferrable")
            if field == "code_roots":
                require(path.endswith("/"), f"End code root {path} with a slash in {SETTINGS}.")
    for path in data["deferrable"]:
        require(not is_security_sensitive_change([path]) and not path.startswith(WORKFLOWS + "/")
                and not any(matches(path, p) for p in data["protected"]),
                f"Remove protected path {path} from deferrable in {SETTINGS}.")
    require(isinstance(data.setdefault("deferrals", {}), dict), f"Supply a deferrals mapping in {SETTINGS}.")
    data["dispatch_injection"] = order_docs.validate_rules(data.get("dispatch_injection"), SETTINGS)
    return data


def day(row: dict, field: str) -> date:
    try:
        return date.fromisoformat(str(row.get(field)))
    except ValueError:
        raise ValueError(f"Set {field} for {row['id']} in {REGISTER} to a calendar date.") from None


def decisions(tree: Tree) -> dict[str, dict]:
    rows = tree.yaml(REGISTER).get("decisions")
    if not isinstance(rows, list):
        raise ValueError(f"Supply a decisions list in {REGISTER}.")
    result = {}
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not re.fullmatch(r"[\w.-]+", key) or key in result:
            raise ValueError(f"Give each decision in {REGISTER} a unique id.")
        require(row.get("status") in ("active", "superseded", "expired", "archived"),
                f"Set the status of {key} in {REGISTER}.")
        result[key] = row
        if row["status"] != "active":
            continue
        day(row, "date")
        require(isinstance(row.get("title"), str) and row["title"].strip(), f"Give {key} a title in {REGISTER}.")
        for path in strings(row.get("applies_to", []), REGISTER):
            path_name(path, directory=True)
        kind = row.get("kind")
        require(kind in (None, "technical", "standing"), f"Set the decision kind for {key} in {REGISTER}.")
        standing = kind == "standing" or row.get("authority") == "owner" or "review_by" in row
        if standing:
            require(kind != "technical", f"Use the standing kind for {key} in {REGISTER}.")
            require("expires" not in row and day(row, "review_by") >= day(row, "date"),
                    f"Give {key} a review date instead of an expiry in {REGISTER}.")
        else:
            day(row, "expires")
        if standing or "replaces" in row:
            require(isinstance(row.get("link"), str) and re.fullmatch(r"(?:https://[^/\s]+/\S+|#[1-9]\d*)", row["link"]),
                    f"Link {key} to its source in {REGISTER}.")
            strings(row.get("replaces", []), REGISTER)
    return result


def obligations(config: dict, flows: dict) -> dict[str, object]:
    items: dict[str, object] = {}
    for section in ("mappings", "tables"):
        for key, docs in config[section].items():
            for doc in docs:
                items[f"{section}:{key}:{doc}"] = True
    for path in config["exclusions"]:
        items[f"exclusion:{path}"] = True
    for path in config["code_roots"]:
        items[f"root:{path}"] = True
    for path in config["protected"]:
        items[f"protected:{path}"] = True
    for kind, flow in flows.items():
        items[f"workflow:{kind}"] = (flow["pages"], flow["url_template"], [s["id"] for s in flow["steps"]])
        for step in flow["steps"]:
            proof = step["proof"]
            require(proof["kind"] != "file" or proof.get("path") or proof.get("paths"),
                    f"Name the proof file for {step['id']} in {flow['workflow_file']}.")
            items[f"step:{kind}:{step['id']}"] = step
    return items


def same(a: object, b: object) -> bool:
    # Python equality conflates booleans and numbers in proof predicates.
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def preserved(key: str, before, after) -> bool:
    if after is None:
        return False
    if key.startswith("workflow:"):
        common = set(before[2]) & set(after[2])
        return (same(before[:2], after[:2])
                and [s for s in before[2] if s in common] == [s for s in after[2] if s in common])
    if not key.startswith("step:"):
        return same(before, after)
    # Extra prerequisites strengthen a rule. Proof settings are specific to each
    # reader, so never guess that a changed proof is equivalent.
    return (set(before["needs"]) <= set(after["needs"])
            and set(before["inputs"]) <= set(after["inputs"])
            and all(same(before[k], after[k]) for k in ("title", "required_for_publish", "required_since", "proof", "redo")))


def matches(path: str, target: str) -> bool:
    return path.startswith(target) if target.endswith("/") else path == target


def present(tree: Tree, key: str) -> bool:
    return any(p.startswith(key) for p in tree.files) if key.endswith("/") else key in tree.files


def local_readme(tree: Tree, path: str, exclusions: list[str] | tuple[str, ...] = ()) -> str | None:
    if any(matches(path, key) for key in exclusions):
        return None
    candidate = order_docs.local_readme_path(path)
    return candidate if candidate is not None and candidate in tree.files else None


def lookup(tree: Tree, path: str) -> dict:
    path_name(path)
    config = settings(tree)
    rows = decisions(tree) if tree.entries(REGISTER) else {}
    mapped = config["mappings"]
    documents = [{"path": doc, "match": "exact" if key == path else "directory"}
                 for key, docs in mapped.items() if matches(path, key) for doc in docs
                 if key == path or doc not in mapped.get(path, [])]
    if not documents:
        readme = local_readme(tree, path, config["exclusions"])
        if readme is not None:
            documents.append({"path": readme, "match": "readme"})
    for kind, docs in config["tables"].items():
        if path == f"{WORKFLOWS}/{kind}.json":
            documents.extend({"path": doc, "match": "table"} for doc in docs)
    rules = [{"id": key, "title": row["title"]} for key, row in rows.items()
             if row["status"] == "active" and any(matches(path, p) for p in row.get("applies_to", []))]
    return {"file": path, "documents": documents, "decisions": rules}


TABLE_BEGIN_PREFIX = "<!-- BEGIN GENERATED: workflow-steps "
TABLE_END = "<!-- END GENERATED: workflow-steps -->"


def table_begin(flow: dict) -> str:
    src = flow.get("workflow_file") or f"{WORKFLOWS}/{flow['kind']}.json"
    return f'<!-- BEGIN GENERATED: workflow-steps src="{src}" -->'


def table(flow: dict) -> str:
    lines = [table_begin(flow), "| Step | Title | Phase | Needs | Proof |", "|---|---|---|---|---|"]
    for step in flow["steps"]:
        proof = step["proof"]
        phase = "Before publication" if step.get("required_for_publish", True) else "After publication"
        detail = json.dumps(proof, sort_keys=True, ensure_ascii=False)
        fields = [step["id"], step["title"], phase, ", ".join(step.get("needs", ())) or "—", detail]
        lines.append("| " + " | ".join(catalogue._cell(html.escape(s)) for s in fields) + " |")
    return "\n".join([*lines, TABLE_END])


def render_table(text: str, doc: str, flow: dict) -> str:
    """Replace the marked workflow-steps block for ``flow`` in ``text``."""
    begin = table_begin(flow)
    src = flow.get("workflow_file") or f"{WORKFLOWS}/{flow['kind']}.json"
    error = f"Regenerate the step table in {doc} from {src}."
    require(text.count(begin) == 1 and text.count(TABLE_END) == text.count(TABLE_BEGIN_PREFIX), error)
    start = text.index(begin)
    after_begin = start + len(begin)
    require((start == 0 or text[start - 1] == "\n")
            and (after_begin == len(text) or text[after_begin] in "\r\n"), error)
    end_start = text.find(TABLE_END, after_begin)
    require(end_start != -1 and TABLE_BEGIN_PREFIX not in text[after_begin:end_start], error)
    after_end = end_start + len(TABLE_END)
    require(after_end == len(text) or text[after_end] in "\r\n", error)
    eol = "\r\n" if "\r\n" in text else "\n"
    block = eol.join(table(flow).splitlines())
    return text[:start] + block + text[after_end:]


def _file_proof_paths(step: dict) -> set[str]:
    proof = step["proof"]
    if proof["kind"] != "file":
        return set()
    found: set[str] = set()
    if isinstance(proof.get("path"), str) and proof["path"]:
        found.add(proof["path"])
    raw_paths = proof.get("paths")
    if isinstance(raw_paths, list):
        found.update(p for p in raw_paths if isinstance(p, str) and p)
    return found


def _table_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_table(text: str, doc: str, flow: dict) -> None:
    src = flow.get("workflow_file") or f"{WORKFLOWS}/{flow['kind']}.json"
    pre_paths: set[str] = set()
    for step in flow["steps"]:
        if step.get("required_for_publish", True):
            pre_paths.update(_file_proof_paths(step))
    for step in flow["steps"]:
        if not step.get("required_for_publish", True):
            require(not (_file_proof_paths(step) & pre_paths),
                    f"Use a post-publication proof for {step['id']} in {src}.")
    rendered = render_table(text, doc, flow)
    require(_table_digest(rendered) == _table_digest(text),
            f"Regenerate the step table in {doc} from {src}.")
    section = 0
    negative_list = False
    tokens = MarkdownIt().parse(text)
    for index, token in enumerate(tokens):
        if token.type not in ("inline", "fence", "code_block", "html_block"):
            continue
        body = token.content.replace("\n", " ") if token.type == "html_block" else token.content
        body = re.sub(r"(?i)</(?:li|tr|p|div)>", "\n", body)
        raw = re.sub(r"<[^<>\n]+>", " ", body).replace("*", "").replace("_", " ").replace("`", "")
        line = " ".join(raw.split()).lower()
        negative = re.search(r"\b(?:not part of (?:the )?work|optional|skipped|out of scope)\b", line)
        previous = tokens[index - 1]
        if previous.type == "heading_open":
            level = int(previous.tag[1])
            if not section or level <= section:
                section = level if negative else 0
        if token.level <= 2:
            negative_list = bool(negative and line.endswith(":"))
        raw = re.sub(r"(?i)[.!?]\s+this step ", " ", raw)
        raw = re.sub(r"(?i)the following step is optional[.:]\s+", "skip ", raw)
        boundary = r"(?<=[.!?])\s+|\n(?=\s*\|)" if token.type == "inline" else r"\n|(?<=[.!?])\s+"
        for sentence in re.split(boundary, raw.lower()):
            phrase = " ".join(sentence.split())
            conflict = re.search(r"\b(?:(?:is|are) (?:optional|not required)|not part of (?:the )?work|can be skipped|"
                                 r"(?:^|may |can )skip)\b", phrase)
            if not (section or negative_list or conflict):
                continue
            for step in flow["steps"]:
                terms = (step["id"].replace("_", " "), step["title"].replace("_", " "))
                if any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", phrase, re.I) for term in terms):
                    raise ValueError(f"Remove the contradiction about required step {step['id']} in {doc}.")


MONTHS = frozenset({
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
})


def strip_header(text: str) -> str:
    """Remove a leading YAML front-matter block if closed by --- or ...."""
    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    if lines and lines[0].rstrip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() in ("---", "...")), None)
        if end is not None:
            return "".join(lines[end + 1:])
    return text


def blocks(text: str) -> list[str]:
    """Split Markdown body into whitespace-normalized blocks (paragraph, list item, table row, code block)."""
    result: list[str] = []
    row: list[str] | None = None
    for token in MarkdownIt().enable("table").parse(strip_header(text)):
        if token.type == "tr_open":
            row = []
        elif token.type == "tr_close":
            if row:
                result.append(" | ".join(row))
            row = None
        elif token.type in ("inline", "html_block"):
            cleaned = " ".join(re.sub(r"<!--.*?-->", " ", token.content, flags=re.S).split())
            if not cleaned:
                continue
            if row is not None:
                row.append(cleaned)
            else:
                result.append(cleaned)
        elif token.type in ("fence", "code_block"):
            cleaned = " ".join(token.content.split())
            if cleaned:
                result.append(cleaned)
    return result


def is_plain(block: str) -> bool:
    """True when a block contains neither any digit nor any English month name."""
    return not any(ch.isdigit() for ch in block) and not any(
        word in MONTHS for word in re.findall(r"[^\W\d_]+", block.casefold())
    )


def _drop_common_dated(before: list[str], after: list[str]) -> tuple[list[str], list[str]]:
    common = Counter(b for b in before if not is_plain(b)) & Counter(a for a in after if not is_plain(a))
    kept_before: list[str] = []
    rem = Counter(common)
    for block in before:
        if rem[block] > 0:
            rem[block] -= 1
        else:
            kept_before.append(block)
    kept_after: list[str] = []
    rem = Counter(common)
    for block in after:
        if rem[block] > 0:
            rem[block] -= 1
        else:
            kept_after.append(block)
    return kept_before, kept_after


def has_substantive_block_change(before: list[str], after: list[str]) -> bool:
    """True when at least one changed, added or removed block lacks digits and month names before and after."""
    if not after or before == after:
        return False
    if [b for b in before if is_plain(b)] == [b for b in after if is_plain(b)]:
        return False
    left, right = _drop_common_dated(before, after)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        bh, ah = left[i1:i2], right[j1:j2]
        if tag == "insert":
            if any(is_plain(b) for b in ah):
                return True
        elif tag == "delete":
            if any(is_plain(b) for b in bh):
                return True
        elif len(bh) == len(ah):
            if any(is_plain(b) and is_plain(a) for b, a in zip(bh, ah, strict=True)):
                return True
        elif all(is_plain(b) for b in bh) and all(is_plain(a) for a in ah):
            return True
    return False


def doc_impact_trailer(base: Tree, head: Tree) -> tuple[str, bool, bool]:
    """Read the single Doc-Impact trailer in base..head and classify waiver vs explanation."""
    reason = git(head.repo, "log", "--no-merges", "--format=%(trailers:key=Doc-Impact,valueonly)",
                 f"{base.sha}..{head.sha}").decode().strip()
    waived = bool(re.fullmatch(r"none \([^\r\n()]*\w[^\r\n()]*\)", reason))
    explained = (
        bool(re.fullmatch(r"[^\r\n]*\w[^\r\n]*", reason))
        and not re.match(r"(?i)^none(?:\s*\(|\s*$)", reason)
    )
    return reason, waived, explained


def _safe_checkout_file(repo_root: Path, rel: str) -> Path:
    path_name(rel)
    root = repo_root.resolve()
    target = repo_root / rel
    current = repo_root
    for segment in PurePosixPath(rel).parts:
        current = current / segment
        require(not current.is_symlink(), f"Refuse symlink target {rel} when writing generated tables.")
    require(target.is_file() and target.resolve().is_relative_to(root),
            f"Restore {rel} as a regular file before writing generated tables.")
    return target


def write_tables(repo: Path, head: Tree, *, kind: str | None = None, check_only: bool = False) -> dict[str, list[str]]:
    """Verify or rewrite generated workflow-step tables declared in docs-as-code.yaml."""
    config = settings(head)
    flows = head.workflows()
    selected = {kind: config["tables"].get(kind, [])} if kind is not None else config["tables"]
    if kind is not None:
        require(kind in flows, f"Supply a workflow in {WORKFLOWS} for the requested kind.")
        require(selected[kind], f"Map {kind} under tables in {SETTINGS} before using --write.")
    repo_root = catalogue.toplevel(repo)
    updated: list[str] = []
    unchanged: list[str] = []
    for flow_kind, docs in selected.items():
        require(flow_kind in flows, f"Restore {WORKFLOWS}/{flow_kind}.json for the step tables in {SETTINGS}.")
        flow = flows[flow_kind]
        for doc in docs:
            path = _safe_checkout_file(repo_root, doc)
            text = path.read_bytes().decode("utf-8")
            rendered = render_table(text, doc, flow)
            if _table_digest(rendered) != _table_digest(text):
                if not check_only:
                    path.write_bytes(rendered.encode("utf-8"))
                updated.append(doc)
            else:
                unchanged.append(doc)
    return {"updated": updated, "unchanged": unchanged}


def part(path: str, roots: set[str]) -> str:
    parent = path.rpartition("/")[0] + "/"
    return path if parent in roots else parent


def missing(tree: Tree, config: dict, roots: set[str]) -> dict[str, str]:
    result = {}
    covered = (*config["mappings"], *config["exclusions"])
    for path in tree.files:
        if (path.startswith(tuple(roots)) and not path.endswith("/README.md")
                and not any(matches(path, key) for key in covered)
                and local_readme(tree, path, config["exclusions"]) is None):
            result[path] = part(path, roots)
    return result


def deferred(before: dict, after: dict, today: date, warnings: list[str]) -> set[str]:
    allowed = set()
    for path, row in after["deferrals"].items():
        require(path in before["deferrable"] and isinstance(row, dict)
                and all(isinstance(row.get(k), str) and row[k].strip() for k in ("owner", "reason")),
                f"Remove the unauthorized or incomplete deferral for {path} in {SETTINGS}.")
        try:
            due = date.fromisoformat(str(row.get("due")))
        except ValueError:
            raise ValueError(f"Give the deferral for {path} a due date in {SETTINGS}.") from None
        require((due - today).days <= 7 and before["deferrals"].get(path, row) == row,  # not-a-parameter: v1 permits at most one calendar week
                f"Keep the original deadline within seven days for {path} in {SETTINGS}.")
        if due >= today:
            allowed.add(path)
        warnings.append(f"{row['owner']} owes the document for {path} by {due} in {SETTINGS}.")
    return allowed


def impact(base: Tree, head: Tree, before: dict, after: dict, flows: dict,
           errors: list[str], warnings: list[str], today: date,
           trailer: tuple[str, bool, bool] | None = None, *, warn_legacy: bool = False) -> dict:
    @lru_cache(maxsize=128)
    def document(tree: Tree, path: str) -> str:
        return tree.read(path).decode()

    @lru_cache(maxsize=128)
    def doc_status(doc: str) -> str:
        prior_blocks = blocks(document(base, doc)) if doc in base.files else []
        head_blocks = blocks(document(head, doc))
        if not head_blocks or head_blocks == prior_blocks:
            return "unchanged"
        if has_substantive_block_change(prior_blocks, head_blocks):
            return "updated"
        return "dated_only"

    for kind, docs in after["tables"].items():
        require(kind in flows, f"Restore {WORKFLOWS}/{kind}.json for the step tables in {SETTINGS}.")
        for doc in docs:
            check_table(document(head, doc), doc, flows[kind])

    roots = set(before["code_roots"]) | set(after["code_roots"])
    prior = missing(base, before, roots)
    old = set(prior.values())
    gaps = missing(head, after, roots)
    new = set(gaps.values())
    for unit in sorted(new - old):
        errors.append(f"Map the new undocumented part {unit} to its document in {SETTINGS}.")

    mappings = after["mappings"]
    for key, docs in mappings.items():
        require(present(head, key), f"Restore {key} or move its mapping in {SETTINGS}.")
        for doc in docs:
            require(doc in head.files and doc != key and doc not in (SETTINGS, REGISTER),
                    f"Restore {doc} as a separate document for {key} in {SETTINGS}.")

    changed = {p for p in head.files.keys() | base.files.keys() if base.files.get(p) != head.files.get(p)}
    new_paths = head.files.keys() - base.files.keys()

    def successors(path: str) -> list[str]:
        return [p for p in new_paths if head.files[p] == base.files.get(path)
                or (p in mappings and path in prior and part(p, roots) == prior[path])]

    reason, waived, explained = trailer if trailer is not None else doc_impact_trailer(base, head)

    def satisfied(doc: str) -> bool:
        status = doc_status(doc)
        return status == "updated" or (status == "dated_only" and explained)

    allowed = deferred(before, after, today, warnings)
    for path in before["deferrals"].keys() - after["deferrals"].keys():
        targets = [path]
        if path not in head.files:
            targets = successors(path)
            if not targets and waived:
                continue
        docs = ([doc for k, paths in mappings.items() if any(matches(p, k) for p in targets) for doc in paths]
                or [doc for p in targets if (doc := local_readme(head, p, after["exclusions"])) is not None])
        owed = [d for d in before["mappings"].get(path, []) if d in head.files] or mappings.get(path) or docs
        require(owed and all(satisfied(doc) for doc in owed),
                f"Update the document for {path} before clearing its deferral in {SETTINGS}.")
    if waived or explained:
        warnings.append(f"Reviewer must confirm Doc-Impact: {reason}.")
    # Only the two reminders for parts already uncovered on the base can be advisory.
    legacy = warnings if warn_legacy else errors
    additions: dict[str, set[str]] = {}
    for path in sorted(changed):
        if path in gaps:
            if not waived and path not in allowed and gaps[path] in old:
                legacy.append(f"Document the changed part {gaps[path]} in {SETTINGS} or explain Doc-Impact for {path}.")
            continue
        direct = mappings.get(path, [])
        nearby = [doc for k, docs in mappings.items() if k.endswith("/") and matches(path, k) for doc in docs]
        readme = None if direct or nearby else local_readme(head, path, after["exclusions"])
        self_readme = (path.endswith("/README.md") and path in head.files
                       and not any(matches(path, key) for key in after["exclusions"])
                       and order_docs.local_readme_path(path[:-9] + "_") == path)
        implicit = [readme] if readme else ([path] if self_readme else [])
        if path in prior or (path.startswith(tuple(roots)) and path not in base.files):
            unit = part(path, roots)
            added = additions.setdefault(unit, set())
            added.update(doc for doc in direct or nearby or implicit if doc not in base.files)
            require(len(added) <= 1, f"Keep one new document for {unit} in {SETTINGS}.")
            moved = path not in head.files and any(p in mappings for p in successors(path))
            if unit in old and not moved and not direct and not waived and path not in allowed and not any(satisfied(doc) for doc in nearby or implicit):
                legacy.append(f"Update the document for {unit} and map it in {SETTINGS}.")
        if not direct and nearby:
            warnings.append(f"Check {', '.join(nearby)} because only its directory matches {path}.")
        if readme is not None and not satisfied(readme) and not ((waived or path in allowed) and path in base.files):
            warnings.append(
                f"Every changed block in {readme} for {path} contains a digit or month name; "
                "add 'Doc-Impact: <what changed and why it is enough>' for the reviewer to confirm."
                if doc_status(readme) == "dated_only"
                else f"Check {readme} for {path} or supply a reviewed 'Doc-Impact: none (<reason>)' line."
            )
        for doc in direct:
            status = doc_status(doc)
            if status == "updated":
                continue
            if status == "dated_only" and explained:
                continue
            if (waived or path in allowed) and path in base.files:
                continue
            if status == "dated_only":
                errors.append(
                    f"Every changed block in {doc} for {path} contains a digit or month name; "
                    "add 'Doc-Impact: <what changed and why it is enough>' for the reviewer to confirm."
                )
            else:
                errors.append(f"Update {doc} for {path} or supply a reviewed 'Doc-Impact: none (<reason>)' line.")
    return {"base": len(old), "head": len(new)}


def check(base: Tree, head: Tree, *, warn_legacy: bool = False) -> tuple[list[str], list[str], dict]:
    registered = bool(base.entries(REGISTER))
    old = decisions(base) if registered else {}
    new = decisions(head) if registered or head.entries(REGISTER) else {}
    before, after = settings(base), settings(head)
    errors, warnings = [], []
    replacements = {}
    today = datetime.now(UTC).date()
    for key, row in new.items():
        if row["status"] != "active":
            continue
        field = "review_by" if "review_by" in row else "expires"
        if day(row, field) < today:
            warnings.append(f"Review {key} in {REGISTER} because {field} has passed.")
        if key not in old and day(row, "date") <= today:
            for target in row.get("replaces", []):
                require(target not in replacements, f"Name just one replacement for {target} in {REGISTER}.")
                replacements[target] = key

    for key, row in old.items():
        if row["status"] != "active":
            continue
        current = new.get(key, {})
        if same(current, row) or ("review_by" in row and same(current, {**row, "review_by": current.get("review_by")})
                              and day(current, "review_by") >= day(row, "review_by")):
            continue
        replacement = replacements.get(f"decision:{key}")
        if not (replacement and current.get("status") == "superseded"
                and current.get("superseded_by") == replacement and day(new[replacement], "date") >= day(row, "date")):
            errors.append(f"Restore {key} or link its superseding decision in {REGISTER}.")

    prior = obligations(before, base.workflows())
    flows = head.workflows()
    candidate = obligations(after, flows)
    for path in sorted(set(after["exclusions"]) - set(before["exclusions"])):
        if f"exclusion:{path}" not in replacements:
            errors.append(f"Remove exclusion:{path} from {SETTINGS} or link its decision in {REGISTER}.")
    for path in sorted(set(after["deferrable"]) - set(before["deferrable"])):
        if f"deferrable:{path}" not in replacements:
            errors.append(f"Link a decision for deferrable:{path} in {REGISTER}.")
    trailer = doc_impact_trailer(base, head)
    waived = trailer[1]
    new_oids = {head.files[p] for p in head.files.keys() - base.files.keys()}
    for key, value in prior.items():
        if key.startswith("mappings:") and key not in candidate:
            _, previous, doc = key.split(":")
            if present(base, previous) and not present(head, previous):
                moved = any(
                    (previous.endswith("/") or not path.endswith("/"))
                    and present(head, path) and not present(base, path) and doc in docs
                    for path, docs in after["mappings"].items()
                )
                prior_oids = (
                    {oid for p, oid in base.files.items() if p.startswith(previous)}
                    if previous.endswith("/")
                    else ({base.files[previous]} if previous in base.files else set())
                )
                retired_without_successor = not (prior_oids & new_oids)
                if moved or (waived and retired_without_successor):
                    continue
        if key not in replacements and not preserved(key, value, candidate.get(key)):
            source = f"{WORKFLOWS}/{key.split(':')[1]}.json" if key.startswith(("step:", "workflow:")) else SETTINGS
            errors.append(f"Restore {key} in {source} or link its replacement in {REGISTER}.")
    counts = impact(base, head, before, after, flows, errors, warnings, today,
                    trailer=trailer, warn_legacy=warn_legacy)
    return errors, warnings, counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check committed documentation obligations against a trusted base.\n"
                    "Use in pull requests with the base checker, never to inspect uncommitted edits.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example:
  .venv/bin/python -m lu_machinery.docs.policy --base origin/main --warn-legacy --json
  .venv/bin/python -m lu_machinery.docs.policy --table guide
  .venv/bin/python -m lu_machinery.docs.policy --table guide --write
Outputs: errors and warnings on stdout, no repository writes unless --write is set.
Exit codes: 0 pass, 1 policy violation, 2 invalid arguments, 3 unreadable Git input.
Related: docs/knowledge/docs-as-code.md and docs/decisions/decisions.yaml.""",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base", help="Trusted base commit, e.g. origin/main or its pinned SHA.")
    parser.add_argument("--warn-legacy", action="store_true",
                        help="With --base, warn on changes to already unmapped parts (default: fail). "
                             "New gaps and exact document ties still block.")
    mode.add_argument("--table", help="Print or rewrite the generated Markdown for a workflow kind, e.g. guide.")
    parser.add_argument("--write", action="store_true",
                        help="Rewrite mapped documents under tables.<kind> in place from Git's index (only with --table).")
    parser.add_argument("--head", default=None, help="Candidate commit, e.g. a merge SHA (default HEAD).")
    parser.add_argument("--repo", type=Path, default=Path("."), help="Git root, e.g. . (default current directory).")
    parser.add_argument("--json", action="store_true", help="Emit errors and warnings as JSON (default plain text).")
    args = parser.parse_args(argv)
    if args.warn_legacy and args.base is None:
        parser.error("--warn-legacy requires --base")
    if args.write and args.table is None:
        parser.error("--write requires --table")
    if args.write and args.head is not None:
        parser.error("--head cannot be combined with --write")
    head_ref = args.head or "HEAD"
    counts = None
    try:
        if args.table is not None:
            if args.write:
                result = write_tables(args.repo, Tree.index(args.repo), kind=args.table)
                if args.json:
                    print(json.dumps({"kind": args.table, **result}))
                else:
                    for doc in result["updated"]:
                        print("Updated:", catalogue.shown(doc))
                    for doc in result["unchanged"]:
                        print("Current:", catalogue.shown(doc))
                return 0
            head = Tree.resolve(args.repo, head_ref)
            flows = head.workflows()
            require(args.table in flows, f"Supply a workflow in {WORKFLOWS} for the requested kind.")
            markdown = table(flows[args.table])
            print(json.dumps({"markdown": markdown}) if args.json else markdown)
            return 0
        head = Tree.resolve(args.repo, head_ref)
        errors, warnings, counts = check(Tree.resolve(args.repo, args.base), head, warn_legacy=args.warn_legacy)
        status = int(bool(errors))
    except ValueError as exc:
        errors, warnings, status = [str(exc)], [], 1
    except (OSError, subprocess.SubprocessError):
        errors, warnings, status = ["Make both commits and their files available locally."], [], 3
    if args.json:
        print(json.dumps({"errors": errors, "warnings": warnings, "undocumented": counts}))
    else:
        for message in warnings:
            print("Warning:", catalogue.shown(message))
        for message in errors:
            print("Error:", catalogue.shown(message))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
