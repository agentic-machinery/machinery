import hashlib
import json
import struct
import subprocess
import sys
from decimal import InvalidOperation

import pytest

from lu_machinery.hygiene import lesson_sources as sources

PDF = b"%PDF-1.6\nsynthetic lesson source\n"
GIF = b"GIF89a\x01\x00\x01\x00"


@pytest.fixture
def intake(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    return project, incoming, project / "data/raw/lesson-sources"


def run(project, incoming, *options):
    return sources.main(["--project-root", str(project), *options, str(incoming)])


def test_repeated_digest_keeps_one_copy_and_one_index_row(intake, capsys):
    project, incoming, vault = intake
    original = incoming / "nested" / "book.raw"
    original.parent.mkdir()
    original.write_bytes(PDF)
    (incoming / "sources.jsonl").write_text(json.dumps({
        "path": "nested/book.raw",
        "url": "https://example.test/Book?edition=2#p10",
        "archive_url": "https://archive.example.test/Book",
        "pages": [{"kind": "lesson", "slug": "a"}, {"kind": "seminar", "slug": "b"}],
    }) + "\n")

    assert run(project, incoming) == 0
    assert capsys.readouterr().out == "new=1 known=0 refused=0\n"
    before = (vault / "index.jsonl").read_bytes()
    assert run(project, incoming) == 0
    assert capsys.readouterr().out == "new=0 known=1 refused=0\n"
    assert (vault / "index.jsonl").read_bytes() == before
    digest = hashlib.sha256(PDF).hexdigest()
    assert [file.name for file in vault.glob("*.pdf")] == [f"{digest}.pdf"]
    assert (vault / f"{digest}.pdf").read_bytes() == original.read_bytes() == PDF
    [line] = before.splitlines()
    row = json.loads(line)
    assert (row["sha256"], row["size"], row["type"]) == (digest, len(PDF), "application/pdf")
    [citation] = row["citations"]
    assert citation == {
        "original_path": str(original),
        "url": "https://example.test/Book?edition=2#p10",
        "archive_url": "https://archive.example.test/Book",
        "pages": [{"kind": "lesson", "slug": "a"}, {"kind": "seminar", "slug": "b"}],
    }
    assert row["text_layer"] == "unknown"

    subprocess.run(["git", "init", "-q", project], check=True, timeout=30)
    ignored = subprocess.run(
        ["git", "-C", project, "check-ignore", str(vault / "index.jsonl"), str(vault / f"{digest}.pdf")],
        capture_output=True, check=True, text=True, timeout=30,
    )
    assert len(ignored.stdout.splitlines()) == 2

    with (incoming / "sources.jsonl").open("a") as manifest:
        manifest.write(json.dumps({
            "path": "nested/book.raw",
            "url": "https://example.test/Book#p11",
            "pages": [{"kind": "lesson", "slug": "c"}],
        }) + "\n")
    assert run(project, incoming) == 0
    assert capsys.readouterr().out == "new=0 known=1 refused=0\n"
    [line] = (vault / "index.jsonl").read_text().splitlines()
    _, added = json.loads(line)["citations"]
    assert added["url"] == "https://example.test/Book#p11"
    assert added["pages"] == [{"kind": "lesson", "slug": "c"}]


def test_cut_copy_never_publishes_object_or_row(intake, monkeypatch, capsys):
    project, incoming, vault = intake
    original = incoming / "book.raw"
    original.write_bytes(PDF)

    def cut(source, target, *args, **kwargs):
        target.write(source.read(8))

    monkeypatch.setattr(sources.shutil, "copyfileobj", cut)
    assert run(project, incoming) == 1
    assert capsys.readouterr().out == "new=0 known=0 refused=1\n"
    assert not (vault / "index.jsonl").exists()
    assert not list(vault.glob("*.pdf"))
    assert original.read_bytes() == PDF


def test_links_are_refused(intake, capsys):
    project, incoming, vault = intake
    outside = incoming.parent / "outside"
    outside.mkdir()
    original = outside / "book.raw"
    original.write_bytes(PDF)
    (incoming / "file-link").symlink_to(original)
    (incoming / "dir-link").symlink_to(outside, target_is_directory=True)
    (incoming / "hard-link").hardlink_to(original)

    assert run(project, incoming) == 1
    assert capsys.readouterr().out == "new=0 known=0 refused=3\n"
    assert not (vault / "index.jsonl").exists()


def test_folder_selection_cannot_escape_input_root(intake, capsys):
    project, incoming, vault = intake
    outside = incoming.parent / "outside"
    outside.mkdir()
    (outside / "book.raw").write_bytes(PDF)

    assert sources.main(["--project-root", str(project), str(incoming), "../outside"]) == 1
    assert capsys.readouterr().out == "new=0 known=0 refused=1\n"
    assert not (vault / "index.jsonl").exists()


def test_file_changed_during_copy_is_refused(intake, monkeypatch, capsys):
    project, incoming, vault = intake
    original = incoming / "book.raw"
    original.write_bytes(PDF)
    real_copy = sources.shutil.copyfileobj

    def mutate(source, target, *args, **kwargs):
        real_copy(source, target, *args, **kwargs)
        original.write_bytes(PDF + b"more bytes\n")

    monkeypatch.setattr(sources.shutil, "copyfileobj", mutate)
    assert run(project, incoming) == 1
    assert capsys.readouterr().out == "new=0 known=0 refused=1\n"
    assert not (vault / "index.jsonl").exists()
    assert not list(vault.glob("*.pdf"))


def test_dry_run_counts_only_and_writes_nothing(intake, capsys):
    project, incoming, vault = intake
    (incoming / "map.raw").write_text('{"type":"Point","coordinates":[0,0]}\n')
    (incoming / "same-file.pdf").write_text('{"type":"Point","coordinates":[0,0]}\n')
    (incoming / "private.pdf").write_bytes(b"\x00\xff\x01\x80")

    assert run(project, incoming, "--dry-run") == 1
    captured = capsys.readouterr()
    assert captured.out == "new=1 known=1 refused=1\n"
    assert captured.err == ""
    assert not vault.parent.exists()


def test_stores_supported_types_by_content_and_records_missing_metadata(intake, capsys):
    project, incoming, vault = intake
    cases = {
        "djvu": (b"AT&TFORM\x00\x00\x00\x0aDJVU", "image/vnd.djvu"),
        "gif": (GIF, "image/gif"),
        "wav": (
            b"RIFF" + struct.pack("<I", 38) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 8000, 1, 8)
            + b"data" + struct.pack("<I", 2) + b"\x80\x80",
            "audio/x-wav",
        ),
        "html": (b"<html><body>sample</body></html>", "text/html"),
        "txt": (b"{A plain source.}\n", "text/plain"),
        "geojson": (b'{"type":"Point","coordinates":[0,0]}', "application/geo+json"),
    }
    for ending, (payload, _) in cases.items():
        (incoming / f"{ending}.raw").write_bytes(payload)

    paths = [str(incoming / f"{ending}.raw") for ending in cases]
    assert sources.main(["--project-root", str(project), *paths]) == 0
    assert capsys.readouterr().out == f"new={len(cases)} known=0 refused=0\n"
    rows = {row["sha256"]: row for row in map(json.loads, (vault / "index.jsonl").read_text().splitlines())}
    for ending, (payload, media_type) in cases.items():
        digest = hashlib.sha256(payload).hexdigest()
        assert (vault / f"{digest}.{ending}").read_bytes() == payload
        assert rows[digest]["type"] == media_type
        [citation] = rows[digest]["citations"]
        assert citation["url"] == citation["archive_url"] == citation["pages"] == "unknown"


