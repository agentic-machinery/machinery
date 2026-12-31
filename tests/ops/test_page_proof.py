"""Publication must use the finished runs, including replies outside the dashboard window."""

import base64
import hashlib
import json
import os
import subprocess
import threading
from collections import Counter
from contextvars import ContextVar
from datetime import UTC, datetime

import pytest

from lu_machinery.api import page_history
from lu_machinery.api.page_life import collect_git_file_index
from lu_machinery.ops import page_proof as proof
from lu_machinery.opsec import prepublish as gate
from lu_machinery.orchestration.stale_task_records import archive_terminal
from lu_machinery.publish import github as pub
from lu_machinery.review import closeout_cli
from tests.opsec_fixtures import CATALOG

PAGE = "a1/lesson-05"
PATH = "site/src/data/a1/lessons/lesson-05/lesson.ts"
RECORD = f"plans/teacher-reads/{PAGE}.json"
SOUND = "plans/a1-course/lessons/lesson-05/receipt.json"
OLD, NEW = "a" * 64, "b" * 64
BASE, HEAD = "c" * 40, "d" * 40
MODEL = "gemini-4-neon-high"


def stamp(n):
    return f"2026-12-25T10:{n:02d}:00Z"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def add_version(root, page, path):
    digest = sha(json.dumps([page, {path: hashlib.sha256((root / path).read_bytes()).hexdigest()}], separators=(",", ":")))
    write(root / f"site/page-versions/{page}/index.json", {
        "schema": "page-versions.v1", "page": page, "kept": [],
        "selected": {"date": "2026-12-25", "version": "1.0", "sha256": digest, "change": "First release."},
    })


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(proof, "batch_state_dir", lambda: tmp_path)
    monkeypatch.setattr(proof, "product_root", lambda: tmp_path)
    monkeypatch.setattr(proof, "SITE", "unit/public")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    api = {}

    def add(name, n, fp, reply):
        prompt = f"Check {PAGE} {fp}"
        run = dict(task_id=name, status="done", run_nonce=f"nonce-{name}", page=PAGE, repo="public",
                   model=MODEL, started_at=stamp(n), finished_at=stamp(n+1), result_sha256=sha(reply), prompt_sha256=sha(prompt))
        write(tasks / f"{name}.json", run)
        (tasks / f"{name}.prompt").write_text(prompt)
        (tasks / f"{name}.result").write_text(reply)
        page_history.record_settled(run, tmp_path)

    steps = ["sound", "teacher_read", "ukrainian_check", "teacher_repairs", "teacher_reread", "final_read"]
    write(tmp_path / "plans/workflow/a1.json", {"steps": [
        {"id": sid, "required_for_publish": True, "proof": {}} for sid in steps]})
    sound = {"clip": {"word": "intro"}}
    sound_hash = sha(json.dumps(sound, separators=(",", ":")))
    check = dict(runner="sound", run_id="nonce-sound")
    write(tmp_path / SOUND, dict(sound=sound, sound_check_run=dict(**check, recorded_at=stamp(1), sound_sha256=sound_hash)))
    add("sound", 1, OLD, f"Sound run: nonce-sound {sound_hash}")
    point = {"place": "1", "issue": "wrong", "quote": "old"}
    inputs = dict(plan_sha256="e" * 64, tutor_sha256="f" * 64)
    first = json.dumps(dict(**inputs, fingerprint=OLD, must=[point]))
    last = json.dumps(dict(**inputs, fingerprint=NEW, must=[]))
    add("first", 2, OLD, first)
    add("last", 6, NEW, last)
    response = f"{first}\n{last}"
    record = dict(**inputs, page=PAGE, model="gemini-4-neon", task=["first", "last"], before_fingerprint=OLD, fingerprint=NEW,
                  response=response, response_sha256=sha(response), must_count=1, sound_check_run=check, sound_sha256=sound_hash,
                  must=[dict(point, status="repaired", proof="corrected word")], writer="claude-opus-5-6",
                  editor="gpt-6.3-astra", reviewer=MODEL, verdicts={}, step_timestamps={})
    for n, step, fp in [(4, "ukrainian_check", OLD), (8, "final_read", NEW)]:
        url = f"https://github.com/unit/public/pull/42#issuecomment-{n}"
        body = f"{PAGE} {step} {fp}\nVERDICT: APPROVED"
        if n == 8:
            body += f"\nSound run: nonce-sound {sound_hash}"
        record["verdicts"][step] = url
        record["step_timestamps"][step] = stamp(n)
        api[f"issues/comments/{n}"] = dict(created_at=stamp(n), html_url=url, body=body, author_association="MEMBER")
        add(step, n, fp, body)
    add("independent", 9, NEW, "VERDICT: APPROVE")
    task = tasks / "independent.json"
    write(task, dict(json.loads(task.read_text()), page=None, worktree_base_sha=HEAD, pr=42, review_profile="ukrainian"))
    api["pulls/42"] = {"number": 42, "head": {"sha": HEAD}, "merge_commit_sha": BASE}
    api[f"commits/{BASE}/pulls"] = [api["pulls/42"]]
    api["deployments?environment=github-pages&per_page=100"] = [{"id": 1, "sha": BASE}]
    api["deployments/1/statuses?per_page=100"] = [{"state": "success"}]
    marker = (f"### Cross-family review\nReview profile: ukrainian\nSources MCP calls: 1\nhead: {HEAD}\n"
              "Reviewer family: google\nVERDICT: APPROVED\nReviewer model: gemini-4-neon-high\nReviewer effort: high\n"
              "Authored by: gpt-6.3-astra\nTask id: independent\n\n"
              f"<!-- cf-verdict v1 sha={HEAD} task=independent started={stamp(9)[:-1]}.000000Z verdict=APPROVED "
              "model=gemini-4-neon-high family=google review_profile=ukrainian sources_calls=1 effort=high -->")
    comment = dict(body=marker, user={"login": "seat"}, author_association="MEMBER",
                   created_at=stamp(11), updated_at=stamp(11), id=999, html_url="https://github.com/unit/public/pull/42#issuecomment-999")
    monkeypatch.setattr(closeout_cli, "load_pull_request_comments", lambda *_: ([comment], "seat"))
    monkeypatch.setattr(proof.page_life, "collect_git_file_index", lambda _, files: (
        True, {files[0]: {"pr_number": 42, "sha": BASE}}, {}))
    write(tmp_path / RECORD, record)
    monkeypatch.setattr(proof, "local_changes", lambda *_: [])
    monkeypatch.setattr(proof, "github", lambda *_: api.get)
    write(tmp_path / PATH, {"title": "Lesson"})
    add_version(tmp_path, PAGE, PATH)
    tree_api(api, PATH)
    for path in (PATH, f"site/page-versions/{PAGE}/index.json"):
        api[f"contents/{path}?ref={HEAD}"] = {"content": base64.b64encode((tmp_path / path).read_bytes()).decode()}
    return tmp_path, record, api


def test_print_only_sentence_does_not_block_language_or_sound_proof(site, capsys):
    """The course check's in_print entry used to invalidate both checks on the same receipt."""
    root, _, _ = site
    workflow = root / "plans/workflow/a1.json"
    plan = json.loads(workflow.read_text())
    plan["steps"].append({
        "id": "auto_checks", "required_for_publish": True,
        "proof": {"kind": "a1_receipt", "path": SOUND},
    })
    write(workflow, plan)

    # The course check fixture from learn-ukrainian/learn-ukrainian.github.io#14843, with the site's recorded clip.
    receipt = json.loads((root / SOUND).read_text())
    receipt.update(
        ukrainian={
            "sha256": "21d5f2da812e9d6acd3880a06aab802ec09658eefda645e670dee38372b8ae3f",
            "words": {
                "кіт": {"lemmas": ["кіт"], "stress": []},
                "це": {"lemmas": ["це"], "stress": []},
                "вихід": {"lemmas": ["вихід"], "stress": ["ви́хід"]},
            },
            "russianisms": [], "phrases": [],
        },
        links={},
        sound_recorded_at=stamp(1),
        in_print={"Це ви́хід.": "joined"},
    )
    write(root / SOUND, receipt)
    assert proof.main(["--page", PAGE]) == 0
    output = capsys.readouterr().out
    assert f"{PAGE}  auto_checks  proved" in output
    assert f"{PAGE}  sound  proved" in output


@pytest.mark.parametrize(("fault", "step"), [
    ("invented task", "teacher_read"), ("failed", "teacher_read"), ("model", "teacher_read"),
    ("copied input", "teacher_read"), ("copied answer", "teacher_read"), ("altered hash", "teacher_read"),
    ("invented repair", "teacher_repairs"), ("invented reread", "teacher_reread"),
    ("invented verdict", "ukrainian_check"), ("no reviewer", "final_read"),
    ("same family", "final_read"), ("sound nonce", "sound"), ("sound bytes", "sound"),
])
def test_invented_steps_cannot_be_proved_by_consistent_page_history(site, capsys, fault, step):
    root, record, api = site
    tasks = root / "tasks"
    path = tasks / "first.json"
    run = json.loads(path.read_text())
    match fault:
        case "invented task":
            record["task"][0] = "absent"
        case "failed":
            run["status"] = "timeout"
        case "model":
            run["model"] = "gpt-6.3-astra"
        case "copied input":
            prompt = f"Check {PAGE} {NEW}"
            run["prompt_sha256"] = sha(prompt)
            (tasks / "first.prompt").write_text(prompt)
        case "copied answer":
            (tasks / "first.result").write_text("different")
        case "altered hash":
            record["response_sha256"] = OLD
        case "invented repair":
            record["must"].clear()
        case "invented reread":
            record["task"][1] = "first"
        case "invented verdict":
            del api["issues/comments/4"]
        case "no reviewer":
            (tasks / "final_read.json").unlink()
        case "same family":
            record["editor"] = "gemini-4-hydrogen-medium"
        case "sound nonce":
            write(tasks / "sound.json", dict(json.loads((tasks / "sound.json").read_text()), run_nonce="other"))
        case "sound bytes":
            receipt = json.loads((root / SOUND).read_text())
            receipt["sound"]["clip"]["word"] = "new"
            write(root / SOUND, receipt)
    write(path, run)
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 1
    assert f"{PAGE}  {step}  missing" in capsys.readouterr().out


@pytest.mark.parametrize("case", [
    "two", "repeated task", "unlabelled", "unindexed", "missing", "changed", "duplicate", "broken", "prose", "private prose",
    "unlabelled private prose", "unlabelled private blank", "unlabelled missing", "stale prompt", "stale result",
])
def test_teacher_reply_must_account_for_every_json_line(site, publish, capsys, case):
    """A complete reply can be refused, or a missing, altered, repeated or unreadable answer can disappear."""
    root, record, _ = site
    first, last = record["response"].splitlines()
    extra = json.dumps(dict(json.loads(first), must=[], part="second"))
    reply = f"{first}\n{extra}\n"
    if case.endswith("prose"):
        reply = f"{first}\nI checked the second part too.\n"
    elif case == "broken":
        reply = f'{first}\n  {{"part":\n'
    elif case == "duplicate":
        reply = f"{first}\n{first}\n"
    elif case not in {"missing", "unlabelled missing"}:
        recorded = extra.replace("second", "secoNd") if case == "changed" else extra
        record.update(response=f"{first}\n{recorded}\n{last}")
        if case == "repeated task":
            record["task"].insert(0, "first")
        if case == "unlabelled private blank" or case.startswith("stale"):
            reply = f"{first}\n\n{extra}\n"
    if case.startswith(("unlabelled", "stale")) or case == "unindexed":
        del record["task"]
        (root / "page-history" / f"{PAGE}.json").unlink()
    record["response_sha256"] = sha(record["response"])
    write(root / RECORD, record)
    task = root / "tasks/first"
    task.with_suffix(".result").write_text(reply)
    run = json.loads(task.with_suffix(".json").read_text())
    run.update(result_sha256=sha(reply), ticket_source_private="private" in case)
    write(task.with_suffix(".json"), run)
    if case.startswith("stale"):
        stale = dict(run, task_id="earlier", run_nonce="older", result_sha256=sha("earlier"))
        write(root / "tasks/earlier.json", stale)
        if case == "stale result":
            (root / "tasks/earlier.prompt").write_bytes(task.with_suffix(".prompt").read_bytes())
        page_history.record_settled(stale, root)
    if case.startswith(("unlabelled", "stale")):
        page_history.record_settled(run, root)
        page_history.record_settled(json.loads((root / "tasks/last.json").read_text()), root)

    code = proof.main(["--page", PAGE])
    output = capsys.readouterr().out
    if case in {"missing", "changed", "duplicate", "broken", "unlabelled missing"}:
        assert code == 1 and "teacher_read  missing" in output
        if case == "broken":
            assert "reply line 2" in output and "first" in output
        else:
            expected_sha = sha(first if case == "duplicate" else extra)
            assert f"answer {expected_sha} of run first is missing in the record" in output
    else:
        assert code == 0, output
        assert output.count("teacher_read  proved") == output.count("teacher_reread  proved") == 1
        if case == "prose":
            assert "additional text: I checked the second part too." in output
        if "private" in case:
            assert "I checked" not in output
        texts = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
        assert publish(texts, [PATH]) is None
        history = page_history.read(root, PAGE)
        first_proof = next(row["publication_proof"] for row in history["tasks"] if row["task_id"] == "first")
        assert first_proof["step"] == "teacher_read"
        if case == "prose":
            assert first_proof["additional text"] == "I checked the second part too."
        if "private" in case:
            assert "I checked" not in repr(history)


@pytest.mark.parametrize("fault", ["prompt", "result", "changed", "broken"])
def test_unrelated_page_runs_cannot_mask_first_answer_failure(site, publish, capsys, fault):
    """Earlier sound or verdict replies can erase a line-one fault or turn unavailable evidence into a refusal."""
    root, record, _ = site
    del record["task"]
    write(root / RECORD, record)
    task = root / "tasks/first"
    if fault in {"prompt", "result"}:
        task.with_suffix(f".{fault}").unlink()
    else:
        reply = '{"must":' if fault == "broken" else record["response"].splitlines()[0].replace("wrong", "wronG")
        task.with_suffix(".result").write_text(reply)
        run = json.loads(task.with_suffix(".json").read_text())
        run["result_sha256"] = sha(reply)
        write(task.with_suffix(".json"), run)
        page_history.record_settled(run, root)

    code = proof.main(["--page", PAGE])
    output = capsys.readouterr().out
    if fault in {"prompt", "result"}:
        assert code == 2 and "teacher_read  unknown" in output
        texts = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
        assert publish(texts, [PATH])
        steps = page_history.read(root, PAGE)["publication"]["steps"]
        assert steps["teacher_read"] == "unknown" and steps.get("teacher_repairs") != "missing"
    else:
        assert code == 1 and "teacher_read  missing" in output
        if fault == "broken":
            assert "unreadable JSON on reply line 1" in output and "first" in output
        else:
            assert f"answer {sha(reply)} of run first is missing in the record" in output


@pytest.mark.parametrize("case", [
    "settled", "settled with place", "changed", "missing", "final repaired", "blank proof", "blank sentence",
])
def test_sentence_finding_counts_as_one_issue_and_refuses_changed_or_missing_text(site, capsys, case):
    """Defect class: plain-sentence MUST findings crashed on point['place'] or failed without naming the text."""
    root, record, _ = site
    first, last = (json.loads(line) for line in record["response"].splitlines())
    sentence = "Exercise 4 uses 'де' before teaching it."
    (last if case == "final repaired" else first)["must"].append("   " if case == "blank sentence" else sentence)
    first_line, last_line = json.dumps(first), json.dumps(last)
    for name, line in (("first", first_line), ("last", last_line)):
        path = root / f"tasks/{name}"
        path.with_suffix(".result").write_text(line)
        write(path.with_suffix(".json"), dict(json.loads(path.with_suffix(".json").read_text()), result_sha256=sha(line)))
    entry = {"issue": sentence.replace("before", "without") if case == "changed" else sentence,
             "status": "repaired", "proof": "   " if case == "blank proof" else "taught earlier"}
    if case == "settled with place":
        entry["place"] = "Exercise 4"
    if case != "missing":
        record["must"].append(entry)
    record.update(response=f"{first_line}\n{last_line}", response_sha256=sha(f"{first_line}\n{last_line}"), must_count=2)
    write(root / RECORD, record)
    code, output = proof.main(["--page", PAGE]), capsys.readouterr().out
    if case in {"settled", "settled with place"}:
        assert code == 0 and "teacher_repairs  proved  2 settled" in output
    elif case == "blank sentence":
        assert code == 1 and "invalid reading answer" in output
    else:
        assert code == 1 and "teacher_repairs  missing" in output
        assert case not in {"changed", "missing"} or sentence in output


@pytest.mark.parametrize("mode", ["unlabelled unindexed", "named", "private"])
def test_missing_answers_name_run_and_digest_without_task_and_list_all_at_once(site, publish, capsys, mode):
    """Defect class: unlabelled multi-answer runs reported missing fingerprint and stopped after the first omission."""
    root, record, _ = site
    first, last = record["response"].splitlines()
    second, m1, m2, m3 = (json.dumps(dict(json.loads(first), must=[], part=p)) for p in ("p2", "m1", "m2", "m3"))
    m4 = json.dumps(dict(json.loads(last), must=[], part="m4"))
    for name, n, fp, reply, priv in [
        ("first", 2, OLD, f"{first}\n{m1}\n{m2}\n", mode == "private"),
        ("second", 3, OLD, f"{second}\n{m3}\n", False), ("last", 6, NEW, f"{last}\n{m4}\n", False),
    ]:
        prompt = f"Check {PAGE} {fp}"
        write(root / f"tasks/{name}.json", dict(
            task_id=name, status="done", run_nonce=f"nonce-{name}", repo="public", model=MODEL,
            page=None if mode == "unlabelled unindexed" else PAGE, started_at=stamp(n), finished_at=stamp(n + 1),
            result_sha256=sha(reply), prompt_sha256=sha(prompt), ticket_source_private=priv))
        (root / f"tasks/{name}.prompt").write_text(prompt)
        (root / f"tasks/{name}.result").write_text(reply)
    record.update(response=f"{first}\n{second}\n{last}", response_sha256=sha(f"{first}\n{second}\n{last}"))
    if mode == "named":
        record["task"] = ["first", "second", "last"]
    else:
        del record["task"]
        (root / "page-history" / f"{PAGE}.json").unlink()
        page_history.record_settled(json.loads((root / "tasks/last.json").read_text()), root)
    write(root / RECORD, record)
    code, output = proof.main(["--page", PAGE]), capsys.readouterr().out
    assert code == 1 and "page fingerprint absent from input" not in output
    who = "private run" if mode == "private" else "first"
    expected = [f"answer {sha(m)} of run {run} is missing in the record" for m, run in ((m1, who), (m2, who), (m3, "second"), (m4, "last"))]
    texts = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
    refusal = publish(texts, [PATH]) or ""
    assert all(line in output and line in refusal for line in expected)
    assert mode != "private" or "of run first " not in output


def test_two_answers_from_one_run_cannot_supply_a_reread_after_a_declined_must(site):
    """A clean last answer in the same run cannot erase a mandatory point in its first answer."""
    root, record, _ = site
    last = record["response"].splitlines()[-1]
    point = {"place": "1", "issue": "wrong"}
    first = json.dumps(dict(json.loads(last), must=[point]))
    reply = f"{first}\n{last}"
    task = root / "tasks/last"
    task.with_suffix(".result").write_text(reply)
    run = json.loads(task.with_suffix(".json").read_text())
    write(task.with_suffix(".json"), dict(run, result_sha256=sha(reply)))
    del record["before_fingerprint"]
    record.update(task=["last", "last"], response=reply, response_sha256=sha(reply),
                  must=[dict(point, status="declined", proof="source checked")], must_count=1)
    rows = list(proof.readings(PAGE, record, proof.Runs(root, PAGE), {"teacher_reread": {}}))
    assert [row.step for row in rows if row.run] == ["teacher_read"]
    assert any(row.step == "teacher_reread" and row.code for row in rows)


