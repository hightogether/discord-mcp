"""Configuration file loading and validation."""

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from platformdirs import user_config_path


class ConfigError(Exception):
    """The configuration file is invalid."""


@dataclass(frozen=True, slots=True)
class Exclusions:
    dm_ids: frozenset[str] = frozenset()
    server_ids: frozenset[str] = frozenset()
    user_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Allowances:
    """The only DMs and servers that may be seen. An empty list allows none."""

    dm_ids: frozenset[str] = frozenset()
    server_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Limits:
    min_seconds_between_requests: float = 1.0
    max_requests_per_tool_call: int = 10


@dataclass(frozen=True, slots=True)
class Config:
    exclude: Exclusions = field(default_factory=Exclusions)
    limits: Limits = field(default_factory=Limits)
    # None when the file has no [allow] section, which allows everything.
    allow: Allowances | None = None


def config_path() -> Path:
    return user_config_path("discord-mcp", appauthor=False) / "config.toml"


def load_config(path: Path | None = None) -> Config:
    """Load the configuration, or the defaults when the file does not exist."""
    path = path or config_path()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Cannot read {path}: {error}") from error

    # Unknown names are errors: a misspelled exclusion must not be silently ignored.
    _reject_unknown(data, {"exclude", "allow", "limits"}, "the top level")
    return Config(
        exclude=_parse_exclusions(_table(data, "exclude")),
        limits=_parse_limits(_table(data, "limits")),
        allow=_parse_allowances(_table(data, "allow")) if "allow" in data else None,
    )


def _parse_exclusions(table: Mapping[str, Any]) -> Exclusions:
    _reject_unknown(table, {"dm_ids", "server_ids", "user_ids"}, "[exclude]")
    return Exclusions(
        dm_ids=_ids(table, "exclude", "dm_ids"),
        server_ids=_ids(table, "exclude", "server_ids"),
        user_ids=_ids(table, "exclude", "user_ids"),
    )


def _parse_allowances(table: Mapping[str, Any]) -> Allowances:
    _reject_unknown(table, {"dm_ids", "server_ids"}, "[allow]")
    return Allowances(
        dm_ids=_ids(table, "allow", "dm_ids"),
        server_ids=_ids(table, "allow", "server_ids"),
    )


def _parse_limits(table: Mapping[str, Any]) -> Limits:
    _reject_unknown(
        table, {"min_seconds_between_requests", "max_requests_per_tool_call"}, "[limits]"
    )
    defaults = Limits()
    spacing = table.get("min_seconds_between_requests", defaults.min_seconds_between_requests)
    if type(spacing) not in (int, float) or not math.isfinite(spacing) or spacing < 0:
        raise ConfigError("limits.min_seconds_between_requests must be a number, 0 or greater.")
    maximum = table.get("max_requests_per_tool_call", defaults.max_requests_per_tool_call)
    if type(maximum) is not int or maximum < 1:
        raise ConfigError("limits.max_requests_per_tool_call must be a whole number, 1 or greater.")
    return Limits(float(spacing), maximum)


def _table(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"{name} must be a table, written as [{name}].")
    return table


def _ids(table: Mapping[str, Any], section: str, name: str) -> frozenset[str]:
    """Read a list of Discord IDs, written either as strings or as integers."""
    values = table.get(name, [])
    if not isinstance(values, list):
        raise ConfigError(f"{section}.{name} must be a list of Discord IDs.")
    ids = set()
    for value in values:
        text = str(value) if type(value) is int else value
        if not isinstance(text, str) or not (text.isascii() and text.isdigit()):
            raise ConfigError(f"{section}.{name} must contain only numeric Discord IDs.")
        ids.add(text)
    return frozenset(ids)


def _reject_unknown(table: Mapping[str, Any], known: set[str], where: str) -> None:
    unknown = sorted(set(table) - known)
    if unknown:
        raise ConfigError(f"Unknown setting in {where}: {', '.join(unknown)}.")
