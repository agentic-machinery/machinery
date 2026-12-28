"""Reproduce the two release-tool changes from trusted inputs. Nothing from a candidate runs."""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tomllib
from datetime import date
from typing import Any

import yaml

from lu_machinery import release_cut as cut
from lu_machinery.ci.queue_review_gate import API_TIMEOUT_SECONDS, GIT_TIMEOUT_SECONDS
from lu_machinery.common import github_client
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.orchestration.fleet_repos import canonical_repository

PIN = ".github/product-consumer.pin"
RECORD = frozenset({"CHANGELOG.md", "package.json", "package-lock.json", "pyproject.toml", "uv.lock"})
ADOPTION = frozenset({"pyproject.toml", "uv.lock"})
WORKFLOW = ".github/workflows/ci.yml"
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("unproven release change")


def _api(endpoint: str, *args: str) -> dict[str, Any]:
    result = github_client.run(
        ["gh", "api", endpoint, *args], fresh=True, capture_output=True, text=True, timeout=API_TIMEOUT_SECONDS,
    )
    _require(result.returncode == 0)
    data = github_client.loads_strict_json(result.stdout)
    if not isinstance(data, dict) or "errors" in data:
        raise ValueError("unreadable release evidence")
    return data


def _blobs(repo: str, revisions: dict[str, set[str]]) -> dict[str, dict[str, str]]:
    """Read whole, ordinary files, fetching large blobs by their immutable Git IDs. Only fixed allowlisted paths enter the query."""
    owner, name = repo.split("/")
    queries = []
    for i, (sha, paths) in enumerate(revisions.items()):
        _require(is_commit_id(sha))
        fields = " ".join(
            f'f{j}:file(path:"{path}") {{ mode object {{ ... on Blob {{ oid text byteSize isTruncated isBinary }} }} }}'
            for j, path in enumerate(sorted(paths))
        )
        queries.append(f'r{i}:object(oid:"{sha}") {{ ... on Commit {{ oid {fields} }} }}')
    query = "query($o:String!,$n:String!){repository(owner:$o,name:$n){" + " ".join(queries) + "}}"
    data = _api("graphql", "-f", f"query={query}", "-f", f"o={owner}", "-f", f"n={name}")["data"]["repository"]
    result: dict[str, dict[str, str]] = {}
    for i, (sha, paths) in enumerate(revisions.items()):
        node = data[f"r{i}"]
        _require(node["oid"] == sha)
        result[sha] = {}
        for j, path in enumerate(sorted(paths)):
            entry = node[f"f{j}"]
            blob = entry["object"]
            _require(entry["mode"] == 0o100644 and blob["isBinary"] is False)
            if blob["isTruncated"] is True:
                oid = blob["oid"]
                _require(is_commit_id(oid))
                full = _api(f"repos/{repo}/git/blobs/{oid}")
                _require(full["sha"] == oid and full["encoding"] == "base64")
                raw = base64.b64decode(full["content"].replace("\n", ""), validate=True)
            else:
                _require(blob["isTruncated"] is False)
                raw = blob["text"].encode()
            _require(len(raw) == blob["byteSize"])
            result[sha][path] = raw.decode()
    return result


def _local(sha: str, paths: set[str]) -> dict[str, str]:
    """The queue supplies a local squash and its actual parent, never a PR patch."""
    _require(is_commit_id(sha))

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], timeout=GIT_TIMEOUT_SECONDS, stderr=subprocess.DEVNULL)

    files = {}
    for path in paths:
        entry = git("ls-tree", "-z", sha, "--", path)
        _require(entry.startswith(b"100644 blob ") and entry.endswith(b"\t" + path.encode() + b"\0"))
        files[path] = git("cat-file", "blob", f"{sha}:{path}").decode()
    return files


def _package(lock: dict) -> dict:
    package, = [p for p in lock["package"] if p["name"] == "lu-machinery"]
    if not isinstance(package, dict) or not _VERSION.fullmatch(package["version"]):
        raise ValueError("invalid machinery package")
    return package