@pytest.mark.parametrize("named", [True, False])
def test_archived_prompt_stays_in_hot_store_and_lookup_does_not_modify_history(site, capsys, named):
    root, record, _ = site
    if not named:
        del record["task"]
    write(root / RECORD, record)
    history = root / "page-history" / f"{PAGE}.json"
    history.unlink()
    tasks = root / "tasks"
    archive_terminal(tasks, apply=True, now=datetime(2100, 1, 1, tzinfo=UTC))
    assert (tasks / "archive/first.json").exists()
    assert proof.main(["--page", PAGE]) == 0
    assert "teacher_read  proved  first" in capsys.readouterr().out
    assert not history.exists()


@pytest.mark.parametrize("lost", ["github", "history", "task"])
def test_unreadable_is_unknown_and_never_exposes_a_private_error(site, lost, capsys, monkeypatch):
    root, _, _ = site
    if lost == "github":
        def offline(_):
            raise OSError("private")
        monkeypatch.setattr(proof, "github", lambda *_: offline)
    else:
        path = root / ("tasks/first.json" if lost == "task" else f"page-history/{PAGE}.json")
        path.write_text("private")
    assert proof.main(["--page", PAGE]) == 2
    assert "private" not in capsys.readouterr().out


@pytest.mark.parametrize(("table", "accepted"), [
    ('{"HASH": ("и", "")}', True),
    (None, False),
    ("{}", False),
    ('{"HASH": ("і", "")}', False),
    ('{"OTHER": ("и", "")}', False),
    ('{"HASH": ("и", "і")}', False),
    ('{"HASH": ("и", ""), "HASH": ("і", "")}', False),
    ('{"HASH": ("и", missing)}', False),
])
def test_empty_said_needs_the_exact_literal_row_at_the_judged_head(site, capsys, table, accepted):
    """A local or base-branch exception cannot fill a missing, different or unreadable row on the PR."""
    root, record, api = site
    path = "scripts/a1_course/vowels.py"
    clip = dict(word="Play the vowel И", said="", instead="", by=0, away=0.1, vowels=[], stress=[], sha256=NEW)
    sound = {"vowel-y.mp3": clip}
    digest = sha(json.dumps(sound, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    record["sound_sha256"] = digest
    receipt = dict(sound=sound, sound_check_run=dict(**record["sound_check_run"], recorded_at=stamp(1), sound_sha256=digest))
    (root / "tasks/sound.result").write_text(f"Sound run: nonce-sound {digest}")
    task = root / "tasks/sound.json"
    write(task, dict(json.loads(task.read_text()), result_sha256=sha(f"Sound run: nonce-sound {digest}")))
    workflow = json.loads((root / "plans/workflow/a1.json").read_text())
    workflow["steps"][0]["proof"] = {"required_fields": list(clip)}
    for name, data in [("plans/workflow/a1.json", workflow), (RECORD, record), (SOUND, receipt)]:
        api[f"contents/{name}?ref={HEAD}"] = {"content": base64.b64encode(json.dumps(data).encode()).decode()}
    local = root / path
    local.parent.mkdir(parents=True)
    local.write_text(f'MISHEARD_SOUND = {{"{NEW}": ("и", "")}}')
    api[f"contents/{path}?ref={BASE}"] = {"content": base64.b64encode(local.read_bytes()).decode()}
    if table is not None:
        rows = table.replace("HASH", NEW).replace("OTHER", OLD)
        source = f'raise RuntimeError("never execute this file")\nMISHEARD_SOUND = {rows}\n'
        api[f"contents/{path}?ref={HEAD}"] = {"content": base64.b64encode(source.encode()).decode()}
    api["pulls/42"] = {"head": {"sha": HEAD}, "changed_files": 1}
    api["pulls/42/files?per_page=100&page=1"] = [{"filename": PATH, "status": "modified"}]
    proof.main(["--pr", "42"])
    result = [line.split()[2] for line in capsys.readouterr().out.splitlines() if line.startswith(f"{PAGE}  sound  ")]
    assert result == ["proved" if accepted else "missing"]


def test_pr_reads_its_head_even_when_the_local_record_is_complete(site, capsys):
    _, _, api = site
    api["pulls/42"] = {"head": {"sha": HEAD}, "changed_files": 1}
    api["pulls/42/files?per_page=100&page=1"] = [{"filename": PATH, "status": "modified"}]
    api[f"contents/plans/workflow/a1.json?ref={HEAD}"] = {"content": base64.b64encode(
        (site[0] / "plans/workflow/a1.json").read_bytes()).decode()}
    assert proof.main(["--pr", "42"]) == 1
    assert f"{PAGE}  teacher_read  missing" in capsys.readouterr().out


@pytest.mark.parametrize(("path", "page"), [
    ("site/src/data/bio/entries/person/entry.json", "bio/person"),
    ("site/src/data/history/lessons/event/lesson.json", "hist/event"),
    ("site/src/content/docs/a2/review.mdx", "a2/review"),
    ("site/src/pages/a1/index.astro", "a1/index"),
])
def test_renamed_learner_page_is_not_treated_as_code(path, page):
    assert proof.changed([{"filename": path, "status": "renamed"}]) == [page]


@pytest.mark.parametrize("case", ["missing", "unknown", "code", "proved", "private", "moved"])
def test_deploy_refuses_unproved_delta_before_sending_and_records_proof(site, case, monkeypatch, synthetic_opsec):
    root, _, api = site
    monkeypatch.setattr(gate, "catalog", lambda: CATALOG)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    monkeypatch.setenv("GH_HOST", "github.com")
    workflow = root / ".github/workflows/deploy-pages.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("on:\n  workflow_dispatch:\n    inputs:\n      sha: {type: string, required: true}\n")
    api["commits/main"] = {"sha": HEAD}
    api["deployments?environment=github-pages&per_page=100"] = [{"id": 2}, {"id": 1, "sha": BASE}]
    api["deployments/2/statuses?per_page=100"] = [{"state": "failure"}]
    api["deployments/1/statuses?per_page=100"] = [{"state": "success"}]
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {
        "status": "ahead", "files": [{"filename": "site/src/theme.css" if case == "code" else PATH, "status": "added"}]}
    for path in [RECORD, SOUND, "plans/workflow/a1.json"]:
        api[f"contents/{path}?ref={HEAD}"] = {"content": base64.b64encode((root / path).read_bytes()).decode()}
    if case == "private":
        task = root / "tasks/first.json"
        write(task, dict(json.loads(task.read_text()), ticket_source_private=True))
    if case == "missing":
        del api["issues/comments/8"]
    if case == "unknown":
        del api["deployments/1/statuses?per_page=100"]
    sent = []

    reads = 0

    def get(endpoint):
        nonlocal reads
        result = api.get(endpoint)
        if endpoint == "commits/main":
            reads += 1
        # A merge can land immediately after the final check. Never look up a new SHA to send.
        if endpoint == "commits/main" and (case == "moved" or reads == 2):
            api[endpoint] = {"sha": BASE}
        return result

    def send(args, **kwargs):
        sent.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(proof, "github", lambda *_: get)
    fields = dict(repo="unit/public", workflow="deploy-pages.yml", ref="main", runner=send)
    with pytest.raises(gate.PublishBlocked):
        pub.publish("workflow-run", **fields, inputs={"sha": BASE})
    assert not sent
    if case in {"missing", "unknown", "moved"}:
        with pytest.raises(gate.PublishBlocked, match=f"{PAGE}  final_read" if case == "missing" else "unknown"):
            pub.publish("workflow-run", **fields)
        assert not sent
    else:
        pub.publish("workflow-run", **fields)
        assert len(sent) == 1 and sent[0][:4] == ["gh", "workflow", "run", "deploy-pages.yml"]
        assert [arg for arg in sent[0] if arg.startswith("--raw-field=")] == [f"--raw-field=sha={HEAD}"]
        history = page_history.read(root, PAGE)
        proofs = {row["task_id"]: row["publication_proof"] for row in history["tasks"] if "publication_proof" in row}
        if case == "code":
            assert not proofs
        else:
            assert proofs["independent"] == {"head": HEAD, "step": "ukrainian_review"}
            assert proofs["first"] == {"head": HEAD, "step": "teacher_read"}
            assert set(proofs) == {"first", "last", "sound", "independent", "ukrainian_check", "final_read"}
        if case == "private":
            private = next(row for row in history["tasks"] if row.get("private"))
            assert not private.keys() & {"model", "result_sha256", "prompt_sha256"}
            assert "publication_proof" not in page_history.public_view(private)


def test_publisher_refuses_an_old_pages_workflow_that_cannot_bind_the_checked_commit(site, monkeypatch, synthetic_opsec):
    root, _, api = site
    monkeypatch.setattr(gate, "catalog", lambda: CATALOG)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    monkeypatch.setenv("GH_HOST", "github.com")
    workflow = root / ".github/workflows/deploy-pages.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("on:\n  workflow_dispatch:\n")
    api["commits/main"] = {"sha": HEAD}
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": []}
    with pytest.raises(gate.PublishBlocked):
        pub.publish("workflow-run", repo="unit/public", workflow="deploy-pages.yml", ref="main",
                    runner=lambda *args, **kwargs: pytest.fail("unbound publication"))


LIFE = "site/src/data/bio/entries/person/entry.json"
LESSON = "site/src/data/history/lessons/event/lesson.json"


def publication_refusal():
    head, refusal = proof.publication(None, None, None)
    assert (head is None) == bool(refusal)
    return refusal


@pytest.fixture
def publish(site):
    """Set the switches at main, then ask for a publication of the changed files."""
    api = site[2]

    def run(texts, changed, base=BASE, head=HEAD):
        api["deployments?environment=github-pages&per_page=100"][0]["sha"] = base
        api["commits/main"] = {"sha": head}
        api[f"compare/{base}...{head}?per_page=1"] = {
            "status": "ahead", "files": [{"filename": path, "status": "modified"} for path in changed]}
        for path, text in texts.items():
            api[f"contents/{path}?ref={head}"] = {"content": base64.b64encode(text.encode()).decode()}
        return publication_refusal()

    return run


def test_hidden_pages_do_not_stop_a_publication_and_are_listed(site, publish, capsys):
    """Defect class: an unfinished page that no reader can open blocks all finished work."""
    off = '{"published": false}'
    picture = LIFE.replace("entry.json", "portret.webp")
    assert publish({LIFE: off, LESSON: off}, [picture, LESSON]) is None
    assert capsys.readouterr().err.splitlines() == ["bio/person  hidden, not checked", "hist/event  hidden, not checked"]
    assert not (site[0] / "page-history/bio/person.json").exists()


@pytest.mark.parametrize("path", [LIFE, LESSON])
def test_turning_a_published_hidden_page_public_checks_its_whole_record(publish, path):
    """Defect class: the text went out unchecked while hidden, then the switch alone opens it to readers."""
    page, later = proof.changed_paths([path])[0], "9" * 40
    assert publish({path: '{"published": false}'}, [path]) is None
    refusal = publish({path: '{"published": true}'}, [path], base=HEAD, head=later)
    assert refusal == f"{page}  teacher_read  missing  page record or fingerprint"


@pytest.mark.parametrize("text", [
    None, "{}", "[]", "not JSON", '{"published": null}', '{"published": 0}', '{"published": "false"}', '{"published": ""}',
])
@pytest.mark.parametrize("path", [LIFE, LESSON])
def test_switch_that_is_not_a_readable_false_counts_as_public(publish, path, text):
    """Defect class: a broken switch lets a page skip the check."""
    page = proof.changed_paths([path])[0]
    assert f"{page}  teacher_read  missing" in publish({} if text is None else {path: text}, [path])


@pytest.mark.parametrize("suffix", [".md", ".mdx"])
def test_course_page_at_the_address_of_a_hidden_life_is_checked(publish, suffix):
    """Defect class: the switch of the life hides a different page that readers can open."""
    course = f"site/src/content/docs/bio/person{suffix}"
    assert "bio/person  teacher_read  missing" in publish({LIFE: '{"published": false}', course: "# Text"}, [course])


@pytest.mark.parametrize("late", [None, "history"])
def test_one_refusal_names_every_failing_page(publish, monkeypatch, capsys, late):
    """Defect class: only the first page is named, or a later unreadable source drops the earlier names."""
    if late:
        prove = proof.prove

        def last_page_breaks(page, *args):
            if page == "hist/event":
                raise OSError("private")
            return prove(page, *args)

        monkeypatch.setattr(proof, "prove", last_page_breaks)
    hidden = LIFE.replace("person", "draft")
    refusal = publish({hidden: '{"published": false}'}, [PATH, hidden, LIFE, LESSON])
    assert [line.split("  ")[0] for line in refusal.splitlines()] == [
        PAGE, "bio/person", "Page proof unknown because the publication difference or history is unreadable" if late else "hist/event"]
    assert capsys.readouterr().err == "bio/draft  hidden, not checked\n"


@pytest.mark.parametrize(("case", "page", "step"), [
    ("N-01", PAGE, "teacher_read"),
    ("N-02", PAGE, "teacher_read"),
    ("N-05", PAGE, "final_read"),
    ("N-09", PAGE, "sound"),
    ("N-11", PAGE, "teacher_read"),
    ("N-12", PAGE, "teacher_read"),
    ("N-20a", "bio/bohdan-khmelnytskyi", "final_read"),
    ("N-20b", "hist/baturyn-1708", "final_read"),
])
def test_gate_three_refuses_fabricated_evidence(site, case, page, step, capsys):
    """The page, digests and comments agree but the independent run or reviewer does not."""
    root, record, api = site
    tasks = root / "tasks"
    first, last = map(json.loads, record["response"].splitlines())

    def replace(name, suffix, text):
        (tasks / f"{name}.{suffix}").write_text(text)
        task = tasks / f"{name}.json"
        data = json.loads(task.read_text())
        data[suffix + "_sha256"] = sha(text)
        write(task, data)

    match case:
        case "N-01":
            record.update(must=[], must_count=0)
            for key in ("before_fingerprint", "task"):
                del record[key]
            record["response"] = json.dumps(last)
            (tasks / "last.json").unlink()
        case "N-02":
            first["plan_sha256"] = "0" * 64
            replace("first", "result", json.dumps(first))
            record["response"] = json.dumps(first) + "\n" + json.dumps(last)
        case "N-05":
            comment = api["issues/comments/8"]
            comment["body"] = "Authored by: claude-opus-5-6\n" + comment["body"]
            replace("final_read", "result", comment["body"])
        case "N-09":
            replace("sound", "result", "Checked something else")
        case "N-11":
            replace("first", "prompt", f"Check a1/lesson-07 {'0' * 64}")
            record["must"][0]["status"] = "declined"
        case "N-12":
            first["must"][0]["quote"] = "words nobody read"
            record["response"] = json.dumps(first) + "\n" + json.dumps(last)
        case "N-20a" | "N-20b":
            for key in ("writer", "editor", "reviewer", "verdicts", "step_timestamps", "sound_check_run", "sound_sha256"):
                del record[key]
            record["page"] = page
            for name in ("first", "last"):
                task = tasks / f"{name}.json"
                write(task, dict(json.loads(task.read_text()), page=page))
    record["response_sha256"] = sha(record["response"])
    write(root / f"plans/teacher-reads/{page}.json", record)
    assert proof.main(["--page", page]) == 1
    assert f"{page}  {step}  missing" in capsys.readouterr().out


def test_truncated_github_difference_cannot_hide_a_late_page_change(tmp_path, monkeypatch):
    """The first 300 files may all be ordinary code. Use both actual commits, even in a dirty checkout."""
    monkeypatch.setattr(proof, "product_root", lambda: tmp_path)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Unit", "-c", "user.email=unit@example.org", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "-q")
    index = "site/page-versions/bio/story/index.json"
    write(tmp_path / index, {})
    git("add", index)
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    write(tmp_path / PATH, {})
    git("add", PATH)
    (tmp_path / index).unlink()
    git("add", "-u")
    git("commit", "-qm", "page")
    head = git("rev-parse", "HEAD")
    (tmp_path / PATH).unlink()
    files = [{"filename": f"code/{n}", "status": "modified"} for n in range(300)]
    assert proof.comparison(lambda _: {"status": "ahead", "files": files}, base, head) == [PAGE, "bio/story"]


def test_a2_teacher_answers_cannot_replace_the_final_head_ukrainian_review(site, capsys):
    """The record predates workflow files. A review of the previous revision is stale."""
    root, record, api = site
    page = "a2/practice"
    record["page"] = page
    for key in ("writer", "editor", "reviewer", "verdicts", "step_timestamps", "sound_check_run", "sound_sha256"):
        del record[key]
    for name in ("first", "last"):
        task = root / "tasks" / f"{name}.json"
        write(task, dict(json.loads(task.read_text()), page=page))
    write(root / f"plans/teacher-reads/{page}.json", record)
    api["pulls/42"]["head"]["sha"] = BASE
    assert proof.main(["--page", page]) == 1
    assert "ukrainian_review  missing" in capsys.readouterr().out
    api["pulls/42"]["head"]["sha"] = HEAD
    assert proof.main(["--page", page]) == 0
    assert "ukrainian_review  proved  independent" in capsys.readouterr().out


def test_new_lesson_changes_cannot_reuse_a_previous_publication_review(site, monkeypatch, capsys):
    monkeypatch.setattr(proof, "local_changes", lambda *_: [PATH])
    assert proof.main(["--page", PAGE]) == 1
    assert "ukrainian_review  missing" in capsys.readouterr().out


def test_issue_in_squash_title_cannot_hide_the_actual_publication_pr(site, monkeypatch):
    root, _, api = site
    monkeypatch.setattr(proof.page_life, "collect_git_file_index", collect_git_file_index)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Unit", "-c", "user.email=unit@example.org", *args], cwd=root, text=True
        ).strip()

    git("init", "-q")
    git("add", RECORD)
    git("commit", "-qm", "publish lesson (#14271) (#42)")
    commit = git("rev-parse", "HEAD")
    api[f"commits/{commit}/pulls"] = [dict(api["pulls/42"], merge_commit_sha=commit)]
    assert proof.main(["--page", PAGE]) == 0


def test_last_approval_cannot_stand_in_for_an_absent_contributing_review(site, monkeypatch, capsys):
    comments, login = closeout_cli.load_pull_request_comments(site[0], proof.SITE, 42)
    other = dict(comments[0], id=998, created_at=stamp(10), updated_at=stamp(10),
                 body=comments[0]["body"].replace("independent", "earlier").replace("10:09:", "10:08:"),
                 html_url="https://github.com/unit/public/pull/42#issuecomment-998")
    monkeypatch.setattr(closeout_cli, "load_pull_request_comments", lambda *_: ([other, *comments], login))
    assert proof.main(["--page", PAGE]) == 1
    assert "ukrainian_review  missing" in capsys.readouterr().out


PERSON = "bio/person"
SOURCES = f"site/src/data/source-checks/{PERSON}.json"
SOL = "gpt-6.2-sol"


@pytest.fixture
def life(site):
    """The complete lesson of ``site`` as a life, with two whole source readings and one corrected sentence."""
    root, record, api = site
    tasks = root / "tasks"
    for task in sorted(tasks.glob("*.json")):
        run = json.loads(task.read_text())
        for kind in ("prompt", "result"):
            path = task.with_suffix(f".{kind}")
            path.write_text(path.read_text().replace(PAGE, PERSON))
            run[f"{kind}_sha256"] = sha(path.read_text())
        write(task, dict(run, page=run["page"] and PERSON))
    for comment in api.values():
        if "body" in comment:
            comment["body"] = comment["body"].replace(PAGE, PERSON)
    record["page"] = PERSON
    del record["sound_check_run"], record["sound_sha256"], record["verdicts"]["ukrainian_check"]
    since = {"required_for_publish": True, "required_since": "2026-12-25", "proof": {}}
    write(root / "plans/workflow/life.json", {"steps": [
        *(dict(since, id=sid) for sid in ("teacher_read", "teacher_reread", "final_read")),
        dict(since, id="source_check", proof={"min_checkers": 2, "one_checker_until": "2026-12-24T16:00:00Z"})]})
    write(root / LIFE, {"published": True, "whats_new": {"published": "2026-12-25T12:00:00Z"}})
    add_version(root, PERSON, LIFE)
    old, new = ["00000001", "00000002"], ["00000003"]
    checks = []

    def compare(name, model, ids, page=PERSON, answered=None, day="2026-12-25", minute=0, also="", faults=()):
        prompt = f"# Compare every sentence\n\n{also}## The page: {page}\n\n" + "\n".join(f"- [{i}] (story) Text." for i in ids)
        reply = "\n".join([json.dumps({"id": " ".join(ids if answered is None else answered), "verdict": "ok"}),
                           *(json.dumps({"id": i, "verdict": verdict, "why": why}) for i, verdict, why in faults)])
        write(tasks / f"{name}.json", dict(
            task_id=name, status="done", run_nonce=f"nonce-{name}", repo="public", model=model, started_at=f"{day}T10:{minute:02}:00Z",
            finished_at=f"{day}T10:{minute + 1:02}:00Z", prompt_sha256=sha(prompt), result_sha256=sha(reply)))
        (tasks / f"{name}.result").write_text(reply)
        (tasks / f"{name}.prompt").write_text(prompt)
        began = datetime.fromisoformat(f"{day}T10:00:00Z").timestamp()
        os.utime(tasks / f"{name}.prompt", (began, began))

    def check(checker, ids, read, day="2026-12-25"):
        checks.append(dict(checker=checker, date=day, wrote=["claude-opus-5-6"], read=read, of=2,
                           text=sha(" ".join(ids))[:8], faults=[]))

    compare("source-neon", MODEL, old, also="## The page: bio/other\n\n- [00000009] (story) Text.\n\n")
    compare("source-sol", SOL, old)
    compare("source-repair", SOL, new)
    for args in (("gemini-4-neon", old, 2), ("gpt-6-2-sol", old, 2), ("gpt-6-2-sol", [old[0], *new], 1)):
        check(*args)
    sources = {"page": PERSON, "checks": checks, "sentences": {"story": " ".join([old[0], *new])}}

    def prove(capsys):
        write(root / SOURCES, sources)
        write(root / f"plans/teacher-reads/{PERSON}.json", record)
        return proof.main(["--page", PERSON]), capsys.readouterr().out

    return root, record, api, sources, compare, check, prove


def test_life_with_finished_source_readings_is_proved(life, capsys):
    """Defect class: honest readings without a page label, in one brief with another page or with a later partial comparison are refused."""
    code, out = life[-1](capsys)
    assert code == 0, out
    assert [line.split("  ")[3] for line in out.splitlines() if "  source_check  proved  " in line] == ["source-neon", "source-sol"]


@pytest.mark.parametrize("fault", [
    "nothing read", "wrong number", "invented", "another page", "older text", "another model", "another day", "failed", "stopped early",
    "order edited later", "answer edited later", "invented correction", "no record", "record of another page",
])
def test_source_reading_without_its_finished_run_is_refused(life, capsys, fault):
    """Defect class: the record claims a comparison that did not take place, or not on this page and text."""
    root, _, _, sources, compare, _, prove = life
    whole, repair = sources["checks"][1], root / "tasks/source-repair.json"
    match fault:
        case "nothing read":
            for check in sources["checks"][:2]:
                check.update(read=0, of=0)
        case "wrong number":
            whole.update(read=3, of=3)
        case "invented":
            (root / "tasks/source-sol.json").unlink()
        case "another page":
            compare("source-sol", SOL, ["00000001", "00000002"], page="bio/other")
        case "older text":
            compare("source-sol", SOL, ["00000001", "00000009"])
        case "another model":
            whole["checker"] = "claude-opus-5-6"
        case "another day":
            whole["date"] = "2026-12-24"
        case "failed":
            task = root / "tasks/source-sol.json"
            write(task, dict(json.loads(task.read_text()), status="timeout"))
        case "stopped early":
            compare("source-sol", SOL, ["00000001", "00000002"], answered=["00000001"])
        case "order edited later":
            compare("source-sol", SOL, ["00000001", "00000009"], answered=["00000001", "00000002"])
            order = root / "tasks/source-sol.prompt"
            was = order.stat()
            order.write_text(order.read_text().replace("00000009", "00000002"))
            os.utime(order, (was.st_atime, was.st_mtime))
        case "answer edited later":
            compare("source-sol", SOL, ["00000001", "00000002"], answered=["00000001"])
            (root / "tasks/source-sol.result").write_text('{"id": "00000001 00000002", "verdict": "ok"}')
        case "invented correction":
            repair.unlink()
        case "no record":
            sources.clear()
        case "record of another page":
            sources["page"] = "bio/other"
    code, out = prove(capsys)
    assert code == 1 and f"{PERSON}  source_check  missing" in out


@pytest.mark.parametrize(("step", "minute"), [("teacher_read", 13), ("teacher_reread", 17), ("source_check", 11)])
def test_time_of_a_reading_must_be_that_of_its_run(life, capsys, step, minute):
    """Defect class: a typed time is believed, or the minutes until an answer reaches its author count as a lie."""
    _, record, _, *_, prove = life
    record["step_timestamps"][step] = f"2026-12-25T10:{minute}:00Z"
    assert prove(capsys)[0] == 0
    for wrong in (f"2026-12-25T10:{minute}:01Z", "2026-12-25T09:59:59Z"):
        record["step_timestamps"][step] = wrong
        code, out = prove(capsys)
        assert code == 1 and f"{PERSON}  {step}  missing  {wrong} is not the time of its run" in out


def test_correction_belongs_to_the_model_that_compared_it(life, capsys):
    """Defect class: a correction is credited to a model that never read it, and another check, also one without a run, hides it."""
    *_, sources, compare, check, prove = life
    sources["checks"][2]["checker"] = "gemini-4-neon"
    assert "source_check  missing  1 of 2 sentences have no finished comparison: 00000003, see check 3 of" in prove(capsys)[1]
    sources["checks"][2]["checker"] = "gpt-6-2-sol"
    sources["sentences"]["story"] += " 00000004"
    compare("source-more", SOL, ["00000004"], minute=5)
    check("gpt-6-2-sol", ["00000001"], 1, day="2026-12-23")
    check("gemini-4-neon", ["00000001", "00000003", "00000004"], 1)
    assert "source_check  missing  2 of 3 sentences" in prove(capsys)[1]  # Which of the two did Sol's check mean?
    sources["checks"][4]["checker"] = "gpt-6-2-sol"
    assert prove(capsys)[0] == 0
    compare("source-more", SOL, ["00000003", "00000004"], minute=5)
    assert "source_check  missing  1 of 3 sentences" in prove(capsys)[1]
    del sources["checks"][3:]
    sources["checks"][2].update(checker="gemini-4-neon", read=1)
    compare("source-sol", SOL, ["00000001", "00000002", "00000003", "00000004"])
    assert "source_check  missing  1 of 2 whole readings" in prove(capsys)[1]


def test_whole_reading_comes_before_a_correction_with_the_same_number(life, capsys):
    """Defect class: an older correction takes the run of a later whole reading, so a repeated reading opens nothing."""
    _, record, _, sources, compare, check, prove = life
    present = ["00000001", "00000003"]
    sources["checks"].clear()
    check("gemini-4-neon", ["00000001", "00000004", "00000005"], 2)
    sources["checks"][0]["of"] = 3
    for name, model, checker in (("neon", MODEL, "gemini-4-neon"), ("sol", SOL, "gpt-6-2-sol")):
        compare(f"source-{name}", model, ["00000004", "00000005"])
        compare(f"source-{name}-whole", model, present, minute=20)
        check(checker, present, 2)
    code, out = prove(capsys)
    assert code == 0, out
    compare("source-repair", SOL, ["00000001"], minute=40)  # A dropped draft.
    record["step_timestamps"]["source_check"] = "2026-12-25T10:40:30Z"
    assert "source_check  missing  2026-12-25T10:40:30Z is not the time" in prove(capsys)[1]


def test_corrections_on_two_days_each_have_their_run(life, capsys):
    """Defect class: a run of the day before makes an honest correction doubtful, or a doubtful run gives a time."""
    _, record, _, sources, compare, check, prove = life
    sources["sentences"]["story"] += " 00000004"
    compare("source-next", SOL, ["00000004"], day="2026-12-26")
    check("gpt-6-2-sol", ["00000001", "00000003", "00000004"], 1, day="2026-12-26")
    sources["checks"].insert(0, sources["checks"].pop())
    code, out = prove(capsys)
    assert code == 0, out
    compare("source-draft", SOL, ["00000001"], day="2026-12-26", minute=40)
    compare("source-both", MODEL, ["00000004"], day="2026-12-26")
    check("gemini-4-neon", ["00000001", "00000003", "00000004"], 1, day="2026-12-26")
    assert prove(capsys)[0] == 0
    record["step_timestamps"]["source_check"] = "2026-12-26T10:40:30Z"
    assert "source_check  missing  2026-12-26T10:40:30Z is not the time" in prove(capsys)[1]


def test_answer_outside_the_checked_text_proves_nothing(life, capsys):
    """Defect class: a check of a known text takes the run of another draft that has the same number of answers."""
    *_, compare, _, prove = life
    compare("source-repair", SOL, ["00000009"])
    assert "source_check  missing  1 of 2 sentences have no finished comparison: 00000003, see check 3" in prove(capsys)[1]
    compare("source-other", SOL, ["00000003"], minute=5)
    assert prove(capsys)[0] == 0


@pytest.mark.parametrize("dropped", [["00000009"], ["00000001", "00000009"], ["00000001", "00000002", "00000009"]])
def test_time_of_a_comparison_that_proves_nothing_is_refused(life, capsys, dropped):
    """Defect class: the time comes from the comparison of a dropped draft that shares sentences with the page, or from none at all."""
    root, record, api, _, compare, _, prove = life
    compare("source-dropped", SOL, dropped, minute=40)
    record["step_timestamps"]["source_check"] = "2026-12-25T10:40:30Z"
    assert f"{PERSON}  source_check  missing  2026-12-25T10:40:30Z is not the time" in prove(capsys)[1]
    record["step_timestamps"]["source_check"] = "2026-12-25T10:00:30Z"
    code, out = prove(capsys)
    assert code == 0 and "source_check  proved  source-sol" in out
    record["step_timestamps"]["source_check"] = "2026-12-25T10:40:30Z"
    api[f"contents/{LIFE}?ref={BASE}"] = {"content": base64.b64encode(b'{"published": true}').decode()}
    write(root / f"plans/teacher-reads/{PERSON}.json", record)
    (root / SOURCES).unlink()
    assert proof.main(["--page", PERSON]) == 1
    assert f"{PERSON}  source_check  missing  2026-12-25T10:40:30Z is not the time" in capsys.readouterr().out


def test_correction_of_a_public_page_does_not_answer_for_its_old_text(life, capsys):
    """Defect class: an unfinished old reading of public text counts against an honest correction and closes the page."""
    root, _, api, sources, compare, check, prove = life
    for name in ("source-neon", "source-sol", "source-repair"):
        (root / f"tasks/{name}.json").unlink()
    for path, data in ((LIFE, {"published": True}), (SOURCES, sources)):
        api[f"contents/{path}?ref={BASE}"] = {"content": base64.b64encode(json.dumps(data).encode()).decode()}
    compare("source-unrecorded", SOL, ["00000001", "00000002"], day="2026-12-26")
    compare("source-new", SOL, ["00000004"], day="2026-12-26", minute=5)
    sources["sentences"]["story"] += " 00000004"
    check("gpt-6-2-sol", ["00000001", "00000003", "00000004"], 1, day="2026-12-26")
    code, out = prove(capsys)
    assert code == 0, out
    compare("source-unrecorded", SOL, ["00000001"], day="2026-12-26")
    assert "source_check  missing  1 of 3 sentences have no finished comparison: 00000004" in prove(capsys)[1]
    compare("source-again", SOL, ["00000004"], day="2026-12-26", minute=9)
    check("gpt-6-2-sol", ["00000001", "00000003", "00000004"], 1, day="2026-12-26")
    assert prove(capsys)[0] == 0
    del api["deployments/1/statuses?per_page=100"]
    assert prove(capsys)[0] == 2


@pytest.mark.parametrize("corrected", [False, True])
def test_whole_reading_may_come_from_several_orders(life, capsys, corrected):
    """Defect class: a long page that one model read in parts counts as unread, before or after a correction."""
    root, record, _, sources, compare, _, prove = life
    for name, model in (("neon", MODEL), ("sol", SOL)):
        (root / f"tasks/source-{name}.json").unlink()
        compare(f"source-{name}-z", model, ["00000001"])
        compare(f"source-{name}-a", model, ["00000002"], minute=2)
    compare("source-repair", SOL, ["00000003"], minute=4)
    if not corrected:
        sources["checks"].pop()
        sources["sentences"]["story"] = "00000001 00000002"
    code, out = prove(capsys)
    assert code == 0, out
    compare("source-neon", MODEL, ["00000001", "00000002"])
    compare("source-dropped", SOL, ["00000009"], minute=20)
    compare("source-sol-a", SOL, ["00000002"], minute=40)
    record["step_timestamps"]["source_check"] = "2026-12-25T10:20:30Z"
    assert "source_check  missing  2026-12-25T10:20:30Z is not the time" in prove(capsys)[1]
    (root / "tasks/source-sol-z.json").unlink()
    assert "1 of 2 whole readings have a finished run" in prove(capsys)[1]


@pytest.fixture
def attached(life):
    """The life whose second whole reading had its order in an attached file. Its prompt only names the file by hash."""
    root = life[0]
    tasks = root / "tasks"
    packet = tasks / "lead.inputs/part-1.md"

    def attach(name="source-sol"):
        task, prompt = tasks / f"{name}.json", tasks / f"{name}.prompt"
        was, order = prompt.stat(), prompt.read_text()
        packet.parent.mkdir(exist_ok=True)
        packet.write_text(order)
        brief = f"Compare only the statement IDs in {packet.name}. Packet SHA-256 {sha(order)}. No other packet."
        prompt.write_text(brief)
        os.utime(prompt, (was.st_atime, was.st_mtime))
        proof_of_mount = {"bytes": len(order.encode()), "mount": "/agy-inputs/0", "sha256": sha(order)}
        write(task, dict(json.loads(task.read_text()), prompt_sha256=sha(brief), write_boundary={"inputs": [proof_of_mount]},
                         options={"inputs": json.dumps([{**proof_of_mount, "index": 0, "path": str(packet)}])}))

    attach()
    return life, packet, attach


@pytest.mark.parametrize("place", ["given path", "permanent copy", "folder of another run"])
def test_comparison_with_an_attached_order_counts(attached, capsys, place):
    """Defect class: a complete comparison counts as never made because its questions came in a file, or that file was moved."""
    (root, *_, compare, _, prove), packet, attach = attached
    compare("source-sol", SOL, ["00000001", "00000002"], faults=[("00000002", "wrong", "The source says no.")])
    attach()
    if place != "given path":
        copy = root / (f"page-proof-packets/{sha(packet.read_text())}.md" if place == "permanent copy" else "tasks/next.artifacts/moved.md")
        copy.parent.mkdir()
        packet.rename(copy)
    found = [c for c in proof.Runs(root, PERSON).comparisons({datetime(2026, 12, 25, tzinfo=UTC).date()})
             if c.run["task_id"] == "source-sol"]
    assert [(c.asked, c.answered, c.faults) for c in found] == [
        (["00000001", "00000002"], {"00000001", "00000002"}, {"00000002": {("wrong", "The source says no.")}})]
    code, out = prove(capsys)
    assert code == 0, out


@pytest.mark.parametrize("fault", ["one changed byte", "not named", "not given", "missing", "another page", "one missing ID"])
def test_comparison_without_its_exact_attached_order_is_refused(attached, capsys, fault):
    """Defect class: a run vouches for questions that nobody can show it was asked, or that it did not all answer."""
    (root, *_, compare, _, prove), packet, attach = attached
    assert prove(capsys)[0] == 0
    task, prompt = root / "tasks/source-sol.json", root / "tasks/source-sol.prompt"
    run = json.loads(task.read_text())
    match fault:
        case "one changed byte":
            packet.write_text(packet.read_text().replace("Text.", "Text!", 1))
        case "not named":
            was = prompt.stat()
            prompt.write_text(prompt.read_text().replace(sha(packet.read_text()), "e" * 64))
            os.utime(prompt, (was.st_atime, was.st_mtime))
            write(task, dict(run, prompt_sha256=sha(prompt.read_text())))
        case "not given":
            write(task, dict(run, write_boundary={"inputs": []}))
        case "missing":
            packet.unlink()
        case "another page":
            compare("source-sol", SOL, ["00000001", "00000002"], page="bio/other")
            attach()
        case "one missing ID":
            compare("source-sol", SOL, ["00000001", "00000002"], answered=["00000001"])
            attach()
    code, out = prove(capsys)
    assert code == 1 and f"{PERSON}  source_check  missing  1 of 2 whole readings have a finished run" in out


def test_damaged_record_of_an_unrelated_run_does_not_close_the_page(attached, capsys):
    """Defect class: looking for attached orders reads records of other work, and one damaged file there makes every page unknown."""
    (root, *_, prove), _, _ = attached
    order = root / "tasks/source-sol.prompt"
    (root / "tasks/other.prompt").write_bytes(order.read_bytes())
    os.utime(root / "tasks/other.prompt", (order.stat().st_atime, order.stat().st_mtime))
    (root / "tasks/other.json").write_text("{")
    code, out = prove(capsys)
    assert code == 0, out


@pytest.fixture
def listed(life):
    """The life with one later check that lists its three sentences. Two runs of one model answered them."""
    *_, sources, compare, check, _ = life
    fault = {"kind": "stronger", "why": "The source says some.", "settled": "corrected"}
    sources["sentences"]["story"] += " 00000004 00000005"
    compare("source-repair", SOL, ["00000003", "00000004"], faults=[("00000004", fault["kind"], fault["why"])])
    compare("source-rest", SOL, ["00000005"], minute=30)
    check("gpt-6-2-sol", ["00000001", "00000003", "00000004", "00000005"], 3)
    sources["checks"][-1].update(ids="00000003 00000004 00000005", of=4, faults=[fault])
    del sources["checks"][2]
    return life


@pytest.mark.parametrize("known", [True, False])
def test_one_check_may_hold_the_answers_of_several_runs(listed, capsys, known):
    """Defect class: finished runs recorded together count as never made, or a dropped draft with the same sentences gives the time."""
    root, record, _, sources, compare, _, prove = listed
    if not known:
        sources["checks"][-1]["text"] = "ffffffff"  # The whole text of that day stands in no order and no longer on the page.
    code, out = prove(capsys)
    assert code == 0, out
    compare("source-draft", SOL, ["00000003", "00000004", "00000005", "00000009"], minute=15,
            faults=[("00000004", "stronger", "The source says some.")])
    for at, code in (("10:30:30", 0), ("10:15:30", 1)):
        record["step_timestamps"]["source_check"] = f"2026-12-25T{at}Z"
        assert prove(capsys)[0] == code
    (root / "tasks/source-rest.json").unlink()
    if not known:
        (root / "tasks/source-draft.json").unlink()
    assert "source_check  missing  3 of 4 sentences have no finished comparison: 00000003 00000004 00000005, see check 3" in prove(capsys)[1]


@pytest.mark.parametrize("forged", [
    "sentence", "another page", "another text", "another model", "failed", "fault left out", "fault reworded", "fault invented",
    "wrong number", "unread text",
])
def test_forged_answer_between_real_ones_fails_the_check(listed, capsys, forged):
    """Defect class: real answers in the same check vouch for one that no finished run gave to this page and text."""
    root, _, _, sources, compare, _, prove = listed
    claim = sources["checks"][-1]
    match forged:
        case "sentence":
            sources["sentences"]["story"] += " 00000006"
            claim.update(ids="00000003 00000004 00000006 00000005", read=4, of=5)
        case "another page":
            compare("source-rest", SOL, ["00000005"], page="bio/other", also=f"About {PERSON}.\n\n")
        case "another text":
            compare("source-rest", SOL, ["00000009"], answered=["00000005"])
        case "another model":
            compare("source-rest", MODEL, ["00000005"])
        case "failed":
            task = root / "tasks/source-rest.json"
            write(task, dict(json.loads(task.read_text()), status="timeout"))
        case "fault left out":
            claim["faults"] = []
        case "fault reworded":
            claim["faults"][0]["why"] = "The source says many."
        case "fault invented":
            claim["faults"].append({"kind": "wrong", "why": "Never said.", "settled": "corrected"})
        case "wrong number":
            claim["read"] = 2
        case "unread text":
            claim["text"] = sha("00000001 00000002")[:8]
    code, out = prove(capsys)
    assert code == 1 and f"{PERSON}  source_check  missing  " in out and "see check 3 of the record" in out


def test_failed_check_takes_no_run_from_an_older_one(life, capsys):
    """Defect class: a check that proves nothing uses up a run, so an honest older check beside it counts as never made."""
    *_, sources, _, check, prove = life
    check("gpt-6-2-sol", ["00000001", "00000003", "00000006"], 2)
    sources["checks"][-1].update(ids="00000003 00000006", of=3)
    code, out = prove(capsys)
    assert code == 0, out


@pytest.mark.parametrize("forged", ["another text", "stopped early", "fault left out"])
def test_whole_reading_that_lists_its_sentences_is_of_the_whole_text(life, capsys, forged):
    """Defect class: a part of a reading, or the reading of another text, passes for a whole one. Runs side by side are no reason to refuse."""
    root, _, _, sources, compare, _, prove = life
    for whole in sources["checks"][:2]:
        whole["ids"] = "00000001 00000002"
    (root / "tasks/source-sol.json").unlink()
    compare("source-sol-z", SOL, ["00000002"])
    compare("source-sol-a", SOL, ["00000001"], minute=2)
    code, out = prove(capsys)
    assert code == 0, out
    for part in "az":
        (root / f"tasks/source-sol-{part}.json").unlink()
    claim = sources["checks"][1]
    match forged:
        case "another text":
            compare("source-sol", SOL, ["00000001", "00000002"])
            claim["text"] = sha("00000001 00000009")[:8]
        case "stopped early":
            compare("source-sol", SOL, ["00000001", "00000002"], answered=["00000001"])
            claim.update(ids="00000001", read=1, of=1, text=sha("00000001")[:8])
        case "fault left out":
            compare("source-sol", SOL, ["00000001", "00000002"], faults=[("00000002", "wrong", "Another year.")])
            claim.update(ids="00000001", read=1, of=1, text=sha("00000001")[:8])
    assert "source_check  missing  1 of 2 whole readings have a finished run, see check 2" in prove(capsys)[1]


@pytest.mark.parametrize("path", [SOURCES, f"plans/teacher-reads/{PERSON}.json", f"plans/teacher-reads/owner-reads/{PERSON}.json"])
def test_changed_record_alone_is_checked_in_its_pull_request_but_stops_no_publication(site, publish, capsys, path):
    """Defect class: a check of a pull request that changes only a record ends with "proved" and no row, or a late record of a public page stops the site."""
    api = site[2]
    api["pulls/42"] = {"head": {"sha": HEAD}, "changed_files": 1}
    api["pulls/42/files?per_page=100&page=1"] = [{"filename": path, "status": "removed"}]
    assert proof.main(["--pr", "42"]) == 1
    assert f"{PERSON}  teacher_read  missing" in capsys.readouterr().out
    assert publish({}, [path]) is None


@pytest.mark.parametrize("page", [PERSON, "hist/story", PAGE])
def test_only_a_whole_clean_lesson_run_can_supply_the_reread(site, page):
    """A missing part, a declined point or a prior fingerprint still requires more evidence."""
    root, record, _ = site
    answer = json.loads(record["response"].splitlines()[-1])
    del record["before_fingerprint"]
    record.update(page=page, task=["last", "last"], must=[], must_count=0)
    task = root / "tasks/last"
    run = dict(json.loads(task.with_suffix(".json").read_text()), page=page)

    def check(*, last=answer, result=None, **changes):
        response = json.dumps(answer) + "\n" + json.dumps(last)
        reply = response if result is None else result
        route = changes.get("page", page)
        task.with_suffix(".result").write_text(reply)
        write(task.with_suffix(".json"), dict(run, page=route, result_sha256=sha(reply)))
        rec = dict(record, response=response, response_sha256=sha(response), **changes)
        rows = list(proof.readings(route, rec, proof.Runs(root, route), {"teacher_reread": {}}))
        return {row.step: row.reason if row.code else row.outcome for row in rows}

    complete = {"teacher_read": "proved", "teacher_repairs": "proved", "teacher_reread": "proved"}
    assert check(last=dict(answer, could=["Optional edit"])) == complete
    for other in ("a1/index", "a1/other", "a2/lesson-01", "bio/index", "hist/index"):
        assert check(page=other)["teacher_reread"] == "no second answer"
    assert check(result=json.dumps(answer))["teacher_read"] == "no answer for record line 2"
    assert check(task=["last", "absent", "missing"])["teacher_read"] == "invalid reading tasks"
    assert check(fingerprint=OLD)["teacher_read"] == "wrong page version"
    assert check(before_fingerprint=NEW)["teacher_reread"] == "no second answer"
    point = {"place": "2", "issue": "wrong"}
    assert check(last=dict(answer, must=[point]), must_count=1,
                 must=[dict(point, status="declined", proof="source")])["teacher_reread"] == "no second answer"
    assert check(last=dict(answer, page="hist/other"))["teacher_reread"] == "no second answer"
    assert check(editor="gemini-4-hydrogen")["teacher_reread"] == "no second answer"
    assert check(must_count=1)["teacher_repairs"] == "unsettled findings"
    assert check(model=SOL)["teacher_read"] == "model differs"
    run["status"] = "timeout"
    assert check()["teacher_read"] == "run did not finish successfully"
    run.update(status="done", model="claude-opus-5-6")
    assert check(model=run["model"], writer="gemini-4-hydrogen") == complete
    assert check(model=run["model"], writer=SOL)["teacher_reread"] == "no second answer"


@pytest.mark.parametrize("same_time", [False, True])
def test_one_clean_a1_run_covers_repairs_and_reread_but_final_must_follow(site, capsys, same_time):
    """A clean A1 reading can leave both times out or date both steps at the first reading."""
    root, record, api = site
    reply = record["response"].splitlines()[-1]
    del record["before_fingerprint"]
    record.update(task="last", response=reply, response_sha256=sha(reply), must=[], must_count=0)
    _language_verdict(site, MODEL, NEW, 4)
    times = record["step_timestamps"]
    times["teacher_read"] = stamp(6)
    if same_time:
        times.update(teacher_repairs=stamp(6), teacher_reread=stamp(6))
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 0, capsys.readouterr().out
    assert "teacher_reread  proved" in capsys.readouterr().out
    # Even a final approval after the recorded time cannot coincide with the end of the run.
    times["final_read"] = api["issues/comments/8"]["created_at"] = stamp(7)
    task = root / "tasks/final_read.json"
    write(task, dict(json.loads(task.read_text()), started_at=stamp(7)))
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 1
    assert "final_read  missing" in capsys.readouterr().out


def test_one_story_run_proves_all_teacher_steps_but_must_precede_final_review(life, capsys):
    """A missing reread proof blocks release, or its missing timestamp lets an early final review through."""
    root, record, *_, prove = life
    path = root / "plans/workflow/life.json"
    workflow = json.loads(path.read_text())
    workflow["steps"].append(dict(id="teacher_repairs", required_for_publish=True, proof={}, needs=["teacher_read"]))
    for step in workflow["steps"]:
        if step["id"] == "teacher_reread":
            step["needs"] = ["teacher_repairs"]
        if step["id"] == "final_read":
            step["needs"] = ["teacher_reread"]
    write(path, workflow)
    reply = record["response"].splitlines()[-1]
    del record["before_fingerprint"]
    record.update(task="last", response=reply, response_sha256=sha(reply), must=[], must_count=0)
    code, out = prove(capsys)
    assert code == 0, out
    for step in ("teacher_read", "teacher_repairs", "teacher_reread", "final_read"):
        assert f"{PERSON}  {step}  proved" in out
    teacher = root / f"plans/teacher-reads/{PERSON}.json"
    teacher.unlink()
    assert proof.main(["--page", PERSON]) == 1
    assert "teacher_read  missing  page record or fingerprint" in capsys.readouterr().out
    teacher.write_text("{")
    assert proof.main(["--page", PERSON]) == 1
    assert "teacher_read  missing  damaged JSON" in capsys.readouterr().out
    times = record["step_timestamps"]
    times.update(teacher_read=stamp(7), teacher_reread=stamp(7))
    assert prove(capsys)[0] == 0
    times["teacher_repairs"] = stamp(7)
    assert "teacher_reread  missing  does not follow teacher_repairs" in prove(capsys)[1]
    del times["teacher_repairs"]
    times["teacher_reread"] = stamp(8)
    assert "teacher_reread  missing" in prove(capsys)[1]
    del times["teacher_reread"]
    times["teacher_read"] = stamp(8)
    assert "final_read  missing  does not follow teacher_read" in prove(capsys)[1]
    del times["teacher_read"]
    task = root / "tasks/last.json"
    write(task, dict(json.loads(task.read_text()), finished_at=stamp(8)))
    assert "final_read  missing  does not follow teacher_read" in prove(capsys)[1]


def test_first_reading_cannot_take_the_time_of_the_second(life, capsys):
    """Defect class: two readings of an unchanged text share its fingerprint, so one run gives both times."""
    root, record, *_, prove = life
    first, last = (json.loads(line) for line in record["response"].splitlines())
    first.update(fingerprint=last["fingerprint"], must=[])
    task = root / "tasks/first"
    run = json.loads(task.with_suffix(".json").read_text())
    prompt = task.with_suffix(".prompt").read_text().replace(record["before_fingerprint"], last["fingerprint"])
    task.with_suffix(".prompt").write_text(prompt)
    task.with_suffix(".result").write_text(json.dumps(first))
    write(task.with_suffix(".json"), dict(run, prompt_sha256=sha(prompt), result_sha256=sha(json.dumps(first))))
    del record["before_fingerprint"]
    record.update(response=f"{json.dumps(first)}\n{json.dumps(last)}", must=[], must_count=0)
    record["response_sha256"] = sha(record["response"])
    record["step_timestamps"].update(teacher_read="2026-12-25T10:13:00Z", teacher_reread="2026-12-25T10:17:00Z")
    code, out = prove(capsys)
    assert code == 0, out
    record["step_timestamps"]["teacher_read"] = "2026-12-25T10:16:00Z"
    assert f"{PERSON}  teacher_read  missing  2026-12-25T10:16:00Z is not the time" in prove(capsys)[1]


def test_second_reading_cannot_be_claimed_when_only_one_took_place(life, capsys):
    """Defect class: the record of an older page names a time for a second reading that has no answer."""
    root, record, _, *_, prove = life
    write(root / LIFE, {"published": True, "whats_new": {"published": "2026-12-24T12:00:00Z"}})
    add_version(root, PERSON, LIFE)
    record.update(task=["last"], response=record["response"].splitlines()[1], must=[], must_count=0)
    del record["before_fingerprint"]
    record["response_sha256"] = sha(record["response"])
    assert prove(capsys)[0] == 0
    record["step_timestamps"]["teacher_reread"] = "2026-12-25T10:07:00Z"
    code, out = prove(capsys)
    assert code == 1 and f"{PERSON}  teacher_reread  missing" in out


@pytest.mark.parametrize(("published", "code"), [("2026-12-24T12:00:00Z", 0), ("2026-12-25T12:00:00Z", 1)])
def test_one_repeated_reading_opens_a_page_from_before_the_records(life, capsys, published, code):
    """Defect class: an unprovable old reading in the record keeps a corrected page closed for ever."""
    root, record, *_, compare, check, prove = life
    write(root / LIFE, {"published": True, "whats_new": {"published": published}})
    add_version(root, PERSON, LIFE)
    for name in ("source-neon", "source-sol", "source-repair", "first"):
        (root / f"tasks/{name}.json").unlink()
    record.update(task=["last"], response=record["response"].splitlines()[1], must=[], must_count=0)
    del record["before_fingerprint"]
    record["response_sha256"] = sha(record["response"])
    present = ["00000001", "00000003"]
    assert f"{PERSON}  source_check  missing" in prove(capsys)[1]
    compare("source-again", MODEL, present, day="2026-12-26")
    check("gemini-4-neon", present, 2, day="2026-12-26")
    result, out = prove(capsys)
    assert result == code
    # The newer page owes a reread. Its one clean teacher run proves it, independently of the source quota.
    assert ("teacher_reread  proved" in out) == bool(code)
    assert "teacher_reread  missing" not in out
    assert ("source_check  missing  1 of 2 whole readings have a finished run" in out) == bool(code)


@pytest.mark.parametrize(("case", "code"), [
    ("public", 0), ("hidden", 1), ("new sentence", 1), ("new whole reading", 0), ("no record yet", 0), ("record removed", 1),
])
def test_text_of_the_last_publication_stays_accepted_and_only_new_text_needs_a_run(life, capsys, case, code):
    """Defect class: a public page whose old readings left no run is closed for ever, or opens the door for new text."""
    root, _, api, sources, *_ = life
    for name in ("source-neon", "source-sol", "source-repair"):
        (root / f"tasks/{name}.json").unlink()

    def last(path, data):
        api[f"contents/{path}?ref={BASE}"] = {"content": base64.b64encode(json.dumps(data).encode()).decode()}

    last(LIFE, {"published": case != "hidden"})
    if case != "no record yet":
        last(SOURCES, sources)
    match case:
        case "new sentence":
            sources["sentences"]["story"] += " 00000004"
        case "new whole reading":
            sources["checks"].append(dict(sources["checks"][0], date="2026-12-26"))
        case "no record yet" | "record removed":
            sources = None
    write(root / SOURCES, sources)
    write(root / f"plans/teacher-reads/{PERSON}.json", life[1])
    assert proof.main(["--page", PERSON]) == code
    assert f"{PERSON}  source_check  {'missing' if code else 'proved'}" in capsys.readouterr().out


@pytest.mark.parametrize("fault", [None, "redated", "absent", "at the final reading"])
def test_owner_approval_counts_only_at_the_time_of_its_comment(site, capsys, fault):
    """Defect class: the owner's approval has an invented time or link, or the time of the final reading it must follow."""
    root, _, api = site
    workflow = root / "plans/workflow/a1.json"
    steps = json.loads(workflow.read_text())["steps"]
    write(workflow, {"steps": [*steps, {"id": "owner_read", "required_for_publish": True, "proof": {}}]})
    said = 8 if fault == "at the final reading" else 12
    url = "https://github.com/unit/public/issues/7#issuecomment-70"
    if fault != "absent":
        api["issues/comments/70"] = dict(created_at=stamp(said), html_url=url, body="Approved", author_association="OWNER")
    write(root / f"plans/teacher-reads/owner-reads/{PAGE}.json", {"page": PAGE, "approved_by": "owner",
          "fingerprint": NEW, "source": url, "recorded_at": stamp(13 if fault == "redated" else said)})
    assert proof.main(["--page", PAGE]) == bool(fault)
    assert ("owner_read  missing" if fault else "owner_read  proved") in capsys.readouterr().out


def test_verdict_posted_by_a_stranger_is_not_a_review(site, capsys):
    """Defect class: anybody with a GitHub account can copy a reviewer's answer under a public pull request."""
    site[2]["issues/comments/8"]["author_association"] = "NONE"
    assert proof.main(["--page", PAGE]) == 1
    assert f"{PAGE}  final_read  missing  GitHub comment" in capsys.readouterr().out


FROZEN_MARK = (
    "---\ntitle: Aspect\n---\n"
    "import MarkTheWords from '@site/src/components/MarkTheWords';\n"
    "import { MarkTheWordsActivity } from '@site/src/components/MarkTheWords';\n\n"
    "Прочитайте текст.\n\n"
    "<MarkTheWords client:only='react' isUkrainian={false}>\n"
    '  <MarkTheWordsActivity instruction="Позначте дієслово." text="Я писав звіт." '
    'correctWords={JSON.parse(`["писав"]`)} />\n'
    "</MarkTheWords>\n"
)
REPAIRED_MARK = (
    "---\ntitle: Aspect\n---\n"
    "import MarkTheWords from '@site/src/components/MarkTheWords';\n\n"
    "Прочитайте текст.\n\n"
    "<MarkTheWords client:only='react' isUkrainian={true} "
    'instruction="Позначте дієслово." text="Я писав звіт." answers={JSON.parse(`["писав"]`)} />\n'
)
PLAIN_ORDER = (
    "---\ntitle: Word order\n---\n"
    "import Unjumble from '@site/src/components/Unjumble';\n\n"
    "Складіть речення.\n\n"
    '<Unjumble client:only=\'react\' items={JSON.parse(`[{"jumbled": "Я / писав", "answer": "Я писав."}]`)} '
    'instruction={"Поставте слова."} />\n'
)
REPAIRED_ORDER = PLAIN_ORDER.replace(" />", " isUkrainian={true} />")
WAITING_FP = "sha256-v2-b64:" + "A" * 43


def _b64(text):
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


@pytest.fixture
def repair(site):
    """Set up a public pre-check docs page and a candidate commit that repairs one exercise."""
    root, _, api = site

    def setup(page, before, after, *, public_waiting=None, target_waiting=None, extra_base=None, extra_head=None):
        doc = f"site/src/content/docs/{page}.mdx"
        api[f"contents/{proof.BEFORE_CHECK}?ref={BASE}"] = _b64(
            json.dumps({page: WAITING_FP} if public_waiting is None else public_waiting)
        )
        if target_waiting is not None:
            api[f"contents/{proof.BEFORE_CHECK}?ref={HEAD}"] = _b64(json.dumps(target_waiting))
        api[f"contents/{doc}?ref={BASE}"] = _b64(before)
        api[f"contents/{doc}?ref={HEAD}"] = _b64(after)
        for path, text in (extra_base or {}).items():
            api[f"contents/{path}?ref={BASE}"] = _b64(text)
        for path, text in (extra_head or {}).items():
            api[f"contents/{path}?ref={HEAD}"] = _b64(text)
        api["commits/main"] = {"sha": HEAD}
        api[f"compare/{BASE}...{HEAD}?per_page=1"] = {
            "status": "ahead", "files": [{"filename": doc, "status": "modified"}],
        }
        api["pulls/77"] = {"head": {"sha": HEAD}, "changed_files": 1}
        api["pulls/77/files?per_page=100&page=1"] = [{"filename": doc, "status": "modified"}]
        local_doc = root / doc
        local_doc.parent.mkdir(parents=True, exist_ok=True)
        local_doc.write_text(after)
        return doc

    return root, api, setup


@pytest.mark.parametrize(("page", "before", "after"), [
    ("a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK),
    ("b1/aspect-past-tense", FROZEN_MARK, REPAIRED_MARK),
    ("b2/idioms-nature", PLAIN_ORDER, REPAIRED_ORDER),
])
def test_repaired_exercise_on_pre_check_page_passes_publication(repair, capsys, page, before, after):
    """Defect class: a pre-check docs page whose only change is an exercise form repair blocks publication."""
    root, _, setup = repair
    setup(page, before, after)
    assert publication_refusal() is None
    assert not (root / "page-history" / f"{page}.json").exists()
    assert proof.main(["--pr", "77"]) == 0
    assert f"{page}  before_check  proved  exercise form only" in capsys.readouterr().out
    assert proof.main(["--page", page]) == 0
    assert f"{page}  before_check  proved  exercise form only" in capsys.readouterr().out


@pytest.mark.parametrize(("fault", "before", "after", "extra_head"), [
    ("changed word", FROZEN_MARK, REPAIRED_MARK.replace("Прочитайте текст.", "Перепишіть текст."), None),
    ("changed instruction", FROZEN_MARK, REPAIRED_MARK.replace("Позначте дієслово.", "Знайдіть дієслово."), None),
    ("changed mark answer", FROZEN_MARK, REPAIRED_MARK.replace('["писав"]', '["звіт"]'), None),
    ("changed order answer", PLAIN_ORDER, REPAIRED_ORDER.replace("Я писав.", "Писав я."), None),
    ("added sentence", FROZEN_MARK, REPAIRED_MARK + "\nДодане речення.\n", None),
    ("added sound", FROZEN_MARK, REPAIRED_MARK + '\n<audio src="/audio/new.mp3" />\n', None),
    ("added picture", FROZEN_MARK, REPAIRED_MARK + "\n![map](/img/map.webp)\n", None),
    ("shadowed md file", FROZEN_MARK, REPAIRED_MARK, {"site/src/content/docs/b1/aspect-past-tense.md": REPAIRED_MARK}),
    ("import spliced in body", FROZEN_MARK, REPAIRED_MARK.replace("Прочитайте", f"Прочит{proof._FROZEN_IMPORT}айте"), None),
    ("import spliced in text", FROZEN_MARK, REPAIRED_MARK.replace("Я писав", f"Я пис{proof._FROZEN_IMPORT}ав"), None),
    ("import spliced in answers", FROZEN_MARK, REPAIRED_MARK.replace('["писав"]', f'["пис{proof._FROZEN_IMPORT}ав"]'), None),
    ("import line in body", FROZEN_MARK, REPAIRED_MARK.replace("Прочитайте текст.\n\n", f"Прочитайте текст.\n{proof._FROZEN_IMPORT}\n"), None),
    ("duplicated leading import", FROZEN_MARK, REPAIRED_MARK.replace(
        "import MarkTheWords from '@site/src/components/MarkTheWords';\n",
        f"import MarkTheWords from '@site/src/components/MarkTheWords';\n{proof._FROZEN_IMPORT * 2}",
    ), None),
])
def test_exercise_repair_refuses_changed_word_answer_sentence_sound_or_picture(
    repair, fault, before, after, extra_head,
):
    """Defect class: a word, answer, sentence, sound, picture or shadowed file slips through as an exercise form repair."""
    page = "b1/aspect-past-tense"
    repair[2](page, before, after, target_waiting={page: "sha256-v2-b64:" + "B" * 43}, extra_head=extra_head)
    refusal = publication_refusal()
    assert refusal is not None and page in refusal and "missing" in refusal, fault
    assert proof.main(["--pr", "77"]) == 1


@pytest.mark.parametrize(("case", "public_waiting", "target_waiting", "expected_code"), [
    ("outside list", {}, None, 1),
    ("invented entry in target", {}, {"b1/aspect-past-tense": WAITING_FP}, 1),
    ("invalid public entry", {"b1/aspect-past-tense": "not-a-fingerprint"}, None, 1),
    ("corrupt public list", [], None, 2),
])
def test_exercise_repair_requires_public_before_check_entry_not_invented(
    repair, case, public_waiting, target_waiting, expected_code,
):
    """Defect class: a page outside the live deployment's before-check.json, or an entry invented in the target commit, passes."""
    page = "b1/aspect-past-tense"
    repair[2](page, FROZEN_MARK, REPAIRED_MARK, public_waiting=public_waiting, target_waiting=target_waiting)
    refusal = publication_refusal()
    assert refusal is not None, case
    assert proof.main(["--pr", "77"]) == expected_code


@pytest.mark.parametrize(("case", "page", "before", "after", "extra_base", "extra_head"), [
    ("a1 workflow", "a1/around-the-city", FROZEN_MARK, REPAIRED_MARK, None, None),
    ("bio workflow", "bio/anna-yaroslavna", FROZEN_MARK, REPAIRED_MARK, None, None),
    ("hist workflow", "hist/baturyn-1708", FROZEN_MARK, REPAIRED_MARK, None, None),
    ("workflow at public base", "a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK,
     {"plans/workflow/a2.json": '{"steps": []}'}, None),
    ("null workflow at public base", "a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK,
     {"plans/workflow/a2.json": "null"}, None),
    ("null workflow at target", "a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK,
     None, {"plans/workflow/a2.json": "null"}),
    ("teacher record at public base", "a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK,
     {"plans/teacher-reads/a2/aspect-concept.json": '{"page": "a2/aspect-concept"}'}, None),
    ("null record at public base", "a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK,
     {"plans/teacher-reads/a2/aspect-concept.json": "null"}, None),
    ("null record at target", "a2/aspect-concept", FROZEN_MARK, REPAIRED_MARK,
     None, {"plans/teacher-reads/a2/aspect-concept.json": "null"}),
    ("hidden draft", "b1/aspect-past-tense",
     FROZEN_MARK.replace("title: Aspect\n", "title: Aspect\ndraft: true\n"),
     REPAIRED_MARK.replace("title: Aspect\n", "title: Aspect\ndraft: true\n"), None, None),
    ("hidden published false", "b1/aspect-past-tense",
     FROZEN_MARK.replace("title: Aspect\n", "title: Aspect\npublished: false\n"),
     REPAIRED_MARK.replace("title: Aspect\n", "title: Aspect\npublished: false\n"), None, None),
    ("missing frontmatter", "b1/aspect-past-tense",
     FROZEN_MARK.split("---\n", 2)[2], REPAIRED_MARK.split("---\n", 2)[2], None, None),
])
def test_exercise_repair_never_applies_to_new_workflows_or_hidden_pages(
    repair, case, page, before, after, extra_base, extra_head,
):
    """Defect class: a new-workflow page (A1, life, history), a graduated page or a hidden page bypasses proof via before-check.json."""
    repair[2](page, before, after, extra_base=extra_base, extra_head=extra_head)
    refusal = publication_refusal()
    assert refusal is not None and page in refusal, case
    assert proof.main(["--pr", "77"]) == 1


@pytest.fixture
def corrected(repair):
    """A docs page with a changed answer, its teacher record and the review of its pull request, but no workflow file."""
    root, api, setup = repair
    record = json.loads((root / RECORD).read_text())
    for key in ("writer", "editor", "reviewer", "verdicts", "step_timestamps", "sound_check_run", "sound_sha256"):
        del record[key]

    def correct(page, **kwargs):
        for name in ("first", "last"):
            task = root / "tasks" / f"{name}.json"
            write(task, dict(json.loads(task.read_text()), page=page))
        teacher = f"plans/teacher-reads/{page}.json"
        write(root / teacher, dict(record, page=page))
        extra = {teacher: json.dumps(dict(record, page=page)), **kwargs.pop("extra_head", {})}
        return setup(page, REPAIRED_MARK, REPAIRED_MARK.replace('["писав"]', '["звіт"]'), extra_head=extra, **kwargs)

    return api, correct


@pytest.mark.parametrize("page", ["b1/restaurant", "b2/numerals"])
@pytest.mark.parametrize("again", [False, True])
def test_correction_of_an_old_public_page_without_a_plan_can_be_published(corrected, capsys, page, again):
    """Defect class: a corrected B1 or B2 page that readers already have closes the whole site, the first or a later time."""
    earlier = {"public_waiting": {}, "extra_base": {f"plans/teacher-reads/{page}.json": json.dumps({"page": page})}}
    corrected[1](page, **(earlier if again else {}))
    assert publication_refusal() is None
    assert proof.main(["--pr", "77"]) == 0
    assert f"{page}  teacher_read  proved" in capsys.readouterr().out


@pytest.mark.parametrize("case", ["new", "listed by itself", "hidden until now", "plan taken away", "empty plan"])
def test_new_page_without_a_plan_stays_refused(corrected, case):
    """Defect class: a B1 page that no reader has yet, or whose plan was removed, goes public on a teacher record alone."""
    api, correct = corrected
    page, plan = "b1/restaurant", "plans/workflow/b1.json"
    doc = correct(page, public_waiting={}, target_waiting={page: WAITING_FP} if case == "listed by itself" else None,
                  extra_base={plan: '{"steps": []}'} if case == "plan taken away" else None,
                  extra_head={plan: "null"} if case == "empty plan" else {})
    if case in {"new", "listed by itself"}:
        del api[f"contents/{doc}?ref={BASE}"]
    elif case == "hidden until now":
        api[f"contents/{doc}?ref={BASE}"] = _b64(REPAIRED_MARK.replace("title: Aspect\n", "title: Aspect\ndraft: true\n"))
    assert publication_refusal() == f"{page}  workflow  missing  no plan"
    assert proof.main(["--pr", "77"]) == 1


@pytest.mark.parametrize("refused", [False, True])
def test_publisher_records_actual_step_outcome_including_a_later_refusal_for_monitor(site, publish, refused):
    root, _, api = site
    texts = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
    if refused:
        del api["issues/comments/8"]
    refusal = publish(texts, [PATH])
    assert bool(refusal) == refused
    report = page_history.read(root, PAGE)["publication"]
    assert report["head"] == HEAD
    assert report["steps"]["teacher_read"] == "proved"
    assert report["steps"]["final_read"] == ("missing" if refused else "proved")
    assert report["verdict"] == ("missing" if refused else "proved")
    assert "response" not in repr(report) and "nonce-" not in repr(report)


def test_checked_readings_cannot_publish_without_a_current_version(site, capsys):
    """A missing index or an added recording must invalidate even an otherwise proved lesson."""
    root, _, _ = site
    index = root / f"site/page-versions/{PAGE}/index.json"
    if index.exists():
        index.unlink()
    assert proof.main(["--page", PAGE]) == 1
    assert "version  missing" in capsys.readouterr().out
    write(root / PATH, {"title": "Lesson"})
    add_version(root, PAGE, PATH)
    assert proof.main(["--page", PAGE]) == 0
    write(root / f"site/public/audio/{PAGE}/new.mp3", "new recording")
    assert proof.main(["--page", PAGE]) == 1
    assert "version  missing" in capsys.readouterr().out


def test_removed_version_alone_cannot_bypass_publication(site):
    """The publisher must inspect a page even when only its version file disappears."""
    _, _, api = site
    del api[f"contents/site/page-versions/{PAGE}/index.json?ref={HEAD}"]
    api["commits/main"] = {"sha": HEAD}
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {
        "status": "ahead", "files": [{"filename": f"site/page-versions/{PAGE}/index.json", "status": "removed"}]}
    assert PAGE in (publication_refusal() or "")


def test_index_only_does_not_make_an_unchanged_public_story_owe_new_readings(site, publish):
    """Metadata for a 0.9 story should need a valid edition, while changed text still owes all readings."""
    _, _, api = site
    index = f"site/page-versions/{PERSON}/index.json"
    story = '{"published":true}'
    digest = sha(json.dumps([PERSON, {LIFE: sha(story)}], separators=(",", ":")))
    edition = dict(version="0.9", date="2026-12-25", sha256=digest, change="First number.")
    record = dict(schema="page-versions.v1", page=PERSON, kept=[], selected=edition)
    tree_api(api, LIFE)
    texts = {LIFE: story, index: json.dumps(record)}
    assert publish(texts, [index]) is None
    assert "teacher_read" in publish(texts, [index, LIFE])
    edition["sha256"] = "0" * 64
    assert "version" in publish({index: json.dumps(record)}, [index])


def test_remote_version_uses_only_the_page_tree_when_the_full_repository_is_truncated(site):
    """A complete page tree still proves its edition in a repository with a truncated recursive listing."""
    _, _, api = site
    api[f"git/trees/{HEAD}?recursive=1"] = {"truncated": True, "tree": []}
    tree_api(api, PATH)
    assert proof.version(PAGE, proof.contents(api.get, HEAD), api.get, HEAD).code == 0


def tree_api(api, path, ref=HEAD):
    parts = path.split("/")
    for part in parts[:-1]:
        child = sha(f"{ref}/{part}")[:40]
        api[f"git/trees/{ref}"] = {"truncated": False, "tree": [{"path": part, "sha": child, "type": "tree"}]}
        ref = child
    api[f"git/trees/{ref}?recursive=1"] = {
        "truncated": False, "tree": [{"path": parts[-1], "type": "blob", "mode": "100644"}]}


def test_page_runner_does_not_schedule_readers_for_a_version_number_alone():
    """Only callers checking the edition need to see a change confined to the version index."""
    files = [{"filename": f"site/page-versions/{PAGE}/index.json", "status": "modified"}]
    metadata = set()
    assert proof.changed(files) == []
    assert proof.changed(files, metadata) == [PAGE] and metadata == {PAGE}


def test_removed_recording_invalidates_the_page_even_when_the_index_also_changes(tmp_path, monkeypatch):
    """Both the GitHub diff and its local fallback must include deleted inputs of an existing page."""
    audio = "site/public/audio/a1/lesson-05/word.wav"
    metadata = set()
    files = [{"filename": audio, "status": "removed"},
             {"filename": f"site/page-versions/{PAGE}/index.json", "status": "modified"}]
    assert proof.changed(files, metadata) == [PAGE] and not metadata
    monkeypatch.setattr(proof, "product_root", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: f"D\0{audio}\0".encode())
    assert audio in proof.local_changes(BASE, HEAD)


def test_deleting_a_page_with_its_index_leaves_no_page_to_publish(site):
    """A removed page must not block publication, even when its recordings and reading record also disappear."""
    _, _, api = site
    index = f"site/page-versions/{PAGE}/index.json"
    files = [PATH, index, "site/public/audio/a1/lesson-05/word.wav", RECORD]
    for path in files:
        api.pop(f"contents/{path}?ref={HEAD}", None)
    changes = [dict(filename=path, status="removed") for path in files]
    api["pulls/42"]["changed_files"] = len(files)
    api["pulls/42/files?per_page=100&page=1"] = changes
    api["commits/main"] = {"sha": HEAD}
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": changes}
    assert publication_refusal() is None
    assert proof.main(["--pr", "42"]) == 0


@pytest.mark.parametrize("course", [True, False])
def test_removing_a_story_cannot_hide_a_surviving_course_or_block_a_retired_unversioned_story(site, course):
    """Routes can have two sources. Removing the numbered one must still check a surviving course page."""
    api = site[2]
    changes = [dict(filename=LIFE, status="removed")]
    if course:
        path = f"site/src/content/docs/{PERSON}.mdx"
        changes += [dict(filename=f"site/page-versions/{PERSON}/index.json", status="removed"),
                    dict(filename=path, status="added")]
        api[f"contents/{path}?ref={HEAD}"] = {"content": base64.b64encode(b"Course").decode()}
    api["pulls/42"]["changed_files"] = len(changes)
    api["pulls/42/files?per_page=100&page=1"] = changes
    api["commits/main"] = {"sha": HEAD}
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": changes}
    assert bool(publication_refusal()) == course
    assert proof.main(["--pr", "42"]) == int(course)


@pytest.mark.parametrize(("case", "refused"), [
    ("damaged", True), ("removed", True), ("release", True), ("baseline", False), ("retired", False),
    ("with note", True), ("with receipt", True),
])
def test_enqueue_and_pr_agree_on_unproved_editions_and_retired_pages(site, case, refused, monkeypatch):
    """Enqueue must not skip index-only edits, demand fresh readings for 0.9 or block a retired route."""
    from lu_machinery.ops import page_conditions

    root, _, api = site
    index = f"site/page-versions/{PAGE}/index.json"
    files = [{"filename": index, "status": "modified"}]
    key = f"contents/{index}?ref={HEAD}"
    if case in {"damaged", "with note"}:
        api[key] = {"content": base64.b64encode(b"{").decode()}
        if case == "with note":
            files.append({"filename": f"plans/teacher-reads/live-checks/{PAGE}.json", "status": "added"})
    elif case in {"removed", "retired"}:
        files[0]["status"] = "removed"
        del api[key]
        if case == "retired":
            files.append({"filename": PATH, "status": "removed"})
            del api[f"contents/{PATH}?ref={HEAD}"]
    elif case in {"baseline", "with receipt"}:
        data = json.loads((root / index).read_bytes())
        data["selected"]["version"] = "0.9"
        api[key] = {"content": base64.b64encode(json.dumps(data).encode()).decode()}
        if case == "with receipt":
            files.append({"filename": SOUND, "status": "modified"})
    api["pulls/42"]["changed_files"] = len(files)
    api["pulls/42/files?per_page=100&page=1"] = files
    monkeypatch.setattr(page_conditions, "_conditions", lambda *_: [])
    assert proof.main(["--pr", "42"]) == int(refused)
    result = page_conditions.check(42, HEAD, (files, [], "seat"), None, None, {})
    assert bool(result) == refused, result


@pytest.mark.parametrize("fault", ["member", "wrong fingerprint", "other recordings", "missing", "unknown", "future"])
def test_a_project_member_or_unbound_receipt_cannot_satisfy_owner_approval(site, capsys, fault):
    """Neither a trusted contributor nor an old, future or unreadable receipt is an owner decision for this page."""
    root, record, api = site
    workflow = root / "plans/workflow/a1.json"
    steps = json.loads(workflow.read_text())["steps"]
    steps.append({"id": "owner_read", "required_for_publish": True, "proof": {"kind": "owner_read"}})
    write(workflow, {"steps": steps})
    link = "https://github.com/unit/public/issues/7#issuecomment-70"
    at = "2099-01-03T10:00:00Z" if fault == "future" else stamp(12)
    api["issues/comments/70"] = dict(created_at=at, html_url=link, body="Approved",
                                     author_association="MEMBER" if fault == "member" else "OWNER")
    owner = dict(page=PAGE, approved_by="owner", fingerprint=OLD if fault == "wrong fingerprint" else NEW,
                 source=link, recorded_at=at, sound_sha256=OLD if fault == "other recordings" else record["sound_sha256"])
    if fault == "unknown":
        owner["override"] = True
    if fault != "missing":
        write(root / f"plans/teacher-reads/owner-reads/{PAGE}.json", owner)
    assert proof.main(["--page", PAGE]) == 1
    assert "owner_read  missing" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["unknown", "missing step"])
def test_publication_refuses_ambiguous_teaching_records_or_an_absent_required_file(site, capsys, kind):
    """A proved reading cannot stand in for malformed evidence or a required source file."""
    root, record, _ = site
    if kind == "missing step":
        path = root / "plans/workflow/a1.json"
        workflow = json.loads(path.read_text())
        workflow["steps"].append({"id": "draft", "required_for_publish": True,
                                  "proof": {"kind": "file", "path": "plans/{slug}/missing.md"}})
        write(path, workflow)
    else:
        write(root / RECORD, dict(record, fake_pass=True))
    assert proof.main(["--page", PAGE]) == 1
    assert ("draft  missing" if kind == "missing step" else "teacher_read  missing") in capsys.readouterr().out


def test_draft_can_collect_release_proof_but_cannot_replace_the_live_edition(site, publish):
    """Refusing draft evidence strands the version update. Deploying a draft exposes unapproved changes."""
    root, _, _ = site
    index = f"site/page-versions/{PAGE}/index.json"
    data = json.loads((root / index).read_bytes())
    data["selected"]["version"] = "draft of 1.1"
    files = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
    refusal = publish({**files, index: json.dumps(data)}, [PATH, index])
    assert refusal and PAGE in refusal
    result = page_history.read(root, PAGE)["publication"]
    assert result["verdict"] == "proved" and result["steps"]["version"] == "proved"


def test_lagging_local_checkout_cannot_disqualify_a_review_at_the_exact_published_commit(site, monkeypatch):
    """An old local record may precede a text change that the current main reading already covers."""
    root, _, api = site
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.setattr(proof, "local_changes", lambda *_: [PATH])
    api[f"commits?sha={HEAD}&path={RECORD}&per_page=1"] = [{"sha": HEAD}]
    api[f"commits/{HEAD}/pulls"] = [dict(api["pulls/42"], merge_commit_sha=HEAD)]
    rows = proof.head_review(PAGE, proof.Runs(root, PAGE), api.get, RECORD, None, HEAD)
    assert rows and all(row.code == 0 for row in rows)


def test_a_repair_recorded_after_its_rereading_cannot_release_changed_text(site, capsys):
    """Individually authentic answers cannot prove a rereading that preceded the repair."""
    root, record, _ = site
    workflow = root / "plans/workflow/a1.json"
    plan = json.loads(workflow.read_text())
    for step in plan["steps"]:
        if step["id"] == "teacher_reread":
            step["needs"] = ["teacher_repairs"]
    write(workflow, plan)
    record["step_timestamps"].update(teacher_read=stamp(3), teacher_repairs=stamp(8), teacher_reread=stamp(7))
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 1
    assert "teacher_reread  missing" in capsys.readouterr().out


@pytest.mark.parametrize(("step", "minute", "dep"), [
    (None, None, None), ("scenes", 0, "sources"), ("language_check", 1, "hidden_page"), ("source_check", 2, "language_check"),
    ("teacher_repairs", 3, "teacher_read"), ("teacher_reread", 6, "teacher_repairs"), ("publish", 8, "final_read"),
])
def test_only_writing_steps_may_share_the_time_of_their_commit(life, capsys, step, minute, dep):
    """Defect class: files written in one commit are refused, or a check, repair or publication counts at the time of the step before it."""
    root, record, *_, prove = life
    writing = ["sources", "scenes", "draft", "fact_check", "edit", "additions", "render", "hidden_page"]
    chain = [*writing, "language_check", "source_check", "teacher_read", "teacher_repairs", "teacher_reread", "final_read", "publish"]
    plan = root / "plans/workflow/life.json"
    known = {item["id"]: item for item in json.loads(plan.read_text())["steps"]}
    file = {"required_for_publish": True, "proof": {"kind": "file", "path": LIFE}}
    write(plan, {"steps": [dict(known.get(sid, file), id=sid, needs=chain[max(n - 1, 0):n]) for n, sid in enumerate(chain)]})
    times = dict.fromkeys(writing, 1) | dict(language_check=2, teacher_read=3, teacher_repairs=6, teacher_reread=7, publish=9)
    record["step_timestamps"].update({sid: stamp(n) for sid, n in times.items()})
    if step:
        record["step_timestamps"][step] = stamp(minute)
    code, out = prove(capsys)
    assert (code, "does not follow" in out) == (int(step is not None), step is not None), out
    if step:
        assert f"{PERSON}  {step}  missing  does not follow {dep}" in out


def test_owner_approval_for_the_same_recordings_survives_the_stored_base64_digest(site):
    """Legacy approval digests and hex run digests can name the same recordings."""
    _, teacher, api = site
    url = "https://github.com/unit/public/issues/7#issuecomment-70"
    api["issues/comments/70"] = dict(created_at=stamp(12), html_url=url, body="Approved", author_association="OWNER")
    encoded = base64.urlsafe_b64encode(bytes.fromhex(teacher["sound_sha256"])).decode().rstrip("=")
    owner = dict(page=PAGE, approved_by="owner", recorded_at=stamp(12), source=url,
                 fingerprint=NEW, sound_sha256=f"sha256-b64:{encoded}")
    assert proof.owner_read(PAGE, owner, api.get, teacher, {}, None, "", SOUND).code == 0


def test_unlinked_final_read_uses_only_independent_review_for_this_head(site, publish, capsys):
    """Writing the final link would move the reviewed head. Earlier reviews and missing language runs cannot stand in."""
    root, record, api = site
    del record["verdicts"]["final_read"], record["step_timestamps"]["final_read"]
    write(root / RECORD, record)
    files = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
    api["pulls/42"]["merged_at"] = stamp(12)
    comment = closeout_cli.load_pull_request_comments(root, proof.SITE, 42)[0][0]
    comment["body"] = comment["body"].replace(
        "<!-- cf-verdict", f"<details><summary>Reviewer's reply</summary>\n\nSound run: nonce-sound {record['sound_sha256']}\n\n</details>\n\n<!-- cf-verdict")
    assert publish(files, [PATH]) is None
    assert page_history.read(root, PAGE)["publication"]["steps"]["final_read"] == "proved"
    api["pulls/42"]["changed_files"] = 1
    api["pulls/42/files?per_page=100&page=1"] = [{"filename": PATH, "status": "modified"}]
    assert proof.main(["--pr", "42"]) == 0
    assert "final_read  proved" in capsys.readouterr().out
    task = root / "tasks/independent.json"
    previous = json.loads(task.read_text())
    write(task, dict(previous, worktree_base_sha=BASE))
    assert proof.main(["--pr", "42"]) == 1
    assert "final_read  missing" in capsys.readouterr().out
    write(task, previous)
    del api["issues/comments/4"]
    assert proof.main(["--pr", "42"]) == 1
    assert "ukrainian_check  missing" in capsys.readouterr().out


def test_pre_repair_plan_binds_only_the_leading_parts_and_never_the_rereading(site, capsys):
    """An old plan is valid for each original part only, and a single changed byte invalidates its digest."""
    root, record, _ = site
    packet = "The original plan.\r\n"
    first, last = map(json.loads, record["response"].splitlines())
    first["plan_sha256"] = sha(packet)
    part = dict(first, must=[])
    record.update(before_plan=packet, task=["first", "part", "last"])
    tasks = root / "tasks"
    (tasks / "part.prompt").write_bytes((tasks / "first.prompt").read_bytes())
    for name, answer in (("first", first), ("part", part)):
        run = json.loads((tasks / "first.json").read_text())
        write(tasks / f"{name}.json", dict(run, task_id=name, run_nonce=f"nonce-{name}", result_sha256=sha(json.dumps(answer))))
        (tasks / f"{name}.result").write_text(json.dumps(answer))
    record["response"] = "\n".join(map(json.dumps, (first, part, last)))
    record["response_sha256"] = sha(record["response"])
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 0
    capsys.readouterr()
    write(root / RECORD, dict(record, before_plan=packet.rstrip()))
    assert proof.main(["--page", PAGE]) == 1
    assert "teacher_read  missing" in capsys.readouterr().out
    write(root / RECORD, dict(record, plan_sha256=sha(packet)))
    assert proof.main(["--page", PAGE]) == 1
    assert "teacher_read  missing" in capsys.readouterr().out


# Forms of the readings of hist/chornobyl-1986 and hist/granite-1990: a text, its plan, and the task that read it.
MIDDLE, LATER = ("sha256-v2-b64:" + c * 43 for c in "yk")


@pytest.mark.parametrize(("middle", "fault"), [
    ([(MIDDLE, "new")], None),
    ([(MIDDLE, "new"), (LATER, "new")], None),
    ([(MIDDLE, "old")], "model, plan or tutor differs"),
    ([(OLD, "new")], "model, plan or tutor differs"),
    ([(MIDDLE, "new"), (OLD, "old")], "wrong page version"),
    ([(NEW, "new"), (MIDDLE, "new")], "wrong page version"),
    ([(None, "new")], "wrong page version"),
    (["no final text", (MIDDLE, "new")], "wrong page version"),
    (["no run", (MIDDLE, "new")], "no matching run"),
    (["late run", (MIDDLE, "new")], "reading out of order"),
])
def test_rereading_of_a_text_between_repairs_is_proved_against_its_own_plan(site, capsys, middle, fault):
    """Fault: an honest extra rereading is refused, or it hides a gap, a wrong plan or an unread final text."""
    root, record, _ = site
    case = middle.pop(0) if isinstance(middle[0], str) else None
    packet = "The original plan."
    plans = {"old": sha(packet), "new": record["plan_sha256"]}
    first, last = map(json.loads, record["response"].splitlines())
    first["plan_sha256"] = plans["old"]
    between = [dict(last, fingerprint=fp, plan_sha256=plans[plan]) for fp, plan in middle]
    names = ["first", *(f"middle-{n}" for n in range(len(between))), "last"]
    answers = [first, *between, last]
    if case == "no final text":
        names, answers = names[:-1], answers[:-1]
    tasks = root / "tasks"
    for n, (name, answer) in enumerate(zip(names, answers, strict=True)):
        if name == "middle-0" and case == "no run":
            continue
        minute = 10 if name == "middle-0" and case == "late run" else 2 + n
        if name == "last":
            minute = 6
        prompt = f"Check {PAGE} {answer['fingerprint']}"
        run = json.loads((tasks / "first.json").read_text())
        write(tasks / f"{name}.json", dict(run, task_id=name, run_nonce=f"nonce-{name}", started_at=stamp(minute), finished_at=stamp(minute + 1),
                                           prompt_sha256=sha(prompt), result_sha256=sha(json.dumps(answer))))
        (tasks / f"{name}.prompt").write_text(prompt)
        (tasks / f"{name}.result").write_text(json.dumps(answer))
    response = "\n".join(map(json.dumps, answers))
    write(root / RECORD, dict(record, before_plan=packet, task=names, response=response, response_sha256=sha(response)))
    code, out = proof.main(["--page", PAGE]), capsys.readouterr().out
    assert (code, fault is None or f"missing  {fault}" in out) == (int(fault is not None), True), out


def test_duplicate_run_status_cannot_turn_a_failed_reading_into_a_pass(site, capsys):
    root, _, _ = site
    path = root / "tasks/first.json"
    path.write_text('{"status":"failed",' + path.read_text().split("{", 1)[1])
    assert proof.main(["--page", PAGE]) == 1
    assert "teacher_read  missing  duplicate field" in capsys.readouterr().out


def test_unmerged_pull_cannot_supply_a_missing_final_read_after_publication(site, publish):
    """The test merge SHA of an open PR is not evidence that the checked page was merged."""
    root, record, api = site
    del record["verdicts"]["final_read"], record["step_timestamps"]["final_read"]
    write(root / RECORD, record)
    api["pulls/42"]["merged_at"] = None
    files = {path: (root / path).read_text() for path in (RECORD, SOUND, "plans/workflow/a1.json")}
    assert "final_read  missing" in (publish(files, [PATH]) or "")


@pytest.mark.parametrize("note", ["...", "Two sentences. Another one."])
def test_a_version_with_an_empty_or_multiple_sentence_description_cannot_be_published(site, capsys, note):
    """The index must also be readable by the lesson site's edition reader."""
    root, _, _ = site
    index = root / f"site/page-versions/{PAGE}/index.json"
    data = json.loads(index.read_bytes())
    data["selected"]["change"] = note
    write(index, data)
    assert proof.main(["--page", PAGE]) == 1
    assert "version  missing" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["writer", "no sound", "early owner", "late reading", "valid"])
