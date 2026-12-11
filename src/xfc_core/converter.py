"""The converter API. A converter module subclasses ``Converter``::

    from xfc_core.converter import Converter, Job, Progress, Result

    class PillowConverter(Converter):
        def convert(self, job: Job, progress: Progress) -> Result:
            ...

Converters run inside worker processes (see ``xfc_core.worker``). See DESIGN.md §6.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import Cancelled

if TYPE_CHECKING:
    from .context import ModuleContext

__all__ = ["Availability", "Cancelled", "Converter", "Job", "Progress", "Result"]


@dataclass(frozen=True)
class Availability:
    """Result of ``Converter.probe()``."""

    ok: bool = True
    reason: str | None = None
    disabled: tuple[tuple[str, str], ...] = ()  # (from, to) pairs this install can't do

    @classmethod
    def unavailable(cls, reason: str) -> Availability:
        """The module can't work here; ``reason`` is shown to the user and the planner routes around
        it.
        """
        return cls(False, reason)


@dataclass(frozen=True)
class Job:
    """One step of a conversion, as the converter sees it."""

    id: str
    source: str  # format id of this step's input
    target: str  # format id this step must produce
    input: Any  # Path, or an internal-format object
    output: Path | None  # where to write; None when the target is internal (return an object)
    output_dir: Path  # where extra outputs go (multi-output conversions)
    workdir: Path  # private scratch dir, deleted after the job
    options: Mapping[str, Any] = field(default_factory=dict)  # validated options of this step
    conversion: int = 0  # index of the [[tool.xfc.conversions]] entry used

    @property
    def input_path(self) -> Path:
        if not isinstance(self.input, Path):
            raise TypeError(f"{self.source} input is an object, not a file")
        return self.input


@dataclass
class Result:
    """What ``convert()`` returns: the files it wrote (``outputs``, default ``[job.output]``), or
    ``object`` for an internal target, plus ``warnings`` shown to the user.
    """

    outputs: list[Path] = field(default_factory=list)  # files written (default: [job.output])
    object: Any = None  # internal-format object, when the target is internal
    warnings: list[str] = field(default_factory=list)


class Progress:
    """Reports progress to the host and carries the cancel request.

    ``update`` is cheap to call often: messages are throttled. Long loops should call
    ``check()``, which raises ``Cancelled`` once the host asked to cancel.
    """

    def __init__(
        self,
        emit: Callable[[float | None, str | None], None] | None = None,
        cancel: threading.Event | None = None,
        min_interval: float = 0.1,
    ) -> None:
        self._emit = emit
        self._cancel = cancel or threading.Event()
        self._min_interval = min_interval
        self._last: float | None = None  # the first update is always sent

    def update(self, fraction: float | None = None, message: str | None = None) -> None:
        """Report progress of this step: ``fraction`` in 0..1 (None: unknown) and an optional
        message. Throttled; a final 1.0 is always sent.
        """
        if fraction is not None:
            fraction = min(max(float(fraction), 0.0), 1.0)
        now = time.monotonic()
        final = fraction is not None and fraction >= 1.0
        due = self._last is None or now - self._last >= self._min_interval
        if self._emit is not None and (final or due):
            self._last = now
            self._emit(fraction, message)

    def check(self) -> None:
        """Raise ``Cancelled`` if the user cancelled. Call it regularly in long loops."""
        if self._cancel.is_set():
            raise Cancelled("cancelled")

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()


class Converter(ABC):
    """Base class of every converter (named by ``[tool.xfc.converter] entry``).

    Created once per worker with the module's ``ModuleContext`` as ``self.ctx``; ``convert()`` is
    then called for each step of each job, one at a time.
    """

    def __init__(self, ctx: ModuleContext) -> None:
        self.ctx = ctx

    def probe(self) -> Availability:
        """Check that everything the converter needs is present (a binary, a codec…)."""
        return Availability()

    @abstractmethod
    def convert(self, job: Job, progress: Progress) -> Result:
        """Convert ``job.input`` to ``job.target``. Raise any exception to fail."""
