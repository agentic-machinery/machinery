"""One follow-up through ordinary admission. A session selector is never a host path."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import time
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import ownership, placement, store, task_inputs
from lu_machinery.dispatcher import session_retention as kept

MAX_CONTEXT = 400_000  # not-a-parameter: hard limit for manual continuation (#3975)
GONE = "continue_session_gone"
ACCOUNT = "continue_account_unavailable"
UNKNOWN = "continue_context_unknown"
LARGE = "continue_context_above_400000"
REFUSALS = (GONE, ACCOUNT, UNKNOWN, LARGE)


def account_home(agent: str, account: str) -> Path:
    """Use the host's binding for this label. Never search another login's home."""
    from lu_machinery.agent_runtime import agy_accounts, attempt_boundary, codex_accounts

    if agent == "agy":
        home = agy_accounts.agy_login_home(account) / ".gemini" / "antigravity-cli"
        login = (home / agy_accounts.LOGIN_PARTS[-1]).lstat()
        if not stat.S_ISREG(login.st_mode) or not login.st_size or login.st_uid != os.geteuid():
            raise ValueError(ACCOUNT)
        return home
    if agent == "codex":
        home = codex_accounts.codex_account_home(account)
        if os.environ.get("CODEX_HOME") and Path(os.environ["CODEX_HOME"]) != home:
            raise ValueError(ACCOUNT)
        if account in codex_accounts.CODEX_SUBSCRIPTION_ACCOUNTS:
            codex_accounts.require_usable_codex_login(account)
        elif not (home / "auth.json").is_file():
            raise ValueError(ACCOUNT)
        return home
    binding = attempt_boundary.verify_claude_account(account)
    if binding:
        return binding.config_dir
    home = Path.home() / ".claude"
    if not attempt_boundary._claude_access_token(home / ".credentials.json"):
        raise ValueError(ACCOUNT)
    return home


def selector(raw: str) -> dict:
    item = json_depth.loads(raw, max_depth=2)  # not-a-parameter: flat selector with string values only
    if (not isinstance(item, dict) or set(item) != {"task_id", "run_nonce", "provider", "account", "id", "kind", "location"}
            or not all(isinstance(v, str) and v for v in item.values())
            or item["provider"] not in kept.SUPPORTED_PROVIDERS or item["kind"] not in ("native", "kept")
            or not kept._UUID_RE.fullmatch(item["id"]) or not re.fullmatch("[a-z-]+", item["account"])
            or not re.fullmatch("[0-9a-f]{64}", item["location"])):
        raise ValueError(GONE)
    kept.entry_name(item["task_id"], item["run_nonce"])
    return item


def check_binding(raw: str, agent: str, mode: str, account: str | None) -> str:
    item = selector(raw)
    if (item["provider"] != agent or item["account"] != account
            or item["kind"] != ("kept" if mode == "read-only" else "native")):
        raise ValueError("continue_identity_mismatch")
    return str(item["id"])


def _location(path: Path, dev: int | None = None, ino: int | None = None) -> str:
    return store.digest(json.dumps([str(path), dev, ino]).encode())


def _home(item: dict) -> Path:
    try:
        return account_home(item["provider"], item["account"])
    except (OSError, ValueError):
        raise ValueError(ACCOUNT) from None


def _files(item: dict, base: Path | None) -> tuple[Path, list[Path]]:
    agent, sid = item["provider"], item["id"]
    private = item["kind"] == "kept"
    if private:
        root = kept.kept_sessions_root(base) / kept.entry_name(item["task_id"], item["run_nonce"])
        directory = root.lstat()
        if (root.parent.is_symlink() or not stat.S_ISDIR(directory.st_mode)
                or _location(root, directory.st_dev, directory.st_ino) != item["location"]):
            raise ValueError(GONE)
        meta = kept._read_meta(root) or {}
        if (any(meta.get(k) != item[k] for k in ("task_id", "run_nonce", "provider", "id", "account"))
                or meta.get("server") != ("peer" if base is not None else "main")
                or (kept._parse_iso_ts(meta.get("expires_at")) or 0) <= time.time()):
            raise ValueError(GONE)
    else:
        root = _home(item)
    if agent == "agy":
        paths = [root / "conversations" / f"{sid}.{suffix}" for suffix in ("db", "pb", "db-wal", "db-shm")]
        paths = [p for p in paths if p.exists()]
        if not any(p.suffix in (".db", ".pb") and p.lstat().st_size for p in paths):
            raise ValueError(GONE)
    elif agent == "codex":
        rollout = kept._find_codex_rollout(root, sid)
        if not rollout or not kept._CODEX_ROLLOUT_RE.fullmatch(rollout.name):
            raise ValueError(GONE)
        paths = [rollout]
    else:
        paths = [p for p in (root / "projects").glob(f"*/{sid}.jsonl") if private or _location(p) == item["location"]]
    if (not paths or (agent != "agy" and len(paths) != 1)
            or (not private and _location(root if agent == "agy" else paths[0]) != item["location"])):
        raise ValueError(GONE)
    for path in paths:
        fd, info, _ = kept._open_dir_chain(path.parent, trusted_root=root, uid=os.geteuid())
        try:
            file = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(file.st_mode) or file.st_uid != os.geteuid() or file.st_nlink != 1
                    or file.st_dev != info.st_dev or file.st_size > kept.MAX_SESSION_BYTES):
                raise ValueError(GONE)
        finally:
            os.close(fd)
    if agent != "agy":
        from lu_machinery.api.telemetry.transcript_tokens import read_context_occupancy

        _limit(read_context_occupancy(paths[0], agent, session_id=sid, trusted_root=root,
                                      max_age_s=kept.RETENTION_SECONDS).tokens)
    return root, paths


def _limit(tokens: int | None) -> None:
    if type(tokens) is not int or tokens <= 0:
        raise ValueError(UNKNOWN)
    if tokens > MAX_CONTEXT:
        raise ValueError(LARGE)


def probe(raw: str, base: Path | None) -> dict:
    """Only a bounded reason or success crosses the wire. Gemini usage is in main's imported stdout."""
    try:
        item = selector(raw)
        if item["kind"] == "kept":
            _home(item)
        _files(item, base)
    except (ValueError, OSError, kept._ExportAborted, OverflowError) as exc:
        return {"reason": str(exc) if str(exc) in REFUSALS else GONE}
    return {"reason": None}


