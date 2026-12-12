"""The set of collaborating objects one running relay is made of."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from claude_relay.access import AgentAccess, ThreadAccess
from claude_relay.audit import AuditLog
from claude_relay.auth import Authenticator
from claude_relay.backends import MemoryBackend
from claude_relay.config import Settings
from claude_relay.spawn import SpawnManager
from claude_relay.storage.agents import AgentRegistry
from claude_relay.storage.messages import MessageStore
from claude_relay.storage.records import IdeaStore, QuestionStore
from claude_relay.storage.transcript import TranscriptStore
from claude_relay.timeutil import Clock, utc_now
from claude_relay.tokens import TokenStore


@dataclass(frozen=True)
class Services:
    settings: Settings
    authenticator: Authenticator
    audit: AuditLog
    messages: MessageStore
    threads: ThreadAccess
    agents: AgentRegistry
    agent_access: AgentAccess
    transcript: TranscriptStore
    questions: QuestionStore
    ideas: IdeaStore
    spawns: SpawnManager
    memory: MemoryBackend | None


def build_services(
    settings: Settings,
    *,
    clock: Clock = utc_now,
    spawn_env: Mapping[str, str] | None = None,
    memory_transport: httpx.AsyncBaseTransport | None = None,
) -> Services:
    """Wire the stores together. ``clock`` and the transports exist for tests."""
    data = settings.data_dir
    policy = settings.compartments
    audit = AuditLog(settings.audit_file, clock)
    messages = MessageStore(data / "threads", clock, settings.max_message_bytes)
    agents = AgentRegistry(data / "agents", clock, settings.active_window)
    tokens = TokenStore(settings.tokens_file, clock, policy, agents)
    return Services(
        settings=settings,
        authenticator=Authenticator(settings.owner_token, tokens, clock),
        audit=audit,
        messages=messages,
        threads=ThreadAccess(messages, policy, audit),
        agents=agents,
        agent_access=AgentAccess(agents, audit, tokens),
        transcript=TranscriptStore(data / "transcript", clock, settings.max_message_bytes),
        questions=QuestionStore(data / "questions", clock),
        ideas=IdeaStore(data / "ideas", clock),
        spawns=SpawnManager(
            settings.spawn, data / "spawns", clock, settings.max_message_bytes, spawn_env
        ),
        memory=(
            MemoryBackend(settings.memory_url, settings.memory_token, memory_transport)
            if settings.memory_url is not None
            else None
        ),
    )
