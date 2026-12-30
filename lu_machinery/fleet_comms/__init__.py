"""Fleet Communications System v1 contracts, storage, and request plane."""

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


def __getattr__(name: str) -> Any:
    """Load each public contract only when requested, including from the SSH command."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name in {"CaptureInput", "conform"}:
        from . import adapter_conformance

        value = getattr(adapter_conformance, name)
    elif name in {"ArtifactRecord", "ArtifactStore"}:
        from . import artifacts

        value = getattr(artifacts, name)
    elif name in {"AssistantSegment", "CompletionState", "ResponseEnvelope", "new_id"}:
        from . import contracts

        value = getattr(contracts, name)
    elif name in {"MessagePlane", "open_message_plane", "read_plane_status", "resolve_plane_mode"}:
        from . import message_plane

        value = getattr(message_plane, name)
    elif name in {"RequestExecutor", "RequestRecord"}:
        from . import request_executor

        value = getattr(request_executor, name)
    else:
        from . import authority

        value = getattr(authority, name)

    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
