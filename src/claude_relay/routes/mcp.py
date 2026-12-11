"""The MCP endpoint. Open to owner and guest tokens; tools are scoped per caller."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from claude_relay.auth import AnyPrincipal, require_principal
from claude_relay.mcp.protocol import handle_message
from claude_relay.routes.deps import ServicesDep

router = APIRouter(tags=["mcp"], dependencies=[Depends(require_principal)])


@router.post("/mcp")
async def mcp_endpoint(
    message: Annotated[Any, Body()], principal: AnyPrincipal, services: ServicesDep
) -> Response:
    """Accept one JSON-RPC message and answer it with one JSON body."""
    reply = await handle_message(services, principal, message)
    if reply is None:
        return Response(status_code=202)
    return JSONResponse(reply)


@router.get("/mcp")
def mcp_stream_not_offered() -> None:
    """The relay never pushes messages, so there is no stream to open."""
    raise HTTPException(
        status_code=405, detail="no server-initiated stream; use POST", headers={"Allow": "POST"}
    )
