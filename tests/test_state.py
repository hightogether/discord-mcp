"""Tests for the state shared between processes, some of them with real processes."""

import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from test_client import USER, install, response

from discord_mcp import keychain
from discord_mcp.__main__ import main
from discord_mcp.client import AccessHaltedError, ClientError, DiscordClient
from discord_mcp.config import Config, Limits
from discord_mcp.limits import RequestBudget, Throttle
from discord_mcp.state import Halt, HaltReason, State, StateError, StateStore, new_halt

WORKER = Path(__file__).with_name("worker.py")
PAUSE = 0.15

type Start = Callable[[], "Session"]


class Session:
    """A separate dmcp process."""

    def __init__(self, folder: Path) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(WORKER), str(folder), str(PAUSE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.answer() == "ready"

    def ask(self, times: int = 1) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(f"{times}\n")
        self.process.stdin.flush()

    def answer(self) -> str:
        assert self.process.stdout is not None
        return self.process.stdout.readline().strip()


@pytest.fixture
def start(tmp_path: Path, state_folder: Path) -> Iterator[Start]:
    state_folder.parent.mkdir()
    sessions = []

    def open_session() -> Session:
        sessions.append(Session(state_folder.parent))
        return sessions[-1]

    yield open_session
    for session in sessions:
        session.process.kill()
        session.process.communicate()


def requests(folder: Path) -> list[tuple[float, float]]:
    path = folder.parent / "requests"
    lines = path.read_text().splitlines() if path.exists() else []
    return sorted((start, end) for start, end in map(json.loads, lines))


def confirm(monkeypatch: pytest.MonkeyPatch, answer: str = "yes", tty: bool = True) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: tty))
    monkeypatch.setattr("builtins.input", lambda prompt: answer)


def save(state: State) -> None:
    with StateStore().lock(1) as lock:
        lock.write(state)


def login(token: str = "token") -> None:
    async def run() -> None:
        async with DiscordClient(Config(limits=Limits(0, 10)), lambda: token) as client:
            await client.login()

    asyncio.run(run())


# Between processes


def test_two_processes_share_the_turn_and_the_pause(start: Start, state_folder: Path) -> None:
    sessions = [start(), start()]
    for session in sessions:
        session.ask(4)
    assert [session.answer() for session in sessions] == ["ok", "ok"]
    spans = requests(state_folder)
    # Each one logs in and lists the servers four times.
    assert len(spans) == 10
    for (_, end), (begin, _) in zip(spans, spans[1:], strict=False):
        assert begin - end >= PAUSE - 0.01


def test_a_process_that_dies_does_not_block_the_others(start: Start, state_folder: Path) -> None:
    (state_folder.parent / "hang").touch()
    first, second = start(), start()
    first.ask()
    deadline = time.monotonic() + 10
    while not (state_folder.parent / "hanging").exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    (state_folder.parent / "hang").unlink()
    second.ask()
    time.sleep(0.3)
    assert requests(state_folder) == []

    first.process.kill()
    assert second.answer() == "ok"
    assert len(requests(state_folder)) == 2


def test_a_stop_reaches_open_and_new_sessions_until_resumed(
    start: Start, state_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = start(), start()
    second.ask()
    assert second.answer() == "ok"
    (state_folder.parent / "captcha").touch()
    first.ask()
    assert "CAPTCHA" in first.answer()
    (state_folder.parent / "captcha").unlink()

    count = len(requests(state_folder))
    for session in (first, second, start()):
        session.ask()
        answer = session.answer()
        assert answer.startswith("AccessHaltedError") and "dmcp resume" in answer
    assert len(requests(state_folder)) == count

    confirm(monkeypatch)
    assert main(["resume"]) == 0
    for session in (first, second):
        session.ask()
        assert session.answer() == "ok"


# Waiting


def test_waiting_for_the_turn_does_not_block_the_event_loop() -> None:
    store = StateStore()

    async def request() -> None:
        async with Throttle(0, store).slot(RequestBudget(1)):
            pass

    async def run() -> None:
        lock = store.try_lock()
        assert lock is not None
        task = asyncio.create_task(request())
        started = time.monotonic()
        for _ in range(10):
            await asyncio.sleep(0.01)
        assert time.monotonic() - started < 0.5 and not task.done()
        lock.release()
        await asyncio.wait_for(task, 5)

        # Giving up while waiting must not keep the turn.
        lock = store.try_lock()
        assert lock is not None
        task = asyncio.create_task(request())
        await asyncio.sleep(0.05)
        task.cancel()
        lock.release()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(request(), 5)

    asyncio.run(run())


def test_a_clock_set_back_does_not_cause_a_long_wait() -> None:
    save(State(last_request=time.time() + 100000))

    async def run() -> None:
        async with asyncio.timeout(5), Throttle(0.05, StateStore()).slot(RequestBudget(1)):
            pass

    asyncio.run(run())


# What is saved


def test_only_times_and_the_reason_are_saved_and_privately(
    monkeypatch: pytest.MonkeyPatch, state_folder: Path
) -> None:
    install(monkeypatch, discord.HTTPException(response(401), "secret-token"))
    with pytest.raises(AccessHaltedError):
        login("secret-token")
    data = json.loads((state_folder / "state.json").read_text())
    assert set(data) == {"last_request", "halt"} and set(data["halt"]) == {"reason", "since"}
    assert data["halt"]["reason"] == "token"
    assert {path.name for path in state_folder.iterdir()} == {"lock", "state.json"}
    assert not any("secret-token" in path.read_text() for path in state_folder.iterdir())
    if sys.platform != "win32":
        assert state_folder.stat().st_mode & 0o777 == 0o700
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in state_folder.iterdir())


