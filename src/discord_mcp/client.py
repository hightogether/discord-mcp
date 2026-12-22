"""Read-only Discord access. This is the only module that imports discord.

Only the HTTP API is used. The gateway is never opened, so the account does not
appear online because of this program.
"""

import logging
from types import TracebackType
from typing import Any, NoReturn, Self

import discord
from discord.utils import Headers

from .models import Account

# At DEBUG level the library logs full responses, message text included.
logging.getLogger("discord").setLevel(logging.WARNING)

# Discord's error code for "You need to verify your account".
_VERIFICATION_REQUIRED = 40002

# The library waits out shorter rate limits by itself. It accepts no value below 30.
_MAX_RATE_LIMIT_WAIT = 30.0


class ClientError(Exception):
    """A Discord request failed. The message is safe to show to the user."""


class AccessHaltedError(ClientError):
    """Discord rejected the session. No more requests are made until restart."""


async def _skip_third_party_properties(*args: Any, **kwargs: Any) -> NoReturn:
    raise RuntimeError("Third-party property lookup is disabled")


# By default the library asks a server run by its author for client properties. When
# that lookup fails it gets them from Discord and Google instead, so make it fail
# before any request is sent.
Headers.get_api_properties = _skip_third_party_properties  # type: ignore[method-assign]


class DiscordClient:
    """An authenticated, read-only session."""

    def __init__(self) -> None:
        # No CAPTCHA handler is given, so a challenge raises CaptchaRequired.
        self._discord = discord.Client(max_ratelimit_timeout=_MAX_RATE_LIMIT_WAIT)
        self._halted: str | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._discord.close()

    async def login(self, token: str) -> Account:
        """Check the token over HTTP and return the account it belongs to."""
        self._ensure_not_halted()
        try:
            await self._discord.login(token)
        except (discord.DiscordException, OSError) as error:
            # "from None" keeps the request, which carries the token, out of tracebacks.
            raise self._translate(error) from None
        user = self._discord.user
        if user is None:
            raise ClientError("Discord did not return an account.")
        return Account(id=str(user.id), username=user.name)

    def _ensure_not_halted(self) -> None:
        if self._halted is not None:
            raise AccessHaltedError(self._halted)

    def _translate(self, error: Exception) -> ClientError:
        """Turn a library error into a readable one, halting when the account needs attention."""
        if isinstance(error, discord.LoginFailure) or getattr(error, "status", None) == 401:
            return self._halt("Discord rejected the token.")
        if isinstance(error, discord.CaptchaRequired):
            return self._halt("Discord asked for a CAPTCHA.")
        if isinstance(error, discord.HTTPException):
            if error.code == _VERIFICATION_REQUIRED:
                return self._halt("Discord asked to verify the account.")
            if error.status == 403:
                return ClientError("Discord denied access (403).")
            if error.status == 404:
                return ClientError("Not found on Discord (404).")
            return ClientError(f"Discord returned an error ({error.status}).")
        if isinstance(error, discord.RateLimited):
            return ClientError(
                f"Discord is limiting requests. Try again in {error.retry_after:.0f} seconds."
            )
        if isinstance(error, OSError):
            return ClientError("Could not connect to Discord. Check your network connection.")
        return ClientError(f"Unexpected Discord error ({type(error).__name__}).")

    def _halt(self, reason: str) -> AccessHaltedError:
        self._halted = (
            f"{reason} All requests are stopped until restart. "
            "Check your account in the official Discord app."
        )
        return AccessHaltedError(self._halted)
