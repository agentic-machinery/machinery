"""Pydantic models for fleet worker rows (monitor-project-state.v2)."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

SEAT_MODELS = frozenset({"single", "multi"})
MAX_WORKERS_PER_REPORT = 200

_AGENT_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
_ID_CHARS = 64  # not-a-parameter: the width of a worker id in the row schema
_ID_RE = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9._:-]{{0,{_ID_CHARS - 1}}}$")
_RUN_ID_RE = re.compile(r"^[0-9a-f]{8}$")
_EPIC_RE = re.compile(r"^epic:[1-9][0-9]{0,6}$")

WorkerKind = Literal["driver", "delegate", "job", "service"]
WorkerState = Literal["live", "starting", "zombie", "needs_attention"]
SeatModel = Literal["single", "multi"]


class WorkerRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: WorkerKind
    agent: str
    harness: str | None = None
    id: str
    run_id: str | None = None
    epic: str | None = None
    state: WorkerState
    age_s: int = Field(ge=0, le=604_800)
    seat_model: SeatModel | None = None

    @field_validator("agent", "harness", mode="before")
    @classmethod
    def _validate_agentish(cls, value: object) -> object:
        if value is None:
            return None
        text = str(value).strip()
        if not _AGENT_RE.fullmatch(text):
            raise ValueError("invalid agent token")
        return text

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: object) -> str:
        text = str(value).strip()
        if not _ID_RE.fullmatch(text):
            raise ValueError("invalid id")
        return text

    @field_validator("run_id", mode="before")
    @classmethod
    def _validate_run_id(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not _RUN_ID_RE.fullmatch(text):
            raise ValueError("invalid run_id")
        return text

    @field_validator("epic", mode="before")
    @classmethod
    def _validate_epic(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not _EPIC_RE.fullmatch(text):
            raise ValueError("invalid epic")
        return text

    @field_validator("seat_model", mode="before")
    @classmethod
    def _validate_seat_model(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if text not in SEAT_MODELS:
            raise ValueError("invalid seat_model")
        return text


def worker_row_dict(row: WorkerRow) -> dict[str, object]:
    return row.model_dump(mode="json")


_ReportText = Annotated[str, StringConstraints(max_length=200)]  # not-a-parameter: far above any name in a row
_OrderTitleText = Annotated[str, StringConstraints(max_length=160)]  # not-a-parameter: matches brief title bound
_StreamText = Annotated[str, StringConstraints(pattern=r"^epic:[1-9][0-9]{0,6}$")]


class PeerWork(BaseModel):
    """One task in another server's report of its own store (``own_work``). A field of a newer release is ignored."""

    model_config = ConfigDict(extra="ignore", strict=True)

    id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")]
    parent: _ReportText | None
    review: bool
    state: Literal["starting", "working", "gone", "waiting", "waiting_gone"]
    task_id: _ReportText | None
    agent: _ReportText | None
    model: _ReportText | None
    observed_model: _ReportText | None
    project: _ReportText | None
    claude_account: _ReportText | None
    codex_account: _ReportText | None
    agy_account: _ReportText | None
    endpoint: _ReportText | None
    repository: _ReportText | None
    title: Annotated[str, StringConstraints(pattern=r"^Review( of pull request #[0-9]{1,10})?$")] | None
    card: _ReportText | None
    private: bool
    started_at: _ReportText | None
    limits: list[Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,64}$")]]
    server: _ReportText | None
    order_title: _OrderTitleText | None = None
    stream: _StreamText | None = None

    @field_validator("order_title")
    @classmethod
    def _validate_order_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or not value.isprintable():
            raise ValueError("invalid order_title")
        return value

    @model_validator(mode="after")
    def _reject_private_words(self) -> PeerWork:
        if self.private and (
            self.order_title is not None or self.stream is not None
            or self.card is not None or self.title is not None
        ):
            raise ValueError("private peer row must carry no words or card")
        return self
