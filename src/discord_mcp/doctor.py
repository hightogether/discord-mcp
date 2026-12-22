"""The checks behind `dmcp doctor`."""

import asyncio

from . import keychain
from .client import ClientError, DiscordClient
from .config import ConfigError, config_path, load_config
from .models import Account

LOGIN_TIMEOUT = 60


def run_doctor() -> bool:
    """Print the result of each check and return whether all of them passed."""
    ready = True

    path = config_path()
    try:
        load_config(path)
    except ConfigError as error:
        ready = False
        print(f"Config: error. {error}")
    else:
        print(f"Config: OK ({path if path.exists() else f'defaults, no file at {path}'})")

    token = None
    try:
        token = keychain.get_token()
    except keychain.KeychainError as error:
        print(f"Keychain: error. {error}")
    else:
        print("Keychain: OK" if token else "Keychain: no token. Run `dmcp auth set`.")

    if not ready or not token:
        print("Login: skipped")
        return False

    try:
        account = asyncio.run(_login(token))
    except TimeoutError:
        print(f"Login: error. Discord did not answer within {LOGIN_TIMEOUT} seconds.")
        return False
    except ClientError as error:
        print(f"Login: error. {error}")
        return False
    print(f"Login: OK, logged in as {account.username}")
    return True


async def _login(token: str) -> Account:
    async with asyncio.timeout(LOGIN_TIMEOUT), DiscordClient() as client:
        return await client.login(token)
