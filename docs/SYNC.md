# Git-synced store

Optional. With `RELAY_SYNC_REMOTE` set, the relay keeps its messages in a git
clone and keeps that clone in step with one remote repository. The remote is
the source of truth for one tenant's messages; every node runs its own relay
over its own clone. Without the variable nothing here applies and messages
live in `<data>/threads` as before.

The code is `src/claude_relay/sync.py`; the tests are `tests/test_sync.py`.

## What is synced and what is not

- Synced: message files, `threads/<thread>/<file>.md`, for the compartments
  named in `RELAY_SYNC_COMPARTMENTS`. Nothing else.
- Local to the node, never synced: the token store, the audit log, the agent
  registry and heartbeats, transcript, questions, ideas and spawn records.
  They live under the data directory, **outside** the clone, and start-up
  refuses a layout where the clone would contain them. The clone also carries
  a `.gitignore` that ignores everything but `threads/`, the relay stages
  files by exact path only, and it refuses to commit if the index holds
  anything that is not a new message file.
- A thread in a compartment the store does not carry is kept on the node and
  never staged.

## One repository per tenant, one relay process per store

A store is one repository holding one tenant's compartments. `SCOPES.md`
describes compartments; sync adds two rules, checked at start-up:

- `RELAY_SYNC_NODE_KIND=client` may not list an owner compartment (including
  the default compartment, which is the owner's unless opted out). A client
  node therefore cannot be pointed at the owner's messages by this relay.
- `RELAY_SYNC_NODE_KIND=owner` may list only owner compartments. A client
  tenant's messages go in that tenant's own store, served by its own relay
  process with its own tokens.

A node that serves two tenants runs two relay processes. A client node holds
one credential, for its own repository. The relay cannot check what a
credential is able to reach at the git host: issue single-repository
credentials (for example a fine-grained token with contents read/write on one
repository) and treat that as the boundary.

## Decisions

**A write succeeds when it is stored locally.** `POST` returns 201 once the
message file exists and is committed in the clone. The push happens in the
same request, but its failure does not fail the write: the commit waits and
the next timer run pushes it. Rejecting writes when the remote is away would
make every node depend on the git host being up; with append-only messages
the queue always merges cleanly later. The cost is that a 201 does not mean
"other nodes have it". `GET /sync` (owner only) shows `state`
(`ok`, `offline`, `halted`), `unsynced_commits`, `last_ok` and the reason.

**On every write: commit, push, and on rejection pull with rebase, up to
three times.** The timer (`RELAY_SYNC_INTERVAL_SECONDS`, default 45) pulls and
pushes whatever is waiting. Rebasing is safe here because local commits only
ever add files no other node can name.

**Filenames cannot collide between nodes.** A message file is
`<sender>-<utc timestamp>-<node id>-<random>.md`. The node id
(`RELAY_SYNC_NODE_ID`, a-z 0-9) is unique per node by configuration; two
nodes with the same id could collide only on the same microsecond and the
same 24 random bits.

**Clocks.** Each message carries the timestamp of the node that accepted it.
Nodes with skewed clocks will list messages slightly out of true order, and a
reader polling with `since=` can miss a message that arrives by sync with a
timestamp older than its cursor. The relay does not correct for this. Keep
node clocks on NTP; a consumer that must not miss anything should track
filenames it has seen, not only a time cursor.

**`token_id` travels in the message header, and is only as trustworthy as
write access to the repository.** The relay stamps `token_id` on a message
when it accepts it. Token stores are local, so an id means something only
together with the node that issued it (the node id is in the filename).
Anyone who can push to the repository can write any header and any filename,
so across nodes `token_id` and the node id say who *claims* to have written a
message. Two things narrow that: a node refuses incoming messages that carry
its own node id (nobody else can speak as this node to this node), and a
store's repository is writable only by that tenant's nodes. A listener that
allowlists by `token_id` should allowlist ids issued by its own node and act
only on messages whose filename carries its own node id, or on a store whose
writers it trusts entirely. Signing messages per node would remove this
limit; it is not implemented.

**Sync commits are authored as `relay-<node id>`**, with an `.invalid`
address. No personal identity or host name enters the history.

**Credentials reach git through a helper, from a file.** The credential is
in a file named by `RELAY_SYNC_CREDENTIAL_FILE` (refused unless only its
owner can read it). Git is given `GIT_ASKPASS` pointing at a small script in
`.git/` that prints the file. The value is never in an argument list, an
environment variable, the remote URL, `.git/config` or a log line; a remote
URL with a user part is refused at start-up, and so are variables named like
`RELAY_SYNC_TOKEN`. There is no default credential.

**Offline.** Reads and writes continue. Commits queue; `state` is `offline`.
On reconnecting, one pull-rebase-push cycle catches up in both directions.

**A remote that is wrong halts sync; nothing is reset.** Before anything
from the remote reaches the working tree, the new commits are checked. Sync
halts (`state: halted`, with the reason) if the remote history is not a
descendant of what this node last accepted (force-push, deleted branch), or
if the new content changes or deletes an existing file, or adds anything
that is not a plain, non-executable message file of acceptable size, in one
of this store's compartments, with a valid name that does not clash by
letter case. A halted node keeps serving local reads and accepting local
writes, does not push, and stays halted until a person repairs the clone or
the remote and restarts the relay. It never runs `reset`, `clean` or a
forced push.

**Git is run defensively.** Argument lists, never a shell; hooks disabled;
user and system git configuration ignored; no terminal prompts; the `ext`
transport disabled; symlink checkout disabled; a timeout on every call
(`RELAY_SYNC_GIT_TIMEOUT_SECONDS`).

**Growth.** The repository grows by one small file and one commit per
message and is never rewritten, because rewriting is exactly what nodes
refuse. At a few hundred messages a day this stays small for years. There is
no pruning or archiving; when it is wanted, it is a new repository and a
planned switch, not a history rewrite.

**POSIX only.** File locks use `fcntl`, as elsewhere in the relay. A relay
host must be Linux or macOS.

## Not covered

- Never run against a hosted git service; all tests use local bare
  repositories, and the per-tenant credential test uses a stand-in for the
  host.
- Never run as a long-lived service; the timer is tested for one pull.
- The lock that serialises sync work is a thread lock plus a lock file. The
  lock file is not tested with two relay processes on one clone, and running
  two processes on one clone is not supported.
- Recovery from a halt is manual and has no tooling.
- Messages are not signed (see `token_id` above).
- Importing an existing message tree into a store is not part of this.
