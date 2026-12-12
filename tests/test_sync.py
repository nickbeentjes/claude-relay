"""The git-synced store, against local bare repositories only.

No test here talks to a network or uses a real credential. "Another node" is
a second clone of the same bare repository; "a hostile remote" is a third
clone that commits with git plumbing, so it can create trees a working
directory on this machine could not hold (case clashes, symlinks).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from claude_relay.config import ConfigError, Settings, SyncSettings
from claude_relay.storage.messages import MessageStore
from claude_relay.sync import ACCEPTED_REF, GITIGNORE, GitError, GitSync, _Entry
from claude_relay.tokens import TokenStore
from tests.conftest import OWNER_TOKEN, POLICY, AppFactory, FakeClock, auth, issue

MAX_BYTES = 2000
CLEAN_ENV = {
    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@test.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@test.invalid",
}


def git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", "-c", "protocol.file.allow=always", *args],  # noqa: S607
        cwd=cwd,
        env=CLEAN_ENV,
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


class Node:
    def __init__(self, sync: GitSync, store: MessageStore) -> None:
        self.sync = sync
        self.store = store
        self.repo = sync.threads_dir.parent

    def post(self, thread: str = "hq.plans", body: str = "hello") -> str:
        message = self.store.post(
            thread=thread, sender="alice", recipient="*", body=body, token_id="tok_a"
        )
        return message.filename

    def files(self) -> set[str]:
        return {
            str(path.relative_to(self.repo))
            for path in self.sync.threads_dir.rglob("*.md")
            if path.is_file()
        }

    @property
    def state(self) -> str:
        return str(self.sync.status()["state"])

    @property
    def reason(self) -> str:
        return str(self.sync.status()["reason"])


NodeFactory = Callable[..., Node]


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    git(bare, "init", "-q", "--bare", "-b", "main")
    return bare


@pytest.fixture
def make_node(tmp_path: Path, remote: Path, clock: FakeClock) -> NodeFactory:
    def factory(node_id: str, *, start: bool = True, **overrides: object) -> Node:
        values: dict[str, object] = {
            "remote": str(remote),
            "repo_dir": tmp_path / node_id / "store",
            "branch": "main",
            "node_id": node_id,
            "node_kind": "owner",
            "compartments": frozenset({"main", "hq"}),
            "interval_seconds": 45,
            "timeout_seconds": 20,
            "credential_file": None,
            "git_bin": "git",
        }
        settings = SyncSettings(**{**values, **overrides})  # type: ignore[arg-type]
        sync = GitSync(settings, POLICY, clock, MAX_BYTES)
        store = MessageStore(
            sync.threads_dir,
            clock,
            MAX_BYTES,
            suffix_factory=lambda: f"{node_id}-{secrets.token_hex(3)}",
            after_write=sync.record,
        )
        if start:
            sync.start()
        return Node(sync, store)

    return factory


def remote_files(remote: Path) -> set[str]:
    listing = git(remote, "ls-tree", "-r", "--name-only", "main")
    return {name for name in listing.splitlines() if name.startswith("threads/")}


class Attacker:
    """A clone that writes to the remote with plumbing, bypassing every relay rule."""

    def __init__(self, tmp_path: Path, remote: Path) -> None:
        self.dir = tmp_path / "attacker"
        git(tmp_path, "clone", "-q", str(remote), str(self.dir))

    def add(self, path: str, content: str = "x\n", mode: str = "100644") -> None:
        blob = git(self.dir, "hash-object", "-w", "--stdin", stdin=content).strip()
        git(self.dir, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")

    def remove(self, path: str) -> None:
        git(self.dir, "update-index", "--force-remove", path)

    def push(self, *flags: str) -> None:
        git(self.dir, "commit", "-q", "-m", "attacker", *flags)
        git(self.dir, "push", "-q", "origin", "HEAD:main", *(["-f"] if flags else []))


# --- the ordinary path ---------------------------------------------------------


def test_a_write_is_committed_and_pushed(make_node: NodeFactory, remote: Path) -> None:
    node = make_node("nodea")
    name = node.post()
    assert remote_files(remote) == {f"threads/hq.plans/{name}"}
    assert "-nodea-" in name
    status = node.sync.status()
    assert (status["state"], status["unsynced_commits"]) == ("ok", 0)
    assert status["last_ok"] is not None
    # Sync commits carry the node's identity, not a person's.
    assert git(remote, "log", "-1", "--format=%an <%ae>").strip() == (
        "relay-nodea <relay-nodea@relay.invalid>"
    )
    assert git(remote, "show", "main:.gitignore") == GITIGNORE


def test_another_node_receives_the_message_with_its_token_id(make_node: NodeFactory) -> None:
    a, b = make_node("nodea"), make_node("nodeb")
    name = a.post(body="from a")
    assert b.sync.sync()["state"] == "ok"
    received = b.store.read("hq.plans", name)
    assert (received.body, received.token_id, received.sender) == ("from a", "tok_a", "alice")
    # A restart finds the same clone and stays in step.
    b.sync.start()
    assert b.state == "ok"


def test_push_rejected_then_rebased(make_node: NodeFactory, remote: Path) -> None:
    # Both nodes start against an empty remote, so both create the first commit.
    a, b = make_node("nodea"), make_node("nodeb")
    first = a.post(body="a first")
    second = b.post(body="b second")  # b has not pulled: its push is rejected, then rebased
    assert remote_files(remote) == {f"threads/hq.plans/{first}", f"threads/hq.plans/{second}"}
    assert b.state == "ok"
    a.sync.sync()
    assert a.files() == b.files() == remote_files(remote)
    # History is linear: nothing was merged or forced.
    assert git(remote, "rev-list", "--merges", "--count", "main").strip() == "0"


def test_two_nodes_writing_at_the_same_time(make_node: NodeFactory, remote: Path) -> None:
    a, b = make_node("nodea"), make_node("nodeb")
    errors: list[BaseException] = []

    def write(node: Node) -> None:
        try:
            for index in range(6):
                node.post(thread="main-notes", body=f"{node.sync.node_id} {index}")
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    workers = [threading.Thread(target=write, args=(node,)) for node in (a, b)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert errors == []
    for node in (a, b, a):
        node.sync.sync()
    assert len(remote_files(remote)) == 12
    assert a.files() == b.files() == remote_files(remote)
    assert (a.state, b.state) == ("ok", "ok")


def test_offline_then_catching_up(
    make_node: NodeFactory, remote: Path, caplog: pytest.LogCaptureFixture
) -> None:
    a, b = make_node("nodea"), make_node("nodeb")
    b.post(body="before the outage")
    away = remote.with_name("away.git")
    remote.rename(away)
    # The write is accepted and stored; only publishing it waits.
    name = a.post(body="written offline")
    assert a.store.read("hq.plans", name).body == "written offline"
    status = a.sync.status()
    assert status["state"] == "offline"
    assert status["unsynced_commits"] == 2  # the store's first commit and the message
    assert str(remote) not in str(status["reason"])
    assert str(remote) not in caplog.text
    away.rename(remote)
    assert a.sync.sync()["state"] == "ok"
    assert a.sync.status()["unsynced_commits"] == 0
    assert len(remote_files(remote)) == 2
    assert len(a.files()) == 2


def test_a_thread_the_store_does_not_carry_stays_local(
    make_node: NodeFactory, remote: Path
) -> None:
    node = make_node("nodea")
    node.post()
    local = node.post(thread="client-acme.orders")
    # Keeping it local is the plan, not a failed attempt to publish it.
    assert (node.state, node.sync.status()["unsynced_commits"]) == ("ok", 0)
    node.post()
    assert f"threads/client-acme.orders/{local}" in node.files()
    assert all("client-acme" not in name for name in remote_files(remote))
    assert len(remote_files(remote)) == 2


def test_own_message_whose_acknowledgement_was_lost(make_node: NodeFactory) -> None:
    node = make_node("nodea")
    node.post()
    # A push that reached the remote but was never recorded as accepted.
    quiet = MessageStore(node.sync.threads_dir, FakeClock(), MAX_BYTES, lambda: "nodea-abc123")
    name = quiet.post(thread="hq.plans", sender="alice", recipient="*", body="unrecorded")
    git(node.repo, "add", "--", f"threads/hq.plans/{name.filename}")
    git(node.repo, "commit", "-q", "-m", "msg")
    git(node.repo, "push", "-q", "origin", "HEAD:main")
    assert node.sync.sync()["state"] == "ok"
    assert node.sync.status()["unsynced_commits"] == 0


# --- local state never leaves the node ------------------------------------------


def test_local_state_cannot_be_staged(make_node: NodeFactory, remote: Path) -> None:
    node = make_node("nodea")
    node.post()
    for stray in ("tokens.json", "audit.jsonl", "agents/a.json", "inboxes/a.inbox"):
        target = node.repo / stray
        target.parent.mkdir(exist_ok=True)
        target.write_text("local state\n")
    # Git itself sees nothing to add outside the message tree...
    assert git(node.repo, "status", "--porcelain").strip() == ""
    # ...and if something is forced into the index, the relay refuses to commit it.
    git(node.repo, "add", "-f", "tokens.json")
    name = node.post(body="after the stray add")
    assert node.state == "offline"
    assert "refusing to commit" in node.reason
    assert node.store.read("hq.plans", name).body == "after the stray add"
    assert git(node.repo, "diff", "--cached", "--name-only").strip() == ""
    tracked = git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert all(path == ".gitignore" or path.startswith("threads/") for path in tracked)
    # The refused message is not lost: it is still on disk for a person to re-add.
    assert f"threads/hq.plans/{name}" in node.files()


def test_local_hooks_are_not_run(make_node: NodeFactory, tmp_path: Path) -> None:
    a, b = make_node("nodea"), make_node("nodeb")
    marker = tmp_path / "hook-ran"
    for hook in ("pre-commit", "post-commit", "post-merge", "pre-push", "post-rewrite"):
        path = a.repo / ".git" / "hooks" / hook
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\ntouch {marker}\n")
        path.chmod(0o755)
    b.post()
    a.sync.sync()
    a.post()
    assert a.state == "ok"
    assert not marker.exists()


# --- a remote that misbehaves ---------------------------------------------------

EXISTING = "threads/hq.plans/alice-20260301T000000000000Z-nodez-aaaaaa.md"


def _modify(x: Attacker) -> None:
    x.add(EXISTING, "rewritten\n")


def _delete(x: Attacker) -> None:
    x.remove(EXISTING)


def _case_clash(x: Attacker) -> None:
    x.add("threads/hq.plans/Case-1.md")
    x.add("threads/hq.plans/case-1.md")


HOSTILE: dict[str, tuple[Callable[[Attacker], None], str]] = {
    "modified message": (_modify, "a change to"),
    "deleted message": (_delete, "a deletion of"),
    "symlink": (lambda x: x.add("threads/hq.plans/link-1.md", "/etc/passwd", "120000"), "plain"),
    "executable": (lambda x: x.add("threads/hq.plans/run-1.md", "#!/bin/sh\n", "100755"), "plain"),
    "file outside threads": (lambda x: x.add("evil.sh"), "not a message file"),
    "workflow file": (lambda x: x.add(".github/workflows/x.yml"), "not a message file"),
    "nested path": (lambda x: x.add("threads/hq.plans/sub/a.md"), "not a message file"),
    "not markdown": (lambda x: x.add("threads/hq.plans/a.txt"), "not a message file"),
    "hidden name": (lambda x: x.add("threads/.hidden/a.md"), "not a message file"),
    "other compartment": (lambda x: x.add("threads/client-acme.x/a-1.md"), "outside this store"),
    "oversized": (lambda x: x.add("threads/hq.plans/big-1.md", "x" * 7000), "oversized"),
    "case clash": (_case_clash, "letter case"),
    "forged node id": (
        lambda x: x.add("threads/hq.plans/alice-20260301T000000000000Z-nodea-ffffff.md"),
        "claims to come from this node",
    ),
    "gitignore replaced": (lambda x: x.add(".gitignore", "*\n"), "a change to"),
}


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_hostile_remote_content_halts_sync_and_changes_nothing(
    case: str, make_node: NodeFactory, tmp_path: Path, remote: Path
) -> None:
    victim = make_node("nodea")
    kept = victim.post(body="mine")
    attacker = Attacker(tmp_path, remote)
    attacker.add(EXISTING, "---\nfrom: alice\ntimestamp: 2026-03-01T00:00:00Z\n---\n\nbody\n")
    attacker.push()
    assert victim.sync.sync()["state"] == "ok"
    before = {name: (victim.repo / name).read_bytes() for name in victim.files()}

    build, expected = HOSTILE[case]
    build(attacker)
    attacker.push()

    assert victim.sync.sync()["state"] == "halted"
    assert expected in victim.reason
    # Nothing from the bad commit reached the working tree, as a file or a link.
    assert {name: (victim.repo / name).read_bytes() for name in victim.files()} == before
    assert not any(path.is_symlink() for path in victim.repo.rglob("*"))
    assert not (victim.repo / "evil.sh").exists()
    # Reads and writes continue; the node does not reset itself or push.
    assert victim.store.read("hq.plans", kept).body == "mine"
    later = victim.post(body="while halted")
    assert victim.store.read("hq.plans", later).body == "while halted"
    assert victim.sync.sync()["state"] == "halted"
    assert victim.sync.status()["unsynced_commits"] == 1
    assert f"threads/hq.plans/{later}" not in remote_files(remote)


def test_first_contact_validates_the_whole_remote(
    make_node: NodeFactory, tmp_path: Path, remote: Path
) -> None:
    seed = make_node("nodea")
    seed.post()
    attacker = Attacker(tmp_path, remote)
    attacker.add("threads/hq.plans/link-1.md", "/etc/passwd", "120000")
    attacker.push()
    fresh = make_node("nodeb")
    assert fresh.state == "halted"
    assert fresh.files() == set()
    # A wrong .gitignore on first contact is named as such.
    assert fresh.sync._entry_problem(_Entry("A", "100644", "0" * 40, ".gitignore")) is None


def test_unexpected_gitignore_on_first_contact(
    make_node: NodeFactory, tmp_path: Path, remote: Path
) -> None:
    git(tmp_path, "clone", "-q", str(remote), str(tmp_path / "seed"))
    seed = Attacker.__new__(Attacker)
    seed.dir = tmp_path / "seed"
    seed.add(".gitignore", "nothing ignored\n")
    seed.push()
    node = make_node("nodea")
    assert (node.state, node.reason) == ("halted", "the remote carries an unexpected .gitignore")


def test_rewritten_history_halts(make_node: NodeFactory, tmp_path: Path, remote: Path) -> None:
    victim = make_node("nodea")
    kept = victim.post(body="original")
    attacker = Attacker(tmp_path, remote)
    attacker.add("threads/hq.plans/alice-20260301T000000000000Z-nodez-bbbbbb.md")
    attacker.push("--amend")  # replaces the victim's commit and force-pushes
    assert victim.sync.sync()["state"] == "halted"
    assert "rewritten" in victim.reason
    assert victim.store.read("hq.plans", kept).body == "original"
    assert victim.sync.sync()["state"] == "halted"  # never resets itself


def test_deleted_remote_branch_halts_and_stays_halted(make_node: NodeFactory, remote: Path) -> None:
    victim = make_node("nodea")
    victim.post()
    tip = git(remote, "rev-parse", "main").strip()
    git(remote, "update-ref", "-d", "refs/heads/main")
    assert victim.sync.sync()["state"] == "halted"
    assert "disappeared" in victim.reason
    # A halted node does not push: it must not recreate the branch on its own.
    victim.post(body="while halted")
    assert git(remote, "for-each-ref", "refs/heads").strip() == ""
    assert len(victim.files()) == 2
    # Nor does it resume by itself when the remote looks right again.
    git(remote, "update-ref", "refs/heads/main", tip)
    assert victim.sync.sync()["state"] == "halted"
    assert git(remote, "rev-parse", "main").strip() == tip


def test_remote_file_at_the_path_of_an_unpushed_local_message(
    make_node: NodeFactory, tmp_path: Path, remote: Path
) -> None:
    victim = make_node("nodea")
    victim.post()
    attacker = Attacker(tmp_path, remote)
    quiet = MessageStore(victim.sync.threads_dir, FakeClock(), MAX_BYTES, lambda: "nodez-abc123")
    mine = quiet.post(thread="hq.plans", sender="alice", recipient="*", body="local, unpushed")
    path = f"threads/hq.plans/{mine.filename}"
    git(victim.repo, "add", "--", path)
    git(victim.repo, "commit", "-q", "-m", "msg")
    attacker.add(path, "someone else's text\n")
    attacker.push()
    assert victim.sync.sync()["state"] == "halted"
    assert "a change to an existing message" in victim.reason
    assert victim.store.read("hq.plans", mine.filename).body == "local, unpushed"


def test_path_rule_rejects_traversal_and_odd_names(make_node: NodeFactory) -> None:
    node = make_node("nodea", start=False)
    for path in (
        "threads/../x.md",
        "threads/hq.plans/../../x.md",
        "threads/hq.plans/a\n.md",
        "threads/hq.plans/a b.md",
        "/threads/hq.plans/a.md",
        "threads/hq.plans/café.md",
        "threads/hq.plans/.md",
    ):
        assert node.sync._entry_problem(_Entry("A", "100644", "0" * 40, path)) is not None
    assert "unsupported" in str(node.sync._entry_problem(_Entry("U", "100644", "0", "x")))
    assert "type change" in str(node.sync._entry_problem(_Entry("T", "100644", "0", "x")))


# --- failures of git itself ------------------------------------------------------


@pytest.fixture
def wrapper(tmp_path: Path) -> Path:
    """A stand-in for the git binary that records how it was called.

    Files in its directory switch behaviours on: ``fail-<subcommand>``,
    ``slow`` and ``expect-credential`` (network commands then succeed only if
    the askpass helper hands over exactly that value).
    """
    control = tmp_path / "wrapper"
    control.mkdir()
    script = control / "git"
    script.write_text(
        f"""#!/bin/sh
