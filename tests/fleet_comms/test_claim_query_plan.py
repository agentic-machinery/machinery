"""Check SQLite work inside a delivery claim without depending on wall time."""

from pathlib import Path

from lu_machinery.fleet_comms.authority import AuthorityService


def _empty_claim_steps(service: AuthorityService) -> int:
    steps = 0

    def count_step() -> int:
        nonlocal steps
        steps += 1
        return 0

    service.store.connection.set_progress_handler(count_step, 1)
    try:
        assert service.claim_next_delivery("claude-cto", "reader") is None
    finally:
        service.store.connection.set_progress_handler(None, 0)
    return steps


def test_empty_claim_does_not_scan_acknowledged_history(tmp_path: Path) -> None:
    with AuthorityService(root=tmp_path / "plane") as service:
        # Compare two nonempty histories so an empty-table shortcut cannot affect the count.
        counts = []
        for batch_size in (1, 16):
            for _ in range(batch_size):
                service.publish_message(sender="worker", body="report", recipients=("claude-cto",))
            leases = service.claim_deliveries("claude-cto", "reader", lease_seconds=300, max_attempts=3)
            assert len(leases) == batch_size
            for lease in leases:
                service.acknowledge_delivery(
                    lease.delivery.delivery_id, worker_id="reader", fence_token=lease.fence_token,
                )
            counts.append(_empty_claim_steps(service))
        assert counts[1] <= counts[0]
