"""The checks behind `dmcp doctor`."""

import asyncio

from . import keychain
from .client import ClientError, DiscordClient
from .config import Config, ConfigError, config_path, load_config
from .models import Account
from .state import StateError, StateStore

LOGIN_TIMEOUT = 60


def run_doctor() -> bool:
    """Print the result of each check and return whether all of them passed."""
    config = None

    path = config_path()
    try:
        config = load_config(path)
    except ConfigError as error:
        print(f"Config: error. {error}")
    else:
        print(f"Config: OK ({path if path.exists() else f'defaults, no file at {path}'})")
        if config.allow is not None:
            print(
                f"Allowed only: {len(config.allow.dm_ids)} DMs and "
                f"{len(config.allow.server_ids)} servers, as listed in [allow]"
            )

    token = None
    try:
        token = keychain.get_token()
    except keychain.KeychainError as error:
        print(f"Keychain: error. {error}")
    else:
        print("Keychain: OK" if token else "Keychain: no token. Run `dmcp auth set`.")

    can_request = False
    try:
        halt = StateStore().read().halt
    except StateError as error:
        print(f"Requests: error. {error}")
    else:
        can_request = halt is None
        print("Requests: OK, not stopped" if halt is None else f"Requests: STOPPED. {halt}")

    if config is None or not token or not can_request:
        print("Login: skipped")
        return False

    try:
        account = asyncio.run(_login(config, token))
    except TimeoutError:
        print(
            f"Login: error. No answer within {LOGIN_TIMEOUT} seconds. Discord is not answering, "
            "or another dmcp process is busy."
        )
        return False
    except ClientError as error:
        print(f"Login: error. {error}")
        return False
    print(f"Login: OK, logged in as {account.username}")
    return True


async def _login(config: Config, token: str) -> Account:
    async with asyncio.timeout(LOGIN_TIMEOUT), DiscordClient(config, lambda: token) as client:
        return await client.login()
