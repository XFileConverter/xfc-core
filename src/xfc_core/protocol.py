"""Host ↔ worker protocol: one JSON object per line (ASCII, so UTF-8 too). See DESIGN.md §8.

Worker → host: ``ready``, ``availability``, ``progress``, ``result``, ``error``.
Host → worker: ``probe``, ``run``, ``cancel``, ``shutdown``.
"""

from __future__ import annotations

import json
import threading
from typing import IO, Any

from . import PROTOCOL_VERSION
from .errors import ProtocolError

__all__ = ["PROTOCOL_VERSION", "Channel", "decode", "encode"]

READY = "ready"
PROBE = "probe"
AVAILABILITY = "availability"
RUN = "run"
PROGRESS = "progress"
RESULT = "result"
ERROR = "error"
CANCEL = "cancel"
SHUTDOWN = "shutdown"


def encode(msg: dict[str, Any]) -> bytes:
    """One protocol line. Non-ASCII characters are sent as JSON ``\\u`` escapes, so strings
    that aren't valid Unicode round-trip too: a file name that isn't valid UTF-8 is a str with
    lone surrogates (``os.fsdecode``), which UTF-8 can't encode but JSON escapes can carry.
    Raises ``ProtocolError`` if the message can't be encoded."""
    try:
        text = json.dumps(msg, separators=(",", ":"), ensure_ascii=True)
    except (TypeError, ValueError) as e:
        raise ProtocolError(f"can't encode a {msg.get('type')!r} message: {e}") from None
    return (text + "\n").encode("ascii")


def decode(line: bytes) -> dict[str, Any]:
    try:
        msg = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ProtocolError(f"malformed protocol line {line[:200]!r}: {e}") from None
    if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
        raise ProtocolError(f"protocol message without a type: {line[:200]!r}")
    return msg


class Channel:
    """A pair of binary streams speaking the protocol. ``send`` is thread-safe."""

    def __init__(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        self._reader = reader
        self._writer = writer
        self._lock = threading.Lock()

    def send(self, msg: dict[str, Any]) -> None:
        self.write(encode(msg))

    def write(self, data: bytes) -> None:
        """Send an already encoded message."""
        with self._lock:
            self._writer.write(data)
            self._writer.flush()

    def recv(self) -> dict[str, Any] | None:
        """The next message, or None at end of stream."""
        line = self._reader.readline()
        if not line:
            return None
        return decode(line)
