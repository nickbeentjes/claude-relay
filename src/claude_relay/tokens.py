"""Scoped token store.

Every agent or client gets its own token. A token has a public id
(``tok_...``), a name that is stamped on everything it posts, a list of
grants (see :mod:`claude_relay.scopes`) and an optional ``client`` flag.

Only the SHA-256 of a token is stored; the token itself is shown once, when
it is issued or rotated. Tokens are 256 random bits, so an unsalted digest
cannot be reversed by guessing. The file is re-read on every request, so
issuing, rotating or revoking takes effect without a restart.

**Names.** A token's name is the sender stamped on what it posts and the name
direct messages are addressed to, so a name identifies one party. No two
tokens share a name (compared ignoring case), and a ``client`` token can
never carry a name that is an agent identifier somebody else registered.
Both rules are applied when a token is issued or rotated and again every
time it is presented (:meth:`TokenStore.refusal_reason`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from claude_relay.errors import ConflictError, InvalidInputError, NotFoundError
from claude_relay.scopes import CompartmentPolicy, Grants, parse_grants
from claude_relay.storage.agents import AgentRegistry
from claude_relay.storage.fsio import exclusive_lock, write_atomic
from claude_relay.timeutil import Clock
from claude_relay.validation import Name, require_name

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "crt_"  # noqa: S105 - a public prefix, not a credential
ID_PREFIX = "tok_"
OWNER_TOKEN_ID = "owner"  # noqa: S105 - the id recorded for the owner token, not a secret
STORE_VERSION = 1
MAX_GRANTS = 64

TokenId = Annotated[str, StringConstraints(pattern=r"^tok_[0-9a-f]{12}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TokenRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: TokenId
    name: Name
    digest: Digest
    client: bool
    grants: list[str] = Field(min_length=1, max_length=MAX_GRANTS)
    created_at: AwareDatetime
    expires_at: AwareDatetime | None
    rotated_at: AwareDatetime | None = None

    @field_validator("grants")
    @classmethod
    def _grants_parse(cls, value: list[str]) -> list[str]:
        try:
            parse_grants(value)
        except InvalidInputError as exc:
            raise ValueError(exc.message) from exc
        return value

    def parsed_grants(self) -> Grants:
        return parse_grants(self.grants)


class TokenStore:
    def __init__(
        self, path: Path, clock: Clock, policy: CompartmentPolicy, agents: AgentRegistry
    ) -> None:
        self._path = path
        self._clock = clock
        self._policy = policy
        self._agents = agents

    def refusal_reason(self, record: TokenRecord, records: list[TokenRecord]) -> str | None:
        """Why this stored token must not be accepted, or ``None`` if it may be.

        These are the rules of :meth:`issue` applied again to what is on disk,
        so a store or an agent registry that was edited by hand, or changed
        after the token was issued, cannot hand a client something it could
        not have been issued.
        """
        if not record.client:
            return None
        if record.parsed_grants().reaches_owner_compartment(self._policy):
            return "it is flagged client but holds an owner-compartment grant"
        folded = record.name.casefold()
        if any(other.id != record.id and other.name.casefold() == folded for other in records):
            return "it is flagged client and shares its name with another token"
        if any(holder != record.id for holder in self._agents.holders_of(record.name)):
            return "it is flagged client and its name is an agent identifier it does not own"
        return None

    def client_named_like(self, name: str) -> TokenRecord | None:
        """The client token whose name equals ``name`` ignoring case, if there is one."""
        folded = name.casefold()
        for record in self.load():
            if record.client and record.name.casefold() == folded:
                return record
        return None

    def load(self) -> list[TokenRecord]:
        """Return every stored record.

        A missing file means no tokens. A file that does not validate also
        means no tokens: the store fails closed and logs the reason.
        """
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            logger.error("token store unreadable, no scoped token will authenticate: %s", exc)
            return []
        try:
            if not isinstance(raw, dict) or raw.get("version") != STORE_VERSION:
                raise TypeError("not a version 1 token store")
            items = raw.get("tokens")
            if not isinstance(items, list):
                raise TypeError("tokens is not a list")
            records = [TokenRecord.model_validate(item) for item in items]
            if len({record.id for record in records}) != len(records):
                raise TypeError("duplicate token id")
        except (TypeError, ValidationError) as exc:
            logger.error(
                "token store invalid, no scoped token will authenticate: %s", type(exc).__name__
            )
            return []
        return records

    def issue(
        self, name: str, grants: list[str], *, client: bool, ttl: timedelta | None
    ) -> tuple[TokenRecord, str]:
        """Create a token and return its record and its value. The value is not stored."""
        require_name(name, "token name")
        if name == OWNER_TOKEN_ID:
            raise InvalidInputError("the name 'owner' is reserved")
        if not grants:
            raise InvalidInputError("a token needs at least one grant")
        if len(grants) > MAX_GRANTS:
            raise InvalidInputError(f"a token can hold at most {MAX_GRANTS} grants")
        parsed = parse_grants(grants)
        if client and parsed.reaches_owner_compartment(self._policy):
            raise InvalidInputError("a client token cannot be granted an owner compartment")
        with exclusive_lock(self._path):
            records = self.load()
            folded = name.casefold()
            if any(record.name.casefold() == folded for record in records):
                raise ConflictError(f"a token named {name} already exists; revoke or rotate it")
            if client and self._agents.holders_of(name):
                raise ConflictError(
                    f"{name} is already an agent identifier in the registry; "
                    "a client token cannot take the name of a registered agent"
                )
            now = self._clock()
            token = TOKEN_PREFIX + secrets.token_urlsafe(32)
            record = TokenRecord(
                id=ID_PREFIX + secrets.token_hex(6),
                name=name,
                digest=token_digest(token),
                client=client,
                grants=grants,
                created_at=now,
                expires_at=now + ttl if ttl is not None else None,
            )
            self._save([*records, record])
        return record, token

    def rotate(self, token_id: str) -> tuple[TokenRecord, str]:
        """Give a token a new value. The old value stops working at once."""
        with exclusive_lock(self._path):
            records = self.load()
            for index, record in enumerate(records):
                if record.id == token_id:
                    reason = self.refusal_reason(record, records)
                    if reason is not None:
                        raise ConflictError(
                            f"token {record.id} cannot be rotated: {reason}; "
                            "revoke it and issue a token under another name"
                        )
                    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
                    rotated = record.model_copy(
                        update={"digest": token_digest(token), "rotated_at": self._clock()}
                    )
                    records[index] = rotated
                    self._save(records)
                    return rotated, token
        raise NotFoundError("no token with that id")

    def revoke(self, id_or_name: str) -> list[TokenRecord]:
        """Remove the token with this id or name; return what was removed."""
        with exclusive_lock(self._path):
            records = self.load()
            removed = [r for r in records if id_or_name in (r.id, r.name)]
            if removed:
                self._save([r for r in records if r not in removed])
        return removed

    def _save(self, records: list[TokenRecord]) -> None:
        payload = {
            "version": STORE_VERSION,
            "tokens": [record.model_dump(mode="json") for record in records],
        }
        write_atomic(self._path, json.dumps(payload, indent=2))
