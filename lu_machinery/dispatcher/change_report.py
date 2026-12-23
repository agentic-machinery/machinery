"""The provider transport carries a declaration separately from the caller's payload."""

import copy
import itertools
import json
import re
from pathlib import PurePosixPath

from lu_machinery.common import json_depth

INSTRUCTION = (
    "Dispatch change-report-v1. Report persistent changes, including committed and untracked files "
    "(both paths for a rename). Use checkout-relative files and opaque outside resource IDs for host "
    "data, other checkouts, settings or services (letters, digits and _ . : - only, at most 128). "
    "Exclude task scratch and dispatcher bookkeeping. "
    "Never report host paths or secrets. "
)
TEXT = (
    INSTRUCTION + 'Append exactly one final line after the requested payload, even for JSON or review replies: '
    'changes: {"files":["relative/path"],"outside":["resource-id"]} (empty array for either empty category), '
    'or changes: "none" if nothing changed. This transport line is removed before payload validation.\n'
)
STRUCTURED = (
    INSTRUCTION + 'Return the requested result under payload and a sibling changes field, '
    'either {"files":["relative/path"],"outside":["resource-id"]} or "none".\n'
)
OUTSIDE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
MISSING = "changes_report_missing_or_invalid"


def _root_definitions(payload: dict) -> dict:
    """Resolve before moving anything. Codex only accepts references to root definitions."""
    from referencing import Registry
    from referencing.exceptions import Unresolvable
    from referencing.jsonschema import DRAFT202012

    definitions: dict = {}
    names: dict[int, str] = {}
    serial = itertools.count()
    references = []
    nodes = []

    def define(target, name):
        if id(target) not in names:
            while name in definitions or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
                name = f"schema_{next(serial)}"
            definitions[name] = target
            names[id(target)] = name
        return names[id(target)]

    def collect(node, resolver):
        if not isinstance(node, dict):
            return
        nodes.append(node)
        for name, target in node.get("$defs", {}).items():
            define(target, name)
        if "$ref" in node:
            try:
                references.append((node, resolver.lookup(node["$ref"]).contents))
            except Unresolvable as exc:
                raise ValueError("unresolved output schema reference") from exc
        # Preserve document order for stable names and digests. Only walk schema
        # positions, never literal values or user-defined property names.
        for key, value in node.items():
            for child in DRAFT202012.subresources_of({key: value}):
                collect(child, resolver.in_subresource(DRAFT202012.create_resource(child)))

    collect(payload, Registry().resolver_with_root(DRAFT202012.create_resource(payload)))
    for node in nodes:
        node.pop("$defs", None)
        node.pop("$id", None)
    for node, target in references:
        node["$ref"] = "#/$defs/" + define(target, "payload")
    return definitions


def transport(schema: dict, *, reply: bool = False) -> dict:
    """Derive a wire schema only. Local references still address the payload schema.

    The provider is asked for the report; its ``reply`` is held to the payload alone (#3167).
    """

    changes = {"type": "object", "additionalProperties": False, "required": ["files", "outside"],
               "properties": {k: {"type": "array", "items": {"type": "string"}} for k in ("files", "outside")}}
    payload = copy.deepcopy(schema)
    payload.pop("$schema", None)
    definitions = _root_definitions(payload)
    return {"type": "object", "additionalProperties": False, "required": ["payload"] if reply else ["payload", "changes"],
            **({"$defs": definitions} if definitions else {}),
            "properties": {"payload": payload, "changes": {} if reply else {"anyOf": [
                {"type": "string", "enum": ["none"]}, changes]}}}


def filename(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 4096 and value != "." and "\x00" not in value
            and not value.startswith("/") and ".." not in value.split("/") and str(PurePosixPath(value)) == value
            and not re.search(r"[\ud800-\udfff]", value))


def normalize(value: object) -> dict:
    """Two empty lists say "none". An outside name in another form is kept as its opaque ID, never in clear."""
    from lu_machinery.dispatcher.change_capture import outside_id  # lazy-ok: most readers need only the instruction

    if value == "none":
        return {"files": [], "outside": []}
    if not isinstance(value, dict) or set(value) != {"files", "outside"}:
        raise ValueError(MISSING)
    files, outside = value["files"], value["outside"]
    if (not isinstance(files, list) or not isinstance(outside, list)
            or not all(filename(name) for name in files)
            or not all(isinstance(name, str) and name.strip() for name in outside)):
        raise ValueError(MISSING)
    return {"files": sorted(set(files)),
            "outside": sorted({name if OUTSIDE.fullmatch(name) else outside_id(name) for name in outside})}


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError(MISSING)
    return result


def extract(record: dict, text: str | None, *, structured: bool = False) -> str | None:
    """Only the final attempt counts. A bad report never costs the payload beside it; a bad payload stays as sent."""
    record["changes_report"] = None
    if not text:
        return text
    try:
        if structured:
            repeated: list[dict] = []

            def pairs(items):
                result = dict(items)
                if len(result) != len(items):
                    repeated.append(result)
                return result

            obj = json_depth.loads(text, max_depth=512, object_pairs_hook=pairs)
            if not isinstance(obj, dict) or "payload" not in obj or not set(obj) <= {"payload", "changes"}:
                return text
            value = obj.get("changes")
            if any(item is not value for item in repeated):
                return text  # a repeated key outside the report leaves the payload ambiguous
            text = json.dumps(obj["payload"], ensure_ascii=False, allow_nan=False)
            if repeated:
                return text
        else:
            body, sep, line = text.rstrip().rpartition("\n")
            if not sep and line.startswith("changes:") and record.get("mode") == "read-only":
                return ""  # a report alone is no reply, and the reply is a read-only task's whole deliverable
            if not sep or not line.startswith("changes:") or re.search(r"(?m)^changes:", body):
                return text
            text = body.removesuffix("\r")
            value = json_depth.loads(line[len("changes:"):], max_depth=4, object_pairs_hook=_unique)
        report = normalize(value)
        if len(json.dumps(report)) <= 256 * 1024:
            record["changes_report"] = report
    except (ValueError, RecursionError, UnicodeError):
        pass
    return text


def enforce(record: dict) -> None:
    """Warn on a delivered record without a valid report. The deliverable alone decides the status (#3167)."""
    audit = record.get("change_audit")
    report = audit.get("reported") if isinstance(audit, dict) else None
    try:
        if isinstance(report, dict) and normalize(report) == report:
            return
    except ValueError:
        pass
    if record.get("status") == "done":
        record["changes_report_warning"] = MISSING