def reported(agent: str, stdout: str, sid: str) -> bool:
    """A seeded file alone cannot prove that the CLI resumed that session."""
    from lu_machinery.common.jsonl import jsonl_lines
    from lu_machinery.dispatcher.session_steps import observed_session

    matched = False
    for line in jsonl_lines(stdout):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
        except (ValueError, RecursionError):
            return False
        if isinstance(event, dict) and (observed := observed_session(agent, event)):
            if observed != sid:
                return False
            matched = True
    return matched


def _agy_limit(record: dict, sid: str) -> None:
    from lu_machinery.api.telemetry.transcript_tokens import _agy_sample
    from lu_machinery.dispatcher.session_steps import events, observed_session

    tokens = None
    matched = False
    for event in events(record, strict=True):
        if observed := observed_session("agy", event):
            if observed != sid:
                raise ValueError(GONE)
            matched = True
        if sample := _agy_sample(event, sid):
            tokens = sample.tokens
    _limit(tokens if matched else None)


def request(parser: argparse.ArgumentParser, args: argparse.Namespace) -> argparse.Namespace:
    """Rebuild only the source restrictions. The caller, budget gates and PR head are current."""
    caller = task_inputs.authorize_caller(os.environ)
    old = store.read(args.source, getattr(args, "source_run", None))
    if not old or old.get("task_id") != args.source or old.get("schema_version") != 2:
        raise ValueError(GONE)
    task_inputs.check_source_authorization(caller, old)
    if not isinstance(old.get("status"), str) or old["status"] not in store.TERMINAL:
        raise ValueError("continue_task_still_running")
    opts = old.get("options")
    if (not isinstance(opts, dict) or any(old.get(k) or opts.get(k) for k in
            ("review_attempt", "orchestrator", "advisory_binding", "advisory_task", "trial_role"))):
        raise ValueError("continue_sealed_task")
    sess = kept.validate_session_record(old.get("session")) or {}
    agent, mode, server = old.get("agent"), old.get("mode"), old.get("server")
    if (sess.get("status") != "available" or not sess.get("place") or not server or sess.get("server") != server
            or not isinstance(agent, str) or agent not in kept.SUPPORTED_PROVIDERS
            or mode not in ("read-only", "workspace-write")
            or (kept._parse_iso_ts(sess.get("expires_at")) or 0) <= time.time()):
        raise ValueError(GONE)
    account = old.get(f"{agent}_account", "a" if agent == "agy" else None)
    if (not isinstance(account, str) or not account or not isinstance(old.get("model"), str)
            or not isinstance(old.get("placement", {}), dict) or not isinstance(old.get("account_choice", {}), dict)
            or old.get("placement", {}).get("server", server) != server
            or old.get("account_choice", {}).get("chosen", account) != account):
        raise ValueError("continue_identity_mismatch")
    nonce = task_inputs.validate_run_nonce(old.get("run_nonce", ""))
    location = _location(Path(sess["place"]), sess.get("dev"), sess.get("ino"))
    raw = json.dumps(dict(task_id=args.source, run_nonce=nonce, location=location,
                          **{k: sess.get(k) for k in ("provider", "id", "kind", "account")}))
    sid = check_binding(raw, agent, mode, account)
    if agent == "agy":
        _agy_limit(old, sid)
    if server == placement.MAIN:
        reason = probe(raw, None)["reason"]
    else:
        try:
            reason = placement.PlacementConfiguration.load().hands(server).probe_session(raw)
        except (placement.HandsUnreachable, placement.HandsRefused, placement.HandsReplyLost):
            raise ValueError("continue_server_unavailable") from None
    if reason:
        raise ValueError(reason)
    start = parser.parse_args(["dispatch", "--agent", agent, "--model", old["model"], "--no-queue",
                               "--worktree", "--server", server, f"--{agent}-account", account,
                               "--account-reason", "continued session"])
    start.task_id = f"resume-{nonce}"
    start.continuation = raw
    start.prompt_file, start.prompt = args.message, args.message_text
    for name in ("repo", "mode", "effort", "provider", "hard_timeout", "silence_timeout", "initial_response_timeout",
                 "pr", "review_profile", "review_author_model", "review_mode", "language_lane", "require_review_verdict",
                 "research_role", "research_task_family", "research_track", "page"):
        if old.get(name) is not None:
            setattr(start, name, old[name])
    for name in ("max_budget_usd", "rules", "advisor"):
        if opts.get(name):
            setattr(start, name, opts[name])
    start.data_class = old.get("data_class") or opts.get("data_class")
    start.base = old.get("worktree_base_ref") or start.base
    start.branch = old.get("review_branch" if mode == "read-only" else "publish_branch")
    if not start.branch:
        start.pinned_head = old.get("worktree_start_sha")
    start.risk = old.get("review_risk")
    start.subject_seat = old.get("review_subject_seats", [])
    start.subject_family = old.get("review_subject_families", [])
    if old.get("review_required_capabilities"):
        start.required_capability = list(old["review_required_capabilities"])
    if not isinstance(old.get("owned_paths"), list) or not old.get("repo"):
        raise ValueError("continue_scope_unknown")
    start.owned_path = ownership.effective_scope(old)
    start.research_owned_path = old.get("research_owned_paths", [])
    if old.get("pr_scope"):
        start.pr_scope = old["pr_scope"]
    if not start.require_review_verdict:
        start.output_schema = old.get("output_schema_path")
    if opts.get("task_card"):
        start.task_card = opts["task_card"]
    return start


