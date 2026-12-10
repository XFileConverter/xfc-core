"""The install root and every path in it. See the architecture's §2 (installed layout).

Nothing outside the root is ever written, and only paths relative to the root are stored, so the
root can be moved or copied.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from .errors import StateError

ENV_ROOT = "XFC_ROOT"


class Root:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).resolve()

    @classmethod
    def from_env(cls) -> Root:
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
    def logs_dir(self) -> Path:
        return self.path / "logs"

    def module_dir(self, module_id: str, version: str) -> Path:
        """``conv.pillow`` 1.4.0 → ``modules/conv/pillow/1.4.0``."""
        kind, _, name = module_id.partition(".")
        if not kind or not name:
            raise StateError(f"invalid module id {module_id!r}")
        return self.modules_dir / kind / name / str(version)

    def config_file(self, module_id: str) -> Path:
        return self.config_dir / f"{module_id}.toml"

    def data_dir(self, module_id: str) -> Path:
        return self.path / "data" / module_id

    def cache_dir(self, module_id: str) -> Path:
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

    def runtime_python(self) -> Path:
        """The interpreter for new processes: the root's runtime, or (in a dev root without
        one) the base interpreter of the running Python, never a venv's."""
        candidates = sorted(self.runtime_dir.glob("python-*"), reverse=True)
        for d in candidates:
            for exe in (d / "python.exe", d / "bin" / "python3", d / "bin" / "python"):
                if exe.is_file():
                    return exe
        if candidates:
            raise StateError(f"no Python executable found in {candidates[0]}")
        return Path(getattr(sys, "_base_executable", sys.executable))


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