@pytest.mark.parametrize(
    "content",
    ["", "{", "[]", "{}", '{"last_request": "x", "halt": null}']
    + ['{"last_request": 1, "halt": {"reason": "other", "since": "2026-12-01T00:00:00+00:00"}}'],
)
def test_damaged_state_stops_requests_until_resumed(
    monkeypatch: pytest.MonkeyPatch, state_folder: Path, content: str
) -> None:
    api = install(monkeypatch, USER)
    state_folder.mkdir(parents=True)
    (state_folder / "state.json").write_text(content)
    with pytest.raises(ClientError, match="damaged"):
        login()
    assert api.calls == 0

    confirm(monkeypatch)
    assert main(["resume"]) == 0
    login()
    assert api.calls == 1


def test_state_that_cannot_be_written_stops_requests(
    monkeypatch: pytest.MonkeyPatch, state_folder: Path
) -> None:
    api = install(monkeypatch, USER)
    # A file where the folder should be.
    state_folder.parent.mkdir()
    state_folder.write_text("")
    with pytest.raises(ClientError, match="cannot be written"):
        login()

    state_folder.unlink()

    def full(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("discord_mcp.state.os.replace", full)
    with pytest.raises(ClientError, match="cannot be written"):
        login()
    assert api.calls == 0


def test_a_stop_that_could_not_be_saved_is_saved_later(monkeypatch: pytest.MonkeyPatch) -> None:
    api = install(monkeypatch, None)
    api.result = discord.HTTPException(response(401), "x")
    real = StateStore._write

    def fail_with_halt(store: StateStore, state: State) -> None:
        if state.halt is not None:
            raise StateError("cannot be written")
        real(store, state)

    async def run() -> None:
        async with DiscordClient(Config(limits=Limits(0, 10)), lambda: "token") as client:
            monkeypatch.setattr(StateStore, "_write", fail_with_halt)
            with pytest.raises(AccessHaltedError):
                await client.login()
            with pytest.raises(ClientError, match="cannot be written"):
                await client.login()
            monkeypatch.setattr(StateStore, "_write", real)
            with pytest.raises(AccessHaltedError):
                await client.login()

    asyncio.run(run())
    assert api.calls == 1
    assert StateStore().read().halt is not None


# Commands


def test_resume_needs_a_person_who_confirms(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    confirm(monkeypatch)
    assert main(["resume"]) == 0
    assert "not stopped" in capsys.readouterr().out

    save(State(1.0, new_halt(HaltReason.CAPTCHA)))
    for answer, tty in (("yes", False), ("no", True), ("", True)):
        confirm(monkeypatch, answer, tty)
        assert main(["resume"]) == 1
        assert StateStore().read().halt is not None
    assert "official Discord app" in capsys.readouterr().out

    def closed(prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", closed)
    assert main(["resume"]) == 130
    assert StateStore().read().halt is not None

    confirm(monkeypatch)
    assert main(["resume"]) == 0
    assert StateStore().read() == State(1.0)


@pytest.mark.parametrize("reason", list(HaltReason))
def test_a_new_token_only_clears_the_stop_of_a_rejected_one(
    monkeypatch: pytest.MonkeyPatch, reason: HaltReason
) -> None:
    halt = new_halt(reason)
    save(State(1.0, halt))
    confirm(monkeypatch)
    monkeypatch.setattr("getpass.getpass", lambda prompt: "new")
    assert main(["auth", "set"]) == 0
    assert keychain.get_token() == "new"
    assert StateStore().read().halt == (None if reason is HaltReason.TOKEN else halt)


def test_an_open_session_never_uses_a_replaced_token(monkeypatch: pytest.MonkeyPatch) -> None:
    api = install(monkeypatch, USER)
    tokens = ["old"]

    async def run() -> None:
        async with DiscordClient(Config(limits=Limits(0, 10)), lambda: tokens[-1]) as client:
            await client.login()
            tokens.append("new")
            with pytest.raises(ClientError, match="token has changed"):
                await client.list_servers()

    asyncio.run(run())
    assert api.calls == 1


def test_a_token_replaced_during_a_request_is_not_blamed(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, discord.HTTPException(response(401), "x"))
    tokens = iter(["old", "new"])

    async def run() -> None:
        async with DiscordClient(Config(limits=Limits(0, 10)), lambda: next(tokens)) as client:
            with pytest.raises(ClientError, match="token has changed"):
                await client.login()

    asyncio.run(run())
    assert StateStore().read().halt is None


def test_a_stop_for_the_account_is_not_replaced_by_one_for_the_token() -> None:
    captcha, token = new_halt(HaltReason.CAPTCHA), new_halt(HaltReason.TOKEN)
    assert State(halt=captcha).halted(token).halt == captcha
    assert State(halt=token).halted(captcha).halt == captcha
    assert isinstance(State().halted(token).halt, Halt)


@pytest.mark.parametrize("damaged", [False, True])
def test_doctor_reports_the_stop_without_contacting_discord(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state_folder: Path,
    tmp_path: Path,
    damaged: bool,
) -> None:
    api = install(monkeypatch, USER)
    monkeypatch.setattr("discord_mcp.doctor.config_path", lambda: tmp_path / "config.toml")
    keychain.set_token("token")
    assert main(["doctor"]) == 0
    assert "Requests: OK" in capsys.readouterr().out and api.calls == 1

    save(State(1.0, new_halt(HaltReason.CAPTCHA)))
    if damaged:
        (state_folder / "state.json").write_text("{")
    assert main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert ("damaged" if damaged else "STOPPED. Discord asked for a CAPTCHA") in output
    assert "Login: skipped" in output and api.calls == 1
