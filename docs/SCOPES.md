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
| `name` | Unique, ignoring case. The sender name on everything the token posts and the name direct messages to it are addressed to. See "Names" below. |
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
grants, expiry and last use (taken from the audit log); never a value. A
token the relay is currently refusing (see "Client tokens" and "Names") is
marked `REFUSED:` with the reason.

`tokens issue` takes exactly one of `--client` and `--agent`. There is no
default: a token issued for a client without the client flag would be free
of the client rules below, so the kind has to be stated every time.

## Compartments

Threads are flat directories. A thread's compartment is derived from its
name:

- `client-acme.invoices` is in compartment `client-acme` (the text before the
  first `.`, case-folded);
- a name without a `.` is in the default compartment
  (`RELAY_DEFAULT_COMPARTMENT`, default `main`).

Compartment names are lower-case ASCII, `[a-z0-9][a-z0-9_-]{0,63}`.

Matching is equality on the derived compartment, never a string prefix:
`client-acme/*` does not cover `client-acmecorp.x`, `client-acme-x.y`, or
the thread called `client-acme`.

**A thread with no `.` in its name is in the default compartment, whatever
it is called.** The thread `client-acme` is not in the compartment
`client-acme`; it is in `main`, next to every other unprefixed thread, and a
token holding `read:client-acme/*` cannot see it. Only `client-acme.<topic>`
is in `client-acme`. When you create a thread for a client, put the
compartment and a `.` in front of the name.

### Owner compartments

`RELAY_OWNER_COMPARTMENTS` lists compartments that belong to the owner
(comma-separated; an entry that is not a valid compartment name is a
start-up error, it is not skipped).

**The default compartment is always an owner compartment**, whether or not
it is in that list. `RELAY_OWNER_COMPARTMENTS=hq` gives the owner
compartments `hq` and `main`. The reason: every unprefixed thread is in the
default compartment, and on a relay that existed before compartments that is
every thread there is. If listing `hq` took `main` off the list, a client
token could be issued `read:main/*` and read all of it.

A deployment that really wants unprefixed threads to be grantable to clients
must opt out explicitly:

```
RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false
RELAY_OWNER_COMPARTMENTS=hq
```

- only a spelled-out false value (`false`, `no`, `off`, `0`) opts out; unset
  or empty means owner; any other value is a start-up error;
- the opt-out needs at least one owner compartment in
  `RELAY_OWNER_COMPARTMENTS`, and that list must not name the default
  compartment (both are start-up errors);
- the relay logs a warning every time it starts, and the token CLI prints
  the same warning on every command.

`CompartmentPolicy` applies the rule itself, not only the settings loader:
constructing a policy with `owners={"hq"}` yields the owners `{"hq",
"main"}` unless `default_is_owner=False` is passed.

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
compartment, by wildcard or by exact thread name. Because the default
compartment is an owner compartment, that includes `main/*` and every
unprefixed thread name. This is enforced twice:

1. at issue time the CLI refuses;
2. on every request the authenticator re-checks the stored record against
   the current owner-compartment list, and a client record that reaches an
   owner compartment is not accepted at all (it is logged by id).

The second check covers a store edited by hand, and a compartment that
became an owner compartment after the token was issued.

## Names

Direct messages are addressed by name, and a token posts under its name, so
a name has to mean one party. Three rules keep a client from holding a name
that belongs to someone on the owner's side:

1. **No two tokens share a name**, compared ignoring case (`Agent` and `agent`
   are the same agent-record file on a case-insensitive filesystem).
2. **A client token cannot be issued under a name that is already an agent
   identifier in the registry**, again ignoring case. This holds whoever
   registered the agent and also when the agent's record file is unreadable:
   an unreadable record is not proof that the name is free.
3. **Nobody but the client token itself can register an agent under a client
   token's name.** The owner gets `409` with the token id in the message.

All three are checked again on every request. A client token is refused
outright (it does not authenticate, and the refusal is logged by token id)
while

- another token in the store has the same name, or
- the registry holds an agent record under its name that it did not write
  itself (the record's `token_id` is not the token's id).

Refusing the whole token, not only the direct messages, is deliberate. A
client that shares a name with an owner-side agent could also post as that
name and, with `agents:write`, overwrite that agent's registry record.

What happens in each order of events:

| First | Then | Result |
| --- | --- | --- |
| Agent `x` is registered | `tokens issue x --client` | Refused: "already an agent identifier". |
| Client token `x` exists | The owner registers agent `x` through the API | Refused with 409. The client keeps working. |
| Client token `x` exists | A record for agent `x` appears on disk some other way (copied in, written by an older version, synced) | The client token stops authenticating until the record is removed or the token is revoked. `tokens list` shows it as `REFUSED`. |
| Client token `x` exists and has registered itself | Nothing else | Works: the record carries the token's own id. |
| Client token `x` is revoked after registering itself | `tokens issue x --client` again | Refused: the old record is still an agent identifier. Rotate instead of revoking (rotation keeps the id), or delete `agents/x.json` first. |

`tokens rotate` applies the same check and refuses to rotate a client token
that is currently refused. There is no rename: a token's name is fixed when
it is issued.

What these rules do not cover: an owner-side agent that posts through the
owner token and never registers has no record for rule 2 to find. Give
client tokens names that could not be mistaken for one of your own agents,
for example the compartment name plus a suffix (`client-acme-server`).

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

Implemented in 0.3.0: see [SYNC.md](SYNC.md) for the store itself, the
`owner`/`client` node kinds and what a shared repository does and does not
prove about `token_id`.

## Not covered

- No rate limiting or lockout; a wrong token costs one SHA-256 and a compare.
- No OAuth. If it is added, its tokens must be scoped tokens from this store,
  never owner-equivalent.
- Transcript, questions, ideas and spawn remain owner-only and are not
  compartmented.
- Grants are per token, not per message: anyone with `write` on a thread can
  address a direct message to any name.
- Client tokens do not expire unless `--days` is given. Expiry is a choice
  made when the token is issued, not a default.
- Two thread names that differ only in case are one compartment and, on a
  case-insensitive filesystem, one directory.
