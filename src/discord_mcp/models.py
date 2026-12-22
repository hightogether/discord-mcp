"""Plain data returned by client.py, free of any Discord library type."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Account:
    """The logged-in user."""

    id: str
    username: str