def test_a_head_verdict_binds_authors_audio_and_owner_time_even_without_local_telemetry(tmp_path, monkeypatch, fault):
    """The same head must never skip final checks or lose a valid owner approval in the Monitor."""
    from tests.ops import test_page_truth as truth

    env = truth._make_base_env(tmp_path, "unlinked", "bio_release" if fault == "writer" else "a1_release")
    teacher = env.repo / f"plans/teacher-reads/{env.page}.json"
    record = json.loads(teacher.read_bytes())
    del record["verdicts"]["final_read"], record["step_timestamps"]["final_read"]
    if fault == "writer":
        record["writer"] = truth._REVIEWER_MODEL
    if fault not in {"writer", "no sound"}:
        env.pr_comments[0]["body"] = env.pr_comments[0]["body"].replace(
            "<!-- cf-verdict", f"<details><summary>Reviewer's reply</summary>\n\nSound run: nonce-sound {record['sound_sha256']}\n\n</details>\n\n<!-- cf-verdict")
    if fault == "late reading":
        record["step_timestamps"]["teacher_reread"] = stamp(11)
    if fault == "early owner":
        owner = env.repo / f"plans/teacher-reads/owner-reads/{env.page}.json"
        env.api["issues/comments/12"]["created_at"] = stamp(10)
        write(owner, dict(json.loads(owner.read_bytes()), recorded_at=stamp(10)))
    write(teacher, record)
    env.api["pulls/42"]["merged_at"] = stamp(13)
    env.head_sha = truth._git_commit(env.repo, "Unlinked final review (#42)")
    result = truth._evaluate_env(env, monkeypatch)
    assert result["proof_may_publish"] == (fault == "valid"), result["proof_failures"]
    assert result["history_release"]["ready"] == (fault == "valid"), result["history_release"]


