"""Errors raised by the protocol library. Nothing else escapes from BlindClient."""

from .models import BlindState


class BlindError(Exception):
    """Base class for every error of this library."""

    # What the blind reported, if it answered but could not do what was asked.
    state: BlindState | None = None


class BlindValueError(BlindError, ValueError):
    """The caller passed a value the blind must not receive."""


class BlindDataError(BlindError):
    """The blind sent data that makes no sense."""


class BlindConnectionError(BlindError):
    """The connection was lost or the blind stopped answering."""


class BlindUnreachableError(BlindConnectionError):
    """No connection could be made."""


class BlindTimeoutError(BlindConnectionError):
    """The whole operation took too long."""


class BlindAuthError(BlindError):
    """The blind rejected the key, and will do so again."""

    def __init__(self, message: str, *, was_reset: bool = False) -> None:
        """Remember whether the blind has no key any more, and can be paired."""
        super().__init__(message)
        self.was_reset = was_reset


class BlindUnknownKeyError(BlindError):
    """The blind is paired, but with a key that nobody here knows."""


class BlindKeyNotSavedError(BlindError):
    """The new key could not be stored, so the blind was not paired."""


class BlindBusyError(BlindError):
    """The blind is being calibrated, or the previous step is still running."""


class BlindMovedError(BlindError):
    """The blind has moved by itself, so this is not the position to save."""


class BlindUnsupportedError(BlindError):
    """The blind is too old for this."""


class BlindNotCalibratedError(BlindError):
    """The blind acknowledges moves but cannot make them until calibrated."""


class BlindLowVoltageError(BlindError):
    """The battery is too low to move the blind."""


class BlindMoveError(BlindError):
    """The blind did not reach the requested angle."""


class BlindSupersededError(BlindError):
    """A newer move replaced this one."""


class BlindUnexpectedError(BlindError):
    """An unforeseen error, logged with its traceback."""
