# Scoped access

How claude-relay decides what a token may see and do. The code is in
`scopes.py` (grammar), `tokens.py` (store), `auth.py` (who is calling),
`access.py` (every decision) and `audit.py` (the record). The tests are in
`tests/test_scopes.py`.

## Tokens

There are two kinds of caller.

- **Owner**: the value of `RELAY_OWNER_TOKEN`. Unrestricted. Its token id is
  the literal `owner`.
- **Scoped token**: issued with `claude-relay tokens issue`. One per agent or
  client.

A scoped token is `crt_` followed by 32 random bytes, URL-safe encoded. It is
printed once at issue or rotation. The store, `tokens.json`, holds one record
per token:

| Field | Meaning |
| --- | --- |
| `id` | `tok_` + 12 hex characters. Stable across rotation. Safe to log. |
| `name` | Unique. The sender name on everything the token posts. |
| `digest` | SHA-256 of the token value. The value itself is never stored. |
| `client` | True for a token held by someone outside the owner's own agents. |
| `grants` | 1 to 64 grant strings, see below. |
| `created_at`, `expires_at`, `rotated_at` | UTC. Expiry is optional. |

The store is read again on every request, so revocation and rotation take
effect on the next request without a restart. If the file is unreadable, has
an unknown version, or any record in it fails validation (including a grant
outside the grammar), no scoped token is accepted; the owner token still
works.

Administration is by CLI only (`tokens issue | list | revoke | rotate`).
There is no HTTP route or MCP tool that creates or changes a token, so no
token can widen itself or mint another. `list` shows ids, names, kind,
grants, expiry and last use (taken from the audit log); never a value.

## Compartments

Threads are flat directories. A thread's compartment is derived from its
name:

- `client-acme.invoices` is in compartment `client-acme` (the text before the
  first `.`, case-folded);
- a name without a `.` is in the default compartment
  (`RELAY_DEFAULT_COMPARTMENT`, default `main`).

Compartment names are lower-case ASCII, `[a-z0-9][a-z0-9_-]{0,63}`.
`RELAY_OWNER_COMPARTMENTS` lists the compartments that belong to the owner;
if unset it is the default compartment alone.

Matching is equality on the derived compartment, never a string prefix:
`client-acme/*` does not cover `client-acmecorp.x`, `client-acme-x.y`, or
the thread called `client-acme`.

## Grants

| Grant | Allows |
| --- | --- |
| `read:<target>` | Read messages in the target |
| `write:<target>` | Post to the target |
| `direct:<target>` | Also read direct messages addressed to others, in threads the token can read |
| `threads:list` | List the threads the token can read |
| `agents:write` | Register and heartbeat under the token's own name |
| `agents:read` | Read the agent registry (a client token sees only its own record) |

`<target>` is `<compartment>/*` or one exact thread name (compared
case-folded, because the supported filesystems may fold case).

## Not found, not forbidden

For a thread no grant of the token covers, every operation (list messages,
read one message, post) raises the same "thread not found" or "message not
found" that a missing thread raises. The decision uses only the token and the
requested name and is taken before any file is touched, so the answer cannot
differ by whether the thread exists, how many messages it has, or whether the
filename is real. Thread listing only visits threads the token can read.

Inside a compartment the token can see, lacking the specific right is a plain
403; that answer too is independent of whether the thread exists.

What "identical" means here, precisely: the same status, body and headers,
produced by the same code path with no storage access. What it does not
mean: this is not a constant-time implementation in the cryptographic sense,
and no timing measurement has been made. A caller also learns nothing new
from the fact that names outside its grants answer "not found", since it
knows its own grants (`GET /whoami`).

## Direct messages

A message whose `to` is not `*` is direct. It is returned only to:

- the token that wrote it (matched by token id, not by `from`);
- the token whose name equals `to`;
- a token holding `direct:` on the thread;
- the owner.

