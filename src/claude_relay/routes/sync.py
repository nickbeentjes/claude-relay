"""Sync status. Owner only: it names the node, its compartments and git errors."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from claude_relay.auth import require_owner
from claude_relay.routes.deps import ServicesDep

router = APIRouter(prefix="/sync", tags=["sync"], dependencies=[Depends(require_owner)])


@router.get("")
def sync_status(services: ServicesDep) -> dict[str, Any]:
    """Whether this node is in step with its remote, and how many commits wait."""
    if services.sync is None:
        return {"enabled": False}
    return services.sync.status()
