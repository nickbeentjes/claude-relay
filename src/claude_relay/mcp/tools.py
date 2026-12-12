"""The MCP tool registry.

Each tool declares its argument model, who may call it, and a handler. The
JSON schema advertised to clients is generated from the argument model, and
the README tool table is generated from this registry, so the three cannot
drift apart.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from claude_relay.auth import Principal
from claude_relay.backends import MemoryBackend
from claude_relay.errors import NotFoundError
from claude_relay.routes.deps import parse_since
from claude_relay.scopes import Capability
from claude_relay.services import Services
from claude_relay.spawn import SpawnModel
from claude_relay.storage.messages import BROADCAST
from claude_relay.storage.transcript import TurnRole
from claude_relay.validation import MessageFilename, Name

ArgsT = TypeVar("ArgsT", bound=BaseModel)


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class NoArgs(_Args):
    pass


class ReadThreadArgs(_Args):
    thread: Name
    since: str | None = Field(
        default=None, description="ISO 8601 with offset; only messages after this"
    )
    limit: int = Field(default=20, ge=1, le=100, description="newest messages kept")
    full: bool = Field(default=True, description="false returns headers without content")


class ReadMessageArgs(_Args):
    thread: Name
    filename: MessageFilename


class PostMessageArgs(_Args):
    thread: Name
    content: str = Field(min_length=1)
    sender: Name | None = Field(
        default=None, alias="from", description="your identifier (owner token only)"
    )
    to: str = Field(
        default=BROADCAST,
        pattern=r"^(\*|[A-Za-z0-9][A-Za-z0-9._-]{0,63})$",
        description="recipient identifier, or * for everyone on the thread",
    )
    in_reply_to: MessageFilename | None = None


class SpawnArgs(_Args):
    directory: str = Field(min_length=1, max_length=4096)
    task: str = Field(min_length=1)
    requested_by: Name
    model: SpawnModel = SpawnModel.SONNET
    name: Name | None = None


class MemorySearchArgs(_Args):
    q: str = Field(min_length=1, max_length=1000)


class MemoryLogTurnArgs(_Args):
    role: TurnRole
    content: str = Field(min_length=1, max_length=100_000)


@dataclass(frozen=True)
class Tool(Generic[ArgsT]):
    name: str
    description: str
    arguments: type[ArgsT]
    owner_only: bool
    handler: Callable[[Services, Principal, ArgsT], Awaitable[dict[str, Any]]]
    capability: Capability | None = None
    """A scoped token must hold this to see or call the tool."""

    def available_to(self, principal: Principal) -> bool:
        if principal.is_owner:
            return True
        return not self.owner_only and (self.capability is None or principal.has(self.capability))

    def describe(self) -> dict[str, Any]:
        """The tool as advertised in ``tools/list``."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.arguments.model_json_schema(by_alias=True),
        }

    async def call(
        self, services: Services, principal: Principal, raw: dict[str, Any]
    ) -> dict[str, Any]:
        return await self.handler(services, principal, self.arguments.model_validate(raw))


async def _list_threads(services: Services, principal: Principal, _: NoArgs) -> dict[str, Any]:
    return {"threads": [t.to_dict() for t in services.threads.list_threads(principal)]}


async def _read_thread(
    services: Services, principal: Principal, args: ReadThreadArgs
) -> dict[str, Any]:
    page = services.threads.list_messages(
        principal, args.thread, since=parse_since(args.since), limit=args.limit
    )
    return {
        "thread": args.thread,
        "count": len(page.messages),
        "omitted_older": page.omitted_older,
        "messages": [m.to_dict(include_body=args.full) for m in page.messages],
    }


async def _read_message(
    services: Services, principal: Principal, args: ReadMessageArgs
) -> dict[str, Any]:
    return services.threads.read(principal, args.thread, args.filename).to_dict()


async def _post_message(
    services: Services, principal: Principal, args: PostMessageArgs
) -> dict[str, Any]:
    message = services.threads.post(
        principal,
        args.thread,
        sender=args.sender,
        recipient=args.to,
        body=args.content,
        in_reply_to=args.in_reply_to,
    )
    return message.to_dict(include_body=False)


