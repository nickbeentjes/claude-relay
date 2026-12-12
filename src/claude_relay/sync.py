"""A message store that is a git clone, synced with one remote repository.

The remote repository is the source of truth for the messages of one tenant.
Each node runs the relay over its own clone: a write is committed and pushed,
and a timer pulls what other nodes wrote. Messages are append-only, one file
each, so two nodes never edit the same path.

Nothing that arrives from the remote is trusted. A fetch only downloads
objects; before any of it reaches the working tree every new path is checked
(see ``_validate``), and a remote that rewrites history, changes or deletes a
message, or carries anything that is not a message file for this store's
compartments halts syncing. A halted node keeps serving and accepting local
messages and never resets itself: a person decides what happens next.

See ``docs/SYNC.md`` for the decisions behind this module.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_relay.config import SyncSettings
from claude_relay.scopes import CompartmentPolicy
from claude_relay.storage.fsio import ensure_dir, exclusive_lock, write_atomic
from claude_relay.timeutil import Clock, format_timestamp
from claude_relay.validation import MESSAGE_FILENAME_PATTERN, NAME_PATTERN

logger = logging.getLogger(__name__)

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Only the message tree is ever tracked. Local state lives outside the clone;
# this file makes that hold even if something is dropped into the clone.
GITIGNORE = "/*\n!/.gitignore\n!/threads/\n"
ACCEPTED_REF = "refs/relay/accepted"
INCOMING_REF = "refs/relay/incoming"
REGULAR_FILE = "100644"
# Room for the header block the relay writes in front of a message body.
HEADER_ALLOWANCE = 4096
PUSH_ATTEMPTS = 3
_REJECTED = ("rejected", "non-fast-forward", "fetch first")
_MESSAGE_PATH_RE = re.compile(
    rf"\Athreads/({NAME_PATTERN[1:-1]})/({MESSAGE_FILENAME_PATTERN[1:-1]})\Z"
)
_URL_USERINFO_RE = re.compile(r"://[^/\s@]+@")
_ASKPASS = """#!/bin/sh
# Hands git the credential from a file named in the environment. The value is
# never in an argument list, an environment variable or the git config.
case "$1" in
  Username*) printf '%s\\n' x-access-token ;;
  *) cat "$RELAY_SYNC_CREDENTIAL_FILE" ;;
