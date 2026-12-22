from pathlib import Path

import pytest

from discord_mcp.config import Allowances, Config, ConfigError, load_config


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.toml")
    assert config == Config()
    assert config.limits.min_seconds_between_requests == 1.0
    assert config.limits.max_requests_per_tool_call == 10


def test_values_are_loaded_and_ids_become_strings(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        '[exclude]\ndm_ids = ["123"]\nuser_ids = [456]\n'
        "[limits]\nmin_seconds_between_requests = 2\nmax_requests_per_tool_call = 5\n",
    )
    config = load_config(path)
    assert config.exclude.dm_ids == {"123"}
    assert config.exclude.server_ids == frozenset()
    assert config.exclude.user_ids == {"456"}
    assert config.limits.min_seconds_between_requests == 2.0
    assert config.limits.max_requests_per_tool_call == 5


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[exclude]\n", None),
        ("[allow]\n", Allowances()),
        ("[allow]\ndm_ids = [123]\n", Allowances(dm_ids=frozenset({"123"}))),
        ('[allow]\nserver_ids = ["9"]\n', Allowances(server_ids=frozenset({"9"}))),
    ],
)
def test_a_missing_allow_section_differs_from_an_empty_one(
    tmp_path: Path, text: str, expected: Allowances | None
) -> None:
    assert load_config(write(tmp_path, text)).allow == expected


@pytest.mark.parametrize(
    "text",
    [
        "not toml",
        "[excludes]\n",
        "exclude = 1",
        "[exclude]\nuser_id = []",
        '[exclude]\nuser_ids = "1"',
        '[exclude]\nuser_ids = ["alex"]',
        "[exclude]\nuser_ids = [true]",
        "[exclude]\nuser_ids = [-1]",
        "[allowed]\n",
        "allow = []",
        "[allow]\nuser_ids = []",
        "[allow]\ndm_id = []",
        '[allow]\ndm_ids = "1"',
        '[allow]\nserver_ids = ["club"]',
        "[limits]\nmin_seconds_between_requests = -1",
        "[limits]\nmin_seconds_between_requests = nan",
        "[limits]\nmax_requests_per_tool_call = 0",
        "[limits]\nmax_requests_per_tool_call = 1.5",
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, text))
