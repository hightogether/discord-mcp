"""A dmcp session with a simulated Discord, run as a separate process by test_state.py.

It does one action per line of its input, and prints the outcome of each one.
"""

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
from discord.http import HTTPClient, Route

from discord_mcp import state
from discord_mcp.client import ClientError, DiscordClient
from discord_mcp.config import Config, Limits

USER = {"id": "42", "username": "daniel", "discriminator": "0", "avatar": None}


def main(folder: Path, pause: float) -> None:
    state.state_folder = lambda: folder / "state"

    async def request(route: Route, **kwargs: Any) -> Any:
        start = time.time()
        if (folder / "hang").exists():
            (folder / "hanging").touch()
            await asyncio.sleep(60)
        await asyncio.sleep(0.02)
        with (folder / "requests").open("a") as log:
            log.write(json.dumps([start, time.time()]) + "\n")
        if (folder / "captcha").exists():
            response: Any = SimpleNamespace(status=400, reason="x")
            raise discord.CaptchaRequired(response, {"captcha_key": ["x"]})  # type: ignore[typeddict-item]
        return USER if route.url.endswith("/users/@me") else []

    HTTPClient.request = staticmethod(request)  # type: ignore[method-assign, assignment]

    async def run() -> None:
        async with DiscordClient(Config(limits=Limits(pause, 10)), lambda: "token") as client:
            print("ready", flush=True)
            while line := await asyncio.to_thread(sys.stdin.readline):
                try:
                    for _ in range(int(line)):
                        await client.list_servers()
                    print("ok", flush=True)
                except ClientError as error:
                    print(f"{type(error).__name__}: {error}", flush=True)

    asyncio.run(run())


if __name__ == "__main__":
    main(Path(sys.argv[1]), float(sys.argv[2]))
