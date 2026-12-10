"""Exception hierarchy. Every error core raises on purpose is an ``XfcError``."""

from __future__ import annotations

from typing import Any


class XfcError(Exception):
    """Base class of all XFileConverter errors."""


class VersionError(XfcError, ValueError):
    """An invalid version or version specifier."""


class SchemaError(XfcError, ValueError):
    """Values that don't match a field schema (options or config).

    ``problems`` maps a field name (or ``""`` for the whole set) to a message.
    """

    def __init__(self, problems: dict[str, str]) -> None:
        self.problems = dict(problems)
        super().__init__("; ".join(f"{k}: {v}" if k else v for k, v in self.problems.items()))


class ManifestError(XfcError):
    """A module manifest that is missing or invalid."""

    def __init__(self, message: str, problems: list[Any] | None = None) -> None:
        self.problems = list(problems or [])
        detail = "".join(f"\n  {p}" for p in self.problems)
        super().__init__(message + detail)


class StateError(XfcError):
    """The install root, ``installed.json`` or a process snapshot is unusable."""


class ConfigError(XfcError):
    """A module config file that can't be read, validated or migrated."""


class DetectionError(XfcError):
    """The format of an input file could not be determined."""


class UnknownFormatError(XfcError):
    """A format id or alias that no installed module declares."""


class NoRouteError(XfcError):
    """No chain of conversions leads from the source to the target format."""

    def __init__(
        self,
        source: str,
        target: str,
        reachable: frozenset[str] = frozenset(),
        can_reach_target: frozenset[str] = frozenset(),
        reason: str = "",
    ) -> None:
        self.source = source
        self.target = target
        self.reachable = reachable
        self.can_reach_target = can_reach_target
        super().__init__(reason or f"no conversion route from {source} to {target}")


class OptionError(XfcError):
    """A user option that no step of the route accepts, or one that is ambiguous."""


class WorkerError(XfcError):
    """Base class for failures of a worker process."""


class ProtocolError(WorkerError):
    """The worker spoke an incompatible or malformed protocol."""


class WorkerCrashed(WorkerError):
    """The worker process died while it was busy."""

    def __init__(self, module: str, exit_code: int | None, stderr_tail: str = "") -> None:
        self.module = module
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail
        msg = f"worker for {module} exited unexpectedly (exit code {exit_code})"
        if stderr_tail:
            msg += "\n--- last worker output ---\n" + stderr_tail
        super().__init__(msg)


class ConversionError(WorkerError):
    """A converter raised an exception (reported by the worker)."""

    def __init__(self, module: str, type_name: str, message: str, traceback: str = "") -> None:
        self.module = module
        self.type_name = type_name
        self.traceback = traceback
        super().__init__(f"{module}: {type_name}: {message}")


class UnavailableError(XfcError):
    """A module needed for the conversion is installed but can't run (its probe failed)."""


class OutputError(XfcError):
    """A conversion finished but its output is missing, empty, of the wrong format, or can't be
    moved into place."""


class Cancelled(XfcError):
    """The job was cancelled. Raised by ``Progress.check()`` and by the engine."""
