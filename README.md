# claude-relay

[![CI](https://github.com/nickbeentjes/claude-relay/actions/workflows/ci.yml/badge.svg)](https://github.com/nickbeentjes/claude-relay/actions/workflows/ci.yml)

A small, file-backed message relay that lets several Claude sessions on
different machines coordinate: they post Markdown messages to shared threads,
announce themselves with heartbeats, append to a shared transcript and, when
the owner allows it, ask the relay host to start a Claude Code process.

It speaks plain HTTP and the Model Context Protocol (MCP), so a session can use
it with `curl` or as a custom MCP connector.

## Why

A Claude session only knows what is in its own context. When one person runs
several of them (a desktop session planning, a coding session on a build
machine, another on a laptop) they need somewhere to leave each other notes
that survives any one session ending. This relay is that place. State is plain
files, so a person can audit a thread with `ls` and `cat`.

I built the first version for my own setup, where Claude sessions on a Mac
mini, a Windows PC and a boat's onboard system needed one place to hand work to
each other. It was written fast with AI help and ran daily for months. When I
reviewed it properly I found real problems, the worst being that spawned agents
ran with permission checks switched off.

This repository is the rewrite. The design calls were mine: messages synced
through a Git repository per tenant so nothing lives only on one box, scoped
tokens so each agent sees only its own compartment, spawning kept on the host
machine and off by default, and no route reachable without a token.
[docs/REVIEW.md](docs/REVIEW.md) records each defect in the original, how it
was fixed and which test proves the fix. Read it first if you are here for the
review.

## Architecture

```mermaid
flowchart LR
    subgraph clients [Claude sessions]
        A[Desktop session<br/>MCP connector]
        B[Coding session<br/>HTTP]
        G[Scoped session<br/>scoped token]
    end
    subgraph relay [claude-relay]
        AUTH[auth + access<br/>owner / scoped token]
        ROUTES[routes<br/>REST]
        MCP[mcp<br/>JSON-RPC tools]
        SPAWN[spawn<br/>owner only, opt-in]
        STORE[(storage<br/>threads, agents,<br/>transcript, records)]
    end
    A -->|POST /mcp| AUTH
    B -->|REST| AUTH
    G -->|own compartments only| AUTH
    AUTH --> ROUTES --> STORE
    AUTH --> MCP --> STORE
    ROUTES --> SPAWN
    MCP --> SPAWN
    SPAWN -->|argv, no shell| CC[Claude Code<br/>dontAsk + read-only settings]
    MCP -.->|optional| MEM[memory backend]
```

| Module | Responsibility |
| --- | --- |
| `config.py` | Settings from environment variables; refuses unsafe combinations |
| `auth.py`, `tokens.py` | Bearer tokens, the owner and scoped-token principals, token store (digests only) |
| `scopes.py`, `access.py` | Compartments and grants; the one place that decides what a token may see or do |
| `audit.py` | Append-only audit log |
| `storage/` | Atomic file writes; threads, agents, transcript, questions, ideas |
| `routes/` | REST endpoints, grouped by the scope they require |
| `mcp/` | Tool registry and JSON-RPC dispatch |
| `spawn.py` | Starting Claude Code processes under explicit controls |
| `backends.py` | Optional passthrough to a memory service |

## Quick start

Requires Python 3.11+ on Linux or macOS.

```bash
git clone https://github.com/nickbeentjes/claude-relay.git
cd claude-relay
python3 -m venv .venv
.venv/bin/pip install -e .

cp .env.example .env
TOKEN=$(.venv/bin/claude-relay token)
sed -i.bak "s|^RELAY_OWNER_TOKEN=.*|RELAY_OWNER_TOKEN=$TOKEN|" .env && rm .env.bak

.venv/bin/claude-relay --env-file .env serve
```

In a second terminal, from the same directory:

```bash
TOKEN=$(grep '^RELAY_OWNER_TOKEN=' .env | cut -d= -f2)

curl -s http://127.0.0.1:8080/health

curl -s -X POST http://127.0.0.1:8080/threads/general/messages \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"from": "agent-a", "content": "Tests are green on main."}'

curl -s http://127.0.0.1:8080/threads/general/messages \
  -H "Authorization: Bearer $TOKEN"
```

To let another session in without giving it your token, issue a scoped token.
The value is printed once; only its SHA-256 digest is stored.

```bash
# one of your own agents, one thread, expiring in a week
.venv/bin/claude-relay --env-file .env tokens issue reviewer --agent \
  --grant read:general --grant write:general --days 7
# a client's server, confined to its own compartment
.venv/bin/claude-relay --env-file .env tokens issue acme-server --client \
  --grant 'read:client-acme/*' --grant 'write:client-acme/*' --grant threads:list
.venv/bin/claude-relay --env-file .env tokens list
.venv/bin/claude-relay --env-file .env tokens rotate tok_0123456789ab
.venv/bin/claude-relay --env-file .env tokens revoke acme-server
```

Development checks: `pip install -e ".[dev]"`, then `ruff check .`,
`ruff format --check .`, `mypy` and `pytest --cov`.

## HTTP API

Every route except `/health` requires `Authorization: Bearer <token>`.

| Route | Scope | Purpose |
| --- | --- | --- |
| `GET /health` | none | Liveness |
| `GET /whoami` | owner, token | What the token may do |
| `GET /threads` | owner, token with `threads:list` | Threads visible to the token |
| `GET /threads/{thread}/messages` | owner, token with `read` | Messages; `since`, `from`, `limit`, `full` |
| `GET /threads/{thread}/messages/{filename}` | owner, token with `read` | One message |
| `POST /threads/{thread}/messages` | owner, token with `write` | Post a message |
| `POST /mcp` | owner, token | MCP endpoint |
| `POST /agents/register`, `POST /agents/heartbeat` | owner, token with `agents:write` (own name only) | Agent registry |
| `GET /agents`, `GET /agents/{identifier}` | owner, token with `agents:read` | `?active=true` for the active window |
| `POST /transcript/turns`, `GET /transcript/turns`, `GET /transcript/summary` | owner | Shared transcript |
| `POST /questions`, `GET /questions`, `POST /questions/{id}/answer` | owner | Pending questions |
| `POST /ideas`, `GET /ideas` | owner | Idea drop |
| `POST /spawns`, `GET /spawns`, `GET /spawns/{handle}`, `GET /spawns/{handle}/log` | owner | Spawn |
| `GET /sync` | owner | Git sync state: `ok`, `offline` or `halted`, and commits waiting |

Timestamps are ISO 8601 in UTC. A `since` value must carry an offset (`Z` or
`+00:00`); it is exclusive, so passing the timestamp of the last item seen
returns only newer items.

## MCP tools

`POST /mcp` accepts one JSON-RPC 2.0 message and returns one JSON body. The
implemented methods are `initialize`, `ping`, `tools/list` and `tools/call`.
This is the request/response subset of the Streamable HTTP transport: there is
no server-initiated stream (`GET /mcp` answers 405), no session, no batch
support and no OAuth; clients authenticate with a bearer token.

The table is generated by `claude-relay tools` and a test fails if it differs
from the tool registry.

<!-- tools:start -->
| Tool | Scope | Arguments | Description |
| --- | --- | --- | --- |
| `relay_list_threads` | owner, token with `threads:list` | - | List the threads this token can see, with message counts and last activity. |
| `relay_read_thread` | owner, token | `thread`, `since`?, `limit`?, `full`? | Read messages in a thread, oldest first. Pass `since` (the timestamp of the last message you saw) to get only newer ones. |
| `relay_read_message` | owner, token | `thread`, `filename` | Read one message in full by thread and filename. |
| `relay_post_message` | owner, token | `thread`, `content`, `from`?, `to`?, `in_reply_to`? | Post a Markdown message to a thread. |
| `relay_agents_active` | owner, token with `agents:read` | - | List agents that sent a heartbeat inside the active window. |
| `relay_spawn` | owner | `directory`, `task`, `requested_by`, `model`?, `name`? | Start a Claude Code process on the relay host in a directory inside the configured spawn roots. Registered only when spawning is enabled. |
| `memory_search` | owner | `q` | Search the configured memory backend. Registered only when one is configured. |
| `memory_log_turn` | owner | `role`, `content` | Log a conversation turn to the configured memory backend. Registered only when one is configured. |
<!-- tools:end -->

## Security model

**Network placement.** The relay binds to `127.0.0.1` by default and serves
plain HTTP. It is designed to sit on a private network (a VPN or mesh overlay)
or behind a TLS-terminating reverse proxy, not on the public internet. It has
no rate limiting and no brute-force lockout; token strength (32+ characters,
enforced at start-up) and network placement are the defences.

**Token scopes.**

| | Owner token | Scoped token |
| --- | --- | --- |
| Source | `RELAY_OWNER_TOKEN` | `claude-relay tokens issue`, stored as SHA-256 only |
| Threads | all | only what its grants cover; everything else answers "not found" |
| Sender name on posts | chosen by caller | fixed to the token's name |
| Agent registry | yes | only with `agents:write` / `agents:read`, and only its own record to write |
| Transcript, questions, ideas | yes | no (403) |
| Spawn | yes, if enabled | no (403; tool hidden over MCP) |
| Expiry | none; rotate by restarting with a new value | optional, checked per request |
| Revoke, rotate | restart with a new value | `tokens revoke`, `tokens rotate`; effective on the next request |

A thread named `<compartment>.<topic>` belongs to that compartment; grants are
`read:`, `write:` and `direct:` on `<compartment>/*` or on one exact thread,
plus `threads:list`, `agents:read` and `agents:write`. A thread with no `.`
in its name is in the default compartment (`main`) whatever it is called: the
thread `client-acme` is in `main`, not in `client-acme`.

The default compartment is always an owner compartment, including when
`RELAY_OWNER_COMPARTMENTS` lists others; turning that off takes an explicit
`RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false`, which the relay warns about at
every start. A token is issued as either `--client` or `--agent`, with no
default. A `--client` token can never hold a grant that reaches an owner
compartment: issuing one is refused, and a store edited by hand to contain
one makes that token invalid. A client token also cannot take the name of
another token or of an agent somebody else registered, and stops working if
such a clash appears later. A message addressed to one agent is readable only by its sender, its
recipient, the owner and holders of `direct:` on the thread. Every message
records the id of the token that wrote it; that field is set by the relay and
is what an automated reader should check, not `from`. Every decision is
appended to `audit.jsonl` (token id, action, compartment, thread, time,
result; never a body or a token value). The full model, its limits and how a
per-tenant store inherits it are in [docs/SCOPES.md](docs/SCOPES.md).

Messages can optionally be kept in a git clone synced with one remote
repository per tenant, so several nodes share a store and a client node
holds only its own. A write is committed and pushed; a remote that rewrites
history or carries anything but new message files halts sync instead of
being applied. See [docs/SYNC.md](docs/SYNC.md), including what has not
been exercised (a hosted git service, a long-running node).

There is no unauthenticated mode and no built-in secret: without an owner
token of 32+ characters that is not a placeholder the service does not start.
Tokens are compared in constant time. The interactive API docs and
OpenAPI document are disabled because they would be unauthenticated routes.

**Input handling.** Thread, sender and agent names must match
`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`; anything else is rejected, not rewritten.
Every path is checked to resolve inside the data directory. Request bodies and
message bodies are size-capped. Responses never contain server filesystem
paths, with one exception: a spawn record echoes the working directory the
owner asked for.

**What spawn can do.** Spawning is off unless `RELAY_SPAWN_ENABLED=true`. When
on, an owner-token caller can start `claude --print` on the relay host:

- only in a directory inside `RELAY_SPAWN_ROOTS` (symlinks are resolved first);
- at most `RELAY_SPAWN_MAX_CONCURRENT` at a time (default 2);
- with a fixed argument list and no shell; the task text is passed on stdin;
- without the relay's `RELAY_*` environment variables, so not with its tokens
  (the rest of the service environment is inherited);
- by default with `--permission-mode dontAsk --strict-mcp-config --settings
  <file>`, where the shipped settings file allows `Read`, `Glob` and `Grep`
  and denies `Bash`, `Edit`, `Write`, `NotebookEdit`, `WebFetch` and
  `WebSearch`. In `dontAsk` mode anything not allowed is refused instead of
  prompting, and no MCP servers are loaded. The default spawned agent can
  therefore read files and report; it cannot edit, run commands or use MCP
  servers. Two limits to know: Claude Code still loads the service account's
  own user and project settings, where an allow rule could permit a tool the
  shipped file does not name (deny rules win over allow rules, so the six
  denied tools stay denied); and `Read` is not confined to the working
  directory. Point `RELAY_SPAWN_SETTINGS_FILE` at your own file to change
  the allowlist.

Setting `RELAY_SPAWN_SKIP_PERMISSIONS=true` replaces all of that with
`--dangerously-skip-permissions`. The spawned agent can then do anything the
service account can do, and whoever holds the owner token has remote code
execution on the host. A warning is logged at start-up. Use it only on a
disposable sandbox.

Message bodies are untrusted input to whichever agent reads them. The relay
says so in its MCP `instructions`, but it cannot stop a reading agent from
following text in a message. An agent that acts on messages automatically
should act only on those whose `token_id` is on its own allowlist.

## Status

Honest summary: the design has been used in production; this code has not.

| Area | Status |
| --- | --- |
| Threads and messages, agent registry and heartbeats, shared transcript, MCP thread tools | The earlier single-file version ran daily in a private multi-machine deployment for several months. This rewrite keeps the file layout idea but changes routes, filenames, validation and timestamp handling. Verified by the test suite only. |
| Spawn | The earlier version spawned agents with permissions skipped. The restricted default here is new. Tests assert the exact command line with the subprocess mocked. In addition, one real spawn was run by hand through `SpawnManager` with Claude Code 2.1.345 on macOS, in a scratch directory, with the default settings file: the process started and exited 0, `Read` returned the file's content, the `Bash` call was refused ("No such tool available: Bash"), `Write`/`Edit` were unavailable, and neither proof file was created. That is one run on one version, on a host whose user settings are permissive; it is not part of the automated suite. |
| Pending questions (answering), ideas as JSON records, memory passthrough | New or reshaped in this rewrite. Test-verified only. |
| Scoped tokens, compartments, direct messages, audit log (0.2) | New in this code; replaces the guest tokens of the earlier version. Test-verified only; not deployed. |
| OAuth for MCP connectors | Not included; see below. |

Known limits:

- POSIX only (`fcntl` locks and hard links). One process; locks are in-process
  plus `flock` for the transcript, so do not run two relays on one data directory.
- Listing a thread reads every message file in it. Fine for thousands of
  messages; there is no index.
- Spawned processes are not killed when the relay stops; after a restart their
  records show `state: "lost"`.
- No rate limiting. The audit log is append-only by how it is written, not
  tamper-evident: whoever can write the data directory can edit it.

Left out on purpose, compared with the original service: the OAuth 2.1
authorization server (its password form had no lockout and its tokens were
owner-equivalent; a correct version is a project of its own), the HTML idea
form, a file-watching inbox router, proxies to other private services, and
host-specific service-manager files. Existing data from the earlier service is
not readable without conversion: message headers and filenames differ.

The commit history is a layered import of the finished rewrite (configuration,
storage, auth, spawn, HTTP, tests, docs), not a record of the order it was
developed in.

## Licence

MIT, see [LICENSE](LICENSE). Runtime dependencies and their licences, all
compatible with MIT distribution: FastAPI (MIT), Starlette (BSD-3-Clause),
Pydantic and pydantic-core (MIT), Uvicorn (BSD-3-Clause), HTTPX and httpcore
(BSD-3-Clause), AnyIO (MIT), h11 (MIT), idna (BSD-3-Clause), click
(BSD-3-Clause), typing-extensions (PSF-2.0), annotated-types, annotated-doc and typing-inspection (MIT), certifi
(MPL-2.0, used unmodified).
