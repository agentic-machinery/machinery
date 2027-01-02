"""Recording and parsing blind edition-2.0 comparisons without trusting caller claims."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api import page_history
from lu_machinery.ops import page_comparison as cmp_mod

PAGE = "a1/lesson-05"
OLD_TEXT = "Стара версія уроку описує алфавіт дуже коротко.\nУ ній немає діалогів для початківців.\n"
NEW_TEXT = (
    "Мама вже тут, а тато на роботі сьогодні.\n"
    "Олена читає нову книгу в класі щодня.\n"
    "Ми вивчаємо українські голосні звуки разом.\n"
    "Студенти вітаються українською мовою щоранку.\n"
)
UK_PROMPT = "Напиши перший урок української мови для початківців з прикладами та вправами.\n"
UK_INST = "Ти пишеш навчальний урок виключно українською мовою без англійських вказівок.\n"
EN_PROMPT = "Write the first Ukrainian lesson for beginners with examples and exercises.\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def make_writer_dir(
    root: Path,
    name: str = "writer-run-1",
    *,
    model: str = "claude-opus-5-6",
    prompt: str = UK_PROMPT,
    instructions: str | None = UK_INST,
    response: str = NEW_TEXT,
    started_at: str = "2026-12-25T09:00:00Z",
    finished_at: str = "2026-12-25T09:10:00Z",
    meta_overrides: dict[str, Any] | None = None,
) -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "role": "writer",
        "cli": "codex",
        "transport": "app-server",
        "model": model,
        "effort": "high",
        "returncode": 0,
        "turn_status": "completed",
        "turn_error": None,
        "started_at": started_at,
        "finished_at": finished_at,
        "prompt_file": "prompt.md",
        "prompt_sha256": _sha(prompt),
        "response_file": "response.txt",
        "response_sha256": _sha(response),
        "events_record": "app_server_events.jsonl",
    }
    _write(folder / "prompt.md", prompt)
    _write(folder / "response.txt", response)
    if instructions is not None:
        _write(folder / "instructions.md", instructions)
        meta["instructions_file"] = "instructions.md"
        meta["instructions_sha256"] = _sha(instructions)
    if meta_overrides:
        meta.update(meta_overrides)
    _write(folder / "clean_start_meta.json", meta)
    return folder


def format_blind_order(first_text: str, second_text: str) -> str:
    h1, h2 = _sha(first_text), _sha(second_text)
    return (
        "Порівняй два тексти наосліп і вибери кращий.\n\n"
        f"=== TEXT {h1} ===\n{first_text.rstrip(chr(10))}\n=== END TEXT {h1} ===\n\n"
        f"=== TEXT {h2} ===\n{second_text.rstrip(chr(10))}\n=== END TEXT {h2} ===\n\n"
        "Заверши відповідь рядком: WINNER: <sha256>\n"
    )


def make_judge_run(
    tasks: Path,
    task_id: str,
    model: str,
    *,
    prompt: str,
    result: str,
    page: str | None = PAGE,
    status: str = "done",
    minute: int = 20,
    extra: dict[str, Any] | None = None,
) -> Path:
    run: dict[str, Any] = {
        "task_id": task_id,
        "run_nonce": f"nonce-{task_id}",
        "status": status,
        "repo": "public",
        "page": page,
        "model": model,
        "started_at": f"2026-12-25T09:{minute:02d}:00Z",
        "finished_at": f"2026-12-25T09:{minute + 1:02d}:00Z",
        "prompt_sha256": _sha(prompt),
        "result_sha256": _sha(result),
    }
    if extra:
        run.update(extra)
    _write(tasks / f"{task_id}.json", run)
    _write(tasks / f"{task_id}.prompt", prompt)
    _write(tasks / f"{task_id}.result", result)
    return tasks / f"{task_id}.json"


def test_help_documents_blind_order_blocks_and_fixed_winner_line(capsys: pytest.CaptureFixture[str]) -> None:
    """Callers starting blind judges must find the exact block format and WINNER line in --help."""
    for argv in (["--help"], ["record", "--help"]):
        with pytest.raises(SystemExit) as exc:
            cmp_mod.main(argv)
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "=== TEXT <64-hex-sha256> ===" in out
        assert "=== END TEXT <64-hex-sha256> ===" in out
        assert "WINNER: <64-hex-sha256>" in out


def test_record_cli_records_comparison_without_prompt_text_or_server_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """AC-04 & AC-05: recording writes only fingerprints, run names, models, times and choices, and appends without overwriting."""
    monkeypatch.setattr(cmp_mod, "batch_state_dir", lambda: tmp_path)
    secret_parent = tmp_path / "private-server-path"
    writer = make_writer_dir(secret_parent, "writer-a1-05")
    tasks = tmp_path / "tasks"
    order_ab = format_blind_order(OLD_TEXT, NEW_TEXT)
    order_ba = format_blind_order(NEW_TEXT, OLD_TEXT)
    new_sha = _sha(NEW_TEXT)
    make_judge_run(tasks, "judge-gpt", "gpt-6.3-astra", prompt=order_ab, result=f"Другий текст кращий.\nWINNER: {new_sha}\n", minute=20)
    make_judge_run(tasks, "judge-gem", "gemini-4-neon-high", prompt=order_ba, result=f"Перший текст живіший.\nWINNER: {new_sha}\n", minute=22)

    assert cmp_mod.main(["record", "--page", PAGE, "--writer", str(writer), "--judge", "judge-gpt", "--judge", "judge-gem"]) == 0
    out = capsys.readouterr().out
    assert "recorded" in out and "lang=uk" in out and "winner=new" in out
    assert str(secret_parent) not in out

    history_file = tmp_path / f"page-history/{PAGE}.json"
    raw = history_file.read_text(encoding="utf-8")
    for forbidden in (str(tmp_path), "private-server-path", "Напиши перший урок", "Мама вже тут", "Стара версія"):
        assert forbidden not in raw
    rows = page_history.read(tmp_path, PAGE)["comparisons"]
    assert len(rows) == 1
    assert rows[0]["writer_run"] == "writer-a1-05"
    assert rows[0]["writer_model"] == "claude-opus-5-6"
    assert rows[0]["prompt_language"] == "uk"
    assert rows[0]["winner"] == "new"
    assert [(j["task_id"], j["choice"]) for j in rows[0]["judges"]] == [("judge-gem", "new"), ("judge-gpt", "new")]

    # Re-running the same comparison leaves the stored row untouched; a second comparison adds a second row.
    before_bytes = history_file.read_bytes()
    assert cmp_mod.main(["record", "--page", PAGE, "--writer", str(writer), "--judge", "judge-gpt", "--judge", "judge-gem"]) == 0
    assert history_file.read_bytes() == before_bytes

    writer2 = make_writer_dir(secret_parent, "writer-a1-05-v2", response=NEW_TEXT + "Ще одне речення для уроку.\n")
    v2_text = (writer2 / "response.txt").read_text(encoding="utf-8")
    make_judge_run(tasks, "judge-v2", "gpt-6.3-astra", prompt=format_blind_order(OLD_TEXT, v2_text),
                   result=f"WINNER: {_sha(v2_text)}\n", minute=30)
    assert cmp_mod.main(["record", "--page", PAGE, "--writer", str(writer2), "--judge", "judge-v2"]) == 0
    assert len(page_history.read(tmp_path, PAGE)["comparisons"]) == 2


def test_record_accepts_attached_judge_order_packet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Judges that receive the two texts in a mounted input file named by SHA-256 verify via TaskFiles."""
    monkeypatch.setattr(cmp_mod, "batch_state_dir", lambda: tmp_path)
    writer = make_writer_dir(tmp_path / "runs", "writer-attached")
    tasks = tmp_path / "tasks"
    packet_text = format_blind_order(OLD_TEXT, NEW_TEXT)
    packet = tasks / "judge-att.inputs/order.md"
    _write(packet, packet_text)
    pkt_sha = _sha(packet_text)
    brief = f"Judge the blind pair in packet {pkt_sha}."
    mount = {"bytes": len(packet_text.encode()), "mount": "/agy-inputs/0", "sha256": pkt_sha}
    make_judge_run(
        tasks, "judge-att", "gpt-6.3-astra", prompt=brief, result=f"WINNER: {_sha(NEW_TEXT)}\n",
        extra={"write_boundary": {"inputs": [mount]}, "options": {"inputs": json.dumps([{**mount, "path": str(packet)}])}},
    )
    row = cmp_mod.record_comparison(PAGE, writer, ["judge-att"], state=tmp_path)
    assert row["winner"] == "new" and row["new_sha256"] == _sha(NEW_TEXT) and row["old_sha256"] == _sha(OLD_TEXT)


