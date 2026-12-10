"""Installed modules (``state/installed.json``, read-only here) and process snapshots.

The manager writes ``installed.json``; core only reads the ``active`` entry of each module. A
**snapshot** fixes the module versions one process (and every worker it starts) uses, so they
can't change under a running program. See DESIGN.md §7.2.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import StateError
from .root import Root, atomic_write
from .versions import Version

INSTALLED_SCHEMA = 1
SNAPSHOT_SCHEMA = 1
ENV_SNAPSHOT = "XFC_SNAPSHOT"


@dataclass(frozen=True)
class ModuleRecord:
    """The active version of one installed module."""

    id: str
    version: str
    source: str  # "registry:<name>", "repo:<owner/name>", "path"
    dir: Path  # where its pyproject.toml, src/ and .venv/ are

    @property
    def is_link(self) -> bool:
        return self.source == "path"


def _read_json(path: Path, what: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as e:
        raise StateError(f"can't read {what} {path}: {e}") from None
    if not isinstance(data, dict):
        raise StateError(f"{what} {path} is not a JSON object")
    return data


def load_installed(root: Root) -> dict[str, ModuleRecord]:
    """Active modules from ``installed.json`` (empty if the file doesn't exist yet)."""
    try:
        data = _read_json(root.installed_file, "installed state")
    except FileNotFoundError:
        return {}
    if data.get("schema") != INSTALLED_SCHEMA:
        raise StateError(f"{root.installed_file}: unsupported schema {data.get('schema')!r}")
    out: dict[str, ModuleRecord] = {}
    for module_id, entry in (data.get("modules") or {}).items():
        active = entry.get("active") if isinstance(entry, dict) else None
        if not active:
            continue
        try:
            version = str(Version.parse(active["version"]))
            source = str(active.get("source", ""))
            if source == "path":
                directory = root.resolve(active["path"])
            else:
                directory = root.module_dir(module_id, version)
        except (KeyError, TypeError, ValueError) as e:
            raise StateError(f"{root.installed_file}: bad entry for {module_id}: {e}") from None
        out[module_id] = ModuleRecord(module_id, version, source, directory)
    return out


@dataclass(frozen=True)
class Snapshot:
    """The module versions a process uses. Passed to workers through ``XFC_SNAPSHOT``."""

    root: Root
    modules: dict[str, ModuleRecord]

    @classmethod
    def from_installed(cls, root: Root) -> Snapshot:
        return cls(root, load_installed(root))

    def get(self, module_id: str) -> ModuleRecord:
        try:
            return self.modules[module_id]
        except KeyError:
            raise StateError(f"module {module_id} is not installed") from None

    def __contains__(self, module_id: object) -> bool:
        return module_id in self.modules

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "modules": {
                m.id: {"version": m.version, "source": m.source, "dir": self.root.relative(m.dir)}
                for m in self.modules.values()
            },
        }

    @classmethod
    def from_json(cls, root: Root, data: dict[str, Any]) -> Snapshot:
        if data.get("schema") != SNAPSHOT_SCHEMA:
            raise StateError(f"unsupported snapshot schema {data.get('schema')!r}")
        mods = {
            mid: ModuleRecord(mid, e["version"], e.get("source", ""), root.resolve(e["dir"]))
            for mid, e in data.get("modules", {}).items()
        }
        return cls(root, mods)

    def write(self, path: Path) -> Path:
        atomic_write(path, json.dumps(self.to_json(), indent=1, sort_keys=True))
        return path

    @classmethod
    def read(cls, root: Root, path: Path) -> Snapshot:
        try:
            return cls.from_json(root, _read_json(path, "snapshot"))
        except FileNotFoundError:
            raise StateError(f"snapshot {path} not found") from None
        except (KeyError, TypeError) as e:
            raise StateError(f"invalid snapshot {path}: {e}") from None

    @classmethod
    def from_env(cls, root: Root) -> Snapshot:
        """The snapshot named by ``XFC_SNAPSHOT``, else the current installed state."""
        value = os.environ.get(ENV_SNAPSHOT)
        return cls.read(root, Path(value)) if value else cls.from_installed(root)
