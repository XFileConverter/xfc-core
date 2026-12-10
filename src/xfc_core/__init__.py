"""XFileConverter core.

Format model, conversion planner, converter API, worker protocol and module boot. Standard library
only. See DESIGN.md in the xfc-core repository.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

PROTOCOL_VERSION = 1
"""Version of the host ↔ worker protocol. A host refuses workers that speak another version."""


def _read_version() -> str:
    # Installed in a root (and in a dev checkout) the package sits in <module dir>/src/xfc_core,
    # next to the module's pyproject.toml. Installed with pip (as another module's dev
    # dependency) there is package metadata instead.
    pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    try:
        with pyproject.open("rb") as f:
            project = tomllib.load(f).get("project", {})
        if project.get("name") == "xfc-core":
            return str(project["version"])
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        pass
    try:
        from importlib.metadata import version

        return version("xfc-core")
    except Exception:  # noqa: BLE001 - any failure means "unknown"
        return "0.0.0"


__version__ = _read_version()