@pytest.mark.parametrize("case", ["both", "only the writer's company", "outsider at another head", "additional objection",
                                  "additional without its run", "outsider before the rereading"])
def test_one_approval_from_outside_the_writers_and_editors_companies_is_the_final_reading(tmp_path, monkeypatch, case):
    """Defect class: a second approval from the writer's company blocks the page, or stands in for the independent final reader."""
    from tests.ops import test_page_truth as truth

    env = truth._make_base_env(tmp_path, "two-seats", "bio_release")
    teacher = env.repo / f"plans/teacher-reads/{env.page}.json"
    record = json.loads(teacher.read_bytes())
    del record["verdicts"]["final_read"], record["step_timestamps"]["final_read"]
    record.update(writer="gpt-6.3-astra", editor="claude-opus-5-6")
    google = env.pr_comments[0]
    google["body"] = google["body"].replace("Authored by: gpt-6.3-astra", "Authored by: claude-opus-5-6")
    sol = dict(google, id=998, created_at=stamp(13), updated_at=stamp(13), html_url=google["html_url"].replace("999", "998"),
               body=google["body"].replace(truth._REVIEWER_MODEL, SOL).replace("google", "openai").replace("independent", "additional"))
    env.pr_comments.append(sol)
    task = env.batch_state / "tasks/independent.json"
    if case != "additional without its run":
        for suffix in (".prompt", ".result"):
            task.with_name(f"additional{suffix}").write_bytes(task.with_suffix(suffix).read_bytes())
        write(task.with_name("additional.json"), dict(
            json.loads(task.read_text()), task_id="additional", run_nonce="nonce-additional", model=SOL))
    if case == "only the writer's company":
        env.pr_comments.remove(google)
        sol["body"] = sol["body"].replace("Authored by: claude-opus-5-6", f"Authored by: {truth._REVIEWER_MODEL}")
    elif case == "outsider at another head":
        reviewed = json.loads(task.read_text())["worktree_base_sha"]
        google["body"] = google["body"].replace(reviewed, "9" * 40)
    elif case == "additional objection":
        sol["body"] = sol["body"].replace("APPROVED", "CHANGES_REQUESTED")
    elif case == "outsider before the rereading":
        record["step_timestamps"]["teacher_reread"] = stamp(12)
    write(teacher, record)
    env.api["pulls/42"]["merged_at"] = stamp(14)
    env.head_sha = truth._git_commit(env.repo, "Two approvals (#42)")
    rows = []
    prove = proof.prove
    monkeypatch.setattr(proof, "prove", lambda *args, **kwargs: rows.extend(prove(*args, **kwargs)) or iter(rows))
    result = truth._evaluate_env(env, monkeypatch)
    refusals = {(step, reason) for step, _, reason in result["proof_failures"]}
    assert refusals == {
        "both": set(),
        "only the writer's company": {(step, "final reviewer wrote or edited the page") for step in ("final_read", "ukrainian_review")},
        "additional without its run": {(step, "no matching run") for step in ("final_read", "ukrainian_review")},
        "outsider before the rereading": {("final_read", "does not follow teacher_reread")},
    }.get(case, {(step, "no final approval") for step in ("final_read", "ukrainian_review")})
    if case == "both":
        assert [row.reason for row in rows if row.step == "final_read"] == ["independent"]
        assert sorted(row.reason for row in rows if row.step == "ukrainian_review") == ["additional", "independent"]


