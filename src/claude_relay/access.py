"""Scope enforcement for threads, messages and the agent registry.

The REST routes and the MCP tools both go through this module, so there is
one place where a caller's grants are checked and one place that writes the
audit log.

**Out of scope means not found.** If a caller holds no grant that covers a
thread, every operation on it answers exactly as if the thread did not exist,
and the decision is made from the token and the thread name alone, before
any storage is touched. An out-of-scope caller therefore gets the same
status, the same body and the same code path whether the thread exists or
not. A caller that does hold a grant on the thread, but not the one the
operation needs (a read-only token posting), gets 403; that answer also does
not depend on whether the thread exists.

**Direct messages.** A message addressed to one agent (``to`` is not ``*``)
is shown only to the token that wrote it, to the token whose name it is
addressed to, and to tokens that hold ``direct:`` on the thread. For
everyone else it is absent from listings, counts and activity times, and
reading it by filename answers ``message not found``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

from claude_relay.audit import AuditLog
from claude_relay.auth import Principal
from claude_relay.errors import (
    ConflictError,
    ForbiddenError,
    InvalidInputError,
    NotFoundError,
    RelayError,
)
from claude_relay.scopes import Capability, CompartmentPolicy, Right
from claude_relay.storage.agents import AgentRecord, AgentRegistry
from claude_relay.storage.messages import Message, MessagePage, MessageStore, ThreadInfo
from claude_relay.tokens import TokenStore

T = TypeVar("T")

_RESULTS = {400: "invalid", 403: "forbidden", 404: "not_found", 409: "conflict", 413: "too_large"}


def _result_of(exc: RelayError) -> str:
    return _RESULTS.get(exc.status_code, "error")


class ThreadAccess:
    def __init__(self, messages: MessageStore, policy: CompartmentPolicy, audit: AuditLog) -> None:
        self._messages = messages
        self._policy = policy
        self._audit = audit

    def list_threads(self, principal: Principal) -> list[ThreadInfo]:
        """Threads the caller can read, counting only messages it can see."""
        try:
            principal.require(Capability.THREADS_LIST)
        except RelayError as exc:
            self._audit.record(principal.token_id, "threads.list", _result_of(exc))
            raise
        if principal.is_owner:
            threads = self._messages.list_threads()
        else:
            threads = self._messages.list_threads(
                include=lambda name: principal.can(Right.READ, name, self._policy),
                visible=lambda message: self._visible(principal, message),
            )
        self._audit.record(principal.token_id, "threads.list", "ok")
        return threads

    def list_messages(
        self,
        principal: Principal,
        thread: str,
        *,
        since: datetime | None = None,
        sender: str | None = None,
        limit: int = 50,
    ) -> MessagePage:
        return self._audited(
            principal,
            "thread.read",
            thread,
            lambda: self._list_messages(principal, thread, since, sender, limit),
        )

    def read(self, principal: Principal, thread: str, filename: str) -> Message:
        return self._audited(
            principal, "message.read", thread, lambda: self._read(principal, thread, filename)
        )

    def post(
        self,
        principal: Principal,
        thread: str,
        *,
        sender: str | None,
        recipient: str,
        body: str,
        in_reply_to: str | None = None,
    ) -> Message:
        return self._audited(
            principal,
            "message.post",
            thread,
            lambda: self._post(principal, thread, sender, recipient, body, in_reply_to),
        )

    def _list_messages(
        self,
        principal: Principal,
        thread: str,
        since: datetime | None,
        sender: str | None,
        limit: int,
    ) -> MessagePage:
        self._require(principal, Right.READ, thread, NotFoundError(f"thread not found: {thread}"))
        return self._messages.list_messages(
            thread,
            since=since,
            sender=sender,
            limit=limit,
            visible=None if principal.is_owner else lambda m: self._visible(principal, m),
        )

    def _read(self, principal: Principal, thread: str, filename: str) -> Message:
        missing = NotFoundError("message not found")
        self._require(principal, Right.READ, thread, missing)
        message = self._messages.read(thread, filename)
        if not self._visible(principal, message):
            raise missing
        return message

    def _post(
        self,
        principal: Principal,
        thread: str,
        sender: str | None,
        recipient: str,
        body: str,
        in_reply_to: str | None,
    ) -> Message:
        self._require(principal, Right.WRITE, thread, NotFoundError(f"thread not found: {thread}"))
        return self._messages.post(
            thread=thread,
            sender=resolve_sender(principal, sender),
            recipient=recipient,
            body=body,
            in_reply_to=in_reply_to,
            token_id=principal.token_id,
        )

    def _require(
        self, principal: Principal, right: Right, thread: str, missing: NotFoundError
    ) -> None:
        """Raise ``missing`` for an out-of-scope thread, 403 for a missing right."""
        if principal.can(right, thread, self._policy):
            return
        if principal.in_scope(thread, self._policy):
            raise ForbiddenError(f"this token cannot {right.value} that thread")
        raise missing

    def _visible(self, principal: Principal, message: Message) -> bool:
        if principal.is_owner or not message.is_direct:
            return True
        return (
            message.token_id == principal.token_id
            or message.recipient == principal.name
            or principal.can(Right.DIRECT, message.thread, self._policy)
        )

    def _audited(
        self, principal: Principal, action: str, thread: str, operation: Callable[[], T]
    ) -> T:
        compartment = self._policy.compartment_of(thread)
        try:
            value = operation()
        except RelayError as exc:
            self._audit.record(
                principal.token_id, action, _result_of(exc), compartment=compartment, thread=thread
            )
            raise
        self._audit.record(principal.token_id, action, "ok", compartment=compartment, thread=thread)
        return value


def resolve_sender(principal: Principal, requested: str | None) -> str:
    """The owner names the sender; a scoped token always posts under its own name."""
    if principal.is_owner:
        if requested is None:
            raise InvalidInputError("'from' is required")
        return requested
    if requested is not None and requested != principal.name:
        raise ForbiddenError("a scoped token cannot post under another name")
    return principal.name


class AgentAccess:
    """The agent registry, as seen through a caller's grants.

    A scoped token with ``agents:write`` can register and heartbeat only the
    agent whose identifier is its own name. A ``client`` token with
    ``agents:read`` sees only its own record; any other identifier answers
    exactly as an unregistered one does.

    An identifier that is the name of a ``client`` token belongs to that
    token: nobody else, the owner included, can register it. Direct messages
    are addressed by name, so an owner-side agent registered under a client's
    name would have its direct messages readable by that client.
    """

    def __init__(self, agents: AgentRegistry, audit: AuditLog, tokens: TokenStore) -> None:
        self._agents = agents
        self._audit = audit
        self._tokens = tokens

    def register(self, principal: Principal, **fields: Any) -> AgentRecord:
        self._require_self(principal, "agents.register", fields["identifier"])
        holder = self._tokens.client_named_like(fields["identifier"])
        if holder is not None and holder.id != principal.token_id:
            self._audit.record(principal.token_id, "agents.register", "conflict")
            raise ConflictError(
                f"{fields['identifier']} is the name of client token {holder.id}; "
                "register the agent under another identifier or revoke that token"
            )
        record = self._agents.register(**fields, token_id=principal.token_id)
        self._audit.record(principal.token_id, "agents.register", "ok")
        return record

    def heartbeat(self, principal: Principal, **fields: Any) -> AgentRecord:
        self._require_self(principal, "agents.heartbeat", fields["identifier"])
        try:
            record = self._agents.heartbeat(**fields)
        except RelayError as exc:
            self._audit.record(principal.token_id, "agents.heartbeat", _result_of(exc))
            raise
        self._audit.record(principal.token_id, "agents.heartbeat", "ok")
        return record

    def list(self, principal: Principal, *, active: bool) -> list[AgentRecord]:
        self._require(principal, Capability.AGENTS_READ, "agents.list")
        records = self._agents.list_active() if active else self._agents.list_all()
        if principal.client:
            records = [r for r in records if r.identifier == principal.name]
        self._audit.record(principal.token_id, "agents.list", "ok")
        return records

    def get(self, principal: Principal, identifier: str) -> AgentRecord:
        self._require(principal, Capability.AGENTS_READ, "agents.get")
        missing = NotFoundError(f"agent not registered: {identifier}")
        try:
            if principal.client and identifier != principal.name:
                raise missing
            record = self._agents.get(identifier)
        except RelayError as exc:
            self._audit.record(principal.token_id, "agents.get", _result_of(exc))
            raise
        self._audit.record(principal.token_id, "agents.get", "ok")
        return record

    def _require(self, principal: Principal, capability: Capability, action: str) -> None:
        try:
            principal.require(capability)
        except RelayError as exc:
            self._audit.record(principal.token_id, action, _result_of(exc))
            raise

    def _require_self(self, principal: Principal, action: str, identifier: str) -> None:
        self._require(principal, Capability.AGENTS_WRITE, action)
        if not principal.is_owner and identifier != principal.name:
            self._audit.record(principal.token_id, action, "forbidden")
            raise ForbiddenError("a scoped token can only register and heartbeat itself")
