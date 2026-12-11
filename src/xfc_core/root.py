"""The install root and every path in it. See the architecture's §2 (installed layout).

Nothing outside the root is ever written, and only paths relative to the root are stored, so the
root can be moved or copied.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from .errors import StateError

ENV_ROOT = "XFC_ROOT"


class Root:
    """An XFileConverter installation folder (portable: everything lives inside it), with the paths
    of its parts: ``modules/``, ``runtime/``, ``config/``, ``state/``, ``data/``, ``cache/``,
    ``logs/``.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).resolve()

    @classmethod
    def from_env(cls) -> Root:
        """The root of the running process, from ``XFC_ROOT`` (set by the launcher). Raises
        ``StateError`` if it isn't set or isn't a folder.
        """
        value = os.environ.get(ENV_ROOT)
        if not value:
            raise StateError(
                f"{ENV_ROOT} is not set: start XFileConverter through its launcher "
                "(or, in development, from a dev root: ./xfc-dev/xfcdev.py dev-root)"
            )
        root = cls(value)
        if not root.path.is_dir():
            raise StateError(f"{ENV_ROOT}={value} is not a directory")
        return root

    def __repr__(self) -> str:
        return f"Root({str(self.path)!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Root) and other.path == self.path

    def __hash__(self) -> int:
        return hash(self.path)

    # ---- layout -------------------------------------------------------------------------

    @property
    def modules_dir(self) -> Path:
        return self.path / "modules"

    @property
    def runtime_dir(self) -> Path:
        return self.path / "runtime"

    @property
    def config_dir(self) -> Path:
        return self.path / "config"

    @property
    def state_dir(self) -> Path:
        return self.path / "state"

    @property
    def installed_file(self) -> Path:
        return self.state_dir / "installed.json"

    @property
    def instances_dir(self) -> Path:
        return self.state_dir / "instances"

    @property
    def jobs_dir(self) -> Path:
        return self.path / "cache" / "jobs"

    @property
    def downloads_dir(self) -> Path:
        return self.path / "cache" / "downloads"

    @property
    def uv_cache_dir(self) -> Path:
        return self.path / "cache" / "uv"

    @property
    def index_cache_dir(self) -> Path:
        return self.state_dir / "index-cache"

    @property
    def config_backup_dir(self) -> Path:
        return self.state_dir / "config-backup"

    @property
    def manager_lock(self) -> Path:
        return self.state_dir / "manager.lock"

    @property
    def launch_file(self) -> Path:
        """Pointer file for launchers: the python, core src and manager src to start with."""
        return self.state_dir / "launch.ptr"

    @property
    def restart_dir(self) -> Path:
        """Restart requests, one file per launcher (``<token>.json``)."""
        return self.state_dir / "restart"

    @property
    def sources_file(self) -> Path:
        """Custom registries and module sources of the manager."""
        return self.config_dir / "sources.toml"

    @property
    def secrets_file(self) -> Path:
        return self.config_dir / "secrets.toml"

    @property
    def logs_dir(self) -> Path:
        return self.path / "logs"

    def module_dir(self, module_id: str, version: str) -> Path:
        """``conv.pillow`` 1.4.0 → ``modules/conv/pillow/1.4.0``."""
        kind, _, name = module_id.partition(".")
        if not kind or not name:
            raise StateError(f"invalid module id {module_id!r}")
        return self.modules_dir / kind / name / str(version)

    def config_file(self, module_id: str) -> Path:
        """``config/<module-id>.toml``: the module's settings."""
        return self.config_dir / f"{module_id}.toml"

    def data_dir(self, module_id: str) -> Path:
        """``data/<module-id>/``: persistent data that survives updates (not created here)."""
        return self.path / "data" / module_id

    def cache_dir(self, module_id: str) -> Path:
        """``cache/<module-id>/``: disposable data (not created here)."""
        return self.path / "cache" / module_id

    # ---- paths stored in files ----------------------------------------------------------

    def relative(self, path: Path | str) -> str:
        """How to store a path: relative to the root (with '/'), whenever that is possible."""
        p = Path(path)
        if not p.is_absolute():
            return p.as_posix()
        try:
            return Path(os.path.relpath(p.resolve(), self.path)).as_posix()
        except ValueError:  # another drive on Windows
            return str(p)

    def resolve(self, stored: str) -> Path:
        """The opposite of ``relative``."""
        p = Path(stored)
        return p if p.is_absolute() else (self.path / p).resolve()

    # ---- interpreter --------------------------------------------------------------------

    def runtime_dir_for(self, version: str) -> Path:
        """``runtime/python-<version>/``."""
        return self.runtime_dir / f"python-{version}"

    def runtime_python(self) -> Path:
        """The interpreter for new processes.

        1. the runtime that ``installed.json`` points at (``"runtime": {"python": "3.13.18"}``);
        2. else the newest ``runtime/python-X.Y.Z/`` (by version, not text order);
        3. else, in a dev root without a runtime, the base interpreter of the running Python,
           never a venv's.
        """
        pointer = self._runtime_pointer()
        if pointer:
            d = self.runtime_dir_for(pointer)
            exe = python_in(d)
            if exe is None:
                raise StateError(f"the runtime {d} (from installed.json) has no Python executable")
            return exe
        candidates = sorted(
            (d for d in self.runtime_dir.glob("python-*") if d.is_dir()),
            key=lambda d: _version_key(d.name[len("python-") :]),
            reverse=True,
        )
        for d in candidates:
            exe = python_in(d)
            if exe is not None:
                return exe
        if candidates:
            raise StateError(f"no Python executable found in {candidates[0]}")
        return Path(getattr(sys, "_base_executable", sys.executable))

    def _runtime_pointer(self) -> str | None:
        try:
            data = json.loads(self.installed_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        runtime = data.get("runtime") if isinstance(data, dict) else None
        value = runtime.get("python") if isinstance(runtime, dict) else None
        return value if isinstance(value, str) and value else None


def python_in(runtime: Path) -> Path | None:
    """The Python executable of a runtime directory (Windows or POSIX layout)."""
    for exe in (runtime / "python.exe", runtime / "bin" / "python3", runtime / "bin" / "python"):
        if exe.is_file():
            return exe
    return None


def _version_key(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else -1)
    return tuple(parts)


def atomic_write(path: Path, data: str | bytes) -> None:
    """Write a file so readers see either the old or the new content, never a partial one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