def test_geojson_beyond_the_nesting_limit_is_refused(intake, capsys):
    project, incoming, vault = intake
    bracket_pairs = 70
    (incoming / "map.raw").write_text(
        '{"type":"FeatureCollection","features":[],"extra":'
        + "[" * bracket_pairs + "0" + "]" * bracket_pairs + "}"
    )

    assert run(project, incoming, "--dry-run") == 1
    assert capsys.readouterr().out == "new=0 known=0 refused=1\n"
    assert not vault.parent.exists()


@pytest.mark.parametrize("from_parent", [False, True], ids=["unmatched-row", "nested-manifest"])
def test_citation_metadata_without_a_matching_input_is_counted(intake, capsys, from_parent):
    project, incoming, vault = intake
    downloads = incoming / "sources"
    downloads.mkdir()
    (downloads / "book.raw").write_bytes(PDF)
    (downloads / "sources.jsonl").write_text(json.dumps({
        "path": "book.raw" if from_parent else "sources/book.raw",
        "url": "https://example.test/Book",
    }) + "\n")

    assert run(project, incoming if from_parent else downloads) == 1
    assert capsys.readouterr().out == "new=1 known=0 refused=1\n"
    [line] = (vault / "index.jsonl").read_text().splitlines()
    assert json.loads(line)["citations"][0]["url"] == "unknown"


