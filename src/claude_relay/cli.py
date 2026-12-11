"""Command-line interface: run the server and manage guest tokens."""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import sys
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

import uvicorn

from claude_relay import __version__
from claude_relay.app import create_app
from claude_relay.config import ConfigError, Settings, load_env_file
from claude_relay.errors import InvalidInputError
from claude_relay.guests import GuestStore
from claude_relay.mcp.tools import markdown_table
from claude_relay.timeutil import format_timestamp, utc_now


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claude-relay", description=__doc__)
    parser.add_argument("--version", action="version", version=f"claude-relay {__version__}")
    parser.add_argument(
        "--env-file",
        type=Path,
        help="read KEY=VALUE settings from this file; real environment variables win",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the HTTP server")
    commands.add_parser("token", help="print a new random token suitable for RELAY_OWNER_TOKEN")
    commands.add_parser("tools", help="print the MCP tool table as Markdown")

    guest = commands.add_parser("guest", help="manage guest tokens")
    actions = guest.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="create a guest and print its token once")
    add.add_argument("name")
    add.add_argument("--threads", required=True, help="comma-separated thread names")
    add.add_argument("--days", type=int, default=14, help="lifetime in days; 0 never expires")
    actions.add_parser("list", help="show guests")
    revoke = actions.add_parser("revoke", help="remove every token issued under a name")
    revoke.add_argument("name")
    return parser


def _load_settings(env_file: Path | None) -> Settings:
    env = dict(load_env_file(env_file)) if env_file is not None else {}
    env.update(os.environ)
    return Settings.from_env(env)


def _guest_command(args: argparse.Namespace, settings: Settings) -> int:
    store = GuestStore(settings.guests_file, utc_now)
    if args.action == "add":
        if args.days < 0:
            raise ConfigError("--days cannot be negative")
        threads = [item.strip() for item in args.threads.split(",") if item.strip()]
        token = store.add(args.name, threads, timedelta(days=args.days) if args.days else None)
        print(f"guest:   {args.name}")
        print(f"threads: {', '.join(threads)}")
        print(f"expires: {f'in {args.days} days' if args.days else 'never'}")
        print(f"token:   {token}")
        print("The token is shown once and is not stored. Send it over a private channel.")
    elif args.action == "list":
        records = store.load()
        if not records:
            print("no guests")
        for record in records.values():
            expiry = format_timestamp(record.expires_at) if record.expires_at else "never"
            print(f"{record.name}\t{','.join(record.threads)}\texpires {expiry}")
    else:
        print(f"revoked {store.revoke(args.name)} token(s) for {args.name}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "token":
        print(secrets.token_urlsafe(32))
        return 0
    if args.command == "tools":
        print(markdown_table())
        return 0
    try:
        settings = _load_settings(args.env_file)
        if args.command == "guest":
            return _guest_command(args, settings)
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )
        app = create_app(settings)
    except (ConfigError, InvalidInputError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    return 0