def prepare(raw: str, tree: Path, destination: Path | None, base: Path | None = None) -> None:
    """Revalidate at launch and copy only the selected session into the new private home or Claude project."""
    from contextlib import ExitStack

    from lu_machinery.api.telemetry.transcript_tokens import _claude_project_dir_name

    item = selector(raw)
    if (item["kind"] == "kept") != (destination is not None):
        raise ValueError(GONE)
    try:
        root, files = _files(item, base)
        if destination is None and item["provider"] != kept._CLAUDE_FORMAT:
            return
        uid, budget = os.geteuid(), kept._Budget.default()
        for path in files:
            parts = path.relative_to(root).parts[:-1]
            if item["provider"] == kept._CLAUDE_FORMAT:
                parts = ("projects", _claude_project_dir_name(tree))
            with ExitStack() as stack:
                src, info, _ = kept._open_dir_chain(path.parent, trusted_root=root, uid=uid)
                stack.callback(os.close, src)
                dst, _, _ = kept._open_dir_strict(str(destination or root), uid=uid)
                stack.callback(os.close, dst)
                for part in parts:
                    dst = kept._mkdir_and_open(dst, part)
                    stack.callback(os.close, dst)
                if not kept._copy_file_strict(src, path.name, dst, path.name, expected_dev=info.st_dev, uid=uid, budget=budget):
                    raise ValueError(GONE)
    except (OSError, kept._ExportAborted):
        raise ValueError(GONE) from None
