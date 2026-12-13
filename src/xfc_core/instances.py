"""Running XFileConverter instances and the module versions each one uses.

Every entry-point process registers itself at start (boot does it). The manager reads the
registry before it activates or deletes versions, and the launcher (phase 3) before it activates
staged versions. An instance is two files in ``state/instances/``:

- ``<pid>-<token>.instance.lock``: locked by the process for its whole life;
- ``<pid>-<token>.instance.json``: its snapshot, written *after* the lock is taken.

An instance is alive exactly when its lock file is locked. The OS releases the lock when the
process exits or crashes, so neither a crash nor a reused pid can make a dead instance look alive.
Readers only look at ``.json`` files, so a process that is still registering is never mistaken
for a dead one. See xfc-manager's DESIGN.md (decision M4).

The root launcher registers too (``module = "launcher"``) and passes its token to the entry point
it starts in ``XFC_LAUNCHER``; the entry's instance records it as ``parent``. ``others_running()``
leaves out the caller's own launcher, so an entry point running under its launcher still counts
as the only instance (DESIGN-launcher.md, L3).
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .lock import FileLock, is_locked
from .root import Root, atomic_write
from .state import Snapshot

log = logging.getLogger("xfc.core")

INSTANCE_SCHEMA = 1
_JSON = ".instance.json"
_LOCK = ".instance.lock"
ENV_LAUNCHER = "XFC_LAUNCHER"  # token of the launcher that started this process


@dataclass(frozen=True)
class InstanceInfo:
    """A live instance, as another process sees it."""

    pid: int
    module: str  # the entry point it runs, e.g. "entry.cli"
    started: float
    versions: dict[str, str]  # module id -> version it uses
    file: Path
    token: str = ""  # "<pid>-<random>", the instance's file name without the suffix
    parent: str | None = None  # token of the launcher that started it
    python: Path | None = None  # the interpreter it runs (a runtime gc must keep)

    def uses_path(self, directory: Path) -> bool:
        """True if the instance's interpreter is inside ``directory`` (compared with symlinked
        directories resolved, as the interpreter's path is stored)."""
        if self.python is None:
            return False
        return self.python.is_relative_to(directory) or self.python.is_relative_to(
            os.path.realpath(directory)
        )

    def uses(self, module_id: str, version: str) -> bool:
        return self.versions.get(module_id) == version


class Instance:
    """The registration of the current process. Keep it referenced while the process runs;
    ``close()`` (also run at exit) removes it."""

    def __init__(
        self, root: Root, snapshot: Snapshot, module: str, parent: str | None = None
    ) -> None:
        self.root = root
        self.token = f"{os.getpid()}-{secrets.token_hex(4)}"
        base = root.instances_dir / self.token
        self.json_file = base.with_name(base.name + _JSON)
        self.lock_file = base.with_name(base.name + _LOCK)
        self._lock = FileLock(self.lock_file).acquire()
        data: dict[str, Any] = {
            "schema": INSTANCE_SCHEMA,
            "pid": os.getpid(),
            "module": module,
            "started": time.time(),
            "token": self.token,
            "parent": parent,
            "python": _stored_path(root, Path(sys.executable)),
            "snapshot": snapshot.to_json(),
        }
        atomic_write(self.json_file, json.dumps(data, indent=1, sort_keys=True))
        atexit.register(self.close)

    def close(self) -> None:
        if not self._lock.locked:
            return
        self.json_file.unlink(missing_ok=True)
        self._lock.release()
        try:
            self.lock_file.unlink(missing_ok=True)
        except OSError:  # Windows: another process is probing it right now; it cleans up
            pass


def _stored_path(root: Root, path: Path) -> str:
    """Relative to the root when inside it, else absolute. The directories are resolved like
    ``Root.path`` (a root reached through a symlink is still recognised), but the file itself is
    kept as named (a runtime's ``bin/python3`` is a symlink), so the path stays inside the
    runtime dir it belongs to."""
    path = Path(os.path.realpath(os.path.abspath(path.parent))) / path.name
    if path.is_relative_to(root.path):
        return Path(os.path.relpath(path, root.path)).as_posix()
    return str(path)


def _load_path(root: Root, stored: str) -> Path:
    return Path(os.path.abspath(root.path / stored))


def register(root: Root, snapshot: Snapshot, module: str, parent: str | None = None) -> Instance:
    """Register the current process. ``parent`` defaults to ``XFC_LAUNCHER``."""
    if parent is None:
        parent = os.environ.get(ENV_LAUNCHER) or None
    return Instance(root, snapshot, module, parent)


def live_instances(root: Root, *, cleanup: bool = True) -> list[InstanceInfo]:
    """Every instance that is still running. With ``cleanup``, the files of dead ones are
    removed."""
    out: list[InstanceInfo] = []
    if not root.instances_dir.is_dir():
        return out
    for json_file in sorted(root.instances_dir.glob("*" + _JSON)):
        lock_file = json_file.with_name(json_file.name[: -len(_JSON)] + _LOCK)
        if not is_locked(lock_file):
            if cleanup:
                _remove_dead(json_file, lock_file)
            continue
        try:
            data = json.loads(json_file.read_text(encoding="utf-8"))
            versions = {
                mid: str(entry["version"]) for mid, entry in data["snapshot"]["modules"].items()
            }
            out.append(
                InstanceInfo(
                    pid=int(data["pid"]),
                    module=str(data.get("module", "")),
                    started=float(data.get("started", 0)),
                    versions=versions,
                    file=json_file,
                    token=str(data.get("token") or json_file.name[: -len(_JSON)]),
                    parent=data.get("parent") or None,
                    python=_load_path(root, data["python"]) if data.get("python") else None,
                )
            )
        except (OSError, ValueError, KeyError, TypeError) as e:
            # alive but unreadable: report it with no versions, so callers stay careful
            log.warning("unreadable instance file %s: %s", json_file, e)
            out.append(InstanceInfo(0, "", 0.0, {}, json_file))
    return out


def others_running(root: Root) -> list[InstanceInfo]:
    """Live instances other than the current process and the launcher that started it."""
    launcher = os.environ.get(ENV_LAUNCHER) or None
    return [
        i
        for i in live_instances(root)
        if i.pid != os.getpid() and (launcher is None or i.token != launcher)
    ]


def _remove_dead(json_file: Path, lock_file: Path) -> None:
    for p in (json_file, lock_file):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
