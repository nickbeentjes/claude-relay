"""Bearer-token authentication.

* **owner** - the single token from ``RELAY_OWNER_TOKEN``. Full access.
* **token** - a scoped token from the token store. It can do what its grants
  say and nothing else; see :mod:`claude_relay.scopes`.

Every route except ``/health`` is mounted on a router that depends on
``require_principal`` or ``require_owner``; there is no unauthenticated mode.
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from claude_relay.audit import AuditLog
from claude_relay.errors import ForbiddenError
from claude_relay.scopes import Capability, CompartmentPolicy, Grants, Right
from claude_relay.timeutil import Clock, to_utc
from claude_relay.tokens import OWNER_TOKEN_ID, TokenStore, token_digest

logger = logging.getLogger(__name__)


class Scope(StrEnum):
    OWNER = "owner"
    TOKEN = "token"  # noqa: S105 - the name of a scope, not a credential


@dataclass(frozen=True)
class Principal:
    """The authenticated caller."""

    scope: Scope
    name: str
    token_id: str
    client: bool = False
    grants: Grants | None = None
    """Parsed grants of a scoped token. The owner has none and needs none:
    what the owner may do follows from ``scope``, never from this being unset,
    so a scoped principal built without grants can do nothing."""
    grant_strings: tuple[str, ...] = ()
    """The grants as stored, for ``/whoami``."""

    @property
    def is_owner(self) -> bool:
        return self.scope is Scope.OWNER

    def can(self, right: Right, thread: str, policy: CompartmentPolicy) -> bool:
        if self.is_owner:
            return True
        return self.grants is not None and self.grants.can(right, thread, policy)

    def in_scope(self, thread: str, policy: CompartmentPolicy) -> bool:
        """True if the caller holds any grant at all that covers the thread."""
        if self.is_owner:
            return True
        return self.grants is not None and self.grants.in_scope(thread, policy)

    def has(self, capability: Capability) -> bool:
        if self.is_owner:
            return True
        return self.grants is not None and capability in self.grants.capabilities

    def require(self, capability: Capability) -> None:
        if not self.has(capability):
            raise ForbiddenError(f"this token lacks the right {capability.value}")


OWNER = Principal(scope=Scope.OWNER, name="owner", token_id=OWNER_TOKEN_ID)


class Authenticator:
    def __init__(self, owner_token: str, tokens: TokenStore, clock: Clock) -> None:
        self._owner_digest = token_digest(owner_token)
        self._tokens = tokens
        self._clock = clock

    def authenticate(self, token: str) -> Principal | None:
        """Return the principal for ``token``, or ``None`` if it is not valid.

        Tokens are compared as SHA-256 digests with ``hmac.compare_digest``,
        so the comparison takes the same time wherever the first difference
        is, and every stored record is checked before returning.

        A ``client`` token is checked here against the same rules as at issue
        time (:meth:`TokenStore.refusal_reason`): its stored grants must not
        reach an owner compartment, and its name must not be another token's
        name or an agent identifier registered by someone else. Editing the
        store or the registry by hand therefore cannot hand a client the
        owner's threads or another agent's direct messages.
        """
        presented = token_digest(token)
        if hmac.compare_digest(presented, self._owner_digest):
            return OWNER
        now = self._clock()
        found: Principal | None = None
        records = self._tokens.load()
        for record in records:
            matches = hmac.compare_digest(presented, record.digest)
            expired = record.expires_at is not None and to_utc(record.expires_at) <= now
            if not matches or expired:
                continue
            reason = self._tokens.refusal_reason(record, records)
            if reason is not None:
                logger.error("token %s refused: %s", record.id, reason)
                continue
            grants = record.parsed_grants()
            found = Principal(
                scope=Scope.TOKEN,
                name=record.name,
                token_id=record.id,
                client=record.client,
                grants=grants,
                grant_strings=tuple(record.grants),
            )
        return found


_bearer = HTTPBearer(auto_error=False, description="Owner or scoped token")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401, detail=detail, headers={"WWW-Authenticate": 'Bearer realm="claude-relay"'}
    )


def require_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """FastAPI dependency: any valid token. Failures are audited without the token."""
    audit: AuditLog = request.app.state.services.audit
    if credentials is None:
        audit.record(None, "auth", "missing")
        raise _unauthorized("missing bearer token")
    authenticator: Authenticator = request.app.state.services.authenticator
    principal = authenticator.authenticate(credentials.credentials)
    if principal is None:
        audit.record(None, "auth", "denied")
        raise _unauthorized("invalid or expired token")
    return principal


def require_owner(
    request: Request, principal: Annotated[Principal, Depends(require_principal)]
) -> Principal:
    """FastAPI dependency: the owner token only. Every use is audited."""
    audit: AuditLog = request.app.state.services.audit
    route = request.scope.get("route")
    action = f"owner-route {request.method} {getattr(route, 'path', request.url.path)}"
    if not principal.is_owner:
        audit.record(principal.token_id, action, "forbidden")
        raise HTTPException(status_code=403, detail="this route requires the owner token")
    audit.record(principal.token_id, action, "allowed")
    return principal


AnyPrincipal = Annotated[Principal, Depends(require_principal)]
OwnerPrincipal = Annotated[Principal, Depends(require_owner)]
