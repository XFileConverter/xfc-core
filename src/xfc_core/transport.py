"""Moving internal-format objects between processes. See DESIGN.md §6.3 and D5.

An internal-format class (named by its format's ``api`` key) implements::

    def __xfc_dump__(self) -> tuple[dict, dict[str, bytes | memoryview]]: ...
    @classmethod
    def __xfc_load__(cls, meta: dict, buffers: dict[str, memoryview]) -> Self: ...

``meta`` must be JSON-serializable. Hops within one module never get here: the worker passes
the object itself (fused). Between modules core uses a transport; phase 1 has the file
transport, which writes each buffer to a file in the job dir. Shared memory and pipes can be
added later as further transports without changing converters.
"""

from __future__ import annotations

import mmap
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .errors import ProtocolError

_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def dump_object(obj: Any) -> tuple[dict[str, Any], dict[str, bytes | memoryview]]:
    """``obj.__xfc_dump__()``, checked: (JSON-compatible meta, named buffers)."""
    dump = getattr(obj, "__xfc_dump__", None)
    if dump is None:
        raise TypeError(f"{type(obj).__name__} has no __xfc_dump__(); it can't leave its process")
    meta, buffers = dump()
    if not isinstance(meta, dict) or not isinstance(buffers, dict):
        raise TypeError(f"{type(obj).__name__}.__xfc_dump__() must return (dict, dict)")
    return meta, buffers


class Transport(ABC):
    """A way of moving internal-format objects between processes (by descriptor)."""

    name: str

    @abstractmethod
    def dump(self, obj: Any, fmt: str, directory: Path) -> dict[str, Any]:
        """Serialize ``obj`` (of internal format ``fmt``); return a JSON descriptor."""

    @abstractmethod
    def load(self, descriptor: dict[str, Any], cls: type) -> Any:
        """Rebuild the object described by ``descriptor`` as ``cls``."""


class FileTransport(Transport):
    """Buffers as files in the job dir, read back through read-only memory maps."""

    name = "file"

    def dump(self, obj: Any, fmt: str, directory: Path) -> dict[str, Any]:
        meta, buffers = dump_object(obj)
        directory.mkdir(parents=True, exist_ok=True)
        entries = []
        for i, (name, data) in enumerate(buffers.items()):
            path = directory / f"{i:03d}-{_SAFE.sub('_', name)[:40]}.bin"
            with path.open("wb") as f:
                f.write(data)
            entries.append(
                {"name": name, "path": str(path), "size": len(memoryview(data).cast("B"))}
            )
        return {"transport": self.name, "format": fmt, "meta": meta, "buffers": entries}

    def load(self, descriptor: dict[str, Any], cls: type) -> Any:
        buffers: dict[str, memoryview] = {}
        for entry in descriptor.get("buffers", []):
            path = Path(entry["path"])
            if entry["size"] == 0:
                buffers[entry["name"]] = memoryview(b"")
                continue
            with path.open("rb") as f:
                mapped = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            buffers[entry["name"]] = memoryview(mapped)
        load = getattr(cls, "__xfc_load__", None)
        if load is None:
            raise TypeError(f"{cls.__name__} has no __xfc_load__()")
        return load(descriptor.get("meta", {}), buffers)


TRANSPORTS: dict[str, Transport] = {t.name: t for t in (FileTransport(),)}


def get_transport(name: str) -> Transport:
    """The transport named in a descriptor (``ProtocolError`` if unknown)."""
    try:
        return TRANSPORTS[name]
    except KeyError:
        raise ProtocolError(f"unknown transport {name!r}") from None
