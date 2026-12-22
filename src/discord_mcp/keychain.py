"""Token storage in the system keychain."""

import keyring
from keyring.errors import KeyringError

SERVICE = "discord-mcp"
ENTRY = "token"


class KeychainError(Exception):
    """The system keychain could not be used."""


def get_token() -> str | None:
    try:
        return keyring.get_password(SERVICE, ENTRY)
    except KeyringError:
        raise KeychainError("The system keychain could not be read.") from None


def set_token(token: str) -> None:
    try:
        keyring.set_password(SERVICE, ENTRY, token)
    except KeyringError:
        raise KeychainError("The token could not be saved in the system keychain.") from None


def clear_token() -> bool:
    """Remove the token. Return False when there was none."""
    if get_token() is None:
        return False
    try:
        keyring.delete_password(SERVICE, ENTRY)
    except KeyringError:
        raise KeychainError("The token could not be removed from the system keychain.") from None
    return True
