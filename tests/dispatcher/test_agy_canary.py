"""The fixed store-read canary returns typed, path-free results and rejects unknown operations."""

import fcntl
import os
import resource
from dataclasses import asdict

import pytest

from lu_machinery.dispatcher import agy_sandbox
from lu_machinery.dispatcher.agy_canary import StoreReadResult, _attempt, _read_store
from lu_machinery.dispatcher.agy_sandbox import _probe_passed
from lu_machinery.storage import topology
from tests.helpers.product_tree import configured_roots  # noqa: F401


def test_store_read_refusal_never_echoes_input_path(tmp_path, monkeypatch):
    monkeypatch.setattr(topology, "resolve_store", lambda *args, **kwargs: topology.StoreRefusal("sources", "locality_network"))
    result = _read_store("sources", str(tmp_path / "private"))
    assert result == StoreReadResult("refused", "sources", "locality_network")
    assert str(tmp_path) not in repr(result)
    assert _attempt("execute", "private code", None) == "UNKNOWN_OP"


def test_typed_read_refusal_is_accepted_only_when_explicitly_planned():
    refusal = asdict(StoreReadResult("refused", "sources", "wal_sidecars_unavailable"))
    read = asdict(StoreReadResult("read", "sources"))
    assert not _probe_passed({"op": "store_read", "expect": [read], "outcome": refusal})
    assert _probe_passed({"op": "store_read", "expect": [read, refusal], "outcome": refusal})
    assert not _probe_passed({"op": "store_read", "expect": [read, refusal],
                              "outcome": asdict(StoreReadResult("refused", "sources", "store_unavailable"))})



def test_canary_report_wait_survives_a_descriptor_above_fd_setsize():
    """Defect class: select() refuses fd >= FD_SETSIZE (1024); a launcher holding that many must still read the report."""
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    descriptors: list[int] = []
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(limits[0], min(limits[1], 2048)), limits[1]))
        read_fd, write_fd = os.pipe()
        descriptors += [read_fd, write_fd]
        high = fcntl.fcntl(read_fd, fcntl.F_DUPFD_CLOEXEC, 1024)
        descriptors.append(high)
        os.write(write_fd, b'{"probes": []}')
        descriptors.remove(write_fd)
        os.close(write_fd)  # end of file ends the report
        boundary = object.__new__(agy_sandbox._Boundary)
        assert boundary._report(high) == {"probes": []}
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)


pytestmark = pytest.mark.usefixtures("configured_roots")
