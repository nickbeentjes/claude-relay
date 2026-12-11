"""The one route that needs no token."""

from __future__ import annotations

from fastapi import APIRouter

from claude_relay import __version__

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness only. Reveals nothing about configuration or storage."""
    return {"status": "ok", "service": "claude-relay", "version": __version__}
