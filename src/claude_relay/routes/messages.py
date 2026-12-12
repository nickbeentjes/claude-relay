"""Threads and messages. Open to the owner and, within their grants, scoped tokens."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from claude_relay.auth import AnyPrincipal, require_principal
from claude_relay.routes.deps import ServicesDep, parse_since
from claude_relay.storage.messages import BROADCAST
from claude_relay.validation import MESSAGE_FILENAME_PATTERN, NAME_PATTERN, MessageFilename, Name

router = APIRouter(tags=["messages"], dependencies=[Depends(require_principal)])

ThreadPath = Annotated[str, Path(pattern=NAME_PATTERN)]
FilenamePath = Annotated[str, Path(pattern=MESSAGE_FILENAME_PATTERN)]


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    sender: Name | None = Field(
        default=None, alias="from", description="Required for the owner; fixed for a scoped token."
    )
    to: str = Field(default=BROADCAST, pattern=r"^(\*|[A-Za-z0-9][A-Za-z0-9._-]{0,63})$")
    content: str = Field(min_length=1)
    in_reply_to: MessageFilename | None = None


@router.get("/whoami")
def whoami(principal: AnyPrincipal) -> dict[str, Any]:
    """What the presented token is allowed to do."""
    return {
        "scope": principal.scope.value,
        "name": principal.name,
        "token_id": principal.token_id,
        "client": principal.client,
        "grants": "*" if principal.grants is None else sorted(principal.grant_strings),
    }


@router.get("/threads")
def list_threads(principal: AnyPrincipal, services: ServicesDep) -> dict[str, Any]:
    return {"threads": [t.to_dict() for t in services.threads.list_threads(principal)]}


@router.get("/threads/{thread}/messages")
def list_messages(
    thread: ThreadPath,
    principal: AnyPrincipal,
    services: ServicesDep,
    since: Annotated[
        str | None, Query(description="ISO 8601 with offset; only messages after this")
    ] = None,
    sender: Annotated[str | None, Query(alias="from", pattern=NAME_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    full: Annotated[bool, Query(description="include message content")] = True,
) -> dict[str, Any]:
    page = services.threads.list_messages(
        principal, thread, since=parse_since(since), sender=sender, limit=limit
    )
    return {
        "thread": thread,
        "count": len(page.messages),
        "omitted_older": page.omitted_older,
        "messages": [m.to_dict(include_body=full) for m in page.messages],
    }


@router.get("/threads/{thread}/messages/{filename}")
def read_message(
    thread: ThreadPath, filename: FilenamePath, principal: AnyPrincipal, services: ServicesDep
) -> dict[str, Any]:
    return services.threads.read(principal, thread, filename).to_dict()


@router.post("/threads/{thread}/messages", status_code=201)
def post_message(
    thread: ThreadPath, body: MessageIn, principal: AnyPrincipal, services: ServicesDep
) -> dict[str, Any]:
    message = services.threads.post(
        principal,
        thread,
        sender=body.sender,
        recipient=body.to,
        body=body.content,
        in_reply_to=body.in_reply_to,
    )
    return message.to_dict(include_body=False)
