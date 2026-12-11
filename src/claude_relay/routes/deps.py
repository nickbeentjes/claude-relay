"""Dependencies and helpers shared by the route modules."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import Depends, Request

from claude_relay.errors import InvalidInputError
from claude_relay.services import Services
from claude_relay.timeutil import parse_timestamp


def get_services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


ServicesDep = Annotated[Services, Depends(get_services)]


def parse_since(value: str | None) -> datetime | None:
    """Parse the ``since`` query parameter; a malformed value is a 400, not a guess."""
    if value is None:
        return None
    try:
        return parse_timestamp(value)
    except ValueError as exc:
        raise InvalidInputError(f"since: {exc}") from exc