def _wheel(repo: str, version: str) -> tuple[dict, str, str]:
    _require(_VERSION.fullmatch(version))
    release = _api(f"repos/{repo}/releases/tags/v{version}")
    _require(release["tag_name"] == f"v{version}" and release["draft"] is False and release["prerelease"] is False)
    _require(release["published_at"])
    filename = f"lu_machinery-{version}-py3-none-any.whl"
    url = f"https://github.com/{repo}/releases/download/v{version}/{filename}"
    asset, = [a for a in release["assets"] if a["name"] == filename]
    _require(asset["state"] == "uploaded" and asset["browser_download_url"] == url)
    _require(re.fullmatch("sha256:[0-9a-f]{64}", asset["digest"]))
    return release, url, asset["digest"]


def _record(before: dict, after: dict, title: str, day: str, machinery: str, product: str) -> None:
    project = tomllib.loads(before["pyproject.toml"])["project"]
    old = project["version"]
    new = cut.next_version(old)
    _require(project["name"] == "lu-machinery" and title == cut.BUMP_TITLE.format(released=old, next=new))
    for name in cut.VERSION_FILES:
        _require(set(cut.version_of(name, before[name]).values()) == {old})
        _require(after[name] == cut.bump_version_file(name, before[name], old, new))
        _require(set(cut.version_of(name, after[name]).values()) == {new})
    lock = tomllib.loads(before["uv.lock"])
    package = _package(lock)
    _require(package["version"] == old and package["source"] == {"editable": "."})
    package["version"] = new
    _require(tomllib.loads(after["uv.lock"]) == lock)
    _require(after["uv.lock"] == _bump_lock(before["uv.lock"], old, new))
    release, url, digest = _wheel(machinery, old)
    notes, separator, _ = release["body"].partition("\n\n## Build\n")
    _require(separator and notes.strip())
    previous, = re.findall(r"^\[Unreleased\]: https://github.com/[^/]+/[^/]+/compare/v([0-9.]+)\.\.\.HEAD$",
                           before["CHANGELOG.md"], re.MULTILINE)
    _require(_VERSION.fullmatch(previous))
    expected = cut.record_changelog(
        before["CHANGELOG.md"], version=old, previous=previous, date=day, notes=notes, repo=machinery,
    )
    _require(expected == after["CHANGELOG.md"])
    if PIN in before:
        number, = re.findall(rf"for {re.escape(product)}#([1-9][0-9]{{0,9}}); uv.lock verified\)\.$",
                             after[PIN], re.MULTILINE)
        adoption = _api(f"repos/{product}/pulls/{number}")
        _require(adoption["merged"] is True and adoption["base"]["ref"] == "main")
        _require(adoption["base"]["repo"]["full_name"] == product and adoption["number"] == int(number))
        _require(adoption["title"] == f"chore(deps): adopt lu-machinery {old}")
        _require(adoption["head"]["repo"]["full_name"] == product)
        _require(adoption["head"]["ref"] == f"release/lu-machinery-{old}")
        commit = adoption["merge_commit_sha"]
        pinned = _blobs(product, {commit: {"uv.lock"}})[commit]["uv.lock"]
        pin = _package(tomllib.loads(pinned))
        _require(pin["version"] == old and pin["source"] == {"url": url})
        _require(pin["wheels"] == [{"url": url, "hash": digest}])
        expected = cut.update_product_consumer_pin(
            before[PIN], product_commit=commit, date=day, version=old,
            product_repo=product, adopt_pr=int(number), commit_kind="merged_adoption",
        )
        _require(after[PIN] == expected)


def _bump_lock(text: str, old: str, new: str) -> str:
    header = f'[[package]]\nname = "lu-machinery"\nversion = "{old}"\n'
    _require(text.count(header) == 1)
    return text.replace(header, header.replace(old, new))


