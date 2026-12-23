"""State shared by every dmcp process of the same user: the turn, the pace and the stop.

On disk there is only the time of the last request, and the reason and date of the stop.
"""

import json
import math
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from platformdirs import user_state_path

if sys.platform == "win32":
    import msvcrt

    def _lock(file: int) -> None:
        msvcrt.locking(file, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def _lock(file: int) -> None:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


_POLL_SECONDS = 0.05


class StateError(Exception):
    """The shared state cannot be used, so no request may be made."""


class HaltReason(StrEnum):
    TOKEN = "token"
    CAPTCHA = "captcha"
    VERIFICATION = "verification"


_REASONS = {
    HaltReason.TOKEN: "Discord rejected the token.",
    HaltReason.CAPTCHA: "Discord asked for a CAPTCHA.",
    HaltReason.VERIFICATION: "Discord asked to verify the account.",
}


@dataclass(frozen=True, slots=True)
class Halt:
    """Why and since when no requests are made."""

    reason: HaltReason
    since: datetime

    def __str__(self) -> str:
        since = self.since.astimezone().isoformat(sep=" ", timespec="minutes")
        fix = "store the current token with `dmcp auth set`, or run `dmcp resume`"
        if self.reason is not HaltReason.TOKEN:
            fix = "run `dmcp resume`"
        return (
            f"{_REASONS[self.reason]} All requests are stopped since {since}, in every session. "
            "Restarting does not change this. The owner must check the account in the official "
            f"Discord app first, and then {fix} in a terminal."
        )


@dataclass(frozen=True, slots=True)
class State:
    # Seconds since the epoch, because processes do not share any other clock.
    last_request: float | None = None
    halt: Halt | None = None

    def halted(self, halt: Halt) -> Self:
        """Add a stop. One that needs `dmcp resume` is never replaced."""
        if self.halt is not None and self.halt.reason is not HaltReason.TOKEN:
            return self
        return replace(self, halt=halt)


class StateLock:
    """The turn of one process. The system releases it if the process dies."""

    def __init__(self, store: "StateStore", file: int) -> None:
        self._store = store
        self._file = file

    def read(self) -> State:
        return self._store.read()

    def write(self, state: State) -> None:
        self._store._write(state)

    def release(self) -> None:
        os.close(self._file)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


def state_folder() -> Path:
    # A folder of its own, because on macOS the parent one also has the config.
    return user_state_path("discord-mcp", appauthor=False) / "state"


class StateStore:
    """The files with the shared state."""

    def __init__(self, folder: Path | None = None) -> None:
        self.folder = folder or state_folder()
        self._path = self.folder / "state.json"

    def try_lock(self) -> StateLock | None:
        """Take the turn, or return None if another process has it."""
        try:
            self._prepare_folder()
            file = os.open(self.folder / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as error:
            raise self._error("written", error) from None
        try:
            _lock(file)
        except (BlockingIOError, PermissionError):
            os.close(file)
            return None
        except OSError as error:
            os.close(file)
            raise self._error("locked", error) from None
        return StateLock(self, file)

    @contextmanager
    def lock(self, timeout: float) -> Iterator[StateLock]:
        """Wait for the turn, blocking the thread. Only for the command line."""
        deadline = time.monotonic() + timeout
        while (lock := self.try_lock()) is None:
            if time.monotonic() >= deadline:
                raise StateError("Another dmcp process is busy with a request. Try again later.")
            time.sleep(_POLL_SECONDS)
        with lock:
            yield lock

    def read(self) -> State:
        """Return the state. A missing file means that nothing has happened yet."""
        try:
            return _parse(json.loads(self._path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return State()
        except OSError as error:
            raise self._error("read", error) from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise StateError(
                f"The shared state in {self._path} is damaged, so requests may have been stopped. "
                "No requests are made. The owner must check the account in the official Discord "
                "app first, and then run `dmcp resume` in a terminal."
            ) from None

    def _write(self, state: State) -> None:
        data: dict[str, Any] = {"last_request": state.last_request, "halt": None}
        if state.halt is not None:
            data["halt"] = {
                "reason": state.halt.reason.value,
                "since": state.halt.since.isoformat(timespec="seconds"),
            }
        # Replaced in one step, so that a process that dies cannot leave half a file.
        temporary = self._path.with_suffix(".tmp")
        try:
            file = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with open(file, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        except OSError as error:
            raise self._error("written", error) from None

    def _prepare_folder(self) -> None:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Windows has no such permissions: there the folder is private because of its parents.
        if sys.platform != "win32" and self.folder.stat().st_mode & 0o077:
            self.folder.chmod(0o700)

    def _error(self, action: str, error: OSError) -> StateError:
        return StateError(
            f"The shared state in {self.folder} cannot be {action} ({type(error).__name__}). "
            "No requests are made without it. Check the permissions of that folder and the "
            "free disk space."
        )


def _parse(data: dict[str, Any]) -> State:
    """Read the content of the file, raising an ordinary error if anything is wrong."""
    last, halt = data["last_request"], data["halt"]
    if last is not None and (type(last) not in (int, float) or not math.isfinite(last)):
        raise ValueError
    if halt is None:
        return State(last)
    since = datetime.fromisoformat(halt["since"])
    if since.tzinfo is None:
        raise ValueError
    return State(last, Halt(HaltReason(halt["reason"]), since))


def new_halt(reason: HaltReason) -> Halt:
    return Halt(reason, datetime.now(UTC).replace(microsecond=0))