def test_trypillia_space_after_check_keeps_publication_and_history_current(tmp_path, monkeypatch):
    """Defect class: the space changed in #14757 invalidates a receipt for the same words."""
    from tests.ops import test_page_truth as truth

    env = truth._make_base_env(tmp_path, "space", "hist_release")
    story = env.repo / f"site/src/data/history/lessons/{env.slug}/lesson.json"
    receipt = env.repo / f"site/src/data/language-checks/{env.page}.json"
    write(story, {"published": True, "body": [{"html": "на певний час.\u00a0Тоді вогнів"}]})
    write(receipt, {"sha256": sha("на певний час. Тоді вогнів")})
    truth._git_commit(env.repo, "Dictionary check", when=stamp(12))
    write(story, {"published": True, "body": [{"html": "на певний час. Тоді вогнів"}]})
    index = env.repo / f"site/page-versions/{env.page}/index.json"
    edition = json.loads(index.read_bytes())
    edition["selected"]["sha256"] = truth._version_fingerprint(env.repo, env.page)
    write(index, edition)
    env.head_sha = truth._git_commit(env.repo, "Review (#42)", when=stamp(14))
    result = truth._evaluate_env(env, monkeypatch)
    assert result["proof_steps"]["language_check"] == "proved", result["proof_failures"]
    assert result["pre_history_step_statuses"]["language_check"] == "done"


