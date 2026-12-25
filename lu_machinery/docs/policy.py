"""Compare documentation obligations in two committed trees without checking either out."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath

from lu_machinery.api import page_life
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.docs import catalogue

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

    def entries(self, *paths: str) -> dict[str, tuple[str, str]]:
        rows = git(self.repo, "ls-tree", "-z", self.sha, "--", *paths)
        result = {}
        for row in rows.split(b"\0")[:-1]:
            meta, name = row.decode().split("\t", 1)
            mode, _, oid = meta.split()
            result[name] = (mode, oid)
        return result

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
            and not data.keys() - {"version", "mappings", "tables", "exclusions"},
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
    for path in strings(data.setdefault("exclusions", []), SETTINGS):
        path_name(path, directory=True)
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
        if "authority" in row or "replaces" in row or "review_by" in row:
            require("expires" not in row and day(row, "review_by") >= day(row, "date"),
                    f"Give {key} a review date instead of an expiry in {REGISTER}.")
            require(isinstance(row.get("link"), str) and re.fullmatch(r"(?:https://[^/\s]+/\S+|#[1-9]\d*)", row["link"]),
                    f"Link {key} to its source in {REGISTER}.")
            strings(row.get("replaces", []), REGISTER)
        else:
            day(row, "expires")
    return result


def obligations(config: dict, flows: dict) -> dict[str, object]:
    items: dict[str, object] = {}
    for section in ("mappings", "tables"):
        for key, docs in config[section].items():
            for doc in docs:
                items[f"{section}:{key}:{doc}"] = True
    for path in config["exclusions"]:
        items[f"exclusion:{path}"] = True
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


def check(base: Tree, head: Tree) -> tuple[list[str], list[str]]:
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
    candidate = obligations(after, head.workflows())
    for path in sorted(set(after["exclusions"]) - set(before["exclusions"])):
        if f"exclusion:{path}" not in replacements:
            errors.append(f"Remove exclusion:{path} from {SETTINGS} or link its decision in {REGISTER}.")
    for key, value in prior.items():
        if key not in replacements and not preserved(key, value, candidate.get(key)):
            source = f"{WORKFLOWS}/{key.split(':')[1]}.json" if key.startswith(("step:", "workflow:")) else SETTINGS
            errors.append(f"Restore {key} in {source} or link its replacement in {REGISTER}.")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check committed documentation obligations against a trusted base.\n"
                    "Use in pull requests with the base checker, never to inspect uncommitted edits.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example:
  .venv/bin/python -m lu_machinery.docs.policy --base origin/main --json
Outputs: errors and warnings on stdout, no repository writes.
Exit codes: 0 pass, 1 policy violation, 2 invalid arguments, 3 unreadable Git input.
Related: docs/knowledge/docs-as-code.md and docs/decisions/decisions.yaml.""",
    )
    parser.add_argument("--base", required=True, help="Trusted base commit, e.g. origin/main or its pinned SHA.")
    parser.add_argument("--head", default="HEAD", help="Candidate commit, e.g. a merge SHA (default HEAD).")
    parser.add_argument("--repo", type=Path, default=Path("."), help="Git root, e.g. . (default current directory).")
    parser.add_argument("--json", action="store_true", help="Emit errors and warnings as JSON (default plain text).")
    args = parser.parse_args(argv)
    try:
        errors, warnings = check(Tree.resolve(args.repo, args.base), Tree.resolve(args.repo, args.head))
        status = int(bool(errors))
    except ValueError as exc:
        errors, warnings, status = [str(exc)], [], 1
    except (OSError, subprocess.SubprocessError):
        errors, warnings, status = ["Make both commits and their files available locally."], [], 3
    if args.json:
        print(json.dumps({"errors": errors, "warnings": warnings}))
    else:
        for message in warnings:
            print("Warning:", catalogue.shown(message))
        for message in errors:
            print("Error:", catalogue.shown(message))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