@pytest.mark.parametrize("fault", [
    "words_answer", "two_winners", "winner_not_last", "unknown_winner_hash", "missing_text", "tampered_block",
    "private_judge", "missing_prompt", "english_instructions",
])
def test_record_refuses_malformed_answers_missing_orders_and_private_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fault: str,
) -> None:
    """Only the fixed WINNER line and hash-verified texts are accepted; no server path or private name appears in errors."""
    monkeypatch.setattr(cmp_mod, "batch_state_dir", lambda: tmp_path)
    secret_dir = tmp_path / "secret-host-folder"
    writer = make_writer_dir(secret_dir, "writer-1", instructions="Write in English only." if fault == "english_instructions" else UK_INST)
    tasks = tmp_path / "tasks"
    new_sha, old_sha = _sha(NEW_TEXT), _sha(OLD_TEXT)
    order = format_blind_order(OLD_TEXT, NEW_TEXT)
    result = f"WINNER: {new_sha}\n"
    extra: dict[str, Any] = {}
    if fault == "words_answer":
        result = "Text Two is clearly better.\n"
    elif fault == "two_winners":
        result = f"WINNER: {old_sha}\nWINNER: {new_sha}\n"
    elif fault == "winner_not_last":
        result = f"WINNER: {new_sha}\nSome trailing explanation.\n"
    elif fault == "unknown_winner_hash":
        result = f"WINNER: {'0' * 64}\n"
    elif fault == "missing_text":
        order = f"=== TEXT {new_sha} ===\n{NEW_TEXT.rstrip(chr(10))}\n=== END TEXT {new_sha} ===\n"
    elif fault == "tampered_block":
        order = order.replace("Стара версія", "Інша версія")
    elif fault == "private_judge":
        extra["ticket_source_private"] = True
    elif fault == "missing_prompt":
        (writer / "prompt.md").unlink()
    make_judge_run(tasks, "secret-judge-name", "gpt-6.3-astra", prompt=order, result=result, extra=extra)
    rc = cmp_mod.main(["record", "--page", PAGE, "--writer", str(writer), "--judge", "secret-judge-name"])
    err = capsys.readouterr().err
    if fault == "english_instructions":
        assert rc == 0
        assert page_history.read(tmp_path, PAGE)["comparisons"][0]["prompt_language"] == "en"
    else:
        assert rc == 1
        assert "secret-host-folder" not in err
        assert "secret-judge-name" not in err
        assert "Напиши перший урок" not in err


def test_sentence_matching_handles_stress_marks_html_and_ts_escapes() -> None:
    """Winner prose matches rendered page text, story JSON and TS strings, and rejects unrelated text."""
    winner = "Мама вже тут, а тато на роботі.\nОлена читає нову книгу щодня.\nЦе третє речення для перевірки.\nЦе четверте речення для уроку.\n"
    lesson_ts = "const x = { uk: 'Ма́ма вже тут, а та́то на робо́ті.', note: '<strong>Оле́на</strong> читає нову книгу щодня.' };"
    assert cmp_mod.winner_matches_page(winner, lesson_ts) is True
    only_one = "const x = { uk: 'Ма́ма вже тут, а та́то на робо́ті.' };"
    assert cmp_mod.winner_matches_page(winner, only_one) is False