@pytest.mark.parametrize("fault, step", [
    ("earlier repair", "teacher_repairs"), ("about_plan", "teacher_read"), ("answer", "teacher_read"),
    ("sentences", "source_check"), ("new title", "language_check"), ("flat dictionary", "language_check"),
])
def test_unusable_records_and_a_stale_dictionary_check_never_count_as_current(tmp_path, monkeypatch, fault, step):
    """A bad record is missing, a valid legacy dictionary stays usable and recorded_at orders the first reading."""
    from tests.ops import test_page_truth as truth

    env = truth._make_base_env(tmp_path, "stale", "bio_release")
    teacher = env.repo / f"plans/teacher-reads/{env.page}.json"
    record = json.loads(teacher.read_bytes())
    if fault == "earlier repair":
        del record["step_timestamps"]["teacher_read"]
        record["step_timestamps"]["teacher_repairs"] = stamp(3)
    elif fault == "about_plan":
        record["about_plan"] = None
    elif fault == "answer":
        record.update(response="123", response_sha256=sha("123"))
    elif fault == "sentences":
        path = env.repo / f"site/src/data/source-checks/{env.page}.json"
        write(path, dict(json.loads(path.read_bytes()), sentences=[]))
    elif fault == "new title":
        path = env.repo / f"site/src/data/bio/entries/{env.slug}/entry.json"
        write(path, dict(json.loads(path.read_bytes()), title="певний час"))
        index = env.repo / f"site/page-versions/{env.page}/index.json"
        edition = json.loads(index.read_bytes())
        edition["selected"]["sha256"] = truth._version_fingerprint(env.repo, env.page)
        write(index, edition)
    else:
        folder = env.repo / "site/src/data/language-checks"
        path = folder / f"{env.page}.json"
        write(path, {**json.loads(path.read_bytes()), "not in VESUM": {"term": {}}})
        write(folder / "accepted.json", {"term": "accepted"})
    write(teacher, record)
    env.head_sha = truth._git_commit(env.repo, "Review (#42)", when=stamp(14))
    result = truth._evaluate_env(env, monkeypatch)
    assert result["proof_steps"][step] == ("proved" if fault == "flat dictionary" else "missing"), result["proof_failures"]


def test_release_receipt_loses_no_required_file_steps_and_cannot_use_a_local_draft(life, publish, capsys):
    root, _, api, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    plan = "plans/workflow/life.json"
    workflow = json.loads((root / plan).read_text())
    draft = "plans/bio-drafts/person/draft.md"
    workflow["steps"].extend([
        dict(id="draft", required_for_publish=True, proof=dict(kind="file", path="plans/bio-drafts/{slug}/draft.md")),
        dict(id="publish", required_for_publish=True,
             proof=dict(kind="json_field", path=LIFE, field="published", equals=True)),
    ])
    files = {path: (root / path).read_text() for path in (
        LIFE, SOURCES, f"plans/teacher-reads/{PERSON}.json", f"site/page-versions/{PERSON}/index.json")}
    files[plan] = json.dumps(workflow)
    write(root / draft, "local copy")
    assert publish(files, [LIFE])
    assert page_history.read(root, PERSON)["publication"]["steps"]["draft"] == "missing"
    assert publish({draft: "published copy"}, [LIFE]) is None
    receipt = page_history.read(root, PERSON)["publication"]
    assert receipt["head"] == HEAD and receipt["verdict"] == "proved"
    assert all(receipt["steps"][step["id"]] == "proved" for step in workflow["steps"])


def test_pages_wait_for_github_side_by_side_and_keep_their_order_and_the_callers_context(monkeypatch):
    """Defect class: pages wait for GitHub one after the other, change places, or read outside the caller's budget and landing class."""
    both, caller = threading.Barrier(2, timeout=20), ContextVar("caller", default="lost")

    def prove(page, *_):
        both.wait()  # Breaks when the second page starts only after the first.
        yield proof.Step(page, caller.get(), 0, "")

    monkeypatch.setattr(proof, "prove", prove)
    caller.set("landing")
    rows = list(proof.target(lambda _: None, HEAD, ["b2/second", "b1/first"]))
    assert [(row.page, row.step) for row in rows] == [("b2/second", "landing"), ("b1/first", "landing")]


def test_pages_of_one_check_share_the_search_and_the_next_check_searches_again(life, publish, capsys, monkeypatch):
    """Defect class: every page searches the whole task store again, or a later check trusts what an earlier one has read."""
    root, _, api, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    assert publish({path: (root / path).read_text() for path in (
        LIFE, SOURCES, f"plans/teacher-reads/{PERSON}.json", f"site/page-versions/{PERSON}/index.json", "plans/workflow/life.json")}, [LIFE]) is None
    reads, read = Counter(), proof.store.read_regular_bytes
    monkeypatch.setattr(proof.store, "read_regular_bytes", lambda path: reads.update([path.name]) or read(path))

    def check():
        return [(row.step, row.code) for row in proof.target(api.get, HEAD, [PERSON, PERSON]) if row.step == "source_check"]

    assert check() == [("source_check", 0)] * 4
    assert reads["source-neon.prompt"] == reads["source-sol.prompt"] == 1
    (root / "tasks/source-sol.result").write_text("changed later")
    assert check() == [("source_check", 1)] * 2


