"""Publication must use the finished runs, including replies outside the dashboard window."""

import base64
import hashlib
import json
import subprocess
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
        api[f"issues/comments/{n}"] = dict(created_at=stamp(n), html_url=url, body=body)
        add(step, n, fp, body)
    add("independent", 9, NEW, "VERDICT: APPROVE")
    task = tasks / "independent.json"
    write(task, dict(json.loads(task.read_text()), page=None, worktree_base_sha=HEAD, pr=42, review_profile="ukrainian"))
    api["pulls/42"] = {"number": 42, "head": {"sha": HEAD}, "merge_commit_sha": BASE}
    api[f"commits/{BASE}/pulls"] = [api["pulls/42"]]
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
    return tmp_path, record, api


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
    workflow.write_text("on:\n  workflow_dispatch:\n")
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

    def get(endpoint):
        result = api.get(endpoint)
        if case == "moved" and endpoint == "commits/main":
            api[endpoint] = {"sha": BASE}
        return result

    def send(args, **kwargs):
        sent.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(proof, "github", lambda *_: get)
    fields = dict(repo="unit/public", workflow="deploy-pages.yml", ref="main", runner=send)
    if case in {"missing", "unknown", "moved"}:
        with pytest.raises(gate.PublishBlocked, match=f"{PAGE}  final_read" if case == "missing" else "unknown"):
            pub.publish("workflow-run", **fields)
        assert not sent
    else:
        pub.publish("workflow-run", **fields)
        assert len(sent) == 1 and sent[0][:4] == ["gh", "workflow", "run", "deploy-pages.yml"]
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


LIFE = "site/src/data/bio/entries/person/entry.json"
LESSON = "site/src/data/history/lessons/event/lesson.json"


@pytest.fixture
def publish(site):
    """Set the switches at main, then ask for a publication of the changed files."""
    api = site[2]
    api["deployments?environment=github-pages&per_page=100"] = [{"id": 1, "sha": BASE}]
    api["deployments/1/statuses?per_page=100"] = [{"state": "success"}]

    def run(texts, changed, base=BASE, head=HEAD):
        api["deployments?environment=github-pages&per_page=100"][0]["sha"] = base
        api["commits/main"] = {"sha": head}
        api[f"compare/{base}...{head}?per_page=1"] = {
            "status": "ahead", "files": [{"filename": path, "status": "modified"} for path in changed]}
        for path, text in texts.items():
            api[f"contents/{path}?ref={head}"] = {"content": base64.b64encode(text.encode()).decode()}
        return proof.publication(None, None, None)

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
    git("commit", "-qm", "base", "--allow-empty")
    base = git("rev-parse", "HEAD")
    write(tmp_path / PATH, {})
    git("add", PATH)
    git("commit", "-qm", "page")
    head = git("rev-parse", "HEAD")
    (tmp_path / PATH).unlink()
    files = [{"filename": f"code/{n}", "status": "modified"} for n in range(300)]
    assert proof.comparison(lambda _: {"status": "ahead", "files": files}, base, head) == [PAGE]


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
