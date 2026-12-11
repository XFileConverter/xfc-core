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
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import secrets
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


@dataclass(frozen=True)
class InstanceInfo:
    """A live instance, as another process sees it."""

    pid: int
    module: str  # the entry point it runs, e.g. "entry.cli"
    started: float
    versions: dict[str, str]  # module id -> version it uses
    file: Path

    def uses(self, module_id: str, version: str) -> bool:
        return self.versions.get(module_id) == version


class Instance:
    """The registration of the current process. Keep it referenced while the process runs;
    ``close()`` (also run at exit) removes it."""

    def __init__(self, root: Root, snapshot: Snapshot, module: str) -> None:
        self.root = root
        base = root.instances_dir / f"{os.getpid()}-{secrets.token_hex(4)}"
        self.json_file = base.with_name(base.name + _JSON)
        self.lock_file = base.with_name(base.name + _LOCK)
        self._lock = FileLock(self.lock_file).acquire()
        data: dict[str, Any] = {
            "schema": INSTANCE_SCHEMA,
            "pid": os.getpid(),
            "module": module,
            "started": time.time(),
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


def register(root: Root, snapshot: Snapshot, module: str) -> Instance:
    return Instance(root, snapshot, module)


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
                )
            )
        except (OSError, ValueError, KeyError, TypeError) as e:
            # alive but unreadable: report it with no versions, so callers stay careful
            log.warning("unreadable instance file %s: %s", json_file, e)
            out.append(InstanceInfo(0, "", 0.0, {}, json_file))
    return out


def others_running(root: Root) -> list[InstanceInfo]:
    """Live instances other than the current process."""
    return [i for i in live_instances(root) if i.pid != os.getpid()]


def _remove_dead(json_file: Path, lock_file: Path) -> None:
    for p in (json_file, lock_file):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
