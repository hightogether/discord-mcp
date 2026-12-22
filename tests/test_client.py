"""Tests for client.py, with the library's HTTP layer replaced."""

import asyncio
import logging
import traceback
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord.http import HTTPClient
from discord.utils import Headers

from discord_mcp.client import AccessHaltedError, ClientError, DiscordClient
from discord_mcp.config import Config, Limits

TOKEN = "secret-token-value"
USER = {"id": "42", "username": "daniel", "discriminator": "0", "avatar": None}


class FakeApi:
    """Answers every library request with one result and counts the calls."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls = 0

    async def request(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def install(monkeypatch: pytest.MonkeyPatch, result: Any) -> FakeApi:
    api = FakeApi(result)
    monkeypatch.setattr(HTTPClient, "request", api.request)
    return api


def make_client() -> DiscordClient:
    return DiscordClient(Config(limits=Limits(0, 10)), lambda: TOKEN)


def response(status: int) -> Any:
    return SimpleNamespace(status=status, reason="reason")


def captcha() -> discord.CaptchaRequired:
    return discord.CaptchaRequired(response(400), {"captcha_key": ["captcha-required"]})  # type: ignore[typeddict-item]


def test_login_returns_the_account_without_opening_the_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_gateway(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("The gateway must not be opened")

    monkeypatch.setattr(discord.Client, "connect", no_gateway)
    monkeypatch.setattr(HTTPClient, "ws_connect", no_gateway)
    install(monkeypatch, USER)

    async def run() -> None:
        async with make_client() as client:
            account = await client.login()
        assert account.id == "42"
        assert account.username == "daniel"

    asyncio.run(run())


@pytest.mark.parametrize(
    "error",
    [
        discord.HTTPException(response(401), "unauthorized"),
        captcha(),
        discord.Forbidden(response(403), {"code": 40002, "message": "verify"}),
    ],
    ids=["401", "captcha", "verification"],
)
def test_account_problems_halt_further_requests(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    api = install(monkeypatch, error)

    async def run() -> None:
        async with make_client() as client:
            for _ in range(2):
                with pytest.raises(AccessHaltedError, match="official Discord app"):
                    await client.login()

    asyncio.run(run())
    assert api.calls == 1


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (discord.Forbidden(response(403), "no"), "403"),
        (discord.NotFound(response(404), "no"), "404"),
        (discord.DiscordServerError(response(500), "no"), "500"),
        (discord.RateLimited(90), "90 seconds"),
        (OSError("offline"), "network"),
    ],
)
def test_other_errors_are_readable_and_do_not_halt(
    monkeypatch: pytest.MonkeyPatch, error: Exception, message: str
) -> None:
    api = install(monkeypatch, error)

    async def run() -> None:
        async with make_client() as client:
            for _ in range(2):
                with pytest.raises(ClientError, match=message) as caught:
                    await client.login()
                assert not isinstance(caught.value, AccessHaltedError)

    asyncio.run(run())
    assert api.calls == 2


def test_token_never_appears_in_errors_or_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    install(monkeypatch, discord.HTTPException(response(401), f"bad {TOKEN}"))

    async def run() -> None:
        async with make_client() as client:
            await client.login()

    with pytest.raises(AccessHaltedError) as caught:
        asyncio.run(run())
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
    assert TOKEN not in caplog.text


def test_library_debug_logging_is_off() -> None:
    assert not logging.getLogger("discord.http").isEnabledFor(logging.INFO)


def test_header_setup_never_contacts_third_party_servers() -> None:
    urls: list[str] = []

    class RecordingSession:
        def _record(self, url: str, **kwargs: Any) -> Any:
            urls.append(url)
            raise OSError("offline")

        get = post = _record

    asyncio.run(Headers.default(RecordingSession()))  # type: ignore[arg-type]
    assert urls
    assert all(
        url.startswith(("https://discord.com/", "https://versionhistory.googleapis.com/"))
        for url in urls
    )
