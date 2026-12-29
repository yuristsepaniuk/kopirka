"""Exit codes and the exception used to carry them out of the call stack."""

from __future__ import annotations

from enum import IntEnum


class Exit(IntEnum):
    """Process exit codes. Stable: scripts may depend on them."""

    OK = 0
    USAGE = 1
    NO_READABLE = 2
    NO_WRITABLE = 3
    NO_DRIVES = 4
    ERRORS = 5
    LOCKED = 6
    AWAITING_CONFIRM = 7
    PAIR_MISMATCH = 8
    NOT_CONFIGURED = 9


class KopirkaError(Exception):
    """An error that maps onto a specific exit code.

    `hint` is a second line printed after the message, meant to tell the user what
    to do about it. Keep messages free of tracebacks: this is a tool people run
    while holding a flash drive, not a library.
    """

    def __init__(
        self,
        message: str,
        exit_code: Exit = Exit.ERRORS,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.hint = hint
