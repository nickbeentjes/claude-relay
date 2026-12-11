"""Shared transcript routes. Owner only."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from claude_relay.auth import require_owner
from claude_relay.routes.deps import ServicesDep, parse_since
from claude_relay.storage.transcript import TurnRole
from claude_relay.validation import NAME_PATTERN, Name, SingleLine

router = APIRouter(prefix="/transcript", tags=["transcript"], dependencies=[Depends(require_owner)])


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    sender: Name = Field(alias="from")
    role: TurnRole
    content: str = Field(min_length=1)
    session_id: SingleLine | None = None
    metadata: dict[str, Any] | None = None


@router.post("/turns", status_code=201)
def append_turn(body: TurnIn, services: ServicesDep) -> dict[str, Any]:
    turn = services.transcript.append(
        sender=body.sender,
        role=body.role,
        content=body.content,
        session_id=body.session_id,
        metadata=body.metadata,
    )
    return {"timestamp": turn.to_dict()["timestamp"]}


@router.get("/turns")
def recent_turns(
    services: ServicesDep,
    since: Annotated[
        str | None, Query(description="ISO 8601 with offset; only turns after this")
    ] = None,
    sender: Annotated[str | None, Query(alias="from", pattern=NAME_PATTERN)] = None,
    session_id: Annotated[str | None, Query(max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Recent turns, newest first."""
    turns = services.transcript.recent(
        since=parse_since(since), sender=sender, session_id=session_id, limit=limit
    )
    return {"count": len(turns), "turns": [t.to_dict() for t in turns]}


@router.get("/summary")
def summary(services: ServicesDep) -> dict[str, Any]:
    return services.transcript.summary()
