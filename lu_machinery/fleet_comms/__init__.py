"""Fleet Communications System v1 contracts, storage, and request plane."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lu_machinery.fleet_comms.adapter_conformance import CaptureInput, conform
    from lu_machinery.fleet_comms.artifacts import ArtifactRecord, ArtifactStore
    from lu_machinery.fleet_comms.authority import (
        AuthorityChannel,
        AuthorityDelivery,
        AuthorityDeliveryLease,
        AuthorityJob,
        AuthorityJobLease,
        AuthorityMessage,
        AuthorityService,
        AuthorityServiceError,
        AuthorityStaleLeaseError,
        ContextRevision,
        HistoricalImportResult,
        open_authority_service,
    )
    from lu_machinery.fleet_comms.contracts import AssistantSegment, CompletionState, ResponseEnvelope, new_id
    from lu_machinery.fleet_comms.message_plane import (
        MessagePlane,
        open_message_plane,
        read_plane_status,
        resolve_plane_mode,
    )
    from lu_machinery.fleet_comms.request_executor import RequestExecutor, RequestRecord

__all__ = [
    "ArtifactRecord",
    "ArtifactStore",
    "AssistantSegment",
    "AuthorityChannel",
    "AuthorityDelivery",
    "AuthorityDeliveryLease",
    "AuthorityJob",
    "AuthorityJobLease",
    "AuthorityMessage",
    "AuthorityService",
    "AuthorityServiceError",
    "AuthorityStaleLeaseError",
    "CaptureInput",
    "CompletionState",
    "ContextRevision",
    "HistoricalImportResult",
    "MessagePlane",
    "RequestExecutor",
    "RequestRecord",
    "ResponseEnvelope",
    "conform",
    "new_id",
    "open_authority_service",
    "open_message_plane",
    "read_plane_status",
    "resolve_plane_mode",
]

# Python executes this package even for the one-shot SSH command. Keep
# the public imports without loading every store and adapter on startup.
_EXPORTS = {
    "adapter_conformance": ("CaptureInput", "conform"),
    "artifacts": ("ArtifactRecord", "ArtifactStore"),
    "authority": (
        "AuthorityChannel",
        "AuthorityDelivery",
        "AuthorityDeliveryLease",
        "AuthorityJob",
        "AuthorityJobLease",
        "AuthorityMessage",
        "AuthorityService",
        "AuthorityServiceError",
        "AuthorityStaleLeaseError",
        "ContextRevision",
        "HistoricalImportResult",
        "open_authority_service",
    ),
    "contracts": ("AssistantSegment", "CompletionState", "ResponseEnvelope", "new_id"),
    "message_plane": ("MessagePlane", "open_message_plane", "read_plane_status", "resolve_plane_mode"),
    "request_executor": ("RequestExecutor", "RequestRecord"),
}


def __getattr__(name: str) -> Any:
    for module, names in _EXPORTS.items():
        if name in names:
            value = getattr(import_module(f".{module}", __name__), name)
            globals()[name] = value
            return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
