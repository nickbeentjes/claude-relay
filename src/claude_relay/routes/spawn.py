"""Spawn routes. Owner only; see ``claude_relay.spawn`` for the controls."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from claude_relay.auth import require_owner
from claude_relay.routes.deps import ServicesDep
from claude_relay.spawn import SpawnModel
from claude_relay.validation import RECORD_ID_PATTERN, Name

router = APIRouter(prefix="/spawns", tags=["spawn"], dependencies=[Depends(require_owner)])

HandlePath = Annotated[str, Path(pattern=RECORD_ID_PATTERN)]


class SpawnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory: str = Field(
        min_length=1, max_length=4096, description="Absolute path inside a configured spawn root."
    )
    task: str = Field(min_length=1, description="Prompt for the spawned Claude Code process.")
    model: SpawnModel = SpawnModel.SONNET
    requested_by: Name = Field(description="Identifier of the agent asking for the spawn.")
    name: Name | None = Field(default=None, description="Optional label used in the handle.")


@router.post("", status_code=202)
async def start_spawn(body: SpawnIn, services: ServicesDep) -> dict[str, Any]:
    """Start a Claude Code process in ``directory`` and return its handle."""
    return await services.spawns.start(
        directory=body.directory,
        task=body.task,
        model=body.model,
        requested_by=body.requested_by,
        name=body.name,
    )


@router.get("")
def list_spawns(services: ServicesDep) -> dict[str, Any]:
    spawns = services.spawns.list_spawns()
    return {"count": len(spawns), "spawns": spawns}


@router.get("/{handle}")
def get_spawn(handle: HandlePath, services: ServicesDep) -> dict[str, Any]:
    return services.spawns.get(handle)


@router.get("/{handle}/log")
def get_spawn_log(
    handle: HandlePath,
    services: ServicesDep,
    tail_bytes: Annotated[int, Query(ge=1, le=1_048_576)] = 65_536,
) -> dict[str, Any]:
    """The last ``tail_bytes`` of the process's combined stdout and stderr."""
    return {"handle": handle, "log": services.spawns.read_log(handle, tail_bytes)}
