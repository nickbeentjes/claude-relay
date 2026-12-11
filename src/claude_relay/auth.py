"""Bearer-token authentication with two scopes.

* **owner** - the single token from ``RELAY_OWNER_TOKEN``. Full access.
* **guest** - a token from the guest store. May list, read and post in the
  threads named on its record, over REST or MCP, and nothing else.

Every route except ``/health`` is mounted on a router that depends on
``require_principal`` or ``require_owner``; there is no unauthenticated mode.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from claude_relay.errors import ForbiddenError
from claude_relay.guests import GuestStore, token_digest
from claude_relay.timeutil import Clock, to_utc


class Scope(StrEnum):
    OWNER = "owner"
    GUEST = "guest"


@dataclass(frozen=True)
class Principal:
    """The authenticated caller."""

    scope: Scope
    name: str
    threads: frozenset[str] | None = None
    """Threads a guest may use; ``None`` for the owner, meaning all threads."""

    @property
    def is_owner(self) -> bool:
        return self.scope is Scope.OWNER

    def can_access(self, thread: str) -> bool:
        return self.threads is None or thread in self.threads

    def require_thread(self, thread: str) -> None:
        if not self.can_access(thread):
            raise ForbiddenError("this token has no access to that thread")


OWNER = Principal(scope=Scope.OWNER, name="owner")


class Authenticator:
    def __init__(self, owner_token: str, guests: GuestStore, clock: Clock) -> None:
        self._owner_digest = token_digest(owner_token)
        self._guests = guests
        self._clock = clock

    def authenticate(self, token: str) -> Principal | None:
        """Return the principal for ``token``, or ``None`` if it is not valid.

        Tokens are compared as SHA-256 digests with ``hmac.compare_digest``,
        so the comparison takes the same time wherever the first difference
        is, and every guest record is checked before returning.
        """
        presented = token_digest(token)
        if hmac.compare_digest(presented, self._owner_digest):
            return OWNER
        now = self._clock()
        found: Principal | None = None
        for digest, record in self._guests.load().items():
            matches = hmac.compare_digest(presented, digest)
            expired = record.expires_at is not None and to_utc(record.expires_at) <= now
            if matches and not expired:
                found = Principal(
                    scope=Scope.GUEST, name=record.sender, threads=frozenset(record.threads)
                )
        return found


_bearer = HTTPBearer(auto_error=False, description="Owner or guest token")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401, detail=detail, headers={"WWW-Authenticate": 'Bearer realm="claude-relay"'}
    )


def require_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """FastAPI dependency: any valid token."""
    if credentials is None:
        raise _unauthorized("missing bearer token")
    authenticator: Authenticator = request.app.state.services.authenticator
    principal = authenticator.authenticate(credentials.credentials)
    if principal is None:
        raise _unauthorized("invalid or expired token")
    return principal


def require_owner(principal: Annotated[Principal, Depends(require_principal)]) -> Principal:
    """FastAPI dependency: the owner token only."""
    if not principal.is_owner:
        raise HTTPException(status_code=403, detail="this route requires the owner token")
    return principal


AnyPrincipal = Annotated[Principal, Depends(require_principal)]
OwnerPrincipal = Annotated[Principal, Depends(require_owner)]
