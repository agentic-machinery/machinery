"""Reconcile against the real peer verbs with only the SSH transport replaced."""

import json
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import placement as pl
from lu_machinery.dispatcher import worker
from lu_machinery.dispatcher.hands_ssh import SshHands
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from tests.dispatcher.test_hands_ssh import LOOPBACK, NONCE, SERVER, TASK, H, PeerHost


@pytest.mark.parametrize("permanent", [False, True])
def test_kept_copy_survives_lost_retain_reply_and_retries_or_alerts_once(tmp_path, monkeypatch, permanent):
    peer = PeerHost(tmp_path / "peer", monkeypatch)
    assert peer.launch(1, inputs={})["ok"]
    launch = peer.host.launch_dir(H, 1)
    source = launch / "out" / ".task" / f"{TASK}.artifacts"
    source.mkdir(parents=True)
    (source / "notes").write_bytes(b"only copy")
    (launch / "audit-before").write_text(json.dumps({"head": peer.head}))
    (peer.host.run_dir(H) / "checkout" / "draft").write_text("unfinished")
    assert peer.call("stop", h=H, linger=False)[0]["ok"]
    (launch / "seal").write_text("{}")
    hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer", identity_file="/k", known_hosts_file="/h",
                     bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")
    attempts, lost = [], []
    now = 1000000
    monkeypatch.setattr(pl, "time", Mock(time=lambda: now))
    monkeypatch.setattr(worker.change_audit, "_alert", Mock())

    def call(verb, fields=None, **kwargs):
        header, data = peer.call(verb, **(fields or {}))
        if not header["ok"]:
            raise pl.HandsRefused(header["code"])
        if verb in ("retain", "release") and verb not in lost:
            lost.append(verb)
            raise pl.HandsReplyLost(verb)
        if verb == "get" and fields["name"] == "artifact-0":
            attempts.append(now)
            if permanent or len(attempts) <= 2:
                data = b"corrupted"
        return header, data

    monkeypatch.setattr(hands, "_call", call)
    tasks = tmp_path / "tasks"
    state = pl.state_directory(tasks)
    state.mkdir(parents=True)
    index = pl.ChargeIndex(state)
    index.open(pl.Charge(SERVER, TASK, NONCE, H, 1, "start"))
    settings = pl.PlacementSettings(enabled=True, import_free_floor_bytes=0, retry_interval_s=7)
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda: pl.PlacementConfiguration(settings))
    run = pl.PlacementRun.create(state, task_record={}, task_id=TASK, nonce=NONCE, server=SERVER,
                                 mode="read-only" if permanent else "workspace-write",
                                 hard_deadline=None, hands=hands, settings=settings)
    with run._locked() as record:
        record.update(current_launch=1, status="done")

    def reconcile():
        worker.reconcile_placement(tasks, hands, settings, settled_run=(TASK, NONCE))

    reconcile()
    kept = peer.host.root / "trash" / H
    assert (kept / source.relative_to(peer.host.run_dir(H)) / "notes").read_bytes() == b"only copy"
    assert (kept / "run.json").exists() and (kept / "launches/1/seal").exists()
    assert not (kept / "checkout").exists()
    assert (kept / "launches/1/recovery/recovery-bundle").is_file()
    assert peer.call("get", h=H, n=1, name="seal", offset=0, limit=500)[0]["code"] == "released"
    missing = run.path.rename(run.path.with_suffix(".missing"))
    reconcile()
    assert kept.exists()
    missing.rename(run.path)
    assert not index.count(SERVER) and len(attempts) == 1
    now += 7
    reconcile()
    assert len(attempts) == 2 and kept.exists()
    assert (tasks / run.read()["recovery_bundle"]["path"]).is_file()
    now += 7
    reconcile()
    assert len(attempts) == 2
    now += 7
    reconcile()
    assert len(attempts) == 3
    if not permanent:
        assert not kept.exists()
        assert (tasks / run.read()["artifacts"]["path"] / "notes").read_bytes() == b"only copy"
        now += 28
        reconcile()
        assert cleanup.kept_runs_report(tasks, apply=False, now=now)["count"] == 0
        return
    owner = cleanup.disk_watermark_alert
    monkeypatch.setattr(owner, "resolve_hygiene_owner", lambda _: owner.OwnerRoute("active", True))
    publish = Mock()
    monkeypatch.setattr(owner, "fleet_comms_publisher", lambda _: publish)
    report = cleanup.kept_runs_report(tasks, apply=True, now=now)
    assert report["count"] == 1 and report["gb"] > 0 and not publish.called
    assert cleanup.build_public_summary({"kept_runs": report})["kept_runs"] == report
    for _ in range(2):
        cleanup.kept_runs_report(tasks, apply=True, now=now + 86400)
    assert publish.call_count == 1 and kept.exists()
    body, _, recipients = publish.call_args.args
    assert TASK in body and "digest_mismatch" in body and "bytes" in body and recipients == ("active",)