@pytest.mark.parametrize("faults", ["429", "503", "429 behind 503"])
def test_refused_first_read_of_a_proof_file_is_not_forgiven_by_a_second_one(life, publish, capsys, faults):
    """Defect class: fetching ahead hides GitHub's refusal, and a page is proved by asking again."""
    root, _, api, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    teacher, draft = f"plans/teacher-reads/{PERSON}.json", "plans/bio-drafts/person/draft.md"
    workflow = json.loads((root / "plans/workflow/life.json").read_text())
    workflow["steps"][0]["proof"] = {"path": teacher}
    workflow["steps"].append(dict(id="draft", required_for_publish=True, proof=dict(kind="file", path=draft)))
    files = {path: (root / path).read_text() for path in (LIFE, SOURCES, teacher, f"site/page-versions/{PERSON}/index.json")}
    assert publish({**files, draft: "text", "plans/workflow/life.json": json.dumps(workflow)}, [LIFE]) is None
    limited, broken = pub.github_client.GitHubRateLimited(9001), OSError("HTTP 503")
    once = {"429": {teacher: limited}, "503": {teacher: broken}, "429 behind 503": {draft: broken, teacher: limited}}[faults]

    def get(path):
        if refusal := once.pop(path.removeprefix("contents/").partition("?")[0], None):
            raise refusal
        return api.get(path)

    def check():
        return {row.step: row.code for row in proof.target(get, HEAD, [PERSON])}

    if faults == "503":
        assert check()["teacher_read"] == 2
    else:
        with pytest.raises(pub.github_client.GitHubRateLimited) as stopped:
            check()
        assert stopped.value.reset_at == 9001
    assert not once and not any(check().values())  # The next check asks again.


def restored_life(api):
    """The last deployment kept this pre-reading edition when it published the replacement."""
    story = '{"published":true}'
    newer = '{"published":true,"updated":true}'
    index = f"site/page-versions/{PERSON}/index.json"
    workflow = "plans/workflow/life.json"
    plan = json.dumps({"steps": [
        {"id": "teacher_read", "required_for_publish": True, "proof": {"path": "plans/teacher-reads/bio/{slug}.json"}},
        {"id": "draft", "required_for_publish": True, "proof": {"path": "plans/bio-drafts/{slug}/draft.md"}},
    ]})
    draft = "plans/bio-drafts/person/draft.md"

    def edition(text):
        return dict(version="0.9", date="2026-12-25", change="First edition.",
                    sha256=sha(json.dumps([PERSON, {LIFE: sha(text)}], separators=(",", ":"))))

    old, current = edition(story), edition(newer)
    manifest = f"site/page-versions/{PERSON}/{old['sha256']}/manifest.json"
    bundle = dict(schema="page-bundle.v1", page=PERSON, sha256=old["sha256"], baseline=OLD,
                  files={LIFE: sha(story), draft: sha("Draft")}, shared={workflow: sha(plan)})
    common = {workflow: plan, manifest: json.dumps(bundle), draft: "Draft",
              f"site/page-versions/blobs/{sha(story)}": story, f"site/page-versions/blobs/{sha('Draft')}": "Draft"}
    for ref, selected, former, text in [(BASE, current, old, newer), (HEAD, old, current, story)]:
        data = dict(schema="page-versions.v1", page=PERSON, selected=selected, kept=[dict(former, state="former")])
        tree_api(api, LIFE, ref)
        for path, value in {**common, index: json.dumps(data), LIFE: text}.items():
            api[f"contents/{path}?ref={ref}"] = {"content": base64.b64encode(value.encode()).decode()}
    return index, manifest, draft, workflow


def test_exact_public_rollback_needs_no_new_readings_and_supplies_no_release_receipt(site, publish):
    root, _, api = site
    index, *_ = restored_life(api)
    assert publish({}, [index, LIFE]) is None
    assert "publication" not in page_history.read(root, PERSON)


@pytest.mark.parametrize("fault", ["waiting", "changed bytes", "changed label", "missing draft", "added record",
                                   "different plan", "no trusted manifest", "no trusted blob", "no baseline", "course"])
def test_rollback_cannot_authorize_unpublished_files_or_untrusted_history(site, publish, fault):
    _, _, api = site
    index, manifest, draft, workflow = restored_life(api)
    assert publish({}, [index, LIFE]) is None
    edits = {}
    if fault == "waiting":
        data = proof.contents(api.get, BASE)(index)
        data["kept"][0]["state"] = "waiting"
        api[f"contents/{index}?ref={BASE}"]["content"] = base64.b64encode(json.dumps(data).encode()).decode()
    elif fault == "changed label":
        data = proof.contents(api.get, HEAD)(index)
        data["selected"]["version"] = "1.0"
        edits[index] = json.dumps(data)
    elif fault == "no baseline":
        bundle = dict(proof.contents(api.get, BASE)(manifest), baseline=None)
        edits[manifest] = json.dumps(bundle)
        api[f"contents/{manifest}?ref={BASE}"]["content"] = base64.b64encode(edits[manifest].encode()).decode()
    elif fault == "no trusted manifest":
        del api[f"contents/{manifest}?ref={BASE}"]
    elif fault == "no trusted blob":
        del api[f"contents/site/page-versions/blobs/{sha('Draft')}?ref={BASE}"]
    elif fault == "missing draft":
        del api[f"contents/{draft}?ref={HEAD}"]
    else:
        path = {"changed bytes": LIFE, "added record": f"plans/teacher-reads/{PERSON}.json",
                "different plan": workflow, "course": f"site/src/content/docs/{PERSON}.mdx"}[fault]
        edits[path] = (proof.contents(api.get, HEAD).raw(path) or b"{}").decode() + " "
    assert publish(edits, [index, LIFE])


@pytest.mark.parametrize("fault", ["index", "base", "story", "manifest", "plan", "steps", "unavailable"])
def test_malformed_restore_still_records_refusal_instead_of_aborting_the_batch(site, publish, fault):
    root, _, api = site
    index, manifest, _, plan = restored_life(api)

    def put(path, data, ref=HEAD):
        api[f"contents/{path}?ref={ref}"] = {"content": base64.b64encode(json.dumps(data).encode()).decode()}

    if fault == "index":
        put(index, {})
    elif fault == "base":
        put(index, {"kept": [None]}, BASE)
    elif fault == "story":
        put(LIFE, [])
    elif fault == "manifest":
        for ref in (BASE, HEAD):
            put(manifest, None, ref)
    elif fault == "plan":
        del api[f"contents/{plan}?ref={HEAD}"]
    elif fault == "steps":
        put(plan, {"steps": [None]})
        bundle = proof.contents(api.get, BASE)(manifest)
        bundle["shared"][plan] = sha(json.dumps({"steps": [None]}))
        for ref in (BASE, HEAD):
            put(manifest, bundle, ref)
    else:
        api[f"git/trees/{HEAD}"]["truncated"] = True
    assert publish({}, [index, LIFE])
    result = page_history.read(root, PERSON)["publication"]
    assert result["steps"]["version"] == ("unknown" if fault == "unavailable" else "missing")


def _move_sound(root, minute):
    receipt = json.loads((root / SOUND).read_text())
    receipt["sound_recorded_at"] = receipt["sound_check_run"]["recorded_at"] = stamp(minute)
    write(root / SOUND, receipt)
    path = root / "tasks/sound.json"
    write(path, dict(json.loads(path.read_text()), started_at=stamp(minute), finished_at=stamp(minute + 1)))


def _language_verdict(site, model, fp, minute, *, signed_by=None):
    root, record, api = site
    body = (f"{signed_by or model} in Codex, Ukrainian check\nStep: ukrainian_check\n"
            f"Page: {PAGE}\nFingerprint: {fp}\nVERDICT: APPROVED")
    api["issues/comments/4"].update(body=body, created_at=stamp(minute))
    record["step_timestamps"]["ukrainian_check"] = stamp(minute)
    write(root / RECORD, record)
    path = root / "tasks/ukrainian_check.json"
    prompt = f"Read {PAGE} {fp}"
    path.with_suffix(".prompt").write_text(prompt)
    path.with_suffix(".result").write_text(body)
    write(path, dict(json.loads(path.read_text()), model=model, started_at=stamp(minute),
                     finished_at=stamp(minute + 1), result_sha256=sha(body), prompt_sha256=sha(prompt)))


def test_sound_can_follow_text_readings_but_replacement_must_precede_final_read(site, capsys):
    """Only the current receipt dates sound. Its timestamp in the teacher record can be stale in either direction."""
    root, record, _ = site
    path = root / "plans/workflow/a1.json"
    workflow = json.loads(path.read_text())
    for step in workflow["steps"]:
        if step["id"] == "sound":
            step["redo"] = {"invalidates": ["teacher_read", "teacher_repairs", "teacher_reread", "final_read"]}
            step["needs"] = ["auto_checks"]
        if step["id"] == "teacher_read":
            step["needs"] = ["sound"]
    write(path, workflow)
    times = record["step_timestamps"]
    times.update(teacher_read=stamp(3), teacher_repairs=stamp(5), teacher_reread=stamp(7), sound=stamp(7))
    _move_sound(root, 7)
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 0, capsys.readouterr().out
    times["sound"] = stamp(1)
    write(root / RECORD, record)
    for minute in (8, 9):
        _move_sound(root, minute)
        assert proof.main(["--page", PAGE]) == 1
        assert "final_read  missing" in capsys.readouterr().out


def test_repeated_automatic_checks_can_follow_final_read_but_must_precede_publication(site, capsys):
    """#14816 permits the build to check again after a reading, even with printed-only words."""
    root, record, _ = site
    path = root / "plans/workflow/a1.json"
    workflow = json.loads(path.read_text())
    workflow["steps"][0]["needs"] = ["auto_checks"]
    workflow["steps"].extend([
        dict(id="auto_checks", needs=["edit"], required_for_publish=True, proof={"kind": "file", "path": SOUND}),
        dict(id="publish", needs=["final_read"], required_for_publish=True, proof={"kind": "file", "path": PATH}),
    ])
    write(path, workflow)
    (root / SOUND).with_name("voices.tsv").write_text("text\tspeaker\toriginal\nterm\tno recording\tno usable take\n")
    times = record["step_timestamps"]
    times.update(sound=stamp(1), auto_checks=stamp(9), edit=stamp(3), publish=stamp(10))
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 0, capsys.readouterr().out
    times["publish"] = stamp(9)
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 1
    assert "publish  missing" in capsys.readouterr().out


def test_late_language_check_must_approve_repaired_text_before_final_read(site, capsys):
    """A repair can precede Ukrainian approval only when the check is of the repaired text."""
    root, record, _ = site
    path = root / "plans/workflow/a1.json"
    workflow = json.loads(path.read_text())
    workflow["steps"][3]["needs"] = ["ukrainian_check"]
    write(path, workflow)
    record["step_timestamps"].update(teacher_read=stamp(3), teacher_repairs=stamp(5), teacher_reread=stamp(7))
    _language_verdict(site, MODEL, NEW, 6)
    assert proof.main(["--page", PAGE]) == 0, capsys.readouterr().out
    for fp, minute, step in [(OLD, 6, "ukrainian_check"), (NEW, 9, "final_read")]:
        _language_verdict(site, MODEL, fp, minute)
        assert proof.main(["--page", PAGE]) == 1
        assert f"{step}  missing" in capsys.readouterr().out


def test_ukrainian_check_can_differ_from_final_reviewer_but_must_match_run_and_exclude_writer(site, capsys):
    """The editor's family can check Ukrainian. A forged attribution or writer-family check cannot pass."""
    _, record, _ = site
    _language_verdict(site, SOL, NEW, 4)
    assert proof.main(["--page", PAGE]) == 0, capsys.readouterr().out
    for model, signature in [(MODEL, SOL), (record["writer"], None), (MODEL, "gpt-unknown")]:
        _language_verdict(site, model, NEW, 4, signed_by=signature)
        assert proof.main(["--page", PAGE]) == 1
        assert "ukrainian_check  missing" in capsys.readouterr().out


def test_linked_final_read_cannot_excuse_writer_family_review_of_record(site, capsys):
    """The recorded final reader may be independent even when the head reviewer wrote the page."""
    root, record, _ = site
    record["writer"] = MODEL
    record["reviewer"] = "claude-opus-5-6"
    for name in ("ukrainian_check", "final_read"):
        path = root / f"tasks/{name}.json"
        write(path, dict(json.loads(path.read_text()), model=record["reviewer"]))
    write(root / RECORD, record)
    assert proof.main(["--page", PAGE]) == 1
    assert "ukrainian_review  missing" in capsys.readouterr().out


def test_publication_refreshes_a_verified_source_correction_without_publishing_a_failed_check(life, publish, capsys):
    """A proof-only history edit left the old head in the release binding even after the correction was checked."""
    root, _, api, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    old = page_history.publication_result(BASE, [("teacher_read", "proved"), ("source_check", "proved")])
    page_history.add(root, PERSON, {}, publication=old)
    files = {path: (root / path).read_text() for path in (
        LIFE, SOURCES, f"plans/teacher-reads/{PERSON}.json", f"site/page-versions/{PERSON}/index.json", "plans/workflow/life.json")}
    assert publish({**files, SOURCES: "{}"}, [SOURCES]) is None
    assert page_history.read(root, PERSON)["publication"] == old
    assert publish(files, [SOURCES]) is None
    updated = page_history.read(root, PERSON)["publication"]
    assert updated["head"] == HEAD
    assert updated["verdict"] == updated["steps"]["final_read"] == updated["steps"]["source_check"] == "proved"


@pytest.mark.parametrize("changed", [SOURCES, "plans/bio-drafts/person/sources.md"])
def test_deployed_proof_correction_renews_only_its_page_when_old_commit_is_missing_locally(life, publish, capsys, changed):
    """A source-only merge was lost once deployed if the publisher lacked the receipt's old Git object."""
    root, _, api, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    plan = "plans/workflow/life.json"
    workflow = json.loads((root / plan).read_text())
    workflow["steps"].append({
        "id": "sources", "required_for_publish": True,
        "proof": {"kind": "file", "path": "plans/bio-drafts/{slug}-sources/sources.md",
                  "paths": ["plans/bio-drafts/{slug}/sources.md"]},
    })
    files = {path: (root / path).read_text() for path in (
        LIFE, SOURCES, f"plans/teacher-reads/{PERSON}.json", f"site/page-versions/{PERSON}/index.json")}
    files.update({plan: json.dumps(workflow), "plans/bio-drafts/person/sources.md": "Corrected source."})
    old = page_history.publication_result(BASE, [("teacher_read", "proved"), ("source_check", "proved")])
    for page in (PERSON, "bio/other"):
        page_history.add(root, page, {}, publication=old)
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {
        "status": "ahead", "files": [{"filename": changed, "status": "modified"}]}
    assert publish(files, [], base=HEAD) is None
    updated = page_history.read(root, PERSON)["publication"]
    assert updated["head"] == HEAD
    assert updated["verdict"] == updated["steps"]["sources"] == updated["steps"]["source_check"] == "proved"
    assert page_history.read(root, "bio/other")["publication"] == old


@pytest.mark.parametrize("fault", ["truncated comparison", "unlisted unit", "unproved sentence"])
def test_deployed_correction_cannot_prove_itself_or_block_another_page(life, publish, capsys, fault):
    """A missing older comparison or unit stopped sibling renewals. A deployed source could approve its own new sentence."""
    root, _, api, sources, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    old = page_history.publication_result(BASE, [("teacher_read", "proved"), ("source_check", "proved")])
    page_history.add(root, PERSON, {}, publication=old)
    files = {path: (root / path).read_text() for path in (
        LIFE, SOURCES, f"plans/teacher-reads/{PERSON}.json", f"site/page-versions/{PERSON}/index.json", "plans/workflow/life.json")}
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {
        "status": "ahead", "files": [{"filename": SOURCES, "status": "modified"}]}
    if fault == "unproved sentence":
        sources["sentences"]["story"] += " 99999999"
        files[SOURCES] = json.dumps(sources)
    else:
        older = page_history.publication_result("e" * 40, [("teacher_read", "proved")])
        page_history.add(root, PAGE, {}, publication=older)
        files["plans/workflow/a1.json"] = json.dumps({"steps": [
            {"id": "sources", "required_for_publish": True, "proof": {"path": "plans/a1-course/sources/unit-{unit}.md"}}]})
        api[f"compare/{older['head']}...{HEAD}?per_page=1"] = {
            "status": "ahead", "files": [{"filename": f"code/{n}", "status": "modified"}
                                         for n in range(300 if fault == "truncated comparison" else 1)]}
    assert publish(files, [], base=HEAD) is None
    if fault == "unproved sentence":
        assert page_history.read(root, PERSON)["publication"] == old
    else:
        assert page_history.read(root, PAGE)["publication"] == older
        assert page_history.read(root, PERSON)["publication"]["head"] == HEAD


def test_deployed_owner_approval_before_final_read_cannot_use_itself_as_the_previous_approval(site, publish):
    """A new approval for identical recordings could bypass the order check after deployment."""
    root, record, api = site
    plan = "plans/workflow/a1.json"
    workflow = json.loads((root / plan).read_text())
    path = f"plans/teacher-reads/owner-reads/{PAGE}.json"
    workflow["steps"].append({"id": "owner_read", "required_for_publish": True, "proof": {"kind": "owner_read", "path": path}})
    link = "https://github.com/unit/public/issues/7#issuecomment-70"
    api["issues/comments/70"] = dict(created_at=stamp(7), html_url=link, body="Approved", author_association="OWNER")
    owner = dict(page=PAGE, approved_by="owner", fingerprint=NEW, source=link, recorded_at=stamp(7),
                 sound_sha256=record["sound_sha256"])
    old = page_history.publication_result(BASE, [("teacher_read", "proved"), ("final_read", "proved")])
    page_history.add(root, PAGE, {}, publication=old)
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": [{"filename": path, "status": "added"}]}
    files = {name: (root / name).read_text() for name in (RECORD, SOUND)}
    assert publish({**files, plan: json.dumps(workflow), path: json.dumps(owner)}, [], base=HEAD) is None
    assert page_history.read(root, PAGE)["publication"] == old


READER = "site/src/trail-post/shell/StoryReader.astro"


@pytest.fixture
def finished_life(life, capsys):
    root, _, api, *_, prove = life
    assert prove(capsys)[0] == 0
    tree_api(api, LIFE)
    index = f"site/page-versions/{PERSON}/index.json"
    files = {path: (root / path).read_text() for path in (
        LIFE, SOURCES, f"plans/teacher-reads/{PERSON}.json", index, "plans/workflow/life.json")}
    edition = json.loads(files[index])
    edition["selected"]["version"] = "0.9"
    files[index] = json.dumps(edition)
    old = page_history.publication_result(BASE, [("teacher_read", "proved"), ("obsolete", "proved")])
    page_history.add(root, PERSON, {}, publication=old)
    history = root / page_history.DIR_NAME / f"{PERSON}.json"
    return root, api, files, history


@pytest.mark.parametrize("shared", [READER, "site/src/data/bio/people.json"])
def test_shared_change_renews_from_current_proof_even_after_deployment(finished_life, publish, shared):
    """The last deployment can already include the shared edit. Neither its diff nor old steps prove this page."""
    root, api, files, _ = finished_life
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": [{"filename": shared, "status": "modified"}]}
    assert publish(files, [], base=HEAD) is None
    receipt = page_history.read(root, PERSON)["publication"]
    assert receipt["head"] == HEAD
    assert "obsolete" not in receipt["steps"]
    assert receipt["verdict"] == receipt["steps"]["final_read"] == receipt["steps"]["source_check"] == "proved"


@pytest.mark.parametrize(("fault", "step"), [("lost run", "teacher_read"), ("unreadable", "version")])
def test_shared_change_cannot_reuse_old_success_or_block_publication(finished_life, publish, capsys, fault, step):
    root, _, files, history = finished_life
    before = history.read_bytes()
    if fault == "lost run":
        (root / "tasks/first.result").write_text("different answer")
    else:
        files[f"site/page-versions/{PERSON}/index.json"] = "{"
    assert publish(files, [READER]) is None
    assert history.read_bytes() == before
    line, = capsys.readouterr().err.splitlines()
    assert PERSON in line and step in line and line.split(step)[-1].strip()


