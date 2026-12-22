import getpass
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from discord_mcp import doctor, keychain
from discord_mcp.__main__ import main
from discord_mcp.client import AccessHaltedError
from discord_mcp.config import Config
from discord_mcp.models import Account

TOKEN = "secret-token-value"


class FakeClient:
    error: Exception | None = None
    tokens: list[str | None] = []

    def __init__(self, config: Config, token_source: Callable[[], str | None]) -> None:
        self.token_source = token_source

    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    async def login(self) -> Account:
        self.tokens.append(self.token_source())
        if self.error:
            raise self.error
        return Account(id="42", username="daniel")


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(doctor, "config_path", lambda: path)
    monkeypatch.setattr(doctor, "DiscordClient", FakeClient)
    monkeypatch.setattr(FakeClient, "error", None)
    monkeypatch.setattr(FakeClient, "tokens", [])
    return path


def enter_token(monkeypatch: pytest.MonkeyPatch, value: str, tty: bool = True) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(getpass, "getpass", lambda prompt: value)


def test_auth_set_and_clear(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    enter_token(monkeypatch, f"  {TOKEN}\n")
    assert main(["auth", "set"]) == 0
    assert keychain.get_token() == TOKEN
    assert main(["auth", "clear"]) == 0
    assert keychain.get_token() is None
    assert main(["auth", "clear"]) == 0
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err


@pytest.mark.parametrize(("value", "tty"), [("  ", True), (TOKEN, False)])
def test_auth_set_refuses_empty_or_piped_input(
    monkeypatch: pytest.MonkeyPatch, value: str, tty: bool
) -> None:
    enter_token(monkeypatch, value, tty)
    assert main(["auth", "set"]) == 1
    assert keychain.get_token() is None


@pytest.mark.parametrize("argv", [["auth", "set", TOKEN], ["auth", TOKEN], [TOKEN]])
def test_token_argument_is_rejected_without_echo(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        main(argv)
    assert caught.value.code == 2
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err


def test_doctor_prints_the_username_but_not_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    keychain.set_token(TOKEN)
    assert main(["doctor"]) == 0
    output = capsys.readouterr()
    assert "logged in as daniel" in output.out
    assert TOKEN not in output.out + output.err


def test_doctor_without_a_token_skips_login(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["doctor"]) == 1
    assert "dmcp auth set" in capsys.readouterr().out
    assert FakeClient.tokens == []


def test_doctor_with_a_broken_config_skips_login(
    fakes: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keychain.set_token(TOKEN)
    fakes.write_text("[excludes]\n")
    assert main(["doctor"]) == 1
    assert "Unknown setting" in capsys.readouterr().out
    assert FakeClient.tokens == []


def test_doctor_reports_a_login_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keychain.set_token(TOKEN)
    monkeypatch.setattr(FakeClient, "error", AccessHaltedError("Discord rejected the token."))
    assert main(["doctor"]) == 1
    assert "Discord rejected the token." in capsys.readouterr().out


def test_serve_refuses_a_broken_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "broken.toml"
    path.write_text("[excludes]\n")
    monkeypatch.setattr("discord_mcp.config.config_path", lambda: path)
    assert main(["serve"]) == 1
    assert "Unknown setting" in capsys.readouterr().err