def test_retry_recovers_the_text_status_of_an_object_without_an_index(intake):
    project, incoming, vault = intake
    (incoming / "picture.raw").write_bytes(GIF)
    assert run(project, incoming) == 0
    index = vault / "index.jsonl"
    assert json.loads(index.read_text())["text_layer"] is False
    index.unlink()

    assert run(project, incoming) == 0
    assert json.loads(index.read_text())["text_layer"] is False
    assert len(list(vault.glob("*.gif"))) == 1


@pytest.mark.parametrize("error", [InvalidOperation, RuntimeError])
def test_parser_failure_refuses_one_file_and_indexes_the_batch(intake, capsys, monkeypatch, error):
    project, incoming, vault = intake
    (incoming / "book.raw").write_bytes(PDF)
    (incoming / "map.raw").write_text('{"type":"Point","coordinates":[0,0]}')

    def decoder_error(stream, *, use_float):
        assert use_float is True
        raise error

    monkeypatch.setattr(sources.json_backend, "basic_parse", decoder_error)
    assert run(project, incoming) == 1
    captured = capsys.readouterr()
    assert captured.out == "new=1 known=0 refused=1\n"
    assert captured.err == ""
    [line] = (vault / "index.jsonl").read_text().splitlines()
    row = json.loads(line)
    assert (vault / f"{row['sha256']}.pdf").read_bytes() == PDF


def test_invalid_maps_leave_the_surrounding_sources_indexed(intake, capsys):
    project, incoming, vault = intake
    good = {"00-start.raw": b"First valid source.\n", "99-end.raw": b"Last valid source.\n"}
    for name, payload in good.items():
        (incoming / name).write_bytes(payload)
    invalid = {
        "01-nesting.raw": b'{"type":"FeatureCollection","features":[],"extra":' + b"[" * 70 + b"0" + b"]" * 70 + b"}",
        "02-exponent.raw": b'{"type":"Point","coordinates":[1e309,0]}',
        "03-integer.raw": b'{"type":"Point","coordinates":[' + b"1" * 5000 + b',0]}',
        "04-encoding.raw": b'{"type":"Point","coordinates":[0,0],"label":"\xff"}',
        "05-cutoff.raw": b'{"type":"Point","coordinates":[0,0]',
    }
    for name, payload in invalid.items():
        (incoming / name).write_bytes(payload)

    assert run(project, incoming) == 1
    captured = capsys.readouterr()
    assert captured.out == "new=2 known=0 refused=5\n"
    assert captured.err == ""
    rows = [json.loads(line) for line in (vault / "index.jsonl").read_text().splitlines()]
    assert {row["sha256"] for row in rows} == {hashlib.sha256(payload).hexdigest() for payload in good.values()}
    assert len(list(vault.glob("*.txt"))) == 2
    assert not list(vault.glob("*.geojson"))


def test_map_byte_limit_refuses_input_without_an_unraisable_decoder_error(intake, capsys, monkeypatch):
    project, incoming, vault = intake
    (incoming / "map.raw").write_text('{"type":"Point","coordinates":[0,0]}')
    monkeypatch.setattr(sources, "GEOJSON_BYTES", 16)
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)

    assert run(project, incoming, "--dry-run") == 1
    captured = capsys.readouterr()
    assert captured.out == "new=0 known=0 refused=1\n"
    assert captured.err == ""
    assert not unraisable
    assert not vault.parent.exists()


def test_index_refuses_a_digest_with_the_wrong_type(intake, capsys):
    project, incoming, vault = intake
    (incoming / "book.raw").write_bytes(PDF)
    assert run(project, incoming) == 0
    capsys.readouterr()
    index = vault / "index.jsonl"
    entry = json.loads(index.read_text())
    entry["sha256"] = 0
    index.write_text(json.dumps(entry) + "\n")

    assert run(project, incoming, "--dry-run") == 2
    assert capsys.readouterr().out == "new=0 known=0 refused=1\n"