def _adopt(before: dict, after: dict, title: str, machinery: str) -> None:
    lock = tomllib.loads(before["uv.lock"])
    package = _package(lock)
    old = package["version"]
    target = tomllib.loads(after["uv.lock"])
    new = _package(target)["version"]
    _require(tuple(map(int, new.split("."))) > tuple(map(int, old.split("."))))
    _require(title == f"chore(deps): adopt lu-machinery {new}")
    base = f"https://github.com/{machinery}/releases/download"
    manifest, url = cut.adopt_manifest(before["pyproject.toml"], base, new)
    _require(manifest == after["pyproject.toml"])
    original = tomllib.loads(before["pyproject.toml"])
    _require(original["tool"]["uv"]["exclude-newer-package"]["lu-machinery"] is False)
    _require(original["project"]["dependencies"] != tomllib.loads(manifest)["project"]["dependencies"])
    old_url = f"{base}/v{old}/lu_machinery-{old}-py3-none-any.whl"
    _require(original["tool"]["uv"]["sources"]["lu-machinery"] == {"url": old_url})
    _require(package["source"] == {"url": old_url})
    wheel, = package["wheels"]
    _require(wheel["url"] == old_url and re.fullmatch("sha256:[0-9a-f]{64}", wheel["hash"]))
    _, published, digest = _wheel(machinery, new)
    _require(url == published)
    expected = _bump_lock(before["uv.lock"], old, new).replace(old_url, url).replace(wheel["hash"], digest)
    _require(after["uv.lock"] == expected)
    package["version"] = new
    package["source"]["url"] = wheel["url"] = url
    wheel["hash"] = digest
    for item in lock["package"]:
        metadata = item.get("metadata", {})
        for group in [metadata.get("requires-dist", []), *metadata.get("requires-dev", {}).values()]:
            for req in group:
                if req["name"] == "lu-machinery" and req.get("url") == old_url:
                    req["url"] = url
    _require(target == lock)


def _product_enabled(workflow: str) -> bool:
    # The product opts in only with its separate, reviewed change to install main's runtime.
    steps = yaml.safe_load(workflow)["jobs"]["ci-gate"]["steps"]
    return any(step.get("env", {}).get("LU_REVIEW_RUNTIME") == "trusted-main"
               and " -m lu_machinery.ci.queue_review_gate" in step.get("run", "") for step in steps)


def proven(repository: str, rows: list, number: int, expected_head: str | None,
           squash: tuple[str, str] | None = None) -> bool:
    """Missing or inconsistent evidence keeps the ordinary tier, including during rollout."""
    try:
        paths = {r["filename"] for r in rows}
        if paths not in (RECORD, RECORD | {PIN}, ADOPTION) or len(paths) != len(rows):
            return False
        _require(all(r["status"] == "modified" and "previous_filename" not in r for r in rows))
        machinery, product = canonical_repository("machinery"), canonical_repository("public")
        repo = canonical_repository(repository)
        _require(repo == (product if paths == ADOPTION else machinery))
        _require(type(number) is int and number > 0)
        pr = _api(f"repos/{repo}/pulls/{number}")
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        _require(is_commit_id(head) and is_commit_id(base) and head != base)
        _require(pr["number"] == number and pr["state"] == "open" and pr["base"]["ref"] == "main")
        _require(pr["base"]["repo"]["full_name"] == repo == pr["head"]["repo"]["full_name"])
        _require(expected_head is None or expected_head == head)
        _require(pr["changed_files"] == len(paths))
        if squash is None:
            compare = _api(f"repos/{repo}/compare/{base}...{head}")
            changed = compare["files"]
            _require(len(changed) == len(paths) and {r["filename"] for r in changed} == paths)
            _require(all(r["status"] == "modified" for r in changed))
            parent = compare["merge_base_commit"]["sha"]
            revisions = {parent: paths, head: paths}
            if repo == product:
                revisions[base] = revisions.get(base, set()) | {WORKFLOW}
            blobs = _blobs(repo, revisions)
            before, after = blobs[parent], blobs[head]
            if repo == product:
                _require(_product_enabled(blobs[base][WORKFLOW]))
        else:
            parent, candidate = squash
            before, after = _local(parent, paths), _local(candidate, paths)
            if repo == product:
                _require(os.environ.get("LU_REVIEW_RUNTIME") == "trusted-main")
                _require(_product_enabled(_local(base, {WORKFLOW})[WORKFLOW]))
        _require(all(before[path] != after[path] for path in paths))
        if repo == product:
            _adopt(before, after, pr["title"], machinery)
        else:
            day = date.fromisoformat(pr["created_at"][:10]).isoformat()
            _record(before, after, pr["title"], day, machinery, product)
        return True
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, RecursionError, cut.CutError,
            subprocess.SubprocessError, RuntimeError, yaml.YAMLError):
        return False