def test_main_moving_during_renewal_discards_the_proof(finished_life, publish, monkeypatch):
    _, api, files, history = finished_life
    before = history.read_bytes()
    judged = proof.judged

    def move(get, head, pages, **kwargs):
        yield from judged(get, head, pages, **kwargs)
        if PERSON in pages:
            api["commits/main"] = {"sha": "e" * 40}

    monkeypatch.setattr(proof, "judged", move)
    assert "main moved" in (publish(files, [READER]) or "")
    assert history.read_bytes() == before


def test_late_renewal_must_wait_for_another_publication(finished_life, publish, monkeypatch, capsys):
    _, _, files, history = finished_life
    before = history.read_bytes()
    clock = [0]
    judged = proof.judged

    def late(get, head, pages, **kwargs):
        yield from judged(get, head, pages, **kwargs)
        if PERSON in pages:
            clock[0] += 1000

    monkeypatch.setattr(proof, "monotonic", lambda: clock[0])
    monkeypatch.setattr(proof, "judged", late)
    assert publish(files, [READER]) is None
    assert history.read_bytes() == before
    line, = capsys.readouterr().err.splitlines()
    assert "next publication" in line
    monkeypatch.setattr(proof, "judged", judged)
    assert publish({}, [READER]) is None
    assert json.loads(history.read_bytes())["publication"]["head"] == HEAD


def test_renewal_preview_and_publisher_select_only_unchanged_finished_stories(site, publish, monkeypatch):
    """Diagnosing stale receipts must neither write nor schedule proofs for ineligible pages."""
    root, _, api = site
    plan = json.dumps({"steps": [
        {"id": "teacher_read", "required_for_publish": True, "proof": {}},
        {"id": "publish", "required_for_publish": True, "proof": {"path": "site/src/data/history/lessons/{slug}/lesson.json"}},
    ]})
    files = {"plans/workflow/history.json": plan, "plans/workflow/life.json": plan}
    old = page_history.publication_result(BASE, [("teacher_read", "proved")])
    for page in ("hist/event", "hist/finished", "hist/draft", "hist/hidden", "hist/baseline", "hist/changed", "bio/person"):
        kind, slug = page.split("/")
        page_history.add(root, page, {}, publication=old)
        files[proof.SWITCH[kind].format(slug)] = json.dumps({"published": slug != "hidden"})
        version = {"finished": "1.0", "draft": "draft of 1.1"}.get(slug, "0.9")
        files[f"site/page-versions/{page}/index.json"] = json.dumps({"selected": {"version": version}})
        if slug != "baseline":
            files[f"plans/teacher-reads/{page}.json"] = json.dumps({"page": page})
    api["commits/main"] = {"sha": HEAD}
    api["deployments?environment=github-pages&per_page=100"][0]["sha"] = HEAD
    api[f"compare/{HEAD}...{HEAD}?per_page=1"] = {"status": "identical", "files": []}
    api[f"compare/{BASE}...{HEAD}?per_page=1"] = {"status": "ahead", "files": [
        {"filename": path, "status": "modified"} for path in ("site/src/data/history/eras.json", proof.SWITCH["hist"].format("changed"))]}
    for path, text in files.items():
        api[f"contents/{path}?ref={HEAD}"] = {"content": base64.b64encode(text.encode()).decode()}
    checked = []

    def judge(get, head, pages, **kwargs):
        checked.extend(pages)
        return [[proof.Step(page, "teacher_read", 1, "missing run")] for page in pages]

    monkeypatch.setattr(proof, "judged", judge)
    monkeypatch.setattr(page_history, "add", lambda *_args, **_kwargs: pytest.fail("unexpected write"))
    assert proof.renewal_pages() == ["hist/event"]
    assert checked == []
    assert publish({}, [], base=HEAD) is None
    assert checked == ["hist/event"]


# --- Edition 2.0 blind comparison & separation proofs (#3170) -------------------------------------------------------

_V2_OLD_TEXT = "Стара версія сторінки містить короткий переказ без деталей.\nУ ній бракує прикладів для читача.\n"
_V2_NEW_TEXT = (
    "Мама вже тут, а тато на роботі сьогодні.\n"
    "Олена читає нову українську книгу щодня.\n"
    "Ми повторюємо голосні звуки разом у класі.\n"
    "Студенти вітаються українською мовою щоранку.\n"
)
_V2_OTHER_TEXT = (
    "Карпати високі й вкриті густим смерековим лісом.\n"
    "Річка Прут тече швидкою гірською долиною.\n"
    "Полонина влітку повна пастухів та овець.\n"
    "Восени в горах рано випадає перший сніг.\n"
)


def _set_edition(root, page, path, version, *, kept=None):
    digest = sha(json.dumps([page, {path: hashlib.sha256((root / path).read_bytes()).hexdigest()}], separators=(",", ":")))
    write(root / f"site/page-versions/{page}/index.json", {
        "schema": "page-versions.v1",
        "page": page,
        "kept": kept if kept is not None else [
            {"version": "1.0", "date": "2026-12-24", "sha256": OLD, "change": "First edition.", "state": "former"},
        ],
        "selected": {"date": "2026-12-25", "version": version, "sha256": digest, "change": "Edition two release."},
    })


def _setup_v2_comparison(root, page, *, writer_model, prompt_text=None, response_text=_V2_NEW_TEXT,
                         old_text=_V2_OLD_TEXT, judges=(("judge-a", "gpt-6.3-astra", "new"), ("judge-b", "gemini-4-neon-high", "new")),
                         writer_name="writer-v2"):
    from tests.ops.test_page_comparison import format_blind_order, make_judge_run, make_writer_dir

    uk_prompt = "Напиши повну українську сторінку за планом із живими прикладами та вправами.\n"
    writer = make_writer_dir(root / "writers", writer_name, model=writer_model,
                             prompt=uk_prompt if prompt_text is None else prompt_text, response=response_text)
    tasks = root / "tasks"
    order = format_blind_order(old_text, response_text)
    new_sha, old_sha = sha(response_text), sha(old_text)
    judge_ids = []
    for idx, (tid, model, pick) in enumerate(judges):
        chosen = new_sha if pick == "new" else old_sha
        make_judge_run(tasks, tid, model, page=page, prompt=order, result=f"Висновок.\nWINNER: {chosen}\n", minute=20 + idx)
        judge_ids.append(tid)
    from lu_machinery.ops import page_comparison as cmp_mod

    return cmp_mod.record_comparison(page, writer, judge_ids, state=root), writer


@pytest.fixture
def v2_lesson(site):
    """AC-02 lesson fixture at edition 2.0: writer Claude, teacher Gemini, Ukrainian check GPT, two non-Claude judges."""
    root, record, api = site
    # Put winner sentences into the first-attack reading prompt (before_fingerprint = OLD).
    first_prompt = f"Check {PAGE} {OLD}\n\n{_V2_NEW_TEXT}"
    (root / "tasks/first.prompt").write_text(first_prompt)
    first_json = root / "tasks/first.json"
    write(first_json, dict(json.loads(first_json.read_text()), prompt_sha256=sha(first_prompt)))
    record["step_timestamps"]["teacher_repairs"] = stamp(5)
    # Ukrainian check from GPT (different from teacher Gemini and writer Claude) on OLD before repair.
    _language_verdict(site, SOL, OLD, 4)
    _set_edition(root, PAGE, PATH, "2.0")
    _setup_v2_comparison(root, PAGE, writer_model=record["writer"])
    return root, record, api


@pytest.fixture
def v2_life(life):
    """AC-02 life fixture at edition 2.0: writer Claude, source checks Gemini + GPT (including repair), two non-Claude judges."""
    root, record, api, sources, compare, check, prove_life = life
    first_prompt = f"Check {PERSON} {OLD}\n\n{_V2_NEW_TEXT}"
    (root / "tasks/first.prompt").write_text(first_prompt)
    first_json = root / "tasks/first.json"
    write(first_json, dict(json.loads(first_json.read_text()), prompt_sha256=sha(first_prompt)))
    _set_edition(root, PERSON, LIFE, "2.0")
    _setup_v2_comparison(root, PERSON, writer_model=record["writer"])
    return root, record, api, sources, compare, check, prove_life


@pytest.mark.parametrize("version_label", ["2.0", "draft of 2.0"])
def test_edition_two_lesson_passes_with_verified_comparison(v2_lesson, capsys, version_label):
    """AC-02: a lesson at edition 2.0 (and draft of 2.0) passes when every fact holds."""
    root, _, _ = v2_lesson
    _set_edition(root, PAGE, PATH, version_label)
    assert proof.main(["--page", PAGE]) == 0
    out = capsys.readouterr().out
    assert f"{PAGE}  comparison  proved" in out and f"{PAGE}  version  proved  {version_label}" in out


@pytest.mark.parametrize("version_label", ["2.0", "draft of 2.0"])
def test_edition_two_life_passes_with_verified_comparison(v2_life, capsys, version_label):
    """AC-02: a life at edition 2.0 (and draft of 2.0) passes when every fact holds."""
    lroot, *_, prove_life = v2_life
    _set_edition(lroot, PERSON, LIFE, version_label)
    code, lout = prove_life(capsys)
    assert code == 0, lout
    assert f"{PERSON}  comparison  proved" in lout and f"{PERSON}  version  proved  {version_label}" in lout


def test_brand_new_edition_two_page_needs_ukrainian_prompt_without_judges(site, capsys):
    """A page that never existed before has no old text to beat: Ukrainian prompt and all steps suffice."""
    root, record, _ = site
    record["step_timestamps"]["teacher_repairs"] = stamp(5)
    _language_verdict(site, SOL, OLD, 4)
    _set_edition(root, PAGE, PATH, "2.0", kept=[])
    assert proof.main(["--page", PAGE]) == 1
    assert "comparison  missing  no recorded comparison" in capsys.readouterr().out
    _setup_v2_comparison(root, PAGE, writer_model=record["writer"], judges=())
    assert proof.main(["--page", PAGE]) == 0
    assert f"{PAGE}  comparison  proved  ukrainian prompt" in capsys.readouterr().out
    # If the page already existed at the deployed base, clearing kept cannot skip comparison.
    site[2][f"contents/{PATH}?ref={BASE}"] = {"content": base64.b64encode(b"old lesson").decode()}
    assert proof.main(["--page", PAGE]) == 1
    assert "comparison  missing  no valid judge runs" in capsys.readouterr().out


@pytest.mark.parametrize(("fault", "expected_step", "expected_reason"), [
    ("english_order", "comparison", "writer order is English"),
    ("order_not_found", "comparison", "writer order not found"),
    ("another_writer", "comparison", "writer model differs from page record"),
    ("lost_comparison", "comparison", "not every judge chose the new text"),
    ("split_judges", "comparison", "not every judge chose the new text"),
    ("judge_same_company", "comparison", "judge is from the writer's company"),
    ("invented_judge", "comparison", "judge run not found"),
    ("unfinished_judge", "comparison", "judge run did not finish"),
    ("result_changed_after", "comparison", "judge result hash differs"),
    ("uk_check_same_company", "ukrainian_check", "same company as teacher reading"),
    ("no_reading_before_repair", "ukrainian_check", "no reading of unrepaired text before repair"),
    ("winner_not_on_page", "comparison", "winner text does not match the page"),
])
def test_edition_two_refuses_each_missing_or_broken_fact(v2_lesson, capsys, fault, expected_step, expected_reason):
    """AC-01: each refusal stops edition 2.0 publication and names the missing fact."""
    root, record, api = v2_lesson
    history_path = root / f"page-history/{PAGE}.json"

    def replace_comparison(**kwargs):
        data = json.loads(history_path.read_text())
        data["comparisons"] = []
        write(history_path, data)
        _setup_v2_comparison(root, PAGE, **kwargs)

    match fault:
        case "english_order":
            replace_comparison(writer_model=record["writer"], prompt_text="Write lesson five in English with examples.\n")
        case "order_not_found":
            data = json.loads(history_path.read_text())
            del data["comparisons"][0]["prompt_sha256"]
            write(history_path, data)
        case "another_writer":
            replace_comparison(writer_model="gpt-6.3-astra", judges=(("judge-x", "gemini-4-neon-high", "new"),))
        case "lost_comparison":
            replace_comparison(writer_model=record["writer"], judges=(("judge-a", "gpt-6.3-astra", "old"), ("judge-b", "gemini-4-neon-high", "old")))
        case "split_judges":
            replace_comparison(writer_model=record["writer"], judges=(("judge-a", "gpt-6.3-astra", "new"), ("judge-b", "gemini-4-neon-high", "old")))
        case "judge_same_company":
            replace_comparison(writer_model=record["writer"], judges=(("judge-a", "claude-opus-5-6", "new"), ("judge-b", "gemini-4-neon-high", "new")))
        case "invented_judge":
            (root / "tasks/judge-a.json").unlink()
        case "unfinished_judge":
            jpath = root / "tasks/judge-a.json"
            write(jpath, dict(json.loads(jpath.read_text()), status="timeout"))
        case "result_changed_after":
            (root / "tasks/judge-a.result").write_text(f"Altered later.\nWINNER: {sha(_V2_NEW_TEXT)}\n")
        case "uk_check_same_company":
            _language_verdict((root, record, api), MODEL, OLD, 4)
        case "no_reading_before_repair":
            record["step_timestamps"]["teacher_repairs"] = stamp(5)
            _language_verdict((root, record, api), SOL, NEW, 6)
        case "winner_not_on_page":
            replace_comparison(writer_model=record["writer"], response_text=_V2_OTHER_TEXT)

    assert proof.main(["--page", PAGE]) == 1
    out = capsys.readouterr().out
    assert f"{PAGE}  {expected_step}  missing" in out and expected_reason in out


def test_edition_two_ukrainian_check_after_repair_passes_with_earlier_pre_repair_reading(v2_lesson, capsys):
    """If Ukrainian check approves the repaired text, an earlier finished reading of the unrepaired text by the same company suffices."""
    root, record, api = v2_lesson
    record["step_timestamps"]["teacher_repairs"] = stamp(5)
    _language_verdict((root, record, api), SOL, NEW, 6)
    assert proof.main(["--page", PAGE]) == 1
    assert "no reading of unrepaired text before repair" in capsys.readouterr().out

    # Add an earlier finished reading of OLD by the same company (openai) before repair at stamp(5).
    pre_prompt, pre_reply = f"Check Ukrainian of {PAGE} {OLD}", "Found one wording fault."
    write(root / "tasks/uk-pre.json", dict(
        task_id="uk-pre", run_nonce="nonce-uk-pre", status="done", repo="public", page=PAGE,
        model=SOL, started_at=stamp(3), finished_at=stamp(4), prompt_sha256=sha(pre_prompt), result_sha256=sha(pre_reply),
    ))
    (root / "tasks/uk-pre.prompt").write_text(pre_prompt)
    (root / "tasks/uk-pre.result").write_text(pre_reply)
    assert proof.main(["--page", PAGE]) == 0


def test_edition_two_source_check_refuses_changed_sentences_compared_only_by_writer_company(v2_life, capsys):
    """AC-01: in source_check at edition 2.0+, sentences compared again after repair from the writer's company do not count."""
    *_, sources, compare, _, prove_life = v2_life
    assert prove_life(capsys)[0] == 0
    # Reassign the repair comparison (00000003) to the writer's company (claude-opus-5-6, anthropic).
    compare("source-repair", "claude-opus-5-6", ["00000003"])
    sources["checks"][2]["checker"] = "claude-opus-5-6"
    code, out = prove_life(capsys)
    assert code == 1 and f"{PERSON}  source_check  missing  1 of 2 sentences have no finished comparison: 00000003" in out


@pytest.mark.parametrize("bad_writer", ["unknown-writer-99", None])
def test_edition_two_source_check_refuses_unknown_writer_company_alone(v2_life, capsys, bad_writer):
    """At edition 2.0+, an unknown or missing writer company fails source_check on its own."""
    root, record, _, sources, _, _, prove_life = v2_life
    runs = proof.Runs(root, PERSON)
    claim = record.get("step_timestamps", {}).get("source_check")
    # Passes with a known writer or below edition 2.0.
    assert all(r.code == 0 for r in proof.source_check(PERSON, sources, claim, runs, 2, None, edition_two=True, writer=record["writer"]))
    assert all(r.code == 0 for r in proof.source_check(PERSON, sources, claim, runs, 2, None, edition_two=False, writer=bad_writer))
    # Fails closed on its own at edition 2.0+ when writer company is unknown.
    rows = proof.source_check(PERSON, sources, claim, runs, 2, None, edition_two=True, writer=bad_writer)
    assert len(rows) == 1 and rows[0].step == "source_check" and rows[0].code == 1
    assert "unknown writer company" in rows[0].reason
    # Also fails source_check inside prove() when no earlier verdict step stops it first.
    record["writer"] = bad_writer
    record["verdicts"] = {}
    record["step_timestamps"].pop("final_read", None)
    code, out = prove_life(capsys)
    assert code != 0 and f"{PERSON}  source_check  missing  unknown writer company" in out


def test_edition_two_picks_second_comparison_matching_page_and_checks_clean_today_text(v2_lesson, capsys):
    """AC-04: when two comparisons stand in history, the publisher picks the one whose winner text stands on the page."""
    root, record, api = v2_lesson
    # Clean reading (no before_fingerprint): Same text reads today's lesson.ts.
    del record["before_fingerprint"]
    record["step_timestamps"].pop("teacher_repairs", None)
    reply = record["response"].splitlines()[-1]
    record.update(task="last", response=reply, response_sha256=sha(reply), must=[], must_count=0)
    _language_verdict((root, record, api), SOL, NEW, 4)
    write(root / RECORD, record)
    (root / PATH).write_text(f"export const lesson = `{_V2_OTHER_TEXT}`;\n")
    _set_edition(root, PAGE, PATH, "2.0")
    # First comparison won for _V2_NEW_TEXT (not on today's page) -> refused.
    assert proof.main(["--page", PAGE]) == 1
    assert "winner text does not match the page" in capsys.readouterr().out
    # Record a second comparison whose winner IS _V2_OTHER_TEXT (on today's page); first row stays in history.
    _setup_v2_comparison(root, PAGE, writer_model=record["writer"], response_text=_V2_OTHER_TEXT,
                         judges=(("judge-2a", "gpt-6.3-astra", "new"), ("judge-2b", "gemini-4-neon-high", "new")),
                         writer_name="writer-v2-second")
    assert len(page_history.read(root, PAGE)["comparisons"]) == 2
    assert proof.main(["--page", PAGE]) == 0
    assert f"{PAGE}  comparison  proved  2 judges, writer-v2-second" in capsys.readouterr().out


@pytest.mark.parametrize("lost", ["judge_result_missing", "judge_prompt_missing", "history_damaged"])
def test_edition_two_unreadable_evidence_is_unknown_never_pass(v2_lesson, capsys, lost):
    """AC-06: unreadable comparison evidence returns unknown (exit 2) and stops publication."""
    root, _, _ = v2_lesson
    if lost == "judge_result_missing":
        (root / "tasks/judge-a.result").unlink()
    elif lost == "judge_prompt_missing":
        (root / "tasks/judge-a.prompt").unlink()
    else:
        (root / f"page-history/{PAGE}.json").write_text("{damaged")
    assert proof.main(["--page", PAGE]) == 2
    out = capsys.readouterr().out
    assert "unknown" in out and "proved  2 judges" not in out


def test_below_edition_two_reads_no_comparison_files_or_extra_page_inputs(site, monkeypatch):
    """AC-03: proving a page below 2.0 does not touch comparison verification or read extra files."""
    root, _, api = site
    from lu_machinery.ops import page_comparison as cmp_mod

    monkeypatch.setattr(cmp_mod, "verify_page_comparison", lambda *a, **kw: pytest.fail("must not run below 2.0"))
    seen = []

    def local(rel):
        seen.append(rel)
        try:
            return proof.store.read_regular_bytes(root / rel)
        except FileNotFoundError:
            return None

    rows = list(proof.prove(PAGE, proof.Reader(local), api.get))
    assert all(row.code == 0 for row in rows)
    assert all(row.step != "comparison" for row in rows)
    assert PATH not in seen  # Below 2.0 never reads lesson.ts via Reader for sentence matching.

