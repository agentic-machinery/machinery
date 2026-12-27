from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup


def test_reminders_use_last_delivery_not_first_crossing(tmp_path):
    sent = []
    owner = cleanup.disk_watermark_alert.OwnerRoute("owner", True, "epic:1", "active")

    def scan(hour, size):
        row = dict(task_id="worker", run_nonce="a", source="hands", status="running", total_bytes=size,
                   scratch_bytes=size, artifacts_bytes=0, logs_bytes=0, largest_category="scratch", folders=[])
        report = {"overruns": [row], "limit_bytes": 100}
        cleanup.task_storage_alert_report(tmp_path, report, project_root=tmp_path, owner_resolver=lambda: owner,
                                          publish_to=lambda m, k, r: sent.append((r, m)), now=f"2026-12-27T{hour:02}:00:00Z")

    for hour, size in enumerate([120, 239, 240, 240, 479, 479, 480, 958, 958, 958]):
        scan(hour, size)
    assert [r for r, _ in sent] == [("owner",)] + [("worker",)] * 4
    assert all(str(size) in msg for size, (_, msg) in zip([120, 240, 479, 958], sent[1:], strict=True))


def test_failed_inbox_does_not_block_others_or_duplicate_retry(tmp_path):
    sent = []

    def send(message, key, recipients):
        sent.append((recipients, key, message))
        if len(sent) == 1:
            raise cleanup.backup_failure_alert.AlertError("lost receipt")

    rows = [dict(task_id=tid, run_nonce="a", total_bytes=300) for tid in ("one", "two")]
    report = {"overruns": rows, "limit_bytes": 100}
    path = tmp_path / "inbox"
    assert cleanup._notify_tasks(path, report, "2026-12-27T00:00:00Z", send) == ["one"]
    rows[0]["total_bytes"] = 450
    for hour in (1, 2):
        assert not cleanup._notify_tasks(path, report, f"2026-12-27T0{hour}:00:00Z", send)
    assert [r for r, _, _ in sent] == [("one",), ("two",), ("one",)]
    assert sent[0] == sent[2]
