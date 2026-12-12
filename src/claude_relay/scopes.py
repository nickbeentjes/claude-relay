"""Compartments, grants and the rules that decide what a token may touch.

**Compartments.** Thread names stay flat on disk (one directory per thread).
A thread whose name contains a ``.`` belongs to the compartment named by the
text before the first ``.``: ``client-acme.invoices`` is in ``client-acme``.
A thread without a ``.`` belongs to the configured default compartment.
Compartment names are compared case-folded, because the two spellings of a
name are the same directory on a case-insensitive filesystem.

**Grants.** A scoped token carries a list of grants:

* ``read:<target>``, ``write:<target>`` - read or post in the target;
* ``direct:<target>`` - additionally read direct messages addressed to other
  agents in the target (a supervisory right);
* ``threads:list``, ``agents:read``, ``agents:write`` - capabilities that are
  not tied to a compartment.

A ``<target>`` is either ``<compartment>/*`` (every thread in the compartment)
or one exact thread name. A compartment grant is matched by equality on the
compartment, never by string prefix, so ``client-acme/*`` does not cover
``client-acmecorp.x``.

**Owner compartments.** Compartments listed as owner compartments belong to
the person who runs the relay. A token flagged ``client`` can never hold a
grant that reaches into one; that is refused when the token is issued and
again every time it is presented.

The default compartment is always an owner compartment, whatever the owner
list says: every thread without a ``.`` lands there, which on an existing
relay means every thread written so far. A deployment that really wants
unprefixed threads to be grantable to clients has to say so explicitly
(``default_is_owner=False``) and must then name at least one other owner
compartment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from claude_relay.errors import InvalidInputError
from claude_relay.validation import NAME_PATTERN

SEPARATOR = "."
COMPARTMENT_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_COMPARTMENT_RE = re.compile(COMPARTMENT_PATTERN)
_THREAD_RE = re.compile(NAME_PATTERN)


class Right(StrEnum):
    READ = "read"
    WRITE = "write"
    DIRECT = "direct"


class Capability(StrEnum):
    THREADS_LIST = "threads:list"
    AGENTS_READ = "agents:read"
    AGENTS_WRITE = "agents:write"


_CAPABILITIES = {capability.value: capability for capability in Capability}
_RIGHTS = {right.value: right for right in Right}


def require_compartment(value: str) -> str:
    """Return ``value`` if it is a valid, canonical (lower-case) compartment name."""
    if not _COMPARTMENT_RE.fullmatch(value):
        raise InvalidInputError(
            "invalid compartment: use 1-64 characters from a-z 0-9 _ - "
            "starting with a letter or digit"
        )
    return value


@dataclass(frozen=True)
class CompartmentPolicy:
    """Which compartment unprefixed threads fall into, and which ones are the owner's."""

    default: str
    owners: frozenset[str]
    default_is_owner: bool = True
    """Unless this is explicitly ``False`` the default compartment is added to
    ``owners`` whether or not the caller listed it."""

    def __post_init__(self) -> None:
        if self.default_is_owner:
            # Listing other owner compartments must never take the default
            # compartment off the list: it holds every unprefixed thread.
            object.__setattr__(self, "owners", frozenset(self.owners) | {self.default})
        elif self.default in self.owners:
            raise ValueError("the default compartment is listed as an owner compartment")
        elif not self.owners:
            raise ValueError("a non-owner default compartment needs at least one owner compartment")

    def compartment_of(self, thread: str) -> str:
        head, separator, _ = thread.partition(SEPARATOR)
        return head.casefold() if separator else self.default

    def is_owner_compartment(self, compartment: str) -> bool:
        return compartment.casefold() in self.owners


@dataclass(frozen=True)
class ThreadGrant:
    """One ``read``/``write``/``direct`` grant, on a compartment or on one thread."""

    right: Right
    compartment: str | None
    thread: str | None

    def covers(self, thread: str, policy: CompartmentPolicy) -> bool:
        if self.compartment is not None:
            return policy.compartment_of(thread) == self.compartment
        return self.thread is not None and thread.casefold() == self.thread.casefold()

    def target_compartment(self, policy: CompartmentPolicy) -> str:
        """The compartment this grant reaches into."""
        if self.compartment is not None:
            return self.compartment
        return policy.compartment_of(self.thread or "")


@dataclass(frozen=True)
class Grants:
    """The parsed grant list of one token."""

    thread_grants: tuple[ThreadGrant, ...]
    capabilities: frozenset[Capability]

    def can(self, right: Right, thread: str, policy: CompartmentPolicy) -> bool:
        return any(g.right is right and g.covers(thread, policy) for g in self.thread_grants)

    def in_scope(self, thread: str, policy: CompartmentPolicy) -> bool:
        """True if any grant at all covers the thread."""
        return any(g.covers(thread, policy) for g in self.thread_grants)

    def reaches_owner_compartment(self, policy: CompartmentPolicy) -> bool:
        return any(
            policy.is_owner_compartment(g.target_compartment(policy)) for g in self.thread_grants
        )


def parse_grant(text: str) -> ThreadGrant | Capability:
    """Parse one grant string; anything not in the grammar is rejected."""
    if text in _CAPABILITIES:
        return _CAPABILITIES[text]
    right_text, separator, target = text.partition(":")
    right = _RIGHTS.get(right_text)
    if not separator or right is None:
        raise InvalidInputError(
            "invalid grant: expected read:<target>, write:<target>, direct:<target>, "
            "threads:list, agents:read or agents:write"
        )
    if target.endswith("/*"):
        return ThreadGrant(right, require_compartment(target[:-2]), None)
    if not _THREAD_RE.fullmatch(target):
        raise InvalidInputError(
            "invalid grant target: use <compartment>/* or one exact thread name"
        )
    return ThreadGrant(right, None, target)


def parse_grants(items: list[str]) -> Grants:
    thread_grants: list[ThreadGrant] = []
    capabilities: set[Capability] = set()
    for item in items:
        parsed = parse_grant(item)
        if isinstance(parsed, Capability):
            capabilities.add(parsed)
        else:
            thread_grants.append(parsed)
    return Grants(tuple(thread_grants), frozenset(capabilities))
