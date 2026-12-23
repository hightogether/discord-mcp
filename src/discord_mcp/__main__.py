"""Command-line entry point."""

import argparse
import getpass
import logging
import sys
from collections.abc import Sequence
from dataclasses import replace
from typing import NoReturn

from . import keychain
from .state import HaltReason, State, StateError, StateStore

# How long to wait for a request of another process to end.
_LOCK_TIMEOUT = 30


class _Parser(argparse.ArgumentParser):
    """A parser that never echoes arguments, in case one of them is a token."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. Never pass the token as an argument.\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="dmcp", description="Read-only MCP server for your Discord messages.")
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("auth", help="manage the stored token")
    actions = auth.add_subparsers(dest="action", required=True)
    actions.add_parser("set", help="store the token in the system keychain")
    actions.add_parser("clear", help="remove the token from the system keychain")
    commands.add_parser("doctor", help="check the keychain, config and login")
    commands.add_parser("resume", help="allow requests again after a stop")
    commands.add_parser("serve", help="run the MCP server over stdio")
    return parser


def _auth_set() -> int:
    # Without a terminal, getpass would fall back to visible input.
    if not sys.stdin.isatty():
        print("Run this command in an interactive terminal.", file=sys.stderr)
        return 1
    token = getpass.getpass("Discord token (hidden): ").strip()
    if not token:
        print("No token entered. Nothing was changed.", file=sys.stderr)
        return 1
    keychain.set_token(token)
    print("Token stored in the system keychain.")
    # Only after storing the token, so that no session tries the old one again.
    with StateStore().lock(_LOCK_TIMEOUT) as lock:
        state = lock.read()
        if state.halt is None:
            return 0
        if state.halt.reason is HaltReason.TOKEN:
            lock.write(replace(state, halt=None))
            print("Requests were stopped because of the previous token. They are allowed again.")
        else:
            print(f"Requests are still stopped. {state.halt}")
    return 0


def _auth_clear() -> int:
    removed = keychain.clear_token()
    print("Token removed from the system keychain." if removed else "There was no stored token.")
    return 0


def _resume() -> int:
    store = StateStore()
    try:
        halt = store.read().halt
    except StateError as error:
        print(error)
    else:
        if halt is None:
            print("Requests are not stopped. Nothing was changed.")
            return 0
        print(halt)
    # A person must decide this, not a program that runs commands.
    if not sys.stdin.isatty():
        print("Run this command in an interactive terminal.", file=sys.stderr)
        return 1
    print("\nOpen the official Discord app and solve anything it asks for before continuing.")
    if input("Type yes if the account works normally there: ").strip().lower() != "yes":
        print("Requests are still stopped. Nothing was changed.")
        return 1
    with store.lock(_LOCK_TIMEOUT) as lock:
        try:
            state = lock.read()
        except StateError:
            # Unreadable, so start again.
            state = State()
        lock.write(replace(state, halt=None))
    print("Requests are allowed again, also in the sessions already open.")
    return 0


def _serve() -> int:
    from .client import DiscordClient
    from .config import ConfigError, load_config
    from .server import create_server

    # Refuse to start with a broken config, because its exclusions could not be applied.
    try:
        config = load_config()
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    create_server(DiscordClient(config, keychain.get_token)).run("stdio")
    return 0


def _doctor() -> int:
    from .doctor import run_doctor

    return 0 if run_doctor() else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    # Logs go to stderr because stdout carries the MCP protocol.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    logging.getLogger("discord_mcp").setLevel(logging.INFO)
    try:
        if args.command == "auth":
            return _auth_set() if args.action == "set" else _auth_clear()
        if args.command == "resume":
            return _resume()
        return _doctor() if args.command == "doctor" else _serve()
    except (keychain.KeychainError, StateError) as error:
        print(error, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("Cancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
