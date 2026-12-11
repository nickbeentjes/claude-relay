"""Guest token store.

A guest token gives one outside party access to named threads and nothing
else. Only the SHA-256 of a token is stored; the token itself is shown once,
when it is created. The file is re-read on every request, so adding or
revoking a guest takes effect without a restart.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from claude_relay.errors import InvalidInputError
from claude_relay.storage.fsio import write_atomic
from claude_relay.timeutil import Clock
from claude_relay.validation import Name, require_name

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "crg_"  # noqa: S105 - a public prefix, not a credential
MAX_GUEST_NAME_LENGTH = 58  # leaves room for the "guest-" sender prefix


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class GuestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    threads: list[Name] = Field(min_length=1)
    created_at: AwareDatetime
    expires_at: AwareDatetime | None

    @property
    def sender(self) -> str:
        """The identifier stamped on everything this guest posts."""
        return f"guest-{self.name}"


class GuestStore:
    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock

    def load(self) -> dict[str, GuestRecord]:
        """Return records keyed by token digest.

        A missing file means no guests. A file that does not validate also
        means no guests: the store fails closed and logs the reason.
        """
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.error("guest store unreadable, no guest will authenticate: %s", exc)
            return {}
        try:
            if not isinstance(raw, dict):
                raise TypeError("top level is not an object")
            return {str(digest): GuestRecord.model_validate(value) for digest, value in raw.items()}
        except (TypeError, ValidationError) as exc:
            logger.error("guest store invalid, no guest will authenticate: %s", type(exc).__name__)
            return {}

    def add(self, name: str, threads: list[str], ttl: timedelta | None) -> str:
        """Create a guest and return its token. The token is not stored."""
        require_name(name, "guest name")
        if len(name) > MAX_GUEST_NAME_LENGTH:
            raise InvalidInputError(f"guest name is longer than {MAX_GUEST_NAME_LENGTH} characters")
        if not threads:
            raise InvalidInputError("a guest needs at least one thread")
        for thread in threads:
            require_name(thread, "thread name")
        now = self._clock()
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        records = self.load()
        records[token_digest(token)] = GuestRecord(
            name=name,
            threads=threads,
            created_at=now,
            expires_at=now + ttl if ttl is not None else None,
        )
        self._save(records)
        return token

    def revoke(self, name: str) -> int:
        """Remove every token issued under ``name``; return how many."""
        records = self.load()
        kept = {digest: record for digest, record in records.items() if record.name != name}
        self._save(kept)
        return len(records) - len(kept)

    def _save(self, records: dict[str, GuestRecord]) -> None:
        payload = {digest: record.model_dump(mode="json") for digest, record in records.items()}
        write_atomic(self._path, json.dumps(payload, indent=2))