To everyone else it does not exist: it is absent from listings, from `count`
and `omitted_older`, from the thread's `message_count` and `last_activity`,
and reading it by filename gives the same answer as a filename that was
never used. The reader still needs `read` on the thread; `direct:` alone
reads nothing.

## Client tokens

A token flagged `client` can never hold a grant that reaches an owner
compartment, by wildcard or by exact thread name. This is enforced twice:

1. at issue time the CLI refuses;
2. on every request the authenticator re-checks the stored record against
   the current owner-compartment list, and a client record that reaches an
   owner compartment is not accepted at all (it is logged by id).

The second check covers a store edited by hand, and a compartment that
became an owner compartment after the token was issued.

## Identity on messages and agents

The relay writes `token_id` into the header of each message and each agent
record from the authenticated caller. It is not an input field: a request
that supplies one is rejected, and a `token_id:` line inside a message body
stays in the body. A scoped token posts only under its own name and can
register or heartbeat only its own name.

An automated reader (a listener that runs commands, for example) should act
only on messages whose `token_id` is on its own allowlist, and treat `from`
as a label. Messages written before this field existed have `token_id: null`
and should be treated as unattributed.

## Audit log

`audit.jsonl`, one JSON object per line, mode 600, opened with `O_APPEND`
under a lock and fsynced:

```json
{"ts": "...", "token_id": "tok_...", "action": "thread.read", "compartment": "main", "thread": "plans", "result": "not_found"}
```

It records allowed and refused thread, message and agent operations, failed
authentication (`token_id: null`), every use of an owner-only route or tool,
and CLI token administration (`admin-cli`). It never holds a message body or
a token value, and a tool name is logged only if it is a registered tool.
The relay never rewrites or truncates the file. That makes it append-only in
practice, not tamper-evident: anyone who can write the data directory can
edit it. Rotation of the file is left to the operator.

## Secrets

There is no default secret. The relay refuses to start unless
`RELAY_OWNER_TOKEN` is at least 32 characters, has no whitespace, has at
least 10 distinct characters and contains none of a list of placeholder
fragments (`changeme`, `letmein`, `example`, ...). The check is a guard
against shipping a default, not a strength meter.

## Per-tenant stores

A later step gives each client its own git repository for its threads, so a
client machine never holds another tenant's data. This model was chosen so
that step inherits it unchanged:

- **One compartment maps to one repository.** The compartment is already the
  unit of every grant, and it is derived from the thread name alone, so the
  storage layer can route `client-acme.*` to a different root without the
  access layer changing. `CompartmentPolicy` is the single place that mapping
  lives.
- **A client node holds one credential.** It needs a relay token scoped to
  its compartment and push access to its own repository, nothing else. The
  `client` rule guarantees the relay token cannot be widened to an owner
  compartment even by mistake.
- **Decisions do not depend on storage.** `ThreadAccess` decides from token
  and name before touching files, so the "not found" behaviour is the same
  whether the compartment is a local directory or a repository that is not
  checked out on this node.
- **State that must not replicate stays local.** `tokens.json`, `audit.jsonl`
  and the agent registry live in the relay's data directory, outside any
  tenant repository.

One thing does not carry over by itself and must be designed in that step:
`token_id` in a message header is trustworthy because only the relay writes
message files. Once a tenant can push commits to its repository directly, a
header in that repository proves only "someone with push access to this
tenant's repository". A reader must then trust `token_id` per repository
(messages arriving through the relay API) or verify the commit's origin, and
must never let a header in a client repository claim an owner identity.

## Not covered

- No rate limiting or lockout; a wrong token costs one SHA-256 and a compare.
- No OAuth. If it is added, its tokens must be scoped tokens from this store,
  never owner-equivalent.
- Transcript, questions, ideas and spawn remain owner-only and are not
  compartmented.
- Grants are per token, not per message: anyone with `write` on a thread can
  address a direct message to any name.
- Two thread names that differ only in case are one compartment and, on a
  case-insensitive filesystem, one directory.
