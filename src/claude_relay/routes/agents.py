"""Agent registry routes. Owner only."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from claude_relay.auth import require_owner
from claude_relay.routes.deps import ServicesDep
from claude_relay.storage.agents import AgentState, ShortText
from claude_relay.validation import NAME_PATTERN, Name, SingleLine

router = APIRouter(prefix="/agents", tags=["agents"], dependencies=[Depends(require_owner)])


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identifier: Name
    role: ShortText
    location: ShortText
    model: ShortText
    capabilities: list[ShortText] = Field(default_factory=list, max_length=32)


class HeartbeatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identifier: Name
    state: AgentState
    current_task: SingleLine | None = None
    percent_complete: Annotated[float, Field(ge=0, le=100)] | None = None
    blocked_on: SingleLine | None = None
    eta: SingleLine | None = None
    session_id: SingleLine | None = None


@router.post("/register")
def register(body: RegisterIn, services: ServicesDep) -> dict[str, Any]:
    """Create or update an agent record; ``first_seen`` is preserved."""
    return services.agents.register(**body.model_dump()).to_dict()


@router.post("/heartbeat")
def heartbeat(body: HeartbeatIn, services: ServicesDep) -> dict[str, Any]:
    """Record a heartbeat for a registered agent."""
    return services.agents.heartbeat(**body.model_dump()).to_dict()


@router.get("")
def list_agents(
    services: ServicesDep,
    active: Annotated[
        bool, Query(description="only agents with a heartbeat inside the active window")
    ] = False,
) -> dict[str, Any]:
    records = services.agents.list_active() if active else services.agents.list_all()
    return {"count": len(records), "agents": [r.to_dict() for r in records]}


@router.get("/{identifier}")
def get_agent(
    identifier: Annotated[str, Path(pattern=NAME_PATTERN)], services: ServicesDep
) -> dict[str, Any]:
    return services.agents.get(identifier).to_dict()