esac
"""

OK = "ok"
OFFLINE = "offline"
HALTED = "halted"


class GitError(Exception):
    """A git command failed or timed out. The message is safe to log."""


@dataclass(frozen=True)
class _Entry:
    status: str
    mode: str
    blob: str
    path: str


class GitSync:
    """Owns the clone in ``settings.repo_dir`` and keeps it in step with the remote."""

    def __init__(
        self,
        settings: SyncSettings,
        policy: CompartmentPolicy,
        clock: Clock,
        max_message_bytes: int,
    ) -> None:
        self._settings = settings
        self._policy = policy
        self._clock = clock
        self._max_blob_bytes = max_message_bytes + HEADER_ALLOWANCE
        self._repo = settings.repo_dir
        self._lock = threading.RLock()
        self._depth = 0
        self._state = OFFLINE
        self._reason: str | None = "not started"
        self._last_ok: datetime | None = None

    @property
    def threads_dir(self) -> Path:
        return self._repo / "threads"

    @property
    def node_id(self) -> str:
        return self._settings.node_id

    # -- public operations: none of these raises for a git or network failure --

    def start(self) -> None:
        """Create or reopen the clone, then try one sync. Raises only for a clone
        that belongs to a different remote, which is a configuration mistake."""
        with self._locked():
            ensure_dir(self._repo)
            if not (self._repo / ".git").is_dir():
                self._git("init", "-q", "-b", self._settings.branch)
                self._git("remote", "add", "origin", self._settings.remote)
            elif self._git("remote", "get-url", "origin").strip() != self._settings.remote:
                raise GitError("the store directory was cloned from a different remote")
            stale = self._repo / ".git" / "rebase-merge"
            if stale.exists():  # the process died in the middle of a rebase
                self._git("rebase", "--abort", check=False)
                if stale.exists():
                    raise GitError("the store has an unfinished rebase that could not be aborted")
            helper = self._repo / ".git" / "relay-askpass"
            write_atomic(helper, _ASKPASS)
            helper.chmod(0o700)
            ensure_dir(self.threads_dir)
        self.sync()

    def record(self, thread: str, filename: str) -> bool:
        """Commit a message file that was just written and try to push it.

        Returns whether the message reached the remote. ``False`` is not a
        failure of the write: the message is stored and committed locally and
        the next sync pushes it.
        """
        if self._policy.compartment_of(thread) not in self._settings.compartments:
            return False  # a thread this store does not carry stays on this node
        with self._locked():
            try:
                self._commit(f"threads/{thread}/{filename}")
                return self._push()
            except GitError as exc:
                self._offline(str(exc))
                return False

    def sync(self) -> dict[str, Any]:
        """Pull what the remote has, push what it lacks, and report the state."""
        with self._locked():
            if self._state != HALTED:
                try:
                    self._pull()
                    if self._state != HALTED and self._ahead() > 0:
                        self._push()
                except GitError as exc:
                    self._offline(str(exc))
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._locked():
            try:
                ahead = self._ahead()
            except GitError:
                ahead = -1
            return {
                "enabled": True,
                "node": self._settings.node_id,
                "kind": self._settings.node_kind,
                "compartments": sorted(self._settings.compartments),
                "state": self._state,
                "reason": self._reason,
                "unsynced_commits": ahead,
                "last_ok": format_timestamp(self._last_ok) if self._last_ok else None,
            }

    # -- state --

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Serialise sync work across threads (lock) and processes (lock file)."""
        with self._lock:
            if self._depth > 0:
                yield
                return
            self._depth += 1
            try:
                with exclusive_lock(self._repo / ".relay-sync"):
                    yield
            finally:
                self._depth -= 1

    def _ok(self) -> None:
        self._state, self._reason, self._last_ok = OK, None, self._clock()

    def _offline(self, reason: str) -> None:
        if self._state != HALTED:
            self._state, self._reason = OFFLINE, reason
            logger.warning("sync: remote not reached (%s); messages stay queued locally", reason)

    def _halt(self, reason: str) -> None:
        self._state, self._reason = HALTED, reason
        logger.error("sync halted: %s. Local reads and writes continue; nothing is reset", reason)

    # -- writing --

    def _commit(self, relative: str) -> None:
        if self._rev("HEAD") is None and self._rev(ACCEPTED_REF) is None:
            write_atomic(self._repo / ".gitignore", GITIGNORE)
            self._git("add", "--", ".gitignore")
            self._git("commit", "-q", "--no-verify", "-m", "relay: init store")
        self._git("add", "--", relative)
        staged = self._entries("diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev")
        problem = next((p for e in staged if (p := self._entry_problem(e)) is not None), None)
        if problem is not None:
            # Something other than new message files is in the index. Nothing
            # the relay does puts it there, so refuse rather than publish it.
            self._git("reset", "-q")
            raise GitError(f"refusing to commit: the index holds {problem}")
        self._git("commit", "-q", "--no-verify", "-m", f"msg {relative[len('threads/') :]}")

    def _push(self) -> bool:
        if self._state == HALTED:
            return False
        for _ in range(PUSH_ATTEMPTS):
            result = self._run("push", "-q", "origin", f"HEAD:refs/heads/{self._settings.branch}")
            if result.returncode == 0:
                self._git("update-ref", ACCEPTED_REF, "HEAD")
                self._ok()
                return True
            if not any(marker in result.stderr for marker in _REJECTED):
                raise GitError(f"push failed: {self._redact(result.stderr)}")
            self._pull()  # another node got there first: take its messages, go again
            if self._state == HALTED:
                return False
        raise GitError("push was rejected repeatedly")

    # -- reading from the remote --

    def _pull(self) -> None:
        branch = self._settings.branch
        accepted = self._rev(ACCEPTED_REF)
        if not self._git("ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip():
            if accepted is not None:
                self._halt("the remote branch has disappeared")
            else:
                self._ok()
            return
        self._git("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{branch}:{INCOMING_REF}")
        incoming = self._rev(INCOMING_REF)
        if incoming is None:
            raise GitError("fetch produced no commit")
        if incoming == accepted:
            self._ok()
            return
        if accepted is not None and not self._is_ancestor(accepted, incoming):
            self._halt("the remote history was rewritten (not a descendant of what was accepted)")
            return
        problem = self._validate(accepted, incoming)
        if problem is not None:
            self._halt(f"the remote carries {problem}")
            return
        head = self._rev("HEAD")
        if head is None or self._is_ancestor(head, incoming):
            self._git("merge", "-q", "--ff-only", incoming)
        elif self._run("rebase", "-q", incoming).returncode != 0:
            self._git("rebase", "--abort", check=False)
            self._halt("local and remote histories do not combine")
            return
        self._git("update-ref", ACCEPTED_REF, incoming)
        self._ok()

    def _validate(self, accepted: str | None, incoming: str) -> str | None:
        """Return what is wrong with the new remote content, or ``None`` if it is safe."""
        local = self._tree("HEAD") if self._rev("HEAD") is not None else {}
        entries = self._entries(
            "diff", "--raw", "-z", "--no-renames", "--no-abbrev", accepted or EMPTY_TREE, incoming
        )
        fresh = []
        for entry in entries:
            if local.get(entry.path) == entry.blob and entry.status == "A":
                continue  # our own message, pushed before the acknowledgement was recorded
            problem = self._entry_problem(entry)
            if problem is not None:
                return problem
            if entry.path in local and entry.path != ".gitignore":
                return f"a change to an existing message ({entry.path!r})"
            fresh.append(entry)
        sizes = self._blob_sizes([entry.blob for entry in fresh])
        for entry in fresh:
            if entry.path == ".gitignore":
                if self._git("cat-file", "blob", entry.blob) != GITIGNORE:
                    return "an unexpected .gitignore"
                continue
            if sizes.get(entry.blob, self._max_blob_bytes + 1) > self._max_blob_bytes:
                return f"an oversized file ({entry.path!r})"
            node = entry.path.removesuffix(".md").rsplit("-", 2)[-2:-1]
            if accepted is not None and node == [self._settings.node_id]:
                return f"a message that claims to come from this node ({entry.path!r})"
        names = set(local) | set(self._tree(incoming))
        if len({name.casefold() for name in names}) != len(names):
            return "paths that differ only by letter case"
        return None

    def _entry_problem(self, entry: _Entry) -> str | None:
        """The rule for one added path, used for remote content and for our own index."""
        if entry.status != "A":
            verb = {"M": "a change to", "D": "a deletion of", "T": "a type change of"}
            return f"{verb.get(entry.status, 'an unsupported change to')} {entry.path!r}"
        if entry.mode != REGULAR_FILE:
            return f"something that is not a plain file ({entry.path!r})"
        if entry.path == ".gitignore":
            return None
        match = _MESSAGE_PATH_RE.match(entry.path)
        if match is None:
            return f"a path that is not a message file ({entry.path!r})"
        if self._policy.compartment_of(match.group(1)) not in self._settings.compartments:
            return f"a thread outside this store's compartments ({match.group(1)!r})"
        return None

    # -- git plumbing --

    def _entries(self, *args: str) -> list[_Entry]:
        fields = self._git(*args).split("\0")
        entries = []
        for meta, path in zip(fields[0::2], fields[1::2], strict=False):
            _, mode, _, blob, status = meta.lstrip(":").split(" ")
            entries.append(_Entry(status=status[:1], mode=mode, blob=blob, path=path))
        return entries

    def _tree(self, rev: str) -> dict[str, str]:
        out = self._git("ls-tree", "-r", "-z", rev)
        return {
            path: meta.split(" ")[2]
            for meta, _, path in (item.partition("\t") for item in out.split("\0") if item)
        }

    def _blob_sizes(self, blobs: list[str]) -> dict[str, int]:
        if not blobs:
            return {}
        out = self._git("cat-file", "--batch-check", stdin="\n".join(blobs) + "\n")
        sizes = {}
        for line in out.splitlines():
            blob, kind, size = line.split(" ")
            if kind == "blob":
                sizes[blob] = int(size)
        return sizes

    def _rev(self, name: str) -> str | None:
        result = self._run("rev-parse", "-q", "--verify", f"{name}^{{commit}}")
        return result.stdout.strip() if result.returncode == 0 else None

    def _is_ancestor(self, older: str, newer: str) -> bool:
        return self._run("merge-base", "--is-ancestor", older, newer).returncode == 0

    def _ahead(self) -> int:
        if self._rev("HEAD") is None:
            return 0
        accepted = self._rev(ACCEPTED_REF)
        span = "HEAD" if accepted is None else f"{ACCEPTED_REF}..HEAD"
        return int(self._git("rev-list", "--count", span).strip())

    def _git(self, *args: str, check: bool = True, stdin: str | None = None) -> str:
        result = self._run(*args, stdin=stdin)
        if check and result.returncode != 0:
            raise GitError(f"git {args[0]} failed: {self._redact(result.stderr)}")
        return result.stdout

    def _run(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        """Run one git command: no shell, no hooks, no user or system config, no prompt."""
        settings = self._settings
        argv = [
            settings.git_bin,
            *("-c", "core.hooksPath=/dev/null"),
            *("-c", "credential.helper="),
            *("-c", "core.symlinks=false"),
            *("-c", "core.fsmonitor=false"),
            *("-c", "protocol.ext.allow=never"),
            *("-c", "commit.gpgsign=false"),
            *("-c", "core.autocrlf=false"),
            *("-c", "gc.auto=0"),
            *("-C", str(self._repo)),
            *args,
        ]
        identity = f"relay-{settings.node_id}"
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": os.environ.get("HOME", str(self._repo)),
            "LC_ALL": "C",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSH_COMMAND": "ssh -oBatchMode=yes",
            "GIT_AUTHOR_NAME": identity,
            "GIT_AUTHOR_EMAIL": f"{identity}@relay.invalid",
            "GIT_COMMITTER_NAME": identity,
            "GIT_COMMITTER_EMAIL": f"{identity}@relay.invalid",
        }
        if settings.credential_file is not None:
            env["GIT_ASKPASS"] = str(self._repo / ".git" / "relay-askpass")
            env["RELAY_SYNC_CREDENTIAL_FILE"] = str(settings.credential_file)
        try:
            return subprocess.run(  # noqa: S603 - fixed argument list, shell never involved
                argv,
                env=env,
                input=stdin,
                stdin=None if stdin is not None else subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=settings.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {args[0]} timed out after {settings.timeout_seconds}s") from exc
        except OSError as exc:
            raise GitError(f"git could not be run ({type(exc).__name__})") from exc

    def _redact(self, text: str) -> str:
        """Git's error text with the remote address and any URL user part removed."""
        cleaned = text.replace(self._settings.remote, "<remote>")
        return _URL_USERINFO_RE.sub("://<redacted>@", cleaned).strip()[:300]