async def _agents_active(services: Services, principal: Principal, _: NoArgs) -> dict[str, Any]:
    records = services.agent_access.list(principal, active=True)
    return {"count": len(records), "agents": [r.to_dict() for r in records]}


async def _spawn(services: Services, _: Principal, args: SpawnArgs) -> dict[str, Any]:
    return await services.spawns.start(
        directory=args.directory,
        task=args.task,
        model=args.model,
        requested_by=args.requested_by,
        name=args.name,
    )


def _memory(services: Services) -> MemoryBackend:
    if services.memory is None:
        raise NotFoundError("no memory backend is configured")
    return services.memory


async def _memory_search(
    services: Services, _: Principal, args: MemorySearchArgs
) -> dict[str, Any]:
    return await _memory(services).search(args.q)


async def _memory_log_turn(
    services: Services, _: Principal, args: MemoryLogTurnArgs
) -> dict[str, Any]:
    return await _memory(services).log_turn(args.role.value, args.content)


THREAD_TOOLS: tuple[Tool[Any], ...] = (
    Tool(
        "relay_list_threads",
        "List the threads this token can see, with message counts and last activity.",
        NoArgs,
        False,
        _list_threads,
        Capability.THREADS_LIST,
    ),
    Tool(
        "relay_read_thread",
        "Read messages in a thread, oldest first. Pass `since` (the timestamp of the last "
        "message you saw) to get only newer ones.",
        ReadThreadArgs,
        False,
        _read_thread,
    ),
    Tool(
        "relay_read_message",
        "Read one message in full by thread and filename.",
        ReadMessageArgs,
        False,
        _read_message,
    ),
    Tool(
        "relay_post_message",
        "Post a Markdown message to a thread.",
        PostMessageArgs,
        False,
        _post_message,
    ),
)
AGENTS_TOOL: Tool[Any] = Tool(
    "relay_agents_active",
    "List agents that sent a heartbeat inside the active window.",
    NoArgs,
    False,
    _agents_active,
    Capability.AGENTS_READ,
)
SPAWN_TOOL: Tool[Any] = Tool(
    "relay_spawn",
    "Start a Claude Code process on the relay host in a directory inside the configured "
    "spawn roots. Registered only when spawning is enabled.",
    SpawnArgs,
    True,
    _spawn,
)
MEMORY_TOOLS: tuple[Tool[Any], ...] = (
    Tool(
        "memory_search",
        "Search the configured memory backend. Registered only when one is configured.",
        MemorySearchArgs,
        True,
        _memory_search,
    ),
    Tool(
        "memory_log_turn",
        "Log a conversation turn to the configured memory backend. Registered only when "
        "one is configured.",
        MemoryLogTurnArgs,
        True,
        _memory_log_turn,
    ),
)
ALL_TOOLS: tuple[Tool[Any], ...] = (*THREAD_TOOLS, AGENTS_TOOL, SPAWN_TOOL, *MEMORY_TOOLS)


def registered_tools(services: Services) -> list[Tool[Any]]:
    """Tools this relay instance offers, given its configuration."""
    tools: list[Tool[Any]] = [*THREAD_TOOLS, AGENTS_TOOL]
    if services.spawns.enabled:
        tools.append(SPAWN_TOOL)
    if services.memory is not None:
        tools.extend(MEMORY_TOOLS)
    return tools


def tools_for(services: Services, principal: Principal) -> list[Tool[Any]]:
    """Tools the caller may see and call, given its scope and capabilities."""
    return [tool for tool in registered_tools(services) if tool.available_to(principal)]


def markdown_table() -> str:
    """The tool list as a Markdown table, used for the README."""
    lines = ["| Tool | Scope | Arguments | Description |", "| --- | --- | --- | --- |"]
    for tool in ALL_TOOLS:
        schema = tool.arguments.model_json_schema(by_alias=True)
        required = set(schema.get("required", []))
        arguments = ", ".join(
            f"`{name}`" if name in required else f"`{name}`?"
            for name in schema.get("properties", {})
        )
        if tool.owner_only:
            scope = "owner"
        elif tool.capability is None:
            scope = "owner, token"
        else:
            scope = f"owner, token with `{tool.capability.value}`"
        lines.append(f"| `{tool.name}` | {scope} | {arguments or '-'} | {tool.description} |")
    return "\n".join(lines)