D='{control}'
printf '%s\\n' "$*" >> "$D/argv.log"
env >> "$D/env.log"
sub=""
for a in "$@"; do
  case "$a" in
    push|fetch|ls-remote|rebase|merge|commit|add|init) sub="$a"; break ;;
  esac
done
if [ -f "$D/slow" ]; then exec sleep 3; fi
if [ -f "$D/fail-$sub" ]; then
  echo "fatal: unable to access https://user:hunter2@git.invalid/x.git" >&2
  exit 1
fi
if [ -f "$D/expect-credential" ]; then
  case "$sub" in
    push|fetch|ls-remote)
      got=$("$GIT_ASKPASS" "Password for 'https://git.invalid': ")
      user=$("$GIT_ASKPASS" "Username for 'https://git.invalid': ")
      if [ "$got" != "$(cat "$D/expect-credential")" ] || [ "$user" != "x-access-token" ]; then
        echo "fatal: Authentication failed for 'https://x:$got@git.invalid/'" >&2
        exit 128
      fi ;;
  esac
fi
exec git "$@"
"""
    )
    script.chmod(0o755)
    return script


def test_git_timeout_and_missing_binary_leave_the_message_stored(
    make_node: NodeFactory, wrapper: Path, tmp_path: Path
) -> None:
    node = make_node("nodea", git_bin=str(wrapper), timeout_seconds=1)
    (wrapper.parent / "slow").touch()
    started = time.monotonic()
    name = node.post()
    assert time.monotonic() - started < 2.9
    assert node.store.read("hq.plans", name).body == "hello"
    assert (node.state, "timed out" in node.reason) == ("offline", True)
    (wrapper.parent / "slow").unlink()
    assert node.sync.sync()["state"] == "ok"

    lost = make_node("nodeb", git_bin=str(tmp_path / "no-such-git"), start=False)
    with pytest.raises(GitError, match="could not be run"):
        lost.sync.start()
    assert lost.sync.status()["unsynced_commits"] == -1


def test_push_and_rebase_failures(make_node: NodeFactory, wrapper: Path) -> None:
    a, b = make_node("nodea", git_bin=str(wrapper)), make_node("nodeb")
    (wrapper.parent / "fail-push").touch()
    a.post()
    assert a.state == "offline"
    # Git's error text is passed on without any user part of a URL.
    assert "hunter2" not in a.reason
    assert "<redacted>" in a.reason
    (wrapper.parent / "fail-push").unlink()
    assert a.sync.sync()["state"] == "ok"

    b.sync.sync()
    b.post()
    (wrapper.parent / "fail-rebase").touch()
    a.post()  # rejected, pulls, and the rebase cannot be completed
    assert (a.state, a.reason) == ("halted", "local and remote histories do not combine")
    assert not (a.repo / ".git" / "rebase-merge").exists()
    assert len(a.files()) == 2  # nothing local was lost


def test_push_rejected_every_time_gives_up_without_forcing(
    make_node: NodeFactory, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = make_node("nodea"), make_node("nodeb")
    a.post()
    b.sync.sync()
    original = GitSync._pull

    def pull_and_let_the_other_node_win() -> None:
        original(b.sync)
        a.post()  # and by the time this node pushes, the remote has moved again

    b.post()
    monkeypatch.setattr(b.sync, "_pull", pull_and_let_the_other_node_win)
    a.post()
    b.post()
    assert (b.state, "rejected repeatedly" in b.reason) == ("offline", True)
    monkeypatch.undo()
    assert b.sync.sync()["state"] == "ok"
    assert b.files() == remote_files(remote)


def test_a_clone_of_another_remote_is_refused(make_node: NodeFactory, tmp_path: Path) -> None:
    node = make_node("nodea")
    other = tmp_path / "other.git"
    other.mkdir()
    git(other, "init", "-q", "--bare")
    moved = make_node("nodea", remote=str(other), start=False)
    with pytest.raises(GitError, match="different remote"):
        moved.sync.start()
    (node.repo / ".git" / "rebase-merge").mkdir()  # as left by a crash, and not abortable
    with pytest.raises(GitError, match="unfinished rebase"):
        node.sync.start()


# --- credentials ------------------------------------------------------------------


def test_credential_reaches_git_only_through_the_helper(
    make_node: NodeFactory,
    wrapper: Path,
    tmp_path: Path,
    remote: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    credential = secrets.token_urlsafe(24)
    held = tmp_path / "credential"
    held.write_text(credential)
    held.chmod(0o600)
    (wrapper.parent / "expect-credential").write_text(credential)
    node = make_node("nodea", git_bin=str(wrapper), credential_file=held)
    node.post()
    assert node.state == "ok"
    assert len(remote_files(remote)) == 1
    logs = wrapper.parent
    assert credential not in (logs / "argv.log").read_text()
    assert credential not in (logs / "env.log").read_text()
    assert credential not in (node.repo / ".git" / "config").read_text()
    assert credential not in caplog.text
    assert credential not in str(node.sync.status())
    helper = node.repo / ".git" / "relay-askpass"
    assert stat.S_IMODE(helper.stat().st_mode) == 0o700
    assert credential not in helper.read_text()


def test_one_tenants_credential_cannot_reach_another_tenants_store(
    make_node: NodeFactory, wrapper: Path, tmp_path: Path, remote: Path
) -> None:
    """Stands in for the git host: the store accepts exactly one credential.

    This shows that a node presents only the credential it was configured
    with, and that a refusal leaves it offline with nothing fetched or pushed.
    It does not show that a real host enforces per-repository credentials.
    """
    (wrapper.parent / "expect-credential").write_text(secrets.token_urlsafe(24))
    wrong = tmp_path / "other-tenant-credential"
    wrong.write_text(secrets.token_urlsafe(24))
    wrong.chmod(0o600)
    owner_node = make_node("nodea")
    owner_node.post(body="owner only")
    intruder = make_node("nodeb", git_bin=str(wrapper), credential_file=wrong)
    assert intruder.state == "offline"
    assert "Authentication failed" in intruder.reason
    assert wrong.read_text() not in intruder.reason
    assert intruder.files() == set()
    intruder.post(body="should not arrive")
    assert len(remote_files(remote)) == 1
    without = make_node("nodec", git_bin=str(wrapper))
    assert without.state == "offline"


# --- configuration ----------------------------------------------------------------


def sync_env(base_env: dict[str, str], remote: Path, **extra: str) -> dict[str, str]:
    return {
        **base_env,
        "RELAY_SYNC_REMOTE": str(remote),
        "RELAY_SYNC_NODE_ID": "nodeb",
        "RELAY_SYNC_NODE_KIND": "owner",
        "RELAY_SYNC_COMPARTMENTS": "main, hq",
        **extra,
    }


def test_sync_settings_from_env(base_env: dict[str, str], remote: Path, tmp_path: Path) -> None:
    assert Settings.from_env(base_env).sync is None
    held = tmp_path / "credential"
    held.write_text("value-in-a-file")
    held.chmod(0o600)
    sync = Settings.from_env(sync_env(base_env, remote, RELAY_SYNC_CREDENTIAL_FILE=str(held))).sync
    assert sync is not None
    assert sync.compartments == frozenset({"main", "hq"})
    assert sync.repo_dir == Path(base_env["RELAY_DATA_DIR"]).resolve() / "store"
    assert (sync.branch, sync.interval_seconds, sync.timeout_seconds) == ("main", 45, 30)
    assert sync.credential_file == held.resolve()
    client = Settings.from_env(
        sync_env(
            base_env,
            remote,
            RELAY_SYNC_NODE_KIND="client",
            RELAY_SYNC_COMPARTMENTS="client-acme",
            RELAY_SYNC_REMOTE="ssh://git@git.invalid/acme.git",
        )
    ).sync
    assert client is not None
    assert client.node_kind == "client"
    for remote_ok in ("https://git.invalid/a.git", "git@git.invalid:a.git", "file:///srv/a.git"):
        assert Settings.from_env(sync_env(base_env, remote, RELAY_SYNC_REMOTE=remote_ok)).sync


BAD_SYNC_ENV: dict[str, tuple[dict[str, str], str]] = {
    "credential in env (token)": ({"RELAY_SYNC_TOKEN": "x"}, "RELAY_SYNC_TOKEN is not read"),
    "credential in env (generic)": ({"RELAY_SYNC_CREDENTIAL": "x"}, "is not read"),
    "credential in env (password)": ({"RELAY_SYNC_PASSWORD": "x"}, "is not read"),
    "https url with token": (
        {"RELAY_SYNC_REMOTE": "https://tok3n@git.invalid/a.git"},
        "must not contain a user name or credential",
    ),
    "https url with user and password": (
        {"RELAY_SYNC_REMOTE": "https://u:p4ss@git.invalid/a.git"},
        "must not contain",
    ),
    "ssh url with password": (
        {"RELAY_SYNC_REMOTE": "ssh://git:p4ss@git.invalid/a.git"},
        "must not contain",
    ),
    "plain http": ({"RELAY_SYNC_REMOTE": "http://git.invalid/a.git"}, "https, ssh or a local"),
    "git protocol": ({"RELAY_SYNC_REMOTE": "git://git.invalid/a.git"}, "https, ssh or a local"),
    "transport helper": ({"RELAY_SYNC_REMOTE": "ext::sh -c id"}, "not a plain repository"),
    "option injection": ({"RELAY_SYNC_REMOTE": "--upload-pack=id"}, "not a plain repository"),
    "no node id": ({"RELAY_SYNC_NODE_ID": ""}, "RELAY_SYNC_NODE_ID"),
    "node id with a dash": ({"RELAY_SYNC_NODE_ID": "node-b"}, "RELAY_SYNC_NODE_ID"),
    "no node kind": ({"RELAY_SYNC_NODE_KIND": ""}, "RELAY_SYNC_NODE_KIND"),
    "unknown node kind": ({"RELAY_SYNC_NODE_KIND": "Owner "}, "RELAY_SYNC_NODE_KIND"),
    "no compartments": ({"RELAY_SYNC_COMPARTMENTS": " , "}, "must list the compartments"),
    "bad compartment": ({"RELAY_SYNC_COMPARTMENTS": "a/b"}, "RELAY_SYNC_COMPARTMENTS"),
    "client node with an owner compartment": (
        {"RELAY_SYNC_NODE_KIND": "client", "RELAY_SYNC_COMPARTMENTS": "client-acme,hq"},
        "cannot carry owner compartments (hq)",
    ),
    "client node with the default compartment": (
        {"RELAY_SYNC_NODE_KIND": "client", "RELAY_SYNC_COMPARTMENTS": "main"},
        "cannot carry owner compartments (main)",
    ),
    "owner node with a client compartment": (
        {"RELAY_SYNC_COMPARTMENTS": "hq,client-acme"},
        "carries only owner compartments",
    ),
    "bad branch": ({"RELAY_SYNC_BRANCH": "-x"}, "RELAY_SYNC_BRANCH"),
    "branch with dots": ({"RELAY_SYNC_BRANCH": "a..b"}, "RELAY_SYNC_BRANCH"),
    "interval too short": ({"RELAY_SYNC_INTERVAL_SECONDS": "1"}, "RELAY_SYNC_INTERVAL_SECONDS"),
    "missing credential file": (
        {"RELAY_SYNC_CREDENTIAL_FILE": "/nonexistent/credential"},
        "does not name a file",
    ),
}


@pytest.mark.parametrize("case", sorted(BAD_SYNC_ENV))
def test_unsafe_sync_configuration_is_refused(
    case: str, base_env: dict[str, str], remote: Path
) -> None:
    extra, expected = BAD_SYNC_ENV[case]
    with pytest.raises(ConfigError) as caught:
        Settings.from_env(sync_env(base_env, remote, **extra))
    assert expected in str(caught.value)
    # A refused remote is never quoted back: it may hold the credential.
    for fragment in ("tok3n", "p4ss"):
        assert fragment not in str(caught.value)


def test_sync_is_all_or_nothing(base_env: dict[str, str], remote: Path, tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="RELAY_SYNC_NODE_ID set without RELAY_SYNC_REMOTE"):
        Settings.from_env({**base_env, "RELAY_SYNC_NODE_ID": "nodeb"})
    readable = tmp_path / "credential"
    readable.write_text("x")
    readable.chmod(0o644)
    with pytest.raises(ConfigError, match="readable by other users"):
        Settings.from_env(sync_env(base_env, remote, RELAY_SYNC_CREDENTIAL_FILE=str(readable)))
    data = Path(base_env["RELAY_DATA_DIR"])
    for inside in (str(data), str(data.parent)):
        with pytest.raises(ConfigError, match="only messages belong in the synced store"):
            Settings.from_env(sync_env(base_env, remote, RELAY_SYNC_DIR=inside))
    with pytest.raises(ConfigError, match="only messages belong"):
        Settings.from_env(
            sync_env(
                base_env,
                remote,
                RELAY_SYNC_DIR=str(tmp_path / "elsewhere"),
                RELAY_AUDIT_FILE=str(tmp_path / "elsewhere" / "audit.jsonl"),
            )
        )


# --- the running application ---------------------------------------------------------


def test_scoped_access_still_holds_for_messages_that_arrived_by_sync(
    make_node: NodeFactory,
    make_app: AppFactory,
    base_env: dict[str, str],
    remote: Path,
    token_store: TokenStore,
    owner: dict[str, str],
) -> None:
    other = make_node("nodea")
    name = other.post(thread="hq.plans", body="owner business")
    app = make_app(**sync_env({}, remote))
    with TestClient(app) as client:
        visitor = issue(
            token_store, "acme-bot", ["read:client-acme/*", "threads:list"], client=True
        )
        # The message is on this node (the owner can read it)...
        seen = client.get(f"/threads/hq.plans/messages/{name}", headers=owner)
        assert (seen.status_code, seen.json()["content"]) == (200, "owner business")
        # ...and a client token gets exactly what it gets for a thread that does not exist.
        hidden = client.get(f"/threads/hq.plans/messages/{name}", headers=visitor)
        absent = client.get("/threads/hq.nothing/messages/a-1.md", headers=visitor)
        assert (hidden.status_code, hidden.json()) == (absent.status_code, absent.json())
        assert hidden.status_code == 404
        assert (
            client.get("/threads", headers=visitor).json()
            == client.get("/threads", headers=visitor, params={"unused": "1"}).json()
        )
        assert "hq.plans" not in client.get("/threads", headers=visitor).text
        # A message posted through the API is stamped, committed and pushed.
        posted = client.post(
            "/threads/hq.plans/messages",
            headers=owner,
            json={"sender": "nick", "content": "reply"},
        )
        assert posted.status_code == 201
        assert "-nodeb-" in posted.json()["filename"]
        assert f"threads/hq.plans/{posted.json()['filename']}" in remote_files(remote)
        # The status route is the owner's alone.
        status = client.get("/sync", headers=owner)
        assert (status.status_code, status.json()["state"]) == (200, "ok")
        assert status.json()["unsynced_commits"] == 0
        assert client.get("/sync", headers=visitor).status_code == 403
        assert client.get("/sync").status_code == 401
    # Local records never entered the clone or the remote.
    store = Path(base_env["RELAY_DATA_DIR"]) / "store"
    assert {p.name for p in store.iterdir()} <= {
        ".git",
        ".gitignore",
        "threads",
        ".relay-sync.lock",
    }
    tracked = git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert all(path == ".gitignore" or path.startswith("threads/") for path in tracked)


def test_sync_status_when_sync_is_off(client: TestClient, owner: dict[str, str]) -> None:
    assert client.get("/sync", headers=owner).json() == {"enabled": False}


def test_the_timer_pulls_without_a_request(
    make_node: NodeFactory,
    make_app: AppFactory,
    remote: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_sleep = asyncio.sleep

    async def short_sleep(_: float) -> None:
        await real_sleep(0.02)

    monkeypatch.setattr("claude_relay.app.asyncio.sleep", short_sleep)
    other = make_node("nodea")
    app = make_app(**sync_env({}, remote))
    with TestClient(app) as client:
        name = other.post(body="arrives on its own")
        deadline = time.monotonic() + 10
        path = f"/threads/hq.plans/messages/{name}"
        while client.get(path, headers=auth(OWNER_TOKEN)).status_code != 200:
            assert time.monotonic() < deadline, "the timer never pulled the message"
            time.sleep(0.05)
    assert app.state.services.sync.status()["state"] == "ok"


def test_accepted_ref_tracks_what_the_remote_has(make_node: NodeFactory, remote: Path) -> None:
    node = make_node("nodea")
    node.post()
    assert git(node.repo, "rev-parse", ACCEPTED_REF) == git(remote, "rev-parse", "main")
